# Cybernet Command voice service

The voice loop for Cybernet Command. It runs on a GPU host (an 8 GB card is plenty, and it can share the card with other workloads) and talks to the wall HUD's browser over WebRTC. The browser carries the microphone and the speaker.

The service has no LLM of its own. The pipeline's "LLM stage" sends each user turn to the orchestrator's Chief and streams the reply back, so spend, tools and the audit trail stay in one place.

```
browser (HUD) ──WebRTC──▶ transport.input()
                          ├─ Silero VAD               (pipecat VADProcessor)
                          ├─ WakeWordProcessor        openWakeWord "hey_jarvis", wake window, barge-in
                          ├─ CybernetWhisperSTT       faster-whisper large-v3-turbo on GPU, small.en CPU fallback
                          ├─ ConversationGate         stand-down → kill switch, wake gate, speaker ID, ambient filter, redaction
                          ├─ OrchestratorLLMProcessor POST /api/chief/converse (SSE), one sentence at a time
                          ├─ Kokoro TTS               bm_fable 50% + bm_george 50%
                          ├─ transport.output() ──WebRTC──▶ browser
                          └─ HeardTextProcessor       records what was played, for barge-in "heard" text
```

Pinned to `pipecat-ai[webrtc,whisper,kokoro]==1.15.0`. Silero VAD is in the core package. Every Pipecat import path in `src/` was checked against the installed 1.15.0 package.

## Quick start (Docker, GPU host)

```bash
cd voice
cp .env.example .env          # set ORCHESTRATOR_URL and VOICE_SERVICE_TOKEN (same value the orchestrator expects)
docker compose up -d --build
curl http://localhost:8810/health
```

The first start downloads Whisper (about 1.6 GB for large-v3-turbo, plus small.en for the fallback) and Kokoro (about 340 MB) into the `voice-models` volume. `/health` reports `"status": "loading"` until the models are ready. Until then, `/api/offer` answers 503.

Requirements on the host: the NVIDIA driver and the NVIDIA Container Toolkit (`docker run --gpus all nvidia/cuda:12.6.3-base-ubuntu24.04 nvidia-smi` must work).

The container uses **host networking**. aiortc picks random UDP ports for WebRTC media, and you cannot pin them to a range, so a bridged container with `ports:` does not work. The HTTP API listens on port 8810 of the host.

## Local development

```bash
cd voice
uv sync                       # creates .venv, installs deps and dev tools
uv run pytest                 # unit tests: no GPU, no models, no network
MODEL_DIR=.models STT_CPU_MODEL=tiny.en uv run cybernet-voice
```

On a Mac there is no CUDA, so STT uses the CPU fallback model automatically.

## HTTP API (port 8810)

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/offer` | Standard Pipecat SmallWebRTC signaling. Body `{"sdp", "type", "pc_id"?, "restart_pc"?, "requestData"?}`. Returns `{"sdp", "type", "pc_id"}`. The orchestrator proxies the HUD's offer here. `requestData.session_id` (optional) sets the Chief session id. |
| PATCH | `/api/offer` | Trickle ICE candidates: `{"pc_id", "candidates": [{"candidate", "sdp_mid", "sdp_mline_index"}]}`. |
| GET | `/health` | Without auth: `status` (`loading`/`ok`/`error`), `version` and `ready`. With auth it adds `gpu_available`, STT model, device and fallback state, TTS voice, wake word, speaker ID and the live sessions. |
| GET | `/config` | The effective configuration. The token is shown only as `"set"`, `"invalid"` or `""`. |
| GET | `/api/voices` | Kokoro voices and the current blend. |
| PUT | `/api/tts/voice` | Switch the voice for every session: `{"voice", "speed"?}`. |
| POST | `/api/tts/preview` | Speak a sample in any voice without changing the live one: `{"voice"?, "speed"?, "text"?}`. Returns WAV. |
| POST | `/api/sessions/{pc_id}/wake` | Tap-to-talk: open the wake window as if the wake word had been heard. |
| POST | `/api/announce` | Speak `{"text"}` on every live session, straight to TTS. Returns `{"sessions": n}`. |

Every endpoint except `/` and the short form of `/health` needs `Authorization: Bearer $VOICE_SERVICE_TOKEN`. If the token is missing, shorter than 24 characters or a placeholder such as `change-me`, the service logs an error at startup and answers 401 to all of them. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

`REQUIRE_OFFER_AUTH=false` turns authentication off on **every** endpoint above, not only `/api/offer`. Use it only on an isolated test network.

## Orchestrator contract (the calls this service makes)

All calls send `Authorization: Bearer $VOICE_SERVICE_TOKEN` to `$ORCHESTRATOR_URL`.

* `POST /api/chief/converse` with `{"text", "session_id", "source": "voice"}`. The orchestrator answers with `text/event-stream`: `data: {"delta": "..."}` repeated, then `data: {"done": true, "reply": "..."}`. An error is `data: {"error": "..."}`. Each sentence is spoken as soon as it is complete. A plain JSON `{"reply": "..."}` response is also accepted.
* `POST /api/killswitch/stand-down` with `{"source": "voice", "phrase": "<what was heard>"}`. The service calls this directly, without a Chief round trip, when it hears a stand-down phrase. The phrase is accepted from any speaker. The service then says "Standing down.", or a failure line if the call failed after one retry.
* `POST /api/voice/state` with `{"state": "idle"|"listening"|"thinking"|"speaking", "text"?, "heard"?}`. This call is best effort: the service posts in order from a background queue, with a 2 s timeout, and never blocks the pipeline.
  * `thinking` carries the user's (redacted) text.
  * `speaking` carries the reply text known so far.
  * After a barge-in, `listening` carries `text` (the planned reply) and `heard` (what the user actually heard: full sentences that finished playing, plus an estimate of the part of the current sentence that played).

## How a turn is handled

1. **Wake.** openWakeWord runs on every audio frame. A detection opens a listening window (`WAKE_LISTEN_SECS`). After each reply finishes, the follow-up window (`FOLLOWUP_WINDOW_SECS`) keeps the service awake without the wake word. The service then falls back to `idle`.
2. **Transcribe.** Silero VAD cuts speech into utterances, and faster-whisper transcribes each one. Utterances spoken while asleep are still transcribed, so "stand down" works without the wake word. To skip them, set `STANDDOWN_REQUIRES_WAKE=true`.
3. **Gate** (this order is the safety contract):
   1. A stand-down phrase calls the kill switch, from any speaker. Speaker ID is bypassed.
   2. The service must have been awake while the words were spoken. An utterance said before the wake word does not count.
   3. If speaker ID is enabled, it must accept the voice.
   4. If the user spoke while the assistant was replying, `BARGE_IN_MODE` decides, and an echo of the assistant's own words is dropped.
   5. The ambient filter checks for fillers and Whisper hallucinations, low confidence or no-speech probability, and (in the follow-up window) whether the text looks addressed to the assistant.
   6. Secrets are redacted: `sk-…`, `ghp_…`, JWTs, long hex or base64 strings, and "password is …".
4. **Converse.** The text goes to the Chief. Sentences go to Kokoro as they complete.
5. **Barge-in.** The wake word (or any speech if `BARGE_IN_MODE=vad`) interrupts the reply. Playback stops, the HTTP stream is cancelled, and `listening` with `heard` is reported.

## Configuration

All settings come from environment variables (or `.env`). `.env.example` lists every variable with its default. List values are comma-separated.

### Server

| Variable | Default | Meaning |
| --- | --- | --- |
| `VOICE_HOST` | `0.0.0.0` | Bind address. |
| `VOICE_PORT` | `8810` | HTTP port. |
| `LOG_LEVEL` | `INFO` | Log level: `DEBUG`, `INFO`, `WARNING`. |
| `REQUIRE_OFFER_AUTH` | `true` | Require the bearer token on every authenticated endpoint (`/api/offer`, `/api/announce`, `/config`, the voice endpoints, tap-to-talk and the detailed `/health`). `false` opens all of them. |
| `ICE_SERVERS` | (empty) | STUN or TURN URLs. Not needed on a flat LAN. |
| `CORS_ORIGINS` | (empty) | Allowed origins, if a browser calls the service directly. |

### Orchestrator

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCHESTRATOR_URL` | `http://localhost:8800` | Orchestrator base URL. |
| `VOICE_SERVICE_TOKEN` | (empty) | Bearer token for every orchestrator call, and the token callers must send to this service. At least 24 characters. This is a secret. |
| `ORCHESTRATOR_TIMEOUT_SECS` | `60` | Read timeout for the converse stream. |
| `STATE_REPORTING_ENABLED` | `true` | Post `/api/voice/state` updates. |
| `VOICE_SESSION_ID` | (empty) | Fixed Chief session id. If empty, the service uses the HUD's `requestData.session_id`, else `voice-<pc_id>`. |
| `ORCHESTRATOR_ERROR_REPLY` | "Sorry, I can't reach Cybernet Command right now." | What the service says if converse fails before any text arrives. |

### Wake word and barge-in

| Variable | Default | Meaning |
| --- | --- | --- |
| `WAKE_WORD_ENABLED` | `true` | If `false`, the service is always awake (useful for testing). |
| `WAKE_WORD_MODEL` | `hey_jarvis` | One or more models, comma-separated: pre-trained openWakeWord names or paths to custom `.onnx` models (for example `hey_jarvis,/models/wake/hey_friday.onnx`). Any of them wakes the assistant. To train "hey friday", see `../docs/wake-word-training.md`. |
| `WAKE_WORD_THRESHOLD` | `0.6` | Detection score threshold (0 to 1). Raise it if the assistant wakes on its own; lower it if it misses the wake word. |
| `WAKE_WORD_PATIENCE` | `3` | Consecutive 80 ms frames that must all reach the threshold before the assistant wakes. `1` fires on a single frame. Near-misses are logged at DEBUG. |
| `WAKE_PHRASES` | `hey jarvis,jarvis` | Spoken forms of the wake phrase. They are removed from the start of transcripts and count as "addressed". |
| `WAKE_TEXT_FALLBACK` | `false` | Also wake when a transcript starts with a wake phrase. |
| `WAKE_LISTEN_SECS` | `8` | How long the service stays awake after the wake word. |
| `FOLLOWUP_WINDOW_SECS` | `8` | How long the service stays awake after each reply, for follow-ups. |
| `WAKE_REPLY` | `Yes?` | What the service says when the user says only the wake word and then pauses. It then listens for the follow-up window. Leave it empty to say nothing. |
| `AUDIO_STALL_SECS` | `20` | The service closes a session when the microphone sends no audio for this many seconds. The HUD then reconnects and asks the browser for the microphone again. `0` turns this off. |
| `AUDIO_SILENCE_WARN_SECS` | `60` | The service logs a warning when the microphone sends only digital silence (all zeros) for this many seconds. This usually means the microphone is muted or the wrong input device is selected. |
| `BARGE_IN_MODE` | `wake` | `wake`: only the wake word or stand-down interrupts a reply. `vad`: any accepted speech interrupts. `off`: nothing interrupts except stand-down. |
| `HEARD_WORDS_PER_SEC` | `2.6` | Speaking rate used to estimate how much of a partly played sentence the user heard. |

### Voice activity detection (Silero)

| Variable | Default | Meaning |
| --- | --- | --- |
| `VAD_CONFIDENCE` | `0.7` | Speech confidence threshold. |
| `VAD_START_SECS` | `0.2` | How much speech is needed before an utterance starts. |
| `VAD_STOP_SECS` | `0.6` | How much silence ends an utterance. |
| `VAD_MIN_VOLUME` | `0.6` | Minimum volume. |

### Speech to text (faster-whisper)

| Variable | Default | Meaning |
| --- | --- | --- |
| `STT_DEVICE` | `auto` | `auto` (GPU if CUDA is present), `cuda` or `cpu`. |
| `STT_MODEL` | `large-v3-turbo` | GPU model. |
| `STT_COMPUTE_TYPE` | `int8_float16` | GPU compute type. |
| `STT_CPU_MODEL` | `small.en` | CPU fallback model. |
| `STT_CPU_COMPUTE_TYPE` | `int8` | CPU compute type. |
| `STT_CPU_THREADS` | `4` | CPU threads for the fallback. |
| `STT_LANGUAGE` | `en` | Language code. If empty, Whisper detects the language. |
| `STT_BEAM_SIZE` | `1` | Beam size. `1` (greedy) is fastest; `5` is a touch more accurate in noise. |
| `STT_GPU_RETRY_SECS` | `300` | After a GPU failure (for example CUDA out of memory), the service uses the CPU for this long, then tries the GPU again. |
| `STT_HOTWORDS` | `Cybernet Gitea Portainer Renovate Prometheus Kea Jellyfin Plex` | Words that bias Whisper toward homelab names. |
| `STT_INITIAL_PROMPT` | (empty) | Optional decoder prompt. |
| `MODEL_DIR` | `/models` | Model cache root. It holds `whisper/`, `kokoro/`, `hf/`, `speechbrain/` and `piper/`. |

### Text to speech

| Variable | Default | Meaning |
| --- | --- | --- |
| `TTS_ENGINE` | `kokoro` | `kokoro` or `piper`. Piper needs the `piper` extra. |
| `KOKORO_VOICE` | `bm_fable:0.5,bm_george:0.5` | A voice blend as `name:weight` pairs. Weights are normalised. A single name such as `bm_george` also works. |
| `KOKORO_LANG` | `en-gb` | espeak-ng language for phonemes. |
| `KOKORO_SPEED` | `1.0` | Speaking rate. |
| `KOKORO_MODEL_PATH` | `$MODEL_DIR/kokoro/kokoro-v1.0.onnx` | Kokoro model file. It is downloaded if missing. |
| `KOKORO_VOICES_PATH` | `$MODEL_DIR/kokoro/voices-v1.0.bin` | Kokoro voices file. It is downloaded if missing. |
| `PIPER_VOICE` | `en_GB-alan-medium` | Piper voice, used only with `TTS_ENGINE=piper`. |

### Ambient filter

| Variable | Default | Meaning |
| --- | --- | --- |
| `AMBIENT_FILTER_ENABLED` | `true` | Turn the filter off to pass every awake transcript. |
| `AMBIENT_MIN_WORDS` | `1` | Minimum number of words just after the wake word. |
| `AMBIENT_FOLLOWUP_MIN_WORDS` | `1` | Minimum number of words in the follow-up window. |
| `AMBIENT_MIN_AVG_LOGPROB` | `-1.0` | Transcripts with a lower Whisper average log probability are dropped. |
| `AMBIENT_MAX_NO_SPEECH_PROB` | `0.6` | Transcripts with a higher no-speech probability are dropped. |
| `AMBIENT_FOLLOWUP_REQUIRE_ADDRESS` | `true` | In the follow-up window, the text must look addressed to the assistant: a question, a command verb, "you", the assistant's name, or a yes/no answer. |
| `AMBIENT_IGNORE_PHRASES` | fillers and hallucinations | Whole utterances to drop, such as "thank you" or "thanks for watching". |

### Stand-down (kill switch)

| Variable | Default | Meaning |
| --- | --- | --- |
| `STANDDOWN_PHRASES` | `stand down,cybernet stand down` | Phrases that trigger the stand-down. Matching ignores case and punctuation and tolerates small mishearings ("standown", "stand dawn"). |
| `STANDDOWN_FUZZY_THRESHOLD` | `0.82` | Similarity needed for a fuzzy match (0 to 1). |
| `STANDDOWN_MAX_EXTRA_WORDS` | `4` | How many words besides the phrase the utterance may contain. A long sentence that only mentions "stand down" does not trigger. |
| `STANDDOWN_REQUIRES_WAKE` | `false` | If `true`, a stand-down needs the wake word. Speech while asleep is then not transcribed at all. |
| `STANDDOWN_CONFIRMATION` | `Standing down.` | What the service says after a successful call. |
| `STANDDOWN_FAILURE_REPLY` | "Stand-down could not reach Cybernet Command. Use the HUD." | What the service says if the call failed. |

### Speaker identification (optional, off by default)

| Variable | Default | Meaning |
| --- | --- | --- |
| `SPEAKER_ID_ENABLED` | `false` | Turn on SpeechBrain ECAPA verification. |
| `SPEAKER_ENROLL_DIR` | `/data/speakers` | Enrollment WAVs: `alice.wav`, or `alice/*.wav` (the embeddings are averaged). |
| `SPEAKER_ID_THRESHOLD` | `0.30` | Cosine similarity needed to accept a voice. |
| `SPEAKER_ID_DEVICE` | `cpu` | Torch device for the encoder. |
| `SPEAKER_ALLOWED` | (empty) | Enrolled names allowed to give commands. If empty, any enrolled speaker is allowed. |

To use speaker ID, build with `INSTALL_EXTRAS=speaker`. This adds torch and makes the image several GB larger. Then put 3 to 5 clean 16 kHz mono clips of each person, 5 to 10 s each, in `voice/speakers/`. If the dependency or the enrollment audio is missing, the service logs a warning and runs without speaker ID. Stand-down never uses speaker ID.

## VRAM budget

large-v3-turbo in `int8_float16` needs about 1 GB of VRAM. Kokoro, Silero, openWakeWord and ECAPA all run on the CPU, so an 8 GB card keeps most of its memory for other workloads. If the GPU model cannot load, or a transcription fails with a CUDA error, the service switches to the CPU model and reports `"gpu_degraded": true` in `/health`.

## Echo

The assistant must not hear itself through the TV. The service relies on the speakerphone's hardware AEC and on the browser's WebRTC AEC (`echoCancellation: true` in `getUserMedia`, which is on by default). As a backstop, a transcript that mostly repeats the reply being spoken is dropped.

## Tests

`uv run pytest` covers redaction, sentence splitting, stand-down matching, the ambient filter and wake gating, heard-text tracking, the SSE client (httpx `MockTransport` and respx), the HTTP endpoints, and frame-level tests of the custom processors with Pipecat's own test harness. The tests need no GPU, no models and no network.
