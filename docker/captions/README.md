# Pluto live captioner

Writes captions for live channels that carry none. Setup builds and starts it on the Pi
(`docker build -t pluto-captions:local . && docker run -d --name pluto-captions --restart=unless-stopped --network=host -v /var/media/HA/captions/models:/models -e THREADS=3 pluto-captions:local`).

- Audio: FFmpeg pulls the channel (HLS/TS) as 16 kHz mono PCM, one segment behind the live edge.
- Words: faster-whisper `tiny.en` (int8, CPU), 8 s chunks.
- Speakers: sherpa-onnx pyannote segmentation + TitaNet embeddings; a voice heard before keeps its number.
- API mode: OpenAI `gpt-4o-transcribe-diarize` with reference clips of the speakers already heard.

HTTP on port 8765: `POST /start {"url","headers","mode","api_key"}`, `GET /cues?since=<id>`, `POST /stop`, `GET /health`.
Cue times are Unix seconds at the stream's live edge; the add-on draws them `lag` seconds later to match the picture.
