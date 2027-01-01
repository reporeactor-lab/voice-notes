"""Recordings that could not be transcribed (no internet, Groq down). Kept until a retry works, so nothing you said is lost.

Each file is sealed (Windows DPAPI or the macOS Keychain): only your user account on this computer can open it, because it may be a diary entry.
Folder: held_audio in the app state folder (system.STATE_DIR)      Name: YYYYMMDD-HHMMSS-ffffff_<kind>.bin
"""
import os
from datetime import datetime
from pathlib import Path

import system

FOLDER = system.STATE_DIR / "held_audio"
STAMP = "%Y%m%d-%H%M%S-%f"


def hold(wav: bytes, kind: str, when: datetime) -> Path:
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = FOLDER / f"{when:{STAMP}}_{kind}.bin"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(system.seal(wav))
    os.replace(tmp, path)
    return path


def waiting() -> list[Path]:
    """Oldest first."""
    return sorted(FOLDER.glob("*_*.bin"))


def load(path: Path) -> tuple[bytes, str, datetime]:
    """(wav bytes, kind, when it was recorded)"""
    stamp, _, kind = path.stem.partition("_")
    return system.unseal(path.read_bytes()), kind, datetime.strptime(stamp, STAMP)
