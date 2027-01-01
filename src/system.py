"""Everything that differs between Windows and macOS, so the rest of the code doesn't have to care.

Windows: winsound, winotify, edge-tts + playsound, DPAPI.   macOS: afplay, osascript, say, Keychain (all built in).
"""
import asyncio
import math
import os
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

IS_WIN, IS_MAC = os.name == "nt", sys.platform == "darwin"
SRC = Path(__file__).parent.resolve()


def _state_dir() -> Path:
    if os.getenv("APPDATA"):
        return Path(os.environ["APPDATA"]) / "voice-notes"
    return (Path.home() / "Library" / "Application Support" if IS_MAC else Path.home()) / "voice-notes"


STATE_DIR = _state_dir()  # log, settings, usage, kept recordings
DIARY_CMD = r".venv\Scripts\python.exe src\diary.py" if IS_WIN else ".venv-mac/bin/python src/diary.py"


# ---------- sound, notifications, speech ----------
def _tone(freq: int, ms: int) -> Path:
    path = Path(tempfile.gettempdir()) / f"voice_notes_beep_{freq}_{ms}.wav"
    if not path.exists():
        rate, n = 22050, 22050 * ms // 1000
        fade = rate // 200  # 5 ms, avoids clicks
        data = (int(9000 * min(1, i / fade, (n - i) / fade) * math.sin(2 * math.pi * freq * i / rate)) for i in range(n))
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"".join(struct.pack("<h", s) for s in data))
    return path


def beep(freq: int, ms: int) -> None:
    if IS_WIN:
        import winsound
        winsound.Beep(freq, ms)
    elif IS_MAC:
        subprocess.Popen(["afplay", str(_tone(freq, ms))], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _applescript(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify(title: str, msg: str) -> None:
    if IS_WIN:
        from winotify import Notification
        Notification(app_id="Voice Notes", title=title, msg=msg).show()
    elif IS_MAC:  # the script goes through stdin: command lines are visible to other programs
        script = f"display notification {_applescript(msg)} with title {_applescript(title)}"
        subprocess.run(["osascript", "-"], input=script.encode("utf-8"), check=True, capture_output=True, timeout=15)


def speak(text: str, voice: str) -> None:
    """Say it aloud and wait until done. Windows uses Microsoft's online voices; macOS its own, offline."""
    if IS_WIN:
        import edge_tts
        from playsound import playsound
        mp3 = Path(tempfile.gettempdir()) / "voice_reply.mp3"
        asyncio.run(edge_tts.Communicate(text, voice).save(str(mp3)))
        playsound(str(mp3))
    elif IS_MAC:
        subprocess.run(["say", "-f", "-"], input=text.encode("utf-8"), check=True)


# ---------- processes ----------
def _python() -> str:
    exe = Path(sys.executable).with_name("pythonw.exe")  # no console window
    return str(exe) if IS_WIN and exe.exists() else sys.executable


def script(name: str, *args: str) -> tuple[list[str], dict]:
    """(command, subprocess options) to run one of our scripts without a console window."""
    return [_python(), str(SRC / name), *args], {"creationflags": 0x08000000} if IS_WIN else {}  # CREATE_NO_WINDOW


def open_dashboard() -> None:
    cmd, options = script("dashboard.py")
    subprocess.Popen(cmd, **options)


def already_running() -> bool:
    """True if another copy of the app is running. Otherwise marks this one as running until it exits."""
    if IS_WIN:
        import ctypes
        already_running.handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\VoiceNotesApp")
        return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    import fcntl
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    already_running.handle = open(STATE_DIR / "app.lock", "w")
    try:
        fcntl.flock(already_running.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True


# ---------- sealing: data only your user account on this computer can open ----------
ENTROPY = b"voice-notes diary auth v1"
KEYCHAIN_ITEM = "Voice Notes"
SEALED = b"VNK1"


def seal(data: bytes) -> bytes:
    if IS_WIN:
        return _dpapi(data, True)
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    nonce = os.urandom(12)
    return SEALED + nonce + ChaCha20Poly1305(_keychain_key(create=True)).encrypt(nonce, data, ENTROPY)


def unseal(data: bytes) -> bytes:
    """ValueError if it was sealed by another user or on another computer."""
    if IS_WIN:
        return _dpapi(data, False)
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    if not data.startswith(SEALED):
        raise ValueError("this was sealed on another computer")
    try:
        return ChaCha20Poly1305(_keychain_key(create=False)).decrypt(data[4:16], data[16:], ENTROPY)
    except InvalidTag:
        raise ValueError("this was sealed by another user or on another computer") from None


def sealed_elsewhere(data: bytes) -> bool:
    """Quick check, without opening it: sealed on the other kind of computer (Windows or Mac)?"""
    return data.startswith(SEALED) == IS_WIN


def _security(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["/usr/bin/security", *args], input=stdin, capture_output=True, text=True, timeout=60)


def _keychain_key(create: bool) -> bytes:
    """The 32-byte key kept in the macOS login Keychain."""
    if not IS_MAC:
        raise ValueError("sealing is only supported on Windows and macOS")
    for attempt in range(2):
        found = _security("find-generic-password", "-s", KEYCHAIN_ITEM, "-w")
        if found.returncode == 0:
            return bytes.fromhex(found.stdout.strip())
        if found.returncode != 44 or not create or attempt:  # 44 = no such item; anything else: never replace the key
            break
        # through stdin, so the key never shows up in the list of running commands
        _security("-i", stdin=f'add-generic-password -a voice-notes -s "{KEYCHAIN_ITEM}" -w {os.urandom(32).hex()}\n')
    raise ValueError(f"could not read the Voice Notes key from your Keychain: {found.stderr.strip()}")


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return Blob(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    src, keep1 = blob(data)
    ent, keep2 = blob(ENTROPY)
    out = Blob()
    crypt32 = ctypes.windll.crypt32
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(src), None, ctypes.byref(ent), None, None, 1, ctypes.byref(out))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(src), None, ctypes.byref(ent), None, None, 1, ctypes.byref(out))
    if not ok:
        raise ValueError("Windows could not open this (it belongs to another Windows user or PC)")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
