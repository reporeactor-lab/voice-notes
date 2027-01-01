"""Background voice notetaker: global hotkeys, Show/Silent modes. No local ML models.

Hotkeys:  Ctrl+Alt+N record/stop   Ctrl+Alt+R record/stop as recall query   Ctrl+Alt+D record/stop as private diary entry
          Ctrl+Alt+T type a note   Ctrl+Alt+M toggle Show/Silent mode   Ctrl+Alt+Q quit   (on a Mac, Alt is the Option key)
"""
import io
import json
import logging
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

import diary
import held_audio
import system
import usage
from notelock import notes_lock

RATE = 16000
APP_DIR = Path(__file__).parent  # src/
ROOT_DIR = APP_DIR.parent  # project root: .env, data/, .venv
VOICE = "en-US-AriaNeural"
GEMINI_MODEL = "gemini-3.5-flash-lite"  # gemini-2.5-flash is closed to new API keys
STT_MODEL = "whisper-large-v3-turbo"
STATE_DIR = system.STATE_DIR
STATE_FILE = STATE_DIR / "state.json"
NOTES_DIR = ROOT_DIR / "data" / "notes"  # overridable with NOTES_DIR in .env

CAPTURE_PROMPT = """You clean up a voice-note transcript. Output Markdown only:
- Remove filler words (um, uh, like, you know) and fix obvious speech errors.
- Put key points as '- ' bullets; put action items as '- [ ] ' todos.
- Finish with one line of 1-2 hashtags (e.g. #work #ideas).
No preamble, no code fences.

Transcript:
"""

RECALL_PROMPT = """Answer the question using ONLY the notes below. Max 2 short sentences, plain text,
no markdown. If the notes don't contain the answer, say so.

NOTES:
{notes}

QUESTION: {question}"""

DIARY_RE = re.compile(r"\W*(?:dear\s+diary|diary)\b[\s,.:;\-]*", re.I)  # "diary ..." / "dear diary, ..." -> private entry
PRIVATE = "(private diary entry, not logged)"

log = logging.getLogger("voice-notes")


# ---------- state / feedback ----------
def load_mode() -> str:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8")).get("mode", "show")
    except Exception:
        return "show"


def save_mode(mode: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))  # keep router cooldowns
    except Exception:
        state = {}
    STATE_FILE.write_text(json.dumps({**state, "mode": mode}), encoding="utf-8")


def beep(freq: int = 880, ms: int = 150) -> None:
    try:
        system.beep(freq, ms)
    except Exception:
        pass


def notify(title: str, msg: str) -> None:
    try:
        system.notify(title, msg[:250])
    except Exception as e:
        log.warning("toast failed: %s", e)


def speak(text: str) -> None:
    try:
        system.speak(text, VOICE)
    except Exception as e:
        log.warning("could not speak reply: %s", e)


# ---------- audio / AI ----------
class Recorder:
    def __init__(self):
        self.stream = None
        self.chunks: list[bytes] = []

    @property
    def active(self) -> bool:
        return self.stream is not None

    def start(self) -> None:
        import sounddevice as sd

        self.chunks = []
        self.stream = sd.RawInputStream(
            samplerate=RATE, channels=1, dtype="int16",
            callback=lambda indata, frames, t, status: self.chunks.append(bytes(indata)),
        )
        self.stream.start()

    def stop(self) -> bytes | None:
        """The recording as WAV bytes, kept in memory only."""
        stream, self.stream = self.stream, None
        stream.stop()
        stream.close()
        if not self.chunks:
            return None
        if system.IS_MAC and not any(map(any, self.chunks)):  # what macOS delivers when access is refused
            raise RuntimeError("The microphone is silent. Allow it in System Settings > Privacy & Security > Microphone.")
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(b"".join(self.chunks))
        self.chunks = []
        return out.getvalue()


def stt_settings() -> tuple[str, str]:
    """(model, prompt) from .env: STT_MODEL (default turbo; whisper-large-v3 is more accurate, a bit slower) and
    STT_VOCAB, a comma-separated list of names/terms Whisper should spell correctly. Read per call, so no code edits."""
    model = os.getenv("STT_MODEL", "").strip() or STT_MODEL
    terms = [t.strip() for t in os.getenv("STT_VOCAB", "").split(",") if t.strip()]
    return model, ("Names and terms that may come up: " + ", ".join(terms) + ".")[:600] if terms else ""


def transcribe(groq_client, wav: bytes) -> str:
    t0 = time.perf_counter()
    model, hint = stt_settings()
    extra = {"prompt": hint} if hint else {}
    try:
        res = groq_client.audio.transcriptions.create(
            file=("voice_note.wav", wav), model=model, language="en", response_format="text", **extra
        )
    except Exception as e:
        usage.record("transcribe", "groq", model, usage.status_of(e), ms=(time.perf_counter() - t0) * 1000)
        raise
    usage.record("transcribe", "groq", model, ms=(time.perf_counter() - t0) * 1000)
    return (res if isinstance(res, str) else res.text).strip()


class Held(Exception):
    """Transcription failed, but the recording is safe and will be retried."""


def transcribe_or_hold(groq_client, wav: bytes, kind: str, when: datetime) -> str:
    """Like transcribe(), but a failed note or diary recording is kept for retry_loop(). A recall question is not:
    an answer much later is no use."""
    try:
        return transcribe(groq_client, wav)
    except Exception as e:
        if kind == "recall" or len(wav) < RATE * 2:  # or under a second of audio: an accidental key press
            raise
        try:
            held_audio.hold(wav, kind, when)
        except Exception:
            log.exception("could not keep the recording")
            raise e
        raise Held("Could not transcribe. Your recording is kept and will be retried automatically.") from e


def ask_gemini(gemini_client, prompt: str, kind: str = "format") -> str:
    t0 = time.perf_counter()
    try:
        res = gemini_client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
    except Exception as e:
        usage.record(kind, "gemini", GEMINI_MODEL, usage.status_of(e), ms=(time.perf_counter() - t0) * 1000)
        raise
    u = res.usage_metadata
    usage.record(kind, "gemini", GEMINI_MODEL, tin=getattr(u, "prompt_token_count", 0),
                 tout=getattr(u, "candidates_token_count", 0), ms=(time.perf_counter() - t0) * 1000)
    return (res.text or "").strip()


# ---------- modes ----------
def _apply_formatting(file: Path, raw: str, formatted: str) -> bool:
    """Replace the plain-transcript body of the section that ends with this raw comment."""
    marker = f"<!-- raw: {raw} -->"
    with notes_lock():
        text = file.read_text(encoding="utf-8")
        end = text.find(marker)
        while end >= 0:
            start = text.rfind("\n## ", 0, end)
            if start >= 0:
                head_end = text.index("\n", start + 1) + 1
                if text[head_end:end].strip() == raw:  # still the plain transcript (not formatted, not edited)
                    file.write_text(text[:head_end] + formatted + "\n" + text[end:], encoding="utf-8")
                    return True
            end = text.find(marker, end + len(marker))
        return False  # note was deleted or already formatted


def _format_in_background(gemini_client, file: Path, raw: str, transcript: str, mode: str) -> None:
    try:
        formatted = ask_gemini(gemini_client, CAPTURE_PROMPT + transcript)
        if formatted and _apply_formatting(file, raw, formatted):
            log.info("formatted note in %s", file.name)
        else:
            formatted = raw
    except Exception as e:  # the plain transcript stays saved
        log.warning("formatting failed, kept plain transcript: %s", e)
        formatted = raw
    if mode == "show":
        notify("Note saved", formatted)


def capture(gemini_client, transcript: str, mode: str, when: datetime | None = None) -> None:
    """Save the plain transcript at once, then let Gemini tidy it in the background."""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    now = when or datetime.now()
    file = NOTES_DIR / f"{now:%Y-%m-%d}.md"
    raw = " ".join(transcript.split()).replace("--", "- -")  # one line, and keep the HTML comment valid
    with notes_lock(required=False), open(file, "a", encoding="utf-8") as f:
        f.write(f"\n## {now:%H:%M}\n{raw}\n<!-- raw: {raw} -->\n")
    log.info("saved to %s", file)
    beep(1000, 200)
    threading.Thread(target=_format_in_background, args=(gemini_client, file, raw, transcript, mode), daemon=True).start()


def recall(gemini_client, question: str, mode: str) -> None:
    cutoff = datetime.now().date() - timedelta(days=6)
    parts = []
    for f in sorted(NOTES_DIR.glob("*.md")) if NOTES_DIR.exists() else []:
        try:
            if datetime.strptime(f.stem, "%Y-%m-%d").date() >= cutoff:
                parts.append(f"# {f.stem}\n{f.read_text(encoding='utf-8')}")
        except ValueError:
            continue  # ignore files not named YYYY-MM-DD.md
    if not parts:
        answer = "I have no notes from the last 7 days."
    else:
        answer = ask_gemini(gemini_client, RECALL_PROMPT.format(notes="\n".join(parts), question=question), "recall")
    log.info("recall answer: %s", answer)
    beep(1000, 200)
    if mode == "show":
        notify("Recall", answer)
        speak(answer)


def is_diary(text: str, force: str | None = None) -> bool:
    return force == "diary" or bool(DIARY_RE.match(text))


def save_diary(text: str, mode: str, when: datetime | None = None) -> None:
    """Private entry: encrypted straight to the diary. Never sent to Gemini, never logged, never in notes/."""
    spoken = DIARY_RE.match(text)  # only a leading "diary", not the word inside the entry
    body = text[spoken.end() if spoken else 0:].strip()
    if not body:
        notify("Diary", "Nothing to save.")
        return
    try:
        diary.add_entry(body, when)
    except diary.NotSetUp:
        log.warning("diary entry dropped: diary is not set up")
        beep(300, 400)
        notify("Diary not set up", f"Run: {system.DIARY_CMD} init   (entry was NOT saved)")
        return
    log.info("diary entry saved (%d characters, encrypted)", len(body))
    beep(1000, 200)
    if mode == "show":
        notify("Diary", "Entry saved (encrypted).")


def route(gemini_client, text: str, mode: str, force: str | None = None, when: datetime | None = None) -> None:
    """Spoken or typed text: a diary entry, a question about your notes, or a note to save."""
    if is_diary(text, force):
        save_diary(text, mode, when)
    elif force == "recall" or re.match(r"\W*(recall|search)\b", text, re.I):
        recall(gemini_client, text, mode)
    else:
        capture(gemini_client, text, mode, when)


def type_note(events: queue.Queue, typing: threading.Event) -> None:
    """Show the note window (own process, so its RAM is freed on close) and queue what was typed."""
    out = Path(tempfile.gettempdir()) / "voice_note_typed.txt"
    try:
        out.unlink(missing_ok=True)
        cmd, options = system.script("note_box.py", str(out))
        subprocess.run(cmd, **options)
        text = out.read_text(encoding="utf-8").strip() if out.exists() else ""
        if text:
            events.put(("text", text))
    except Exception:
        log.exception("note window failed")
    finally:
        out.unlink(missing_ok=True)
        typing.clear()


def triage_loop(minutes: float) -> None:
    """Run note triage (agent.py) every `minutes`, starting one interval after launch. Never raises."""
    import agent

    while True:
        time.sleep(minutes * 60)
        try:
            code = agent.main([])
            log.info("scheduled triage finished (exit code %s)", code)
        except BaseException:  # a failed run must not kill the schedule
            log.exception("scheduled triage failed")


RETRY_FIRST, RETRY_MAX = 5 * 60, 6 * 3600  # seconds; the wait doubles after each failure


def retry_held(groq_client, gemini_client, get_mode, waits: dict) -> None:
    """Try each kept recording that is due. waits: {file name: (next try, wait)}, in memory, so a restart retries at once."""
    for path in held_audio.waiting():
        due, wait = waits.get(path.name, (0, RETRY_FIRST))
        if time.time() < due:
            continue
        try:
            wav, kind, when = held_audio.load(path)
            text = transcribe(groq_client, wav)
            log.info("heard (retry of %s): %s", f"{when:%Y-%m-%d %H:%M}", PRIVATE if is_diary(text, kind) else text)
            if text:
                route(gemini_client, text, get_mode(), None if kind == "record" else kind, when)
            path.unlink()  # only once it is saved
            waits.pop(path.name, None)
        except Exception as e:
            log.warning("kept recording %s still not transcribed: %s", path.name, e)
            waits[path.name] = (time.time() + wait, min(wait * 2, RETRY_MAX))


def retry_loop(groq_client, gemini_client, get_mode) -> None:
    waits: dict = {}
    while True:
        try:
            retry_held(groq_client, gemini_client, get_mode, waits)
        except Exception:
            log.exception("retrying kept recordings failed")
        time.sleep(60)


# ---------- app ----------
def setup_logging() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(STATE_DIR / "app.log", encoding="utf-8")]
    if sys.stderr:  # pythonw has no console
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def fatal(msg: str) -> None:
    log.error(msg)
    notify("Voice Notes error", msg)
    beep(300, 500)
    sys.exit(1)


def main() -> None:
    global NOTES_DIR
    if "--triage" in sys.argv:  # on-demand triage; does not start the hotkey app
        import agent
        sys.exit(agent.main([a for a in sys.argv[1:] if a != "--triage"]))
    setup_logging()
    load_dotenv(ROOT_DIR / ".env")
    if os.getenv("NOTES_DIR"):
        NOTES_DIR = Path(os.environ["NOTES_DIR"]).expanduser()
    if system.already_running():  # e.g. launcher clicked twice: quietly do nothing
        log.info("already running; exiting")
        sys.exit(0)
    missing = [k for k in ("GROQ_API_KEY", "GEMINI_API_KEY") if not os.getenv(k)]
    if missing:
        fatal(f"Missing {', '.join(missing)}. Copy .env.example to .env and fill in your keys.")

    events: queue.Queue = queue.Queue()
    busy = True  # until the heavy libraries below have loaded

    def post(ev: str):
        return lambda: events.put(ev) if (ev == "quit" or not busy) else None

    mode, recorder, kind = load_mode(), Recorder(), "record"
    tray = None
    try:  # tray icon is optional: the hotkeys work without it
        if system.IS_MAC:
            from tray_mac import Tray
        else:
            from tray import Tray
        tray = Tray(lambda ev: post(ev)(), mode)
        if not tray.start():
            log.warning("tray icon could not be created")
    except Exception:
        log.exception("tray unavailable")
        tray = None

    hotkeys = {"n": post("record"), "r": post("recall"), "d": post("diary"), "t": post("type"), "m": post("mode"), "q": post("quit")}

    def work() -> None:
        """Load the AI libraries, then handle one event at a time until Quit."""
        nonlocal mode, kind, busy
        from groq import Groq
        from google import genai

        groq_client = Groq(api_key=os.environ["GROQ_API_KEY"])
        gemini_client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

        if not system.IS_MAC:  # on a Mac the menu bar icon listens for them
            import keyboard
            for key, callback in hotkeys.items():
                keyboard.add_hotkey(f"ctrl+alt+{key}", callback)
        typing = threading.Event()  # a note window is open

        busy = False
        try:
            triage_minutes = float(os.getenv("TRIAGE_INTERVAL_MINUTES", "60") or 60)
        except ValueError:
            triage_minutes = 60
        if triage_minutes > 0:  # 0 turns scheduled triage off
            threading.Thread(target=triage_loop, args=(triage_minutes,), daemon=True).start()
            log.info("triage scheduled every %g minutes", triage_minutes)
        threading.Thread(target=retry_loop, args=(groq_client, gemini_client, lambda: mode), daemon=True).start()
        if tray:
            tray.update("idle", mode)
        log.info("ready (mode=%s, notes=%s). Ctrl+Alt+N record, R recall, D diary, T type, M mode, Q quit.", mode, NOTES_DIR)
        if mode == "show":
            notify("Voice Notes running", "Mode: show. Ctrl+Alt+N to record.")
        else:
            beep(600, 100)

        while True:
            ev = events.get()
            try:
                if ev == "quit":
                    if recorder.active:
                        recorder.stop()
                    log.info("bye")
                    break
                if ev == "type":
                    if not typing.is_set():
                        typing.set()
                        threading.Thread(target=type_note, args=(events, typing), daemon=True).start()
                elif isinstance(ev, tuple):  # ("text", typed or pasted note)
                    busy = True
                    if tray:
                        tray.update("busy", mode)
                    log.info("typed: %s", PRIVATE if is_diary(ev[1]) else " ".join(ev[1].split())[:300])
                    route(gemini_client, ev[1], mode)
                elif ev == "mode":
                    mode = "silent" if mode == "show" else "show"
                    save_mode(mode)
                    log.info("mode: %s", mode)
                    beep(1200 if mode == "show" else 500, 150)
                    notify("Voice Notes", f"{mode.capitalize()} mode")  # always confirm the switch
                elif not recorder.active:  # record / recall / diary -> start
                    kind = ev
                    recorder.start()
                    log.info("recording%s...", f" ({kind})" if kind != "record" else "")
                    beep(800, 100)
                else:  # stop and process
                    busy = True
                    if tray:
                        tray.update("busy", mode)
                    when = datetime.now()
                    wav = recorder.stop()
                    beep(600, 100)
                    transcript = transcribe_or_hold(groq_client, wav, kind, when) if wav else ""
                    log.info("heard: %s", PRIVATE if is_diary(transcript, kind) else transcript)
                    if not transcript:
                        if mode == "show":
                            notify("Voice Notes", "Nothing heard.")
                    else:
                        route(gemini_client, transcript, mode, None if kind == "record" else kind, when)
            except Exception as e:  # mic/API/network errors must not kill the app
                log.exception("error")
                if ev in ("record", "recall", "diary"):
                    recorder.stream = None
                beep(300, 400)
                if mode == "show":
                    notify("Recording kept" if isinstance(e, Held) else "Voice Notes error", str(e))
            finally:
                busy = False
                if tray:
                    tray.update("recording" if recorder.active else "idle", mode)
        if tray:
            tray.stop()

    if system.IS_MAC:
        if not tray:
            fatal("The menu bar icon could not start. See app.log.")
        tray.run(work, hotkeys)
    else:
        work()


if __name__ == "__main__":
    main()
