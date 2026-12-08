# Context collection overview

This repository contains the collection and processing tools, not an operating
machine's private archive or live configuration. Cloning it on another computer
lets you review the code and deployment options; it does not install services,
restore credentials, or transfer private data.

| Area | Shared implementation |
|---|---|
| Codex | The scheduled importer can exclude specific sessions before either archive path reads their bodies. Set `session_ids` in the private `background/codex-exclusions.json`; existing archives are unchanged. |
| ChatGPT | The desktop collector can run `python -m tools.chat_context.native_retry` before reading conversation bodies. It defers unchanged blocked sessions without marking them complete, retries newer ones, and bounds probes for missing timestamps. The helper does not install the desktop schedule. |
| OpenCode V2 | The local importer archives visible text from eligible top-level interactive sessions. It does not import tools, reasoning, or attachments. |
| Memory and Gmail | Daily memory observations and eligible Gmail body reviews route to GPT-6.2 Sol; history and reflection keep their existing route. Gmail reference collection itself does not use a model. |
| Plaud | The [audio importer](../../tools/plaud_ingest/README.md) archives verified original audio. The [offline ASR tools](../../tools/plaud_asr/README.md) provide resumable transcription for new recordings, manual full-text lookup with audio timestamps, and optional offline speaker diarization. Audio, transcripts and speaker turns are separate artifacts. No Plaud summary or memory promotion is enabled by these tools. |
| Search and backup | Archived text feeds the local search index. The encrypted backup tool can preserve the private data independently of Git. |

The existing scheduling and backup scripts are Linux-oriented. On Windows,
review the repository first rather than copying Linux service definitions or
assuming a clone contains the running deployment.
