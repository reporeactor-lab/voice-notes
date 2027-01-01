# Voice Notes

Press a hotkey anywhere on Windows or macOS, speak, and your words become tidy Markdown notes.

Voice Notes runs in the background. It transcribes speech with Groq Whisper, cleans it up with Gemini and saves one plain file per day on your computer. It can also answer questions about recent notes, pull out tasks and keep an encrypted diary. A separate [offline mode](#local-offline-speech-to-text-optional) transcribes without the internet.

[Setup](#setup) · [Hotkeys](#hotkeys) · [Usage](#usage) · [Privacy](#privacy) · [Troubleshooting](#troubleshooting) · [How it works](IMPLEMENTATION.md)

![The dashboard, showing voice notes tidied into bullets, to-dos and tags](docs/dashboard-notes.png)

It also pulls out tasks and drafts messages for you to review. Nothing is sent automatically.

![Tasks with priorities and due dates, next to a drafted email](docs/dashboard-tasks.png)

*Screenshots show sample notes.*

## Features

- **Capture**: speech or typed text is saved at once as a plain transcript, then cleaned up in the background into bullets, todos and hashtags.
- **No lost recordings**: if transcription fails (no internet, Groq down), a note or diary recording is kept, encrypted, and retried automatically.
- **Recall**: ask a question and get a short answer based on the last 7 days of notes (shown as a notification and spoken).
- **Private diary**: entries are encrypted at rest and never logged. Say "diary ..." / "dear diary ..." or use the diary hotkey. See [Privacy](#privacy) for what is sent where.
- **Triage agent**: runs hourly (configurable) to sort notes into categories, extract tasks, and queue external-action drafts. Nothing is ever sent for you.
- **Dashboard**: local web page to browse, add, edit and delete notes, and to see categories, tasks, API usage and the private diary.
- **Tray or menu bar icon**: shows whether the app is idle, recording (red) or working (orange).
- **Local offline mode** (optional): `src/voice_to_text.py` transcribes English speech on your computer with `faster-whisper`, with no API keys or internet needed after the one-time model download. It is separate from the hotkey app.

## Requirements

- Windows, or macOS 11 or newer
- [Python](https://www.python.org) 3.12 or newer
- A [Groq](https://console.groq.com) API key (speech-to-text)
- A [Gemini](https://aistudio.google.com) API key (formatting and recall)
- Local offline mode only: the packages in `requirements-local.txt` (about 300 MB, not installed by default); no API keys. The `base.en` model (about 140 MB) is downloaded once on first use.

## Setup

### Windows

1. Download or clone this project, then double-click `Voice Notes.bat`. The first run creates `.venv` and installs the packages.
2. Notepad opens a new `.env` file. Fill in `GROQ_API_KEY` and `GEMINI_API_KEY`, save, then run `Voice Notes.bat` again.
3. Press `Ctrl+Alt+N`, say something, and press it again. Your note is in `data\notes`.

### macOS

1. Download or clone this project, open Terminal in its folder and run the line below. The first run creates `.venv-mac` and installs the packages.

   ```
   bash "Voice Notes.command"
   ```

2. TextEdit opens a new `.env` file. Fill in `GROQ_API_KEY` and `GEMINI_API_KEY`, save, then run the same line again. A microphone appears in the menu bar.
3. Press `Ctrl+Option+N`, say something, and press it again. macOS asks once to let Terminal use the microphone: allow it, then record again. Your note is in `data/notes`.

After that you can usually just double-click `Voice Notes.command`. If macOS blocks it because it was downloaded, keep using the Terminal line.

### Optional

Run these from the project folder. On a Mac, use `.venv-mac/bin/python` and `/` instead of `.venv\Scripts\python.exe` and `\`.

- **Use the diary.** Create it once. This prints a recovery passkey that is never shown again; if you lose it, the diary can't be recovered.

  ```
  .venv\Scripts\python.exe src\diary.py init
  ```

- **Start when you log in.** Add `--remove` to undo it. On a Mac, a Terminal window opens at login to start the app.

  ```
  .venv\Scripts\python.exe src\install_startup.py
  ```

### Configuration (`.env`)

| Variable | Purpose |
| --- | --- |
| `GROQ_API_KEY`, `GEMINI_API_KEY` | Required API keys |
| `NOTES_DIR` | Where notes are stored (default `data/notes`) |
| `DIARY_DIR` | Where the encrypted diary is stored (default `data/diary`) |
| `STT_MODEL` | Speech model; `whisper-large-v3` is more accurate, default `whisper-large-v3-turbo` is faster |
| `STT_VOCAB` | Comma-separated names/terms Whisper should spell correctly |
| `TRIAGE_INTERVAL_MINUTES` | How often the running app triages new notes (default `60`; `0` turns it off) |

## Hotkeys

On a Mac, `Alt` is the `Option` key.

| Hotkey | Action |
| --- | --- |
| `Ctrl+Alt+N` | Start/stop recording a note |
| `Ctrl+Alt+R` | Start/stop recording a recall question |
| `Ctrl+Alt+D` | Start/stop recording a private diary entry |
| `Ctrl+Alt+T` | Open a window to type or paste a note |
| `Ctrl+Alt+M` | Toggle Show / Silent mode |
| `Ctrl+Alt+Q` | Quit |

On Windows you can also left-click the tray icon to start or stop a note, or right-click it for the menu. On a Mac, click the microphone in the menu bar for the same choices. Show mode displays notifications and speaks recall answers; Silent mode only beeps.

## Local offline speech-to-text (optional)

A separate script for when you want fully local dictation. Nothing is sent to Groq or Gemini, and the hotkey app is not involved.

Install its packages once, then run it:

```
.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.venv\Scripts\python.exe src\voice_to_text.py [--save]
```

- Listens to the default microphone in 5-second blocks (mono, 16 kHz) and prints each English transcript to the console as it is recognised. Silence is skipped (voice activity detection, 500 ms minimum silence).
- `--save` also appends every non-empty transcript to today's `data/notes/YYYY-MM-DD.md` (or `NOTES_DIR` from `.env`) in the same format the hotkey app uses, so the hourly triage agent and the dashboard pick it up like any other note. Without `--save` nothing is written.
- Stop with `Ctrl+C`.
- Model: `base.en` on CPU, `int8`. The first run downloads it to the Hugging Face cache; after that it works offline.
- It does not listen while it transcribes each 5-second block, so words spoken between blocks can be cut or missed.

On a Mac, after the normal setup:

```
.venv-mac/bin/python -m pip install -r requirements-local.txt
.venv-mac/bin/python src/voice_to_text.py [--save]
```

Local mode has not been tested on a Mac yet.

## Usage

- **Notes** are saved to `data\notes\YYYY-MM-DD.md`.
- **Dashboard**: double-click `Open Dashboard.bat` (Windows) or `Open Dashboard.command` (Mac), or use the icon's menu. It opens `http://127.0.0.1:8765` and closes itself after about 20 idle minutes.
- **Triage** runs every hour while the app is running, starting one hour after launch. Drafts it writes wait in `data\pending_actions.md` for you to send yourself.

Commands, run from the project folder. Put `.venv\Scripts\python.exe` in front of each; on a Mac, put `.venv-mac/bin/python` in front and write `src/` instead of `src\`:

| Command | What it does |
| --- | --- |
| `src\agent.py` | Triage new notes now (`--dry-run` only shows what it would do) |
| `src\diary.py init` | Create the diary and print the recovery passkey once |
| `src\diary.py enroll --user NAME --env ENV` | Add an authenticator app by QR code, to unlock with a 6-digit code |
| `src\diary.py profiles` | List enrolled authenticator profiles |
| `src\diary.py revoke --user NAME --env ENV` | Remove a profile |
| `src\diary.py status` | Show how many days and entries exist |
| `src\diary.py read [--date YYYY-MM-DD]` | Unlock and print the diary |

## Project structure

```
voice-notes/
├── Voice Notes.bat, Voice Notes.command        launchers for Windows and macOS (set up on first run)
├── Open Dashboard.bat, Open Dashboard.command  open the dashboard
├── requirements.txt      packages for the hotkey app
├── requirements-local.txt  extra packages for local offline mode
├── IMPLEMENTATION.md     detailed how it works, tech stack and APIs
├── docs/                 screenshots
├── .env.example          copy to .env and add your keys
├── src/                  application code
│   ├── app.py            hotkey app: recording, transcription, routing
│   ├── voice_to_text.py  optional local offline speech-to-text (faster-whisper)
│   ├── agent.py, tools.py  triage agent and the local actions it may call
│   ├── router.py         Groq/Gemini LLM failover
│   ├── diary.py          encrypted diary
│   ├── dashboard.py      local web dashboard
│   ├── system.py         what differs between Windows and macOS: sounds, notifications, encryption
│   ├── tray.py, tray_mac.py  Windows tray icon; macOS menu bar icon and hotkeys
│   ├── note_box.py       typed-note window
│   ├── notelock.py       lock so programs never overwrite each other's note changes
│   ├── held_audio.py     encrypted recordings waiting for a transcription retry
│   ├── usage.py          API usage log read by the dashboard
│   └── install_startup.py  start the app at login (or stop doing so)
└── data/                 your data (git-ignored)
    ├── notes/            daily notes
    ├── diary/            encrypted diary, vault and auth files
    └── tasks.md, pending_actions.md, agent_log.md   written by the triage agent
```

App state, logs, usage and any recordings waiting for a retry (encrypted) are stored in `%APPDATA%\voice-notes` (Windows) or `~/Library/Application Support/voice-notes` (Mac).

## Privacy

Your files stay on your computer, but the main app uses online services:

| Service | What it receives |
| --- | --- |
| Groq | The audio of every recording, **including spoken diary entries**, and note text during triage |
| Gemini | Note text for cleanup, the last 7 days of notes when you ask a question, and note text if triage falls back to it. A diary entry only if you click "Fix" on it |
| Microsoft Edge text-to-speech | The text of recall answers, in Show mode. Windows only: Macs speak with a built-in voice |

- To keep a diary entry entirely on your computer, type it on the dashboard's Diary page.
- Notes are plain text files, and `app.log` (in the folder named above) contains what you said or typed, except diary entries. Remove note text before sharing a log.
- `.gitignore` excludes `.env`, `data/`, logs, `.venv` and `.venv-mac`. It does not protect them if you zip or upload the folder yourself. Never share your API keys or diary passkey.

## Troubleshooting

| Problem | Try this |
| --- | --- |
| Nothing happens when you start it | It may already be running: look for the tray or menu bar icon. Otherwise check `app.log` in the folder named under [Project structure](#project-structure) |
| Setup fails or you see a `SyntaxError` | Check that `py -3 --version` (Mac: `python3 --version`) shows 3.12 or newer, delete `.venv` (Mac: `.venv-mac`) and start the app again |
| Mac: "The microphone is silent" | Allow Terminal in System Settings > Privacy & Security > Microphone, then restart the app |
| Mac: no notifications | Allow Script Editor in System Settings > Notifications |
| Mac: a hotkey does nothing | Another app may use it, or your keyboard layout differs: hotkeys follow the US key positions. Use the menu bar icon |
| "Recording kept" | Transcription failed, usually because of the connection. The app retries by itself; restart it to retry at once |
| "Diary not set up" | Run the `init` command in [Setup](#setup). The entry was not saved |
| Authenticator code refused on a second computer | Codes work only on the computer where you set them up. Unlock with your recovery passkey, then run `enroll` there with a different `--env` name |
| Names are spelled wrong | Add them to `STT_VOCAB` in `.env` and restart the app |
| Local mode says packages are missing | Install `requirements-local.txt` as shown [above](#local-offline-speech-to-text-optional) |

## License

Released under the [MIT License](LICENSE).
