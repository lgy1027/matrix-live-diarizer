<div align="center">

# Matrix Live Diarizer

A local-first meeting transcription tool · no data egress by default · upload diarization + live captions + voice matching

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%E2%80%933.12-blue.svg)](https://www.python.org/)
[![Node](https://img.shields.io/badge/node-20%2B-green.svg)](https://nodejs.org/)
![Release](https://img.shields.io/badge/release-v0.2.0--beta-orange.svg)

[中文](README.md) · [Usage](docs/USAGE.md) · [LLM setup](docs/LLM_SETUP.md) · [Privacy](docs/PRIVACY.md) · [Security](docs/SECURITY.md) · [API](docs/API.md) · [Models](docs/MODELS.md)

</div>

> This is local-first software for a trusted single machine. It is suitable for local trial and iteration; it is **not** a public, multi-tenant, compliance-archive, or automatic identity-verification service.

## What it solves

Turn a meeting recording into a structured, speaker-attributed, correctable, exportable transcript — with **audio and transcripts never leaving your machine**. Online ASR services (Feishu, iFlytek, cloud ASR) all require uploading audio; this project does not. LLM summaries can run on local Ollama; a public LLM only receives transcript text when you explicitly allow it (never audio, never voiceprints).

Two paths in one tool, covering a meeting from live capture to post-meeting processing:

- 📤 **Upload a recording (post-meeting quality path)**: decode → ASR → multi-speaker diarization (`pyannote` first, seamless fallback to local 3D-Speaker spectral clustering without token) → voice-match enrolled people → store → correct / summarize / export.
- ⚡ **Live captions (during the meeting)**: browser mic → VAD segmenting → live ASR + online speaker clustering & identity hints → automatic background offline refinement on stop.

```mermaid
flowchart LR
  A["Browser Mic / Audio Upload"] --> B["VAD / Decode"]
  B --> C["ASR (Qwen3 / FunASR / External HTTP ASR)"]
  B --> D["Diarization (pyannote / Local 3D-Speaker Clustering)"]
  C & D --> E["Turn & Word Alignment + Voice Matching (S-Norm + Multi-Engine Cache)"]
  E --> F["SQLite Store · Correction · LLM/Local Minutes · Multi-Format Export"]
```

## Core features

- 🖥️ **Local-first**: on-device inference by default; runs offline after initial model download (when LLM and external ASR are off).
- 👥 **Token-free multi-speaker diarization**: prefers `pyannote community-1` when available and automatically falls back to local **3D-Speaker spectral clustering + temporal smoothing** (`local-clustering`) when `HF_TOKEN` is unset; automatically re-transcribes per speaker turn for ASR engines without word timestamps.
- 🧬 **Voice matching & feedback loop**: caches embeddings per speaker engine (switching engines automatically backfills existing samples in the background without re-recording), applies S-Norm cross-device calibration, and auto-enrolls clean meeting slices upon manual confirmation. **Always correctable; not identity authentication.** Samples support **file upload or in-browser recording**.
- 📝 **Correctable minutes**: custom dark audio player (click any transcript segment to seek), double-click editing, batch speaker reassignment/merging, summary generation (LLM or local TextRank fallback).
- 📤 **Multi-format export**: Markdown / SRT / VTT / JSON.
- 🔧 **Swappable engines**: ASR (`Qwen3-ASR` / `SenseVoice` / `Paraformer` / `Paraformer Streaming` / **External OpenAI-compatible HTTP ASR**) and speaker (`CamPlus` / `ERes2NetV2` / `ResNet34`) switchable at runtime and configurable directly in Settings with encrypted local DB storage.

## Product boundary

- Uploaded recordings drive post-meeting quality processing (diarization / minutes / export); live mode provides near-real-time captions during the meeting and automatically queues offline refinement when recording stops.
- Diarization creates anonymous speaker labels. Strict voice matches may display an enrolled person automatically, but this is not identity authentication and is always correctable.
- When `HF_TOKEN` is unset, the app automatically falls back to local 3D-Speaker clustering for diarization; output remains anonymous only if both diarization and speaker engines are unavailable or disabled.
- Data stays local by default and external LLM/ASR features are off. Initial model downloads require network access.
- macOS MPS occasionally deadlocks; a load timeout (default 90s) falls back to CPU. The service is single-process (`WORKERS=1`) — do not raise it.
- Public hosting and regulated medical or legal workflows are outside the supported scope.

> **About the name**: live and upload are two entry points to the same meeting, both first-class. Live capture performs low-latency online clustering and identity hints, then automatically runs full-recording offline refinement (`pyannote` or local clustering) after recording stops.

## Screenshots

<div align="center">
  <img src="docs/images/PRIVATE-MEETING-WORKSPACE.png" alt="Meeting workspace" width="100%">
  <p><b>Meeting workspace</b> · transcription, correction, speaker attribution, minutes, and export — all local</p>
</div>

<table>
  <tr>
    <td width="50%" align="center"><b>Live captions</b></td>
    <td width="50%" align="center"><b>Meetings library</b></td>
  </tr>
  <tr>
    <td><img src="docs/images/Live-Transcription.png" alt="Live captions" width="100%"></td>
    <td><img src="docs/images/Meetings.png" alt="Meetings library" width="100%"></td>
  </tr>
  <tr>
    <td width="50%" align="center"><b>People & voice samples (with in-browser recording)</b></td>
    <td width="50%" align="center"><b>Engines & settings</b></td>
  </tr>
  <tr>
    <td><img src="docs/images/People.png" alt="People & voice samples" width="100%"></td>
    <td><img src="docs/images/settings.png" alt="Settings" width="100%"></td>
  </tr>
</table>

## Core flow

**Upload a recording (post-meeting)**

1. Upload a recording and choose "quick transcript" or "meeting mode".
2. A background job decodes, transcribes, and optionally diarizes.
3. In the meeting detail, review auto-matches, confirm medium-confidence suggestions, and correct the text.
4. Generate or edit minutes, then export the formats you need.

**Live captions (during the meeting)**

1. Grant microphone access in the browser and start recording.
2. VAD auto-segments, ASR transcribes in real time, and enrolled speakers are voice-identified as they speak.
3. On stop, segments are persisted and enter the same correction / minutes / export flow as uploaded meetings.

## Quick start

Python 3.10–3.12, Node.js 20+, and FFmpeg are required. CI covers Python 3.10–3.12 on Ubuntu and Python 3.12 on macOS and Windows. The first start downloads ~1.8GB of models and may take tens of minutes depending on network speed; once downloaded, it can run permanently offline when LLM is off.

```bash
git clone https://github.com/lgy1027/matrix-live-diarizer.git
cd matrix-live-diarizer
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cd web && npm ci && npm run build && cd ..
python main.py
```

Open `http://127.0.0.1:8000`. The default server binds only to loopback. Default account is `admin/admin`; the first login forces a password change.

Interfaces are still iterating; do not use this project as the only copy or as a long-term archive.

Docker (CPU only):

```bash
docker compose up --build
```

CUDA users should use a local Python environment and follow PyTorch's official install instructions for the matching version (the Docker image is CPU only). Multi-architecture images require maintainers to run `docker buildx build --platform linux/amd64,linux/arm64` and verify each target; no prebuilt images are promised.

## Optional configuration

Copy `.env.example` to `.env`. Most local single-machine setups need no changes. Common keys:

```dotenv
HOST=127.0.0.1
ASR_DEVICE=auto
ASR_ENGINE=qwen3
SPEAKER_ENGINE=campplus
HF_TOKEN=
LLM_ENABLED=false
```

`ASR_ENGINE` can be `qwen3` / `sensevoice` / `paraformer` / `paraformer_streaming` / `external`; `SPEAKER_ENGINE` can be `campplus` / `eres2net` / `wespeaker`. See `.env.example` for the rest. **Both External HTTP ASR and LLM settings can be configured directly in the Settings UI and saved encrypted in the local SQLite database** (see the [LLM setup guide](docs/LLM_SETUP.md)).

**When `HF_TOKEN` is needed** (leave empty otherwise):

- ✅ Optional for `pyannote/speaker-diarization-community-1` diarization (requires accepting terms on Hugging Face); **leave empty to automatically use local 3D-Speaker spectral clustering without any token**.
- ✅ Recommended if you enable **word-level timestamps** (Qwen3-ForcedAligner) to avoid HF rate limits.
- ❌ Default local transcription / live captions / local clustering diarization / local voice matching → **not needed**.

Use `HOST=0.0.0.0` and `DEPLOYMENT_MODE=lan` only when explicitly deploying to a LAN, and pair them with a strong random `JWT_SECRET` and trusted `ALLOWED_ORIGINS`. Cross-machine access also requires HTTPS (see "Cross-machine access" below).

## Cross-machine access (optional)

The default `HOST=127.0.0.1` listens only on localhost — use `http://127.0.0.1:8000` locally; microphone and upload work normally.

To access from **another machine** (uploading recordings and in-browser recording both need the mic), HTTPS is required: browsers disable `getUserMedia` on `http://IP` non-localhost origins. The server can run HTTPS directly with a self-signed certificate. Install OpenSSL first, then use the cross-platform Python script to include the host's IPv4 addresses in the certificate.

macOS / Linux:

```bash
python3 scripts/gen_self_cert.py
ENABLE_HTTPS=1 HOST=0.0.0.0 \
DEPLOYMENT_MODE=lan ALLOWED_ORIGINS=https://<host-IP>:8000 \
python main.py
```

Windows PowerShell:

```powershell
python .\scripts\gen_self_cert.py
$env:ENABLE_HTTPS = "1"
$env:HOST = "0.0.0.0"
$env:DEPLOYMENT_MODE = "lan"
$env:ALLOWED_ORIGINS = "https://<host-IP>:8000"
python main.py
```

The backward-compatible `bash scripts/gen_self_cert.sh` entry point remains available on macOS and Linux.

Open `https://<host-IP>:8000`; accept the "not secure" warning on first visit.

## Data and network

- Meeting audio: `data/media/` (uploaded originals, named by meeting id)
- Person voice-sample audio: `data/media/voices/<person_id>/`
- Transcripts, people, multi-engine voice embedding cache, settings, and encrypted external ASR / LLM API keys: `data/matrix.db`
- Model cache: project-root `models/` by default (overridable via `MODELS_DIR`)
- Optional public LLM: only sends transcript text when the user explicitly allows it

This data is not encrypted at the application level; use OS-level disk encryption and protect the local account. Deleting a meeting or person removes the managed audio files; stop the service before deleting the entire `data/` directory.

## Development verification

```bash
pytest -q --ignore=tests/test_smoke_boot.py
```

```bash
cd web
npm run check:i18n
npm run typecheck
npm run build
npm audit --omit=dev --audit-level=high
```

A real-model smoke test downloads and loads large models, so it is not run in normal CI: `MATRIX_TEST_REAL_DEPENDENCIES=1 pytest tests/test_smoke_boot.py -v`. On PowerShell run `$env:MATRIX_TEST_REAL_DEPENDENCIES="1"` first.

## Contributing

Pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and conventions.

## Reporting issues

- Bugs and feature requests: open a [GitHub Issue](https://github.com/lgy1027/matrix-live-diarizer/issues).
- Security vulnerabilities: follow [SECURITY.md](SECURITY.md) to report privately; do not attach recordings, transcripts, or credentials to issues.

## License

Project code is under the [MIT License](LICENSE). Model weights keep their upstream licenses and terms; MIT does not relicense them. See [docs/MODELS.md](docs/MODELS.md) and verify upstream terms before deployment.
