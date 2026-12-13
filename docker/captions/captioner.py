"""Pluto live captioner.

Listens to a live channel's audio (FFmpeg pulls the HLS/TS stream and hands over
16 kHz mono PCM), transcribes it in short chunks and labels every stretch of
speech with a speaker number that stays the same for that voice while the
channel plays. The add-on polls /cues and draws the text in the speaker's colour.

Local mode (default): faster-whisper (tiny.en, int8) for the words, sherpa-onnx
(pyannote segmentation + TitaNet embeddings) for who is talking.
API mode: OpenAI's diarizing transcription, with short reference clips of the
speakers already heard so the numbering stays put between chunks.

HTTP API (JSON):
  POST /start {"url", "headers": {}, "mode": "local"|"openai", "api_key": ""}
  GET  /cues?since=<id>   -> {"cues": [{"id", "start", "end", "speaker", "text"}], "state", "error"}
  POST /stop
  GET  /health
Cue times are Unix seconds at the stream's live edge.
"""
import base64
import io
import json
import os
import subprocess
import tarfile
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
WHISPER_MODEL = os.environ.get('WHISPER_MODEL', 'tiny.en')
THREADS = int(os.environ.get('THREADS', '3'))
# FFmpeg joins an HLS stream one segment back from the live edge by default
# (-live_start_index -1), so audio arriving now was broadcast about this long ago.
EDGE_OFFSET = float(os.environ.get('EDGE_OFFSET', '6'))
MAX_CUE_CHARS = 64
MAX_SPEAKERS = 8
# Cosine distance under which a voice is the same speaker heard before.
SAME_SPEAKER = float(os.environ.get('SAME_SPEAKER', '0.6'))
CUE_HISTORY = 600
# Seconds of a voice needed before its embedding is trusted to name the speaker.
MIN_VOICE = 1.5
REFERENCE_SECONDS = 5.0
OPENAI_URL = 'https://api.openai.com/v1/audio/transcriptions'
OPENAI_MODEL = os.environ.get('OPENAI_MODEL', 'gpt-4o-transcribe-diarize')

SEGMENTATION = ('https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/'
                'sherpa-onnx-pyannote-segmentation-3-0.tar.bz2',
                'sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx')
EMBEDDING = ('https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/'
             'nemo_en_titanet_small.onnx', 'nemo_en_titanet_small.onnx')


def log(message):
    print(time.strftime('%H:%M:%S'), message, flush=True)


def fetch_models():
    """Download the diarization models into MODEL_DIR once; faster-whisper caches its own there."""
    os.makedirs(MODEL_DIR, exist_ok=True)
    seg = os.path.join(MODEL_DIR, SEGMENTATION[1])
    if not os.path.exists(seg):
        log('Downloading speaker segmentation model')
        with urllib.request.urlopen(SEGMENTATION[0], timeout=120) as response:
            with tarfile.open(fileobj=io.BytesIO(response.read()), mode='r:bz2') as archive:
                archive.extractall(MODEL_DIR)
    emb = os.path.join(MODEL_DIR, EMBEDDING[1])
    if not os.path.exists(emb):
        log('Downloading speaker embedding model')
        urllib.request.urlretrieve(EMBEDDING[0], emb)
    return seg, emb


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


class SpeakerBank:
    """Numbers voices 1, 2, 3... and recognises them again from their embeddings."""

    def __init__(self):
        self.centroids = []
        self.counts = []

    def assign(self, embedding):
        embedding = embedding / (np.linalg.norm(embedding) + 1e-9)
        if self.centroids:
            distances = [1 - float(np.dot(embedding, c) / (np.linalg.norm(c) + 1e-9)) for c in self.centroids]
            best = int(np.argmin(distances))
            if distances[best] < SAME_SPEAKER or len(self.centroids) >= MAX_SPEAKERS:
                n = self.counts[best]
                self.centroids[best] = (self.centroids[best] * n + embedding) / (n + 1)
                self.counts[best] = n + 1
                return best + 1
        self.centroids.append(embedding)
        self.counts.append(1)
        if len(self.centroids) > 1:
            log('New voice {} (nearest known {:.2f} away)'.format(len(self.centroids), min(distances)))
        return len(self.centroids)


class LocalEngine:
    """faster-whisper words + sherpa-onnx speaker turns, on the CPU."""

    def __init__(self):
        from faster_whisper import WhisperModel
        import sherpa_onnx as so
        seg, emb = fetch_models()
        self.whisper = WhisperModel(WHISPER_MODEL, device='cpu', compute_type='int8',
                                    cpu_threads=THREADS, download_root=MODEL_DIR)
        config = so.OfflineSpeakerDiarizationConfig(
            segmentation=so.OfflineSpeakerSegmentationModelConfig(
                pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=seg), num_threads=1),
            embedding=so.SpeakerEmbeddingExtractorConfig(model=emb, num_threads=1),
            clustering=so.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            min_duration_on=0.2, min_duration_off=0.4)
        self.diarizer = so.OfflineSpeakerDiarization(config)
        self.extractor = so.SpeakerEmbeddingExtractor(
            so.SpeakerEmbeddingExtractorConfig(model=emb, num_threads=1))
        self.bank = SpeakerBank()

    def embed(self, samples):
        stream = self.extractor.create_stream()
        stream.accept_waveform(RATE, samples)
        stream.input_finished()
        return np.array(self.extractor.compute(stream), dtype=np.float32)

    def turns(self, samples):
        """(start, end, speaker number) for every stretch of speech in the chunk."""
        segments = self.diarizer.process(samples).sort_by_start_time()
        speech = {}
        for segment in segments:
            a, b = int(segment.start * RATE), int(segment.end * RATE)
            speech.setdefault(segment.speaker, []).append(samples[a:b])
        local = {}
        longest = max(speech, key=lambda who: sum(len(p) for p in speech[who]), default=None)
        for who, pieces in speech.items():
            audio = np.concatenate(pieces)
            if len(audio) >= MIN_VOICE * RATE:
                local[who] = self.bank.assign(self.embed(audio))
        # Too little of a voice to recognise: lend it the chunk's main speaker.
        fallback = local.get(longest, 1)
        return [(segment.start, segment.end, local.get(segment.speaker, fallback)) for segment in segments]

    def transcribe(self, samples):
        segments, _ = self.whisper.transcribe(samples, language='en', beam_size=1,
                                              word_timestamps=True, vad_filter=True,
                                              condition_on_previous_text=False)
        words = [(w.start, w.end, w.word) for s in segments for w in (s.words or [])]
        if not words:
            return []
        turns = self.turns(samples)

        def speaker_at(t):
            for start, end, speaker in turns:
                if start - 0.3 <= t <= end + 0.3:
                    return speaker
            nearest = min(turns, key=lambda turn: min(abs(turn[0] - t), abs(turn[1] - t)), default=None)
            return nearest[2] if nearest else 1
        return group_words(words, speaker_at)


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
        self.thread.start()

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
            self.cues = self.cues[-CUE_HISTORY:]

    def run(self):
        size = int(CHUNK_SECONDS * RATE) * 2
        try:
            self.process = subprocess.Popen(ffmpeg_command(self.url, self.headers),
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as error:
            self.state, self.error = 'failed', 'ffmpeg: {}'.format(error)
            return
        self.state = 'listening'
        while not self.stop_event.is_set():
            data = b''
            # Audio arrives at playback speed, so the chunk's first byte landed
            # CHUNK_SECONDS before the last one; the edge time is that of the first byte.
            while len(data) < size and not self.stop_event.is_set():
                piece = self.process.stdout.read(size - len(data))
                if not piece:
                    break
                data += piece
            if len(data) < RATE * 2:
                break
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
        if self.process and self.process.poll() not in (None, 0) and not self.stop_event.is_set():
            self.error = (self.process.stderr.read() or b'').decode(errors='replace').strip()[-300:]
            self.state = 'failed'
        else:
            self.state = 'stopped'


class Server:
    def __init__(self):
        self.session = None
        self.engines = {}
        self.lock = threading.Lock()

    def engine(self, mode, api_key):
        if mode == 'openai':
            return OpenAIEngine(api_key)
        if 'local' not in self.engines:
            log('Loading local models')
            self.engines['local'] = LocalEngine()
        self.engines['local'].bank = SpeakerBank()  # new channel, new speaker numbering
        return self.engines['local']

    def start(self, payload):
        with self.lock:
            if self.session:
                self.session.stop()
            engine = self.engine(payload.get('mode') or 'local', payload.get('api_key') or '')
            self.session = Session(payload['url'], payload.get('headers') or {}, engine)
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
    threading.Thread(target=lambda: SERVER.engine('local', ''), daemon=True).start()  # warm up
    log('Pluto captioner listening on port {}'.format(PORT))
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
