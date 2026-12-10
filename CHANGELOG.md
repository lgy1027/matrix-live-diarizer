# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
project follows semantic versioning after its first stable release.

## [0.4.0] - Unreleased

### Added

- Dual-track browser audio capture modes (`mic`, `mic+system`, `system`) with mix gain control and system-share end detection.
- Custom hotwords and domain vocabulary (`GET/PUT /v1/asr/hotwords`) with automatic people-name inclusion and injection into Paraformer, External HTTP ASR, and LLM summary prompts.
- Live speaker pre-labeling in `/live` mapping high-confidence `auto_matched` person hints directly to speaker labels.
- Cross-meeting retrieval and grounded Q&A (`POST /v1/meetings/ask`) with timestamped citations and local extractive fallback.
- Speaker filter chips, speaker merge selector, and `?t=` timestamp seeking in `MeetingDetailView`.
- SSRF-safe signed webhook notifications (`GET/PUT /v1/settings/webhook`, `POST /v1/settings/webhook/test`) for `meeting.completed` and `note.generated`.
- GHCR Docker publish workflow and feature request issue template.

## [0.3.0] - 2026-12-10

### Added

- Local 3D-Speaker spectral clustering diarization (`local-clustering`) with temporal smoothing and `< 0.9s` micro-turn absorption as a token-free alternative to `pyannote`.
- Turn-based re-transcription for ASR engines without word timestamps, plus mixed-cluster speaker splitting and in-meeting cohort normalization.
- Multi-engine voice sample embedding cache (`voice_sample_embeddings`) with automatic background re-embedding on speaker engine switches.
- External OpenAI-compatible HTTP ASR configuration and encrypted secret storage in SQLite.
- Custom `AudioPlayer` with HTTP Range seeking and in-memory PCM preview in `PeopleView`.

## [0.2.0-beta] - 2026-08-03

### Added

- Add durable background processing jobs with cancellation, recovery, retry, and progress states.
- Persist live meetings and audio, then queue full-quality refinement when a recording ends.
- Add LAN/public deployment guards, authentication hardening, readiness checks, and browser security headers.
- Add frontend unit tests, CodeQL, dependency review, dependency auditing, and Dependabot.

### Changed

- Move blocking persistence work out of the WebSocket event loop.
- Keep speaker creation and transcript writes in the same database transaction.
- Make model downloads atomic and validate pinned revisions before reuse.
- Enforce the supported single-process runtime instead of accepting unsafe worker counts.

### Security

- Pin default Qwen model downloads to immutable upstream revisions.
- Publish downloaded model directories atomically to prevent partial-cache use.
- Pin GitHub Actions to immutable commits.
- Require patched cryptography and cffi releases during dependency resolution.
- Bound concurrent login attempts and protect trusted-proxy address handling.
- Reject unsafe LLM endpoints and keep public providers behind explicit opt-in.

### Fixed

- Prevent active live meetings from being deleted during recording or refinement.
- Avoid releasing or closing inference resources while provider worker threads are still running.
- Classify permanent processing failures by exception type instead of parsing error text.
- Persist finalized live transcript segments before they are sent to the browser.
- Validate diarization waveform shape, range, sample rate, and integer PCM normalization.
- Send only the requested PCM view when a browser audio frame is a typed-array slice.
- Build native Docker wheels for the target architecture.
- Make the Docker health check work in HTTP and HTTPS modes.
- Exclude local model caches and development artifacts from Docker contexts.
- Restrict pytest discovery to the project test suite.

[0.2.0-beta]: https://github.com/lgy1027/matrix-live-diarizer/compare/v0.1.0-beta...v0.2.0-beta
