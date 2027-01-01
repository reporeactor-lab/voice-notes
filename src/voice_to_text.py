"""Local, offline, English-only speech-to-text. Separate from app.py (the Groq/Gemini hotkey app).

Usage:  python src/voice_to_text.py [--save]
--save also appends each non-empty transcript to today's note (data/notes/YYYY-MM-DD.md, or NOTES_DIR from .env)
in the same format app.py uses, so the triage agent can process it later. Ctrl+C stops.
"""
import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from notelock import notes_lock

RATE = 16000
BLOCK_SECONDS = 5
ROOT_DIR = Path(__file__).parent.parent  # project root: .env, data/


def save_note(text: str) -> None:
    notes_dir = Path(os.getenv("NOTES_DIR") or ROOT_DIR / "data" / "notes").expanduser()
    notes_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    raw = " ".join(text.split()).replace("--", "- -")  # one line, and keep the HTML comment valid
    with notes_lock(required=False), open(notes_dir / f"{now:%Y-%m-%d}.md", "a", encoding="utf-8") as f:
        f.write(f"\n## {now:%H:%M}\n{raw}\n<!-- raw: {raw} -->\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Local offline English speech-to-text from the default microphone.")
    parser.add_argument("--save", action="store_true", help="also append non-empty transcripts to today's daily note")
    args = parser.parse_args()
    load_dotenv(ROOT_DIR / ".env")
    try:
        import numpy as np
        import sounddevice as sd
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise SystemExit(f"Local mode needs extra packages ({e.name} is missing). Install them with:\n"
                         f'  "{sys.executable}" -m pip install -r requirements-local.txt')

    model = WhisperModel("base.en", device="cpu", compute_type="int8")
    print("Listening (Ctrl+C to stop)...", flush=True)
    try:
        while True:
            audio = sd.rec(BLOCK_SECONDS * RATE, samplerate=RATE, channels=1, dtype="float32")
            sd.wait()
            segments, _ = model.transcribe(
                np.asarray(audio).flatten(),
                language="en",
                vad_filter=True,
                vad_parameters=dict(min_silence_duration_ms=500),
            )
            text = " ".join(s.text.strip() for s in segments).strip()
            if text:
                print(text, flush=True)
                if args.save:
                    save_note(text)
    except KeyboardInterrupt:
        sd.stop()
        print("\nStopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
