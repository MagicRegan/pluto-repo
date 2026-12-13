# Pluto live captioner

Writes captions for live channels that carry none. Setup builds and starts it on the Pi
(`docker build -t pluto-captions:local . && docker run -d --name pluto-captions --restart=unless-stopped --network=host -v /var/media/HA/captions/models:/models -e THREADS=3 pluto-captions:local`).

- Audio: FFmpeg pulls the channel (HLS/TS) as 16 kHz mono PCM, one segment behind the live edge.
- Words and speakers: Moonshine Voice streaming (`tiny-streaming-en`, `identify_speakers`); lines publish as they complete and are republished with the same `key` once the speaker is known - a voice heard before keeps its number. `MOONSHINE_MODEL=BASE_STREAMING` for more accuracy if the Pi keeps up.
- API mode: OpenAI `gpt-4o-transcribe-diarize` with reference clips of the speakers already heard.

HTTP on port 8765: `POST /start {"url","headers","mode","api_key"}`, `GET /cues?since=<id>` (a cue with a `key` replaces an earlier cue with that key), `POST /stop`, `GET /health`.
Cue times are Unix seconds at the stream's live edge; the add-on draws them `lag` seconds later to match the picture.
