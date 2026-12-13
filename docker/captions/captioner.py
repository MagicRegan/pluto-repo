"""Pluto live captioner.

Listens to a live channel's audio (FFmpeg pulls the HLS/TS stream and hands over
16 kHz mono PCM), transcribes it and labels every line with a speaker number that stays the
same for that voice while the channel plays. The add-on polls /cues and draws
the text in the speaker's colour.

Local mode (default): Moonshine Voice streaming (tiny-streaming-en) with its
built-in speaker identification; lines are published as they complete and
republished (same "key") when the speaker label arrives or changes.
API mode: OpenAI's diarizing transcription on 8 s chunks, with short reference
clips of the speakers already heard so the numbering stays put between chunks.

HTTP API (JSON):
  POST /start {"url", "headers": {}, "mode": "local"|"openai", "api_key": ""}
  GET  /cues?since=<id>   -> {"cues": [{"id", "key"?, "start", "end", "speaker", "text"}], "state", "error"}
  POST /stop
  GET  /health
Cue times are Unix seconds at the stream's live edge.
"""
import base64
import io
import json
import os
import subprocess
import threading
import time
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

RATE = 16000
CHUNK_SECONDS = float(os.environ.get('CHUNK_SECONDS', '8'))
PORT = int(os.environ.get('PORT', '8765'))
MODEL_DIR = os.environ.get('MODEL_DIR', '/models')
MOONSHINE_MODEL = os.environ.get('MOONSHINE_MODEL', 'TINY_STREAMING')  # BASE_STREAMING on a Pi 5 with headroom
THREADS = int(os.environ.get('THREADS', '3'))
# FFmpeg joins an HLS stream one segment back from the live edge by default
# (-live_start_index -1), so audio arriving now was broadcast about this long ago.
EDGE_OFFSET = float(os.environ.get('EDGE_OFFSET', '6'))
MAX_CUE_CHARS = 64
MAX_SPEAKERS = 8
CUE_HISTORY = 600
# Seconds of a voice kept as a reference clip for the API's speaker numbering.
REFERENCE_SECONDS = 5.0
OPENAI_URL = 'https://api.openai.com/v1/audio/transcriptions'
OPENAI_MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-transcribe-diarize')


def log(message):
    print(time.strftime('%H:%M:%S'), message, flush=True)


def ffmpeg_command(url, headers):
    command = ['ffmpeg', '-nostdin', '-loglevel', 'error', '-live_start_index', '-1']
    agent = headers.get('User-Agent') or headers.get('user-agent')
    if agent:
        command += ['-user_agent', agent]
    extra = ''.join('{}: {}\r\n'.format(k, v) for k, v in headers.items() if k.lower() != 'user-agent')
    if extra:
        command += ['-headers', extra]
    return command + ['-i', url, '-vn', '-ac', '1', '-ar', str(RATE), '-f', 's16le', '-']


def wav_bytes(samples):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
    return buffer.getvalue()


def group_words(words, speaker_at):
    """Turn timed words into cues: one speaker per cue, broken at MAX_CUE_CHARS.

    `words` are (start, end, text); `speaker_at(t)` names the speaker talking at time t.
    """
    cues = []
    for start, end, text in words:
        speaker = speaker_at((start + end) / 2)
        last = cues[-1] if cues else None
        if last and last['speaker'] == speaker and len(last['text']) + len(text) <= MAX_CUE_CHARS:
            last['text'] = ' '.join((last['text'] + text).split())
            last['end'] = end
        else:
            cues.append({'start': start, 'end': end, 'speaker': speaker, 'text': ' '.join(text.split())})
    return [cue for cue in cues if cue['text']]


class MoonshineEngine:
    """Moonshine Voice streaming transcription with its own speaker identification.

    Audio is fed continuously; the model emits lines as they complete and labels
    the speaker on each (a voice heard before keeps its index), so a session can
    publish a cue the moment its line completes and republish it when the
    speaker label arrives or changes."""

    def __init__(self, publish):
        from moonshine_voice import (Transcriber, ModelArch, get_model_for_language,
                                     get_diarization_model)
        import pathlib
        cache = pathlib.Path(MODEL_DIR)
        path, arch = get_model_for_language('en', ModelArch[MOONSHINE_MODEL], cache_root=cache)
        diarization = get_diarization_model(cache_root=cache)
        self.transcriber = Transcriber(path, arch, options={
            'identify_speakers': '1', 'diarization_model_dir': diarization})
        self.transcriber.add_listener(self._on_line)
        self.publish = publish
        self.lines = {}
        self.started = None

    def start(self, edge):
        self.lines = {}
        self.started = edge
        self.transcriber.start()

    def stop(self):
        try:
            self.transcriber.stop()
        except Exception as error:
            log('Moonshine stop: {}'.format(error))

    def feed(self, samples):
        self.transcriber.add_audio(samples.tolist(), RATE)

    @staticmethod
    def speaker(line):
        """1-based speaker number from the line's spans (the one speaking longest); 0 = not known yet."""
        spans = line.speaker_spans or []
        if not spans:
            return 0
        time_by = {}
        for span in spans:
            time_by[span.speaker_index] = time_by.get(span.speaker_index, 0) + (span.duration or 0.01)
        return max(time_by, key=time_by.get) + 1

    def _on_line(self, event):
        line = event.line
        if not line.is_complete or not (line.text or '').strip():
            return
        cue = {'key': line.line_id, 'start': line.start_time,
               'end': line.start_time + max(line.duration, 0.5),
               'speaker': self.speaker(line), 'text': line.text.strip()[:MAX_CUE_CHARS * 2]}
        if self.lines.get(line.line_id) == (cue['text'], cue['speaker']):
            return
        self.lines[line.line_id] = (cue['text'], cue['speaker'])
        if len(self.lines) > 400:
            for key in sorted(self.lines)[:100]:
                self.lines.pop(key, None)
        self.publish([cue], self.started)


class OpenAIEngine:
    """OpenAI diarized transcription; reference clips keep speaker numbers stable across chunks."""

    def __init__(self, api_key):
        self.api_key = api_key
        self.references = []  # (number, wav bytes)

    def _multipart(self, fields, files):
        boundary = '----PlutoCaptions{}'.format(int(time.time() * 1000))
        body = io.BytesIO()
        for name, value in fields:
            body.write('--{}\r\nContent-Disposition: form-data; name="{}"\r\n\r\n{}\r\n'
                       .format(boundary, name, value).encode())
        for name, filename, data in files:
            body.write('--{}\r\nContent-Disposition: form-data; name="{}"; filename="{}"\r\n'
                       'Content-Type: audio/wav\r\n\r\n'.format(boundary, name, filename).encode())
            body.write(data)
            body.write(b'\r\n')
        body.write('--{}--\r\n'.format(boundary).encode())
        return 'multipart/form-data; boundary={}'.format(boundary), body.getvalue()

    def remember(self, label, samples, segments):
        """Give a newly heard voice the next number, keeping a clip of it for later chunks."""
        number = len(self.references) + 1
        if number > MAX_SPEAKERS:
            return 1
        pieces = [samples[int(s['start'] * RATE):int(s['end'] * RATE)] for s in segments if s.get('speaker') == label]
        clip = np.concatenate(pieces)[:int(REFERENCE_SECONDS * RATE)] if pieces else samples[:0]
        if len(clip) < RATE:
            return 1
        self.references.append((number, wav_bytes(clip)))
        return number

    def transcribe(self, samples):
        fields = [('model', OPENAI_MODEL), ('response_format', 'diarized_json'),
                  ('chunking_strategy', 'auto')]
        files = [('file', 'chunk.wav', wav_bytes(samples))]
        for number, clip in self.references:
            fields.append(('known_speaker_names[]', 'Speaker {}'.format(number)))
            fields.append(('known_speaker_references[]',
                           'data:audio/wav;base64,' + base64.b64encode(clip).decode()))
        content_type, body = self._multipart(fields, files)
        request = urllib.request.Request(OPENAI_URL, data=body, headers={
            'Authorization': 'Bearer ' + self.api_key, 'Content-Type': content_type})
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode())
        cues = []
        labels = {}
        for segment in payload.get('segments') or []:
            label = str(segment.get('speaker') or 'A')
            if label.startswith('Speaker '):
                number = int(label.split()[-1])
            elif label in labels:
                number = labels[label]
            else:
                number = labels[label] = self.remember(label, samples, payload.get('segments') or [])
            text = (segment.get('text') or '').strip()
            if text:
                cues.append({'start': segment['start'], 'end': segment['end'], 'speaker': number, 'text': text})
        return cues


class Session:
    """One channel being listened to."""

    def __init__(self, url, headers, engine):
        self.url, self.headers, self.engine = url, headers, engine
        self.cues = []
        self.next_id = 1
        self.state = 'starting'
        self.error = ''
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.process = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def begin(self):
        self.thread.start()
        return self

    def stop(self):
        self.stop_event.set()
        if self.process:
            try:
                self.process.kill()
            except OSError:
                pass

    def since(self, last_id):
        with self.lock:
            return [cue for cue in self.cues if cue['id'] > last_id]

    def add(self, cues, edge):
        with self.lock:
            for cue in cues:
                cue['id'] = self.next_id
                self.next_id += 1
                cue['start'] = round(edge + cue['start'], 2)
                cue['end'] = round(edge + cue['end'], 2)
                self.cues.append(cue)
                if 'key' in cue:
                    log('{} {}: {}'.format(cue['key'], cue['speaker'], cue['text'])[:160])
            self.cues = self.cues[-CUE_HISTORY:]

    def run(self):
        try:
            self.process = subprocess.Popen(ffmpeg_command(self.url, self.headers),
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as error:
            self.state, self.error = 'failed', 'ffmpeg: {}'.format(error)
            return
        self.state = 'listening'
        if hasattr(self.engine, 'feed'):
            self.stream()
        else:
            self.chunks()
        if self.process and self.process.poll() not in (None, 0) and not self.stop_event.is_set():
            self.error = (self.process.stderr.read() or b'').decode(errors='replace').strip()[-300:]
            self.state = 'failed'
        else:
            self.state = 'stopped'

    def read(self, seconds):
        size = int(seconds * RATE) * 2
        data = b''
        while len(data) < size and not self.stop_event.is_set():
            piece = self.process.stdout.read(size - len(data))
            if not piece:
                break
            data += piece
        return data

    def stream(self):
        """Feed the audio on as it arrives; the engine publishes lines itself (Moonshine)."""
        block = 1.0
        first = True
        try:
            while not self.stop_event.is_set():
                data = self.read(block)
                if len(data) < RATE // 2:
                    break
                if first:
                    # The engine's clock starts at this first sample, which left the
                    # live edge about EDGE_OFFSET + block seconds ago.
                    self.engine.start(time.time() - len(data) / (RATE * 2) - EDGE_OFFSET)
                    first = False
                self.engine.feed(np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0)
        finally:
            if not first:
                self.engine.stop()

    def chunks(self):
        """Transcribe whole chunks (OpenAI)."""
        while not self.stop_event.is_set():
            data = self.read(CHUNK_SECONDS)
            if len(data) < RATE * 2:
                break
            # Audio arrives at playback speed, so the chunk's first byte landed
            # CHUNK_SECONDS before the last one; the edge time is that of the first byte.
            edge = time.time() - len(data) / (RATE * 2) - EDGE_OFFSET
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            started = time.monotonic()
            try:
                cues = self.engine.transcribe(samples)
            except Exception as error:  # keep listening; one bad chunk is not the end
                log('Transcription failed: {}'.format(error))
                self.error = str(error)
                continue
            self.add(cues, edge)
            log('{:.1f}s of audio in {:.1f}s: {}'.format(
                len(samples) / RATE, time.monotonic() - started,
                ' | '.join('{}: {}'.format(c['speaker'], c['text']) for c in cues)[:160]))


class Server:
    def __init__(self):
        self.session = None
        self.engines = {}
        self.lock = threading.Lock()

    def engine(self, mode, api_key, publish):
        if mode == 'openai':
            return OpenAIEngine(api_key)
        if 'local' not in self.engines:
            log('Loading Moonshine')
            self.engines['local'] = MoonshineEngine(publish)
        self.engines['local'].publish = publish
        return self.engines['local']

    def start(self, payload):
        with self.lock:
            if self.session:
                self.session.stop()
            session = Session(payload['url'], payload.get('headers') or {}, None)
            session.engine = self.engine(payload.get('mode') or 'local', payload.get('api_key') or '',
                                         session.add)
            self.session = session.begin()
            return {'state': self.session.state}

    def stop(self):
        with self.lock:
            if self.session:
                self.session.stop()
                self.session = None
        return {'state': 'stopped'}

    def cues(self, since):
        session = self.session
        if not session:
            return {'cues': [], 'state': 'idle', 'error': ''}
        return {'cues': session.since(since), 'state': session.state, 'error': session.error}


SERVER = Server()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, query = self.path.partition('?')
        if path == '/health':
            return self._send({'ok': True, 'state': SERVER.cues(0)['state']})
        if path == '/cues':
            since = 0
            for part in query.split('&'):
                if part.startswith('since='):
                    since = int(part[6:] or 0)
            return self._send(SERVER.cues(since))
        self._send({'error': 'not found'}, 404)

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        payload = json.loads(self.rfile.read(length) or b'{}') if length else {}
        if self.path == '/start' and payload.get('url'):
            return self._send(SERVER.start(payload))
        if self.path == '/stop':
            return self._send(SERVER.stop())
        self._send({'error': 'bad request'}, 400)


def main():
    threading.Thread(target=lambda: SERVER.engine('local', '', lambda cues, edge: None), daemon=True).start()
    log('Pluto captioner listening on port {}'.format(PORT))
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
