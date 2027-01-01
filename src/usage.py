"""Append-only API usage log: one JSON line per API request. The dashboard reads it.

File: usage.jsonl in the app state folder (system.STATE_DIR)
Fields: ts (epoch), kind (transcribe|format|recall|triage), provider, model, status ("ok" or HTTP code/"error"),
        tin / tout (tokens, 0 when the API doesn't report them), ms (latency).
"""
import json
import time

import system

FILE = system.STATE_DIR / "usage.jsonl"


def status_of(exc: Exception) -> str:
    """HTTP status of an SDK exception as a string, else 'error'."""
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return str(code) if isinstance(code, int) else "error"


def record(kind: str, provider: str, model: str, status: str = "ok", tin: int = 0, tout: int = 0, ms: int = 0) -> None:
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 1), "kind": kind, "provider": provider, "model": model,
                                "status": status, "tin": int(tin or 0), "tout": int(tout or 0), "ms": int(ms)}) + "\n")
    except OSError:
        pass  # never let bookkeeping break note taking
