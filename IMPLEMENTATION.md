# Voice Notes — Implementation Guide

What is implemented, how it works, what it does, and the tech stack and APIs it uses. Everything here is taken from the code in `src/`; file names and line-level behaviour can be checked there.

- [1. What it is](#1-what-it-is)
- [2. Two ways to transcribe](#2-two-ways-to-transcribe)
- [3. Architecture](#3-architecture)
- [4. Components in detail](#4-components-in-detail)
- [5. Tech stack](#5-tech-stack)
- [6. External APIs and endpoints](#6-external-apis-and-endpoints)
- [7. Data, files and formats](#7-data-files-and-formats)
- [8. Security and privacy](#8-security-and-privacy)
- [9. Configuration reference](#9-configuration-reference)
- [10. Limitations](#10-limitations)

---

## 1. What it is

A background voice notetaker for Windows and macOS. You press a global hotkey, speak, and the words are transcribed, saved as Markdown into one file per day, and tidied up. On top of that it can answer questions about your recent notes, keep an encrypted private diary, run an hourly "triage" agent that sorts notes into categories and extracts tasks, and show everything in a local web dashboard.

Main capabilities:

| Capability | What it does |
| --- | --- |
| Capture | Voice (or typed) text is saved immediately as a plain transcript, then reformatted in the background. |
| Recall | A spoken question is answered from the last 7 days of notes. |
| Private diary | Entries are encrypted to a vault and never logged. Spoken entries go to Groq for transcription; Gemini sees one only if you use "Fix". |
| Triage agent | An LLM with three safe tools files notes, adds tasks and drafts (never sends) messages. |
| Dashboard | Local web UI for notes, categories, tasks, API usage and the diary. |
| Tray / menu bar icon | Shows state: idle, recording (red), working (amber). |
| Local offline mode | A separate script that transcribes on your own PC with no network. |

## 2. Two ways to transcribe

There are two independent speech-to-text paths. The offline one is a separate script, so either can be used at any time.

| | Cloud mode | Local offline mode |
| --- | --- | --- |
| Entry point | `Voice Notes.bat` / `Voice Notes.command` -> `src/app.py` | `src/voice_to_text.py` |
| Trigger | Global hotkeys (`Ctrl+Alt+N` etc.) | Runs continuously until `Ctrl+C` |
| Speech-to-text | Groq `whisper-large-v3-turbo` over HTTPS | `faster-whisper` `base.en` on your CPU |
| Needs internet / API keys | Yes (Groq + Gemini keys) | No (model is downloaded once, about 141 MB) |
| Cleanup / formatting | Gemini rewrites into bullets, todos, hashtags | None: raw text only |
| Saved to | `data/notes/YYYY-MM-DD.md` | Console; with `--save` also `data/notes/YYYY-MM-DD.md` |
| Diary / recall voice commands | Yes | No |

```mermaid
flowchart LR
    MIC[Microphone] --> A[Cloud: app.py]
    MIC --> B[Local: voice_to_text.py]
    A -->|WAV over HTTPS| G[Groq Whisper]
    G --> A
    B -->|float32 audio| W[faster-whisper base.en on CPU]
    W --> B
    A --> N[("data/notes/YYYY-MM-DD.md")]
    B -->|"with --save"| N
    N --> T[Triage agent]
    N --> D[Dashboard]
```

## 3. Architecture

```mermaid
flowchart TD
    HK[Global hotkeys and tray] --> APP[app.py event loop]
    APP --> REC[Recorder: sounddevice 16 kHz mono int16]
    REC --> STT[Groq Whisper transcription]
    STT --> ROUTE{route}
    ROUTE -->|starts with diary / dear diary| DIARY[diary.py encrypt and append]
    ROUTE -->|recall / search| RECALL[Gemini answers from last 7 days]
    ROUTE -->|otherwise| CAP[capture: save plain text now]
    CAP --> FMT[Gemini formats in background thread]
    FMT --> NOTES[(daily note file)]
    CAP --> NOTES
    APP -->|every N minutes| AGENT[agent.py triage]
    AGENT --> ROUTER[router.py Groq and Gemini failover]
    AGENT --> TOOLS[tools.py save_note, add_task, queue_external_action]
    TOOLS --> OUT[(topic notes, tasks.md, pending_actions.md)]
    DASH[dashboard.py localhost:8765] --> NOTES
    DASH --> OUT
    DASH --> DIARY
```

Design points:

- **One daily file per day** (`data/notes/YYYY-MM-DD.md`). Each note is a `## HH:MM` section. This is the shared contract between capture, the triage agent, recall and the dashboard.
- **Save first, polish later.** The plain transcript is written before Gemini is called, so a network or API failure never loses a note.
- **One process, one event queue.** Hotkey and tray callbacks only enqueue events; the main loop handles them one at a time, so recording and processing never overlap.
- **Single instance.** A named mutex on Windows, or a locked `app.lock` file on macOS, makes a second launch exit quietly.
- **One platform layer.** `system.py` holds what differs between Windows and macOS. The app's work runs on the main thread on Windows; on macOS the menu bar needs the main thread, so the work runs beside it (`tray_mac.Tray.run`).

## 4. Components in detail

### 4.1 `src/app.py` — the hotkey app

- **Hotkeys** (Windows: `keyboard`; macOS: Carbon `RegisterEventHotKey`, which needs no Accessibility permission; Alt is Option): `Ctrl+Alt+N` note, `R` recall, `D` diary, `T` typed note, `M` toggle Show/Silent, `Q` quit. Pressing a record hotkey toggles start/stop.
- **Recording**: `sounddevice.RawInputStream`, 16000 Hz, mono, `int16`; chunks are collected in memory and turned into an in-memory WAV when you stop. Audio is written to disk only if transcription fails (next point).
- **Failed transcription** (`transcribe_or_hold`, `retry_loop`, `held_audio.py`): a note or diary recording of a second or more is sealed (see `system.py`) in the `held_audio` folder of the app state folder and retried within a minute, then after 5 minutes, doubling up to 6 hours; a restart retries at once. It is saved under the time it was recorded, then the audio is deleted. Recall questions are not kept.
- **Transcription** (`transcribe`): calls Groq `audio.transcriptions.create` with model from `STT_MODEL` (default `whisper-large-v3-turbo`), `language="en"`, `response_format="text"`, plus an optional vocabulary prompt built from `STT_VOCAB`.
- **Routing** (`route`):
  - text starting with "diary" / "dear diary" (or the diary hotkey) -> encrypted diary, not sent to Gemini or logged (the audio has already been to Groq for transcription);
  - text starting with "recall" / "search" (or the recall hotkey) -> recall;
  - anything else -> capture.
- **Capture**: appends `## HH:MM`, the one-line transcript and an HTML comment `<!-- raw: ... -->` holding the original wording. A background thread asks Gemini (`gemini-3.5-flash-lite`) to remove filler words, add bullets, `- [ ]` todos and 1-2 hashtags, then replaces the plain body only if the section is still unedited.
- **Recall**: concatenates notes from the last 7 days and asks Gemini to answer in at most two sentences using only those notes. In Show mode the answer is a notification and is spoken.
- **Feedback** on Windows: beeps (`winsound`), toasts (`winotify`), speech (`edge-tts` neural voice `en-US-AriaNeural`, played with `playsound`). On macOS, built-in tools: `afplay`, `osascript` and `say`.
- **Show / Silent mode**: Show displays toasts and speaks recall answers; Silent only beeps. Persisted in `state.json` in the app state folder (section 7).
- **Typed notes**: `Ctrl+Alt+T` launches `note_box.py` (a `tkinter` window) in its own process so its memory is freed on close.
- **Scheduled triage**: a daemon thread runs `agent.main()` every `TRIAGE_INTERVAL_MINUTES` (default 60; first run one interval after launch; 0 disables).
- **Resilience**: mic/API/network errors are caught per event, logged to `app.log`, and never end the app.

### 4.2 `src/voice_to_text.py` — local offline speech-to-text

Runs fully on your machine. Steps in `main()`:

1. Parse the optional `--save` flag; load `.env` (for `NOTES_DIR`).
2. Create `faster_whisper.WhisperModel("base.en", device="cpu", compute_type="int8")` once at startup. The first run downloads the model (about 141 MB) from Hugging Face into its cache; afterwards no network is needed.
3. Loop until `Ctrl+C`:
   - record a 5-second block with `sounddevice.rec(5 * 16000, samplerate=16000, channels=1, dtype="float32")` and `sd.wait()`;
   - flatten the `(N, 1)` array to 1-D with `numpy`;
   - `model.transcribe(audio, language="en", vad_filter=True, vad_parameters=dict(min_silence_duration_ms=500))`. The built-in Silero VAD removes silence so empty blocks produce no text (this avoids Whisper's habit of inventing "Thank you." on silence);
   - join the segment texts, and print them with `flush=True` if non-empty.
4. With `--save`, each non-empty transcript is appended to today's `data/notes/YYYY-MM-DD.md` (folder from `NOTES_DIR`, else `data/notes`), using exactly the layout `app.py` writes:

   ```
   ## 14:32
   buy milk and call Sam
   <!-- raw: buy milk and call Sam -->
   ```

   `--` is replaced by `- -` so the HTML comment stays valid. Because the format matches, the triage agent, recall and the dashboard treat these notes like any other.
5. `Ctrl+C` stops any recording in progress, prints "Stopped." and returns exit code 0.

Importing the module has no side effects; the model is loaded and the microphone opened only inside `main()`.

### 4.3 `src/agent.py` — triage agent

Run hourly by the app, or by hand with `python src\agent.py [--dry-run]` (also `python src\app.py --triage`).

- Scans each `YYYY-MM-DD.md` for `## HH:MM` sections that lack a `<!-- triaged ... -->` marker.
- Skips "noise" (4 words or fewer, all filler such as "thank you", "ok") without calling a model, and marks it ignored.
- For each remaining note it runs a tool-calling loop (max 5 turns, up to 3 resamples for an invalid tool call). The system prompt supplies today's date, an 8-day calendar for resolving "tomorrow"/"Friday", the existing categories and the 25 most recent open tasks (to avoid duplicates).
- The model must call `save_note` once, `add_task` per personal action, and `queue_external_action` for any email/message/Jira update someone else should receive. If the note looks outbound but no draft was queued, the agent nudges the model once.
- On success the note is located again (it may have been formatted or edited during the model call) and marked triaged; every tool call is logged to `data/agent_log.md`. If every model is unavailable the run stops and leaves notes untriaged for next time.
- `--dry-run` prints planned actions, changes no files and does not write cooldown state.

### 4.4 `src/tools.py` — the only actions the agent can take

All local, none contact the outside world:

| Tool | Effect |
| --- | --- |
| `save_note(category, title, bullets, tags)` | Appends a titled bullet section to `notes/<category>.md`; reuses near-identical existing category names; never writes into a daily file. |
| `add_task(task, due_date, priority)` | Appends `- [ ] [P1|P2] task (due YYYY-MM-DD)` to `data/tasks.md`; ignores past dates; skips near-duplicates (difflib ratio >= 0.85). |
| `queue_external_action(action_type, target, draft)` | Appends a quoted draft to `data/pending_actions.md` with an "Approved and sent manually" checkbox. **Nothing is ever sent.** Skips near-duplicate drafts. |

Model output is flattened to one line so it cannot inject Markdown headings.

### 4.5 `src/router.py` — LLM failover

Plain `openai` SDK pointed at two OpenAI-compatible endpoints. Models are tried in this order:

1. `groq:openai/gpt-oss-20b`
2. `groq:qwen/qwen3.8-27b`
3. `gemini:gemini-helium`
4. `gemini:gemini-4-hydrogen`

On HTTP 429 the model is put on cooldown (60 s, or 6 h if the message mentions a daily quota); on 5xx, a lost connection, a timeout or another 4xx error, 60 s; if the model no longer exists, 6 h. The next model is then tried. Only HTTP 400 (such as an invalid tool call) is raised, so the agent can resample. Cooldowns persist in `state.json` (not during `--dry-run`). Clients use `max_retries=0` so a failure fails over immediately instead of waiting. Each request is recorded in the usage log.

### 4.6 `src/diary.py` — encrypted private diary

- **Write without a passkey**: every entry is encrypted to the vault's X25519 public key (ephemeral key exchange, HKDF-SHA256, ChaCha20-Poly1305), so the running app can add entries while the diary stays locked.
- **Read needs the private key**, which is stored encrypted under a key derived with scrypt (`n=2^15, r=8, p=1`) from a recovery passkey shown **once** at `init`. Losing it makes entries unrecoverable.
- **Authenticator-app unlock**: TOTP profiles (one per user + environment) enrolled by QR code (`qrcode`); profile secrets are sealed with Windows DPAPI, or on macOS with ChaCha20-Poly1305 under a random key kept in the login Keychain; codes cannot be replayed.
- **CLI**: `init`, `enroll`, `profiles`, `revoke`, `status`, `read [--date]`.
- Visible without the passkey: the day of each entry, entries per day and sizes.

### 4.7 `src/dashboard.py` — local web dashboard

- Standard library only (`http.server`), bound to `127.0.0.1:8765`, started via `Open Dashboard.bat` / `.command` or the icon's menu, auto-exits after about 20 idle minutes (background auto-refresh does not count as activity).
- Pages: overview, notes list, categories, tasks, API usage, and the unlockable diary. Charts are hand-built inline SVG.
- Actions (POST JSON): add, edit, delete notes, protect a note into the diary, and diary routes (status, add, unlock, lock, read, edit, unprotect, fix).
- "Fix" asks Gemini to correct misheard words in one diary entry; this is the one case where decrypted diary text leaves the PC, for that single request, and nothing is saved until you review and accept.
- Reads `data/notes/`, `tasks.md`, `pending_actions.md`, `agent_log.md` and `usage.jsonl`, `app.log` and `state.json` in the app state folder.

### 4.8 Small modules

| File | Role |
| --- | --- |
| `system.py` | Everything that differs between Windows and macOS: state folder, beeps, notifications, speech, starting scripts, single instance, sealing. |
| `tray_mac.py` | macOS menu bar icon (PyObjC) and global hotkeys. |
| `tray.py` | Windows system-tray icon via raw `ctypes` Win32 calls (no packages). Left-click toggles recording, right-click menu, colour shows state. |
| `note_box.py` | `tkinter` window for typed/pasted notes (`Ctrl+S` or `Cmd+S` saves, `Esc` cancels). On a Mac without `tkinter` it uses a system dialog. |
| `notelock.py` | One lock for changes to the notes files, shared by the app, triage agent, dashboard and `voice_to_text.py`, across threads and processes. |
| `held_audio.py` | Stores and reads the encrypted recordings waiting for a transcription retry. |
| `usage.py` | Append-only JSON-lines log of every API request: timestamp, kind, provider, model, status, tokens in/out, latency. |
| `install_startup.py` | Starts the app at login. Windows: a Startup shortcut that runs `app.py` with `pythonw.exe`. macOS: a login agent that opens `Voice Notes.command` in Terminal, which holds the microphone permission. |
| `Voice Notes.bat` | Launcher: creates `.venv` and installs `requirements.txt` on first run, creates `.env` from `.env.example`, starts the app without a console. |
| `Voice Notes.command` | The same launcher for macOS, using `.venv-mac`. |
| `Open Dashboard.bat`, `Open Dashboard.command` | Open the dashboard. |

## 5. Tech stack

| Area | Technology |
| --- | --- |
| Language / runtime | Python 3.12+ (venv in `.venv` on Windows, `.venv-mac` on macOS) |
| Audio capture | `sounddevice` (PortAudio) |
| Array handling | `numpy` (local mode) |
| Local speech-to-text | `faster-whisper` (CTranslate2 engine, Silero VAD via `onnxruntime`, models from Hugging Face), `base.en`, CPU, `int8` |
| Cloud speech-to-text | `groq` SDK, `whisper-large-v3-turbo` (configurable) |
| Text formatting / recall | `google-genai` SDK, `gemini-3.5-flash-lite` |
| Agent LLMs | `openai` SDK against Groq and Gemini OpenAI-compatible endpoints |
| Text-to-speech | Windows: `edge-tts` (Microsoft Edge neural voices) + `playsound==1.2.2`; macOS: `say` |
| Hotkeys | Windows: `keyboard`; macOS: Carbon via `ctypes` |
| Notifications | Windows: `winotify`, `winsound` (beeps); macOS: `osascript`, `afplay` (beeps) |
| Config | `python-dotenv` (`.env`) |
| Encryption | `cryptography` (X25519, HKDF, ChaCha20-Poly1305, scrypt), Windows DPAPI via `ctypes` or the macOS Keychain via `security`, TOTP implemented with `hmac`/`struct` |
| QR codes | `qrcode` |
| UI | Tray via `ctypes`/Win32, menu bar via `pyobjc-framework-Cocoa`; typed-note window via `tkinter`; dashboard via `http.server` + inline HTML/CSS/JS/SVG |
| Storage | Plain Markdown files, JSON / JSON-lines, encrypted `.diary` files; no database |

`requirements.txt`: `sounddevice`, `groq`, `google-genai`, `openai`, `python-dotenv`, `cryptography`, `qrcode`; on Windows also `edge-tts`, `playsound==1.2.2`, `keyboard`, `winotify`; on macOS also `pyobjc-framework-Cocoa`.

`requirements-local.txt` (local offline mode only, not installed by the launcher): `faster-whisper`, `sounddevice`, `numpy`, `python-dotenv`.

## 6. External APIs and endpoints

| Service | Used for | Where | Auth |
| --- | --- | --- | --- |
| Groq Audio Transcriptions (Whisper) | Cloud speech-to-text | `app.transcribe` via `groq` SDK | `GROQ_API_KEY` |
| Google Gemini `generate_content` | Note formatting, recall answers, diary "fix" | `app.ask_gemini` via `google-genai` | `GEMINI_API_KEY` |
| Groq OpenAI-compatible chat, `https://api.groq.com/openai/v1` | Triage agent (tool calling) | `router.py` | `GROQ_API_KEY` |
| Gemini OpenAI-compatible chat, `https://generativelanguage.googleapis.com/v1beta/openai/` | Triage agent fallback | `router.py` | `GEMINI_API_KEY` |
| Microsoft Edge TTS service | Spoken recall answers (Windows only) | `system.speak` via `edge-tts` | none |
| Hugging Face Hub | One-time download of the `base.en` model for local mode | `faster-whisper` on first run | none (anonymous) |

Local mode makes no network calls after the model is cached. The only other local network surface is the dashboard on `127.0.0.1`.

Internal OS APIs: Win32 (`user32`, `shell32`, `gdi32`, `kernel32` via `ctypes`) for the tray and the single-instance mutex; DPAPI; on macOS AppKit, Carbon hotkeys and the Keychain; PortAudio via `sounddevice`.

## 7. Data, files and formats

```
voice-notes/
├── data/                        git-ignored
│   ├── notes/
│   │   ├── YYYY-MM-DD.md        daily capture (cloud and local --save)
│   │   └── <category>.md        topic notes written by the triage agent
│   ├── diary/                   encrypted entries, vault, auth profiles
│   ├── tasks.md                 open and done tasks
│   ├── pending_actions.md       drafted messages awaiting your approval
│   └── agent_log.md             one line per agent tool call
└── app state folder: %APPDATA%\voice-notes (Windows), ~/Library/Application Support/voice-notes (macOS)
    ├── app.log                  application log
    ├── held_audio\              encrypted recordings waiting for a transcription retry
    ├── notes.lock               lock file for note changes
    ├── state.json               Show/Silent mode and model cooldowns
    └── usage.jsonl              one JSON line per API request
```

Daily-note section (written by capture, typed notes and `voice_to_text.py --save`):

```
## 14:32
Cleaned or plain text
<!-- raw: original one-line transcript -->
<!-- triaged 2026-12-30 15:00 -->      <- added by the triage agent when done
```

Temporary files: `voice_reply.mp3` and, briefly, `voice_note_typed.txt` in the system temp folder.

## 8. Security and privacy

- Secrets live in `.env`, which is git-ignored; only `.env.example` is committed.
- In cloud mode audio is sent to Groq and written to disk only if transcription fails; then it is encrypted for your user account and deleted once a retry succeeds. In local mode it is never written to disk.
- Diary text is encrypted at rest, excluded from logs (`(private diary entry, not logged)`) and not sent to Gemini unless you use "Fix". The audio of a spoken entry does go to Groq for transcription; type the entry to keep it entirely on your PC.
- The triage agent can only write local files; external actions are drafts you send yourself.
- The dashboard listens on localhost only, accepts POST only with a same-origin `Host`/`Origin` and `Content-Type: application/json`, caps request size at 64 KB, rate-limits diary unlock (5 failures -> 1 minute lockout, doubling up to an hour) and holds unlocked diary sessions only in memory with a timeout.
- Local mode keeps all speech on the machine.

## 9. Configuration reference

All optional unless noted; set in `.env` at the project root.

| Variable | Default | Purpose |
| --- | --- | --- |
| `GROQ_API_KEY` | required for cloud mode | Groq speech-to-text and agent models |
| `GEMINI_API_KEY` | required for cloud mode | Gemini formatting, recall, agent fallback |
| `NOTES_DIR` | `data/notes` | Notes folder (also used by `voice_to_text.py --save`) |
| `DIARY_DIR` | `data/diary` | Encrypted diary folder |
| `STT_MODEL` | `whisper-large-v3-turbo` | Cloud Whisper model (`whisper-large-v3` is more accurate, slower) |
| `STT_VOCAB` | empty | Names/terms Whisper should spell correctly (cloud mode) |
| `TRIAGE_INTERVAL_MINUTES` | `60` | Scheduled triage interval; `0` turns it off |

Local mode has no settings of its own: the model, block length and VAD parameters are constants in `src/voice_to_text.py`.

## 10. Limitations

- Windows and macOS only; other systems have no tray, hotkeys or sealing.
- macOS: hotkeys follow US key positions, and the microphone permission belongs to Terminal.
- Authenticator profiles and kept recordings open only on the computer that made them. The diary itself can be moved and opened with the recovery passkey.
- Local mode:
  - English only (`base.en`); accuracy is lower than the cloud `large-v3` models, especially for names and jargon (`STT_VOCAB` does not apply);
  - audio is split into fixed 5-second blocks, and nothing is heard while a block is being transcribed, so words between blocks may be cut or missed, and there is a delay of one block plus processing time before text appears;
  - no formatting, diary or recall voice commands: it records plain text only;
  - the first run needs internet once to fetch the model.
- The triage agent depends on third-party model availability and quotas; when all are unavailable notes stay untriaged until the next run.
- Notes are plain text on disk (apart from the diary); protect the PC and use the dashboard "protect" action for sensitive entries.
