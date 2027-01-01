"""Private daily diary, encrypted at rest. Entries append to one file per day; only your passkey can read them.

How it works
  python diary.py init     creates the vault and prints your recovery passkey ONCE (it is never stored anywhere)
  python diary.py enroll --user NAME --env ENV   scan a QR code into an authenticator app on your phone (one per user + env)
  python diary.py profiles | revoke --user NAME --env ENV
  python diary.py status   shows how many days / entries exist (nothing is decrypted)
  python diary.py read     asks for an authenticator code (or the recovery passkey) and prints the diary (--date YYYY-MM-DD)

Writing needs no passkey: every entry is encrypted to the vault's public key (X25519 + ChaCha20-Poly1305),
so the running app can add entries while the diary stays locked. Reading needs the private key, which is itself
encrypted with a key derived (scrypt) from your passkey. Lose the passkey and the entries are unrecoverable.
Visible without the passkey: the day of each entry, how many entries per day, and their sizes.
"""
import argparse
import base64
import getpass
import hmac
import json
import os
import re
import secrets
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

import system

APP_DIR = Path(__file__).parent.resolve().parent  # project root: .env, data/
INFO = b"voice-notes diary v1"
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}  # ~32 MB, ~0.1 s: only paid when unlocking
MAX_ENTRY = 20000
DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.diary")


class NotSetUp(Exception):
    """No vault yet: run `python diary.py init`."""


def diary_dir() -> Path:
    return Path(os.getenv("DIARY_DIR") or APP_DIR / "data" / "diary").expanduser()


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.b64decode(s)


def normalize(passkey: str) -> str:
    return re.sub(r"[\s-]", "", passkey).upper()


def _passkey_key(passkey: str, salt: bytes, params: dict) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, **params).derive(normalize(passkey).encode("utf-8"))


def _entry_key(shared: bytes, epk: bytes, pub: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + pub, info=INFO).derive(shared)


def _vault() -> dict:
    try:
        return json.loads((diary_dir() / "vault.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise NotSetUp(f"Diary is not set up. Run: {system.DIARY_CMD} init") from None


def is_setup() -> bool:
    return (diary_dir() / "vault.json").is_file()


def init() -> str:
    """Create the vault. Returns the new passkey (shown once; never stored)."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

    if is_setup():
        raise FileExistsError("A diary vault already exists; creating another would orphan your entries.")
    priv = X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    raw_priv = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    raw = base64.b32encode(secrets.token_bytes(20)).decode("ascii")  # 160 bits, 32 characters
    passkey = "-".join(raw[i:i + 4] for i in range(0, 32, 4))
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    enc_priv = ChaCha20Poly1305(_passkey_key(passkey, salt, SCRYPT)).encrypt(nonce, raw_priv, b"vault v1")
    folder = diary_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "vault.json").write_text(json.dumps({
        "v": 1, "kdf": {"name": "scrypt", **SCRYPT}, "salt": _b64(salt), "pub": _b64(pub),
        "nonce": _b64(nonce), "enc_priv": _b64(enc_priv)}, indent=1), encoding="utf-8")
    return passkey


def _encrypt_line(day: str, t: str, text: str) -> str:
    """One stored line: {t, text} encrypted to the vault's public key (needs no passkey)."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    text = text.strip()
    if not text:
        raise ValueError("the entry is empty")
    if len(text) > MAX_ENTRY:
        raise ValueError("the entry is too long")
    pub = _unb64(_vault()["pub"])
    eph = X25519PrivateKey.generate()
    epk = eph.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    key = _entry_key(eph.exchange(X25519PublicKey.from_public_bytes(pub)), epk, pub)
    nonce = secrets.token_bytes(12)
    plain = json.dumps({"t": t, "text": text}).encode("utf-8")
    return json.dumps({"v": 1, "e": _b64(epk), "n": _b64(nonce),
                       "c": _b64(ChaCha20Poly1305(key).encrypt(nonce, plain, day.encode("ascii")))})


def add_entry(text: str, when: datetime | None = None) -> None:
    """Encrypt and append one entry to that day's file. Needs no passkey."""
    when = when or datetime.now()
    day = f"{when:%Y-%m-%d}"
    line = _encrypt_line(day, f"{when:%H:%M}", text)
    with open(diary_dir() / f"{day}.diary", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def unlock(passkey: str):
    """The private key object, or ValueError('wrong passkey')."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    v = _vault()
    params = {k: v["kdf"][k] for k in ("n", "r", "p")}
    try:
        raw = ChaCha20Poly1305(_passkey_key(passkey, _unb64(v["salt"]), params)).decrypt(
            _unb64(v["nonce"]), _unb64(v["enc_priv"]), b"vault v1")
    except InvalidTag:
        raise ValueError("wrong passkey") from None
    return X25519PrivateKey.from_private_bytes(raw)


def _day_files(date: str | None = None) -> list[Path]:
    folder = diary_dir()
    files = sorted((f for f in folder.glob("*.diary") if DAY_FILE.fullmatch(f.name)), reverse=True) if folder.is_dir() else []
    return [f for f in files if date is None or f.stem == date]


def _decrypt_line(priv, day: str, line: str) -> dict:
    """The {t, text} inside one stored line, or ValueError."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    try:
        d = json.loads(line)
        epk = _unb64(d["e"])
        key = _entry_key(priv.exchange(X25519PublicKey.from_public_bytes(epk)), epk, pub)
        return json.loads(ChaCha20Poly1305(key).decrypt(_unb64(d["n"]), _unb64(d["c"]), day.encode("ascii")))
    except (ValueError, KeyError, InvalidTag):
        raise ValueError("this entry could not be decrypted") from None


def read_days(priv, date: str | None = None) -> list[dict]:
    """[{date, entries: [{t, text}]}], newest day first, entries in the order they were written."""
    days = []
    for f in _day_files(date):
        entries = []
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entries.append(_decrypt_line(priv, f.stem, line))
            except ValueError:
                entries.append({"t": "", "text": "(this entry could not be decrypted)"})
        days.append({"date": f.stem, "entries": entries})
    return days


def _day_lines(date: str) -> tuple[Path, list[str]]:
    path = diary_dir() / f"{date}.diary"
    if not DAY_FILE.fullmatch(path.name) or not path.is_file():
        raise ValueError("unknown diary day")
    return path, [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def entry_at(priv, date: str, index: int) -> dict:
    """Decrypt entry number `index` (the position read_days shows) of that day."""
    _, lines = _day_lines(date)
    if not 0 <= index < len(lines):
        raise ValueError("entry not found - refresh the diary")
    return _decrypt_line(priv, date, lines[index])


def replace_entry(priv, date: str, index: int, text: str) -> None:
    """Re-encrypt entry number `index` with new text, keeping its time."""
    path, lines = _day_lines(date)
    if not 0 <= index < len(lines):
        raise ValueError("entry not found - refresh the diary")
    t = _decrypt_line(priv, date, lines[index]).get("t", "")
    lines[index] = _encrypt_line(date, t, text)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def remove_entry(date: str, index: int) -> None:
    """Delete entry number `index` of that day; delete the day's file when it was the last one."""
    path, lines = _day_lines(date)
    if not 0 <= index < len(lines):
        raise ValueError("entry not found - refresh the diary")
    del lines[index]
    if lines:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        path.unlink()


def status() -> dict:
    """Counts only; nothing is decrypted."""
    files = _day_files()
    return {"setup": is_setup(), "days": len(files),
            "entries": sum(sum(1 for l in f.read_text(encoding="utf-8").splitlines() if l.strip()) for f in files)}


# ---------- authenticator-app unlock (TOTP): one profile per user + environment ----------
# Scan a QR code once into Google/Microsoft Authenticator, Authy, 1Password, ... then unlock with the 6-digit code.
# Each profile has its own secret and its own wrapped copy of the diary key. Both are sealed (Windows DPAPI or the macOS Keychain),
# so they only open for your user account on this computer. A 6-digit code cannot be used as an encryption key, so this is an access gate
# on top of the encrypted files; the long recovery passkey from `init` stays the cryptographic root and the way back in.
STEP = 30
MAX_CODE_ATTEMPTS = 3


def totp_code(secret: bytes, step: int) -> str:
    """RFC 6238 / RFC 4226: HMAC-SHA1, 6 digits."""
    h = hmac.new(secret, struct.pack(">Q", step), "sha1").digest()
    o = h[-1] & 15
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** 6:06d}"


def _auth_file() -> Path:
    return diary_dir() / "auth.json"


def _load_profiles() -> list[dict]:
    try:
        return json.loads(_auth_file().read_text(encoding="utf-8")).get("profiles", [])
    except FileNotFoundError:
        return []


def _save_profiles(profiles: list[dict]) -> None:
    tmp = _auth_file().with_suffix(".tmp")
    tmp.write_text(json.dumps({"v": 1, "profiles": profiles}, indent=1), encoding="utf-8")
    os.replace(tmp, _auth_file())


def profiles() -> list[dict]:
    """Public labels only: [{id, user, env, here}]. here = False: set up on the other kind of computer, so unusable on this one."""
    return [{"id": p["id"], "user": p["user"], "env": p["env"], "here": not system.sealed_elsewhere(_unb64(p["secret"]))}
            for p in _load_profiles()]


def new_secret() -> bytes:
    return secrets.token_bytes(20)  # 160 bits, the standard TOTP size


def otpauth_uri(user: str, env: str, secret: bytes) -> str:
    from urllib.parse import quote

    issuer = f"Voice Notes Diary ({env})"
    return (f"otpauth://totp/{quote(issuer)}:{quote(user)}?secret={base64.b32encode(secret).decode().rstrip('=')}"
            f"&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period={STEP}")


def _check(secret: bytes, code: str, after_step: int) -> int | None:
    """The matching time step (this one or a neighbour, never one already used), else None."""
    code = re.sub(r"\s", "", code)
    if not re.fullmatch(r"\d{6}", code):
        return None
    now = int(time.time() // STEP)
    for step in (now, now - 1, now + 1):
        if step > after_step and hmac.compare_digest(totp_code(secret, step), code):
            return step
    return None


def verify_code(secret: bytes, code: str) -> bool:
    """Used at enrollment to prove the phone is set up correctly."""
    return _check(secret, code, 0) is not None


def add_profile(priv, user: str, env: str, secret: bytes) -> str:
    """Give (user, env) its own authenticator secret and its own sealed copy of the diary key."""
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    user, env = user.strip(), env.strip()
    if not re.fullmatch(r"[\w .@-]{1,40}", user) or not re.fullmatch(r"[\w .@-]{1,40}", env):
        raise ValueError("user and env may only use letters, digits, space, . _ @ - (max 40 characters)")
    existing = _load_profiles()
    if any(p["user"].lower() == user.lower() and p["env"].lower() == env.lower() for p in existing):
        raise ValueError(f"{user} @ {env} is already enrolled; revoke it first to start over")
    slot_key, nonce = secrets.token_bytes(32), secrets.token_bytes(12)
    raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pid = secrets.token_hex(6)
    existing.append({
        "id": pid, "user": user, "env": env, "created": datetime.now().isoformat(timespec="seconds"),
        "last_step": int(time.time() // STEP),  # the code used to enroll can't be replayed
        "secret": _b64(system.seal(secret)), "key": _b64(system.seal(slot_key)), "nonce": _b64(nonce),
        "enc_priv": _b64(ChaCha20Poly1305(slot_key).encrypt(nonce, raw, b"slot v1"))})
    _save_profiles(existing)
    return pid


def revoke_profile(user: str, env: str) -> bool:
    keep = [p for p in _load_profiles() if not (p["user"].lower() == user.lower() and p["env"].lower() == env.lower())]
    changed = len(keep) != len(_load_profiles())
    if changed:
        _save_profiles(keep)
    return changed


def unlock_with_code(code: str, profile_id: str | None = None):
    """The private key for a valid authenticator code (one use per code), or ValueError('wrong code')."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    all_profiles = _load_profiles()
    opened = False
    for p in all_profiles:
        if profile_id and p["id"] != profile_id:
            continue
        try:
            step = _check(system.unseal(_unb64(p["secret"])), code, p["last_step"])
        except ValueError:
            continue  # sealed for another user or computer
        opened = True
        if step is None:
            continue
        p["last_step"] = step  # burn the code before anything else
        _save_profiles(all_profiles)
        try:
            raw = ChaCha20Poly1305(system.unseal(_unb64(p["key"]))).decrypt(_unb64(p["nonce"]), _unb64(p["enc_priv"]), b"slot v1")
        except (InvalidTag, ValueError):
            raise ValueError("this profile could not be opened") from None
        return X25519PrivateKey.from_private_bytes(raw)
    if all_profiles and not opened:
        raise ValueError("this authenticator was set up on another computer; use your recovery passkey here")
    raise ValueError("wrong code")


def _print_qr(uri: str) -> None:
    """Black-on-white QR in the terminal whatever the terminal theme."""
    import qrcode

    os.system("")  # switch on ANSI colours in the Windows console
    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(uri)
    qr.make(fit=True)
    for row in qr.get_matrix():
        print("".join("\x1b[40m  \x1b[0m" if cell else "\x1b[47m  \x1b[0m" for cell in row))


def enroll_interactive(user: str, env: str) -> int:
    if any(p["user"].lower() == user.strip().lower() and p["env"].lower() == env.strip().lower() for p in profiles()):
        print(f"{user} @ {env} is already enrolled; run revoke first to start over.")
        return 1
    try:
        priv = unlock(getpass.getpass("Recovery passkey (needed once to enroll): "))
    except (ValueError, NotSetUp) as e:
        print(e)
        return 1
    secret = new_secret()
    key = base64.b32encode(secret).decode().rstrip("=")
    print(f"\nScan this QR code with your authenticator app (Google/Microsoft Authenticator, Authy, 1Password...).\n"
          f"Account: Voice Notes Diary ({env}) - {user}\n")
    try:
        _print_qr(otpauth_uri(user, env, secret))
    except Exception as e:  # no qrcode package or terminal problem: the manual key still works
        print(f"(could not draw the QR code: {e})")
    print(f"\nCan't scan? Choose 'enter a setup key' in the app and type:\n\n    {key}\n")
    for _ in range(MAX_CODE_ATTEMPTS):
        if verify_code(secret, input("Enter the 6-digit code now showing in the app: ")):
            try:
                add_profile(priv, user, env, secret)
            except ValueError as e:
                print(e)
                return 1
            print(f"\nDone. '{user} @ {env}' can now unlock the diary with its authenticator code.")
            return 0
        print("That code didn't match. Wait for the next code and try again.")
    print("Not enrolled.")
    return 1



def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(APP_DIR / ".env")
    ap = argparse.ArgumentParser(description="Private encrypted diary")
    ap.add_argument("command", choices=["init", "enroll", "profiles", "revoke", "status", "read"])
    ap.add_argument("--date", help="read: only this day (YYYY-MM-DD)")
    ap.add_argument("--user", help="enroll / revoke: who this authenticator is for")
    ap.add_argument("--env", help="enroll / revoke: which environment (for example home, work, laptop)")
    args = ap.parse_args(argv)
    if args.command in ("enroll", "revoke") and not (args.user and args.env):
        ap.error(f"{args.command} needs --user and --env")
    if args.command == "init":
        try:
            passkey = init()
        except FileExistsError as e:
            print(e)
            return 1
        print(f"\nYour diary passkey (shown only once, not stored anywhere):\n\n    {passkey}\n")
        print("Save it in a password manager now. Without it your diary can never be read, and it cannot be reset.")
        print(f"Next: {system.DIARY_CMD} enroll --user YOU --env home   (scan the QR code into your phone's authenticator app)")
        print("Then say or type 'diary ...' (or press Ctrl+Alt+D) to add entries; unlock the Diary tab in the dashboard to read them.")
        return 0
    if args.command == "status":
        print(json.dumps({**status(), "profiles": [f"{p['user']} @ {p['env']}" for p in profiles()]}))
        return 0
    if args.command == "profiles":
        for p in profiles():
            print(f"{p['user']} @ {p['env']}")
        return 0
    if args.command == "enroll":
        return enroll_interactive(args.user, args.env)
    if args.command == "revoke":
        print("Revoked." if revoke_profile(args.user, args.env) else "No such profile.")
        return 0
    try:
        if any(p["here"] for p in profiles()):
            code = input("Authenticator code (leave empty to use the recovery passkey): ").strip()
            priv = unlock_with_code(code) if code else unlock(getpass.getpass("Recovery passkey: "))
        else:
            priv = unlock(getpass.getpass("Recovery passkey: "))
    except (ValueError, NotSetUp) as e:
        print(e)
        return 1
    for day in read_days(priv, args.date):
        print(f"\n=== {day['date']} ===")
        for e in day["entries"]:
            print(f"[{e.get('t', '')}] {e.get('text', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
