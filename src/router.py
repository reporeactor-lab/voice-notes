"""Dual-provider LLM failover on the plain `openai` SDK (Groq + Gemini OpenAI-compat endpoints)."""
import json
import os
import re
import time

import openai
from openai import OpenAI

import system
import usage

STATE_FILE = system.STATE_DIR / "state.json"

CHAIN = [
    "groq:openai/gpt-oss-20b",
    "groq:qwen/qwen3.8-27b",
    "gemini:gemini-helium",
    "gemini:gemini-4-hydrogen",
]
PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY"),
}
SHORT_COOLDOWN = 60            # per-minute limits and 5xx
LONG_COOLDOWN = 6 * 3600       # daily quota exhausted, or the model no longer exists
DAILY = re.compile(r"per.?day|daily|\brpd\b|\btpd\b", re.I)

GONE = re.compile(r"decommissioned|model_not_found", re.I)

PERSIST = True                 # False = keep cooldowns in memory only (used by --dry-run)
_memory: dict[str, float] = {}
_clients: dict[str, OpenAI] = {}


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _active_cooldowns() -> dict[str, float]:
    now = time.time()
    merged = {**_load_state().get("cooldowns", {}), **_memory}
    return {m: t for m, t in merged.items() if t > now}


def _set_cooldown(model: str, seconds: int) -> None:
    until = time.time() + seconds
    if not PERSIST:
        _memory[model] = until
        return
    state = _load_state()
    state["cooldowns"] = {**_active_cooldowns(), model: until}
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def _client(provider: str) -> OpenAI:
    if provider not in _clients:
        base_url, key_name = PROVIDERS[provider]
        key = os.getenv(key_name)
        if not key:
            raise RuntimeError(f"{key_name} is not set")
        # max_retries=0: surface 429/5xx immediately so we can fail over instead of waiting
        _clients[provider] = OpenAI(api_key=key, base_url=base_url, max_retries=0, timeout=60)
    return _clients[provider]


def chat_with_failover(messages, tools=None, **kwargs):
    """Try each model in CHAIN in order; return (response, "provider:model")."""
    cooling = _active_cooldowns()
    skipped = []
    for spec in CHAIN:
        if spec in cooling:
            skipped.append(f"{spec} (cooling {int(cooling[spec] - time.time())}s)")
            continue
        provider, model = spec.split(":", 1)
        args = {"model": model, "messages": messages, **kwargs}
        if tools:
            args["tools"] = tools
        t0 = time.perf_counter()
        ms = lambda: (time.perf_counter() - t0) * 1000  # noqa: E731
        try:
            response = _client(provider).chat.completions.create(**args)
            u = getattr(response, "usage", None)
            usage.record("triage", provider, model, tin=getattr(u, "prompt_tokens", 0),
                         tout=getattr(u, "completion_tokens", 0), ms=ms())
            return response, spec
        except openai.RateLimitError as e:
            usage.record("triage", provider, model, "429", ms=ms())
            _set_cooldown(spec, LONG_COOLDOWN if DAILY.search(str(e)) else SHORT_COOLDOWN)
            skipped.append(f"{spec} (429)")
        except openai.APIStatusError as e:
            usage.record("triage", provider, model, str(e.status_code), ms=ms())
            gone = e.status_code == 404 or bool(GONE.search(str(e)))
            if e.status_code == 400 and not gone:
                raise  # e.g. an invalid tool call: the caller resamples
            _set_cooldown(spec, LONG_COOLDOWN if gone else SHORT_COOLDOWN)
            skipped.append(f"{spec} ({e.status_code})")
        except openai.APIConnectionError as e:  # no connection, or a timeout
            usage.record("triage", provider, model, "error", ms=ms())
            _set_cooldown(spec, SHORT_COOLDOWN)
            skipped.append(f"{spec} ({type(e).__name__})")
    raise RuntimeError("All models unavailable: " + "; ".join(skipped))
