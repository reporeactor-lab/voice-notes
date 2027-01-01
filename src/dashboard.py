"""Local dashboard for your voice notes (standard library only, nothing to install). It can add, edit and delete notes.

Run:  python dashboard.py   -> opens http://127.0.0.1:8765   (--port N, --no-browser, --idle-minutes N)
It is never started automatically: use "Open Dashboard" or the tray / menu bar icon. It exits after ~20 idle minutes.
Reads: data/notes/, data/tasks.md, data/pending_actions.md, data/agent_log.md, and usage.jsonl, app.log, state.json in system.STATE_DIR
"""
import argparse
import hashlib
import html
import json
import os
import re
import secrets
import threading
import time
import webbrowser
from collections import Counter
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv

import system
from notelock import notes_lock

APP_DIR = Path(__file__).parent.resolve()  # src/
ROOT_DIR = APP_DIR.parent  # project root: .env, data/
STATE_DIR = system.STATE_DIR
LOG_LINE = re.compile(r"^- (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \| note (.+?) \| (\S+) \| (\w+)\((.*)\) -> (.*)$")
HTTPX_LINE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ INFO HTTP Request: POST (\S+) "HTTP/[\d.]+ (\d+)', re.M)
TASK_LINE = re.compile(r"^- \[( |x)\] (?:\[(P\d)\] )?(.*?)(?: \(due (\d{4}-\d{2}-\d{2})\))?\s*$", re.I)
COMMENT = re.compile(r"<!--.*?-->", re.S)
APP_KINDS = {"transcribe", "format", "recall"}
PALETTE = ["#4f7cff", "#22b8a5", "#f5a623", "#e5566d", "#9b6bff", "#5fb760", "#e07bbd", "#8a94a6"]
LAST_ACTIVITY = [time.time()]


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def split_sections(text: str) -> list[tuple[str, str, str]]:
    """Split a markdown file on '## ' headings -> [(heading, body, id)]. The id is a hash of the section text."""
    out = []
    for p in re.split(r"(?m)^## ", text)[1:]:
        head, _, body = p.partition("\n")
        out.append((head.strip(), body, hashlib.sha1(p.strip().encode("utf-8")).hexdigest()[:16]))
    return out


def split_entries(text: str) -> list[tuple[str, str]]:
    return [(h, b) for h, b, _ in split_sections(text)]


def _locate(stem: str, sid: str) -> tuple[Path, list[str], int]:
    """(file, its '## ' sections, index of the one whose id matches). Rejects names outside the notes folder."""
    import tools

    folder = tools.notes_dir().resolve()
    path = folder / f"{stem}.md"
    if not re.fullmatch(r"[\w.-]+", stem) or path.resolve().parent != folder or not path.is_file():
        raise ValueError("unknown notes file")
    parts = re.split(r"(?m)^(?=## )", path.read_text(encoding="utf-8"))
    for i, part in enumerate(parts):
        if part.startswith("## ") and hashlib.sha1(part[3:].strip().encode("utf-8")).hexdigest()[:16] == sid:
            return path, parts, i
    raise ValueError("note not found - it may have changed; refresh the page")


def _clean(text: str) -> str:
    """User text for a note body: can't start a new section or forge a triage/raw marker."""
    text = str(text).replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("the note is empty")
    if len(text) > 20000:
        raise ValueError("the note is too long")
    return re.sub(r"(?m)^##(?= )", "###", text).replace("<!--", "<!- -")


@notes_lock()
def delete_section(stem: str, sid: str) -> None:
    """Remove the one '## ' section whose id matches; delete the file when no sections remain."""
    path, parts, i = _locate(stem, sid)
    kept = parts[:i] + parts[i + 1:]
    if any(p.startswith("## ") for p in kept):
        path.write_text("".join(kept), encoding="utf-8")
    else:
        path.unlink()


@notes_lock()
def edit_section(stem: str, sid: str, text: str) -> None:
    """Replace the visible text of a section; its heading and hidden <!-- ... --> markers (raw, triaged) stay."""
    path, parts, i = _locate(stem, sid)
    part = parts[i]
    heading, _, body = part.partition("\n")
    markers = "".join("\n" + c for c in COMMENT.findall(body))
    parts[i] = f"{heading}\n{_clean(text)}{markers}{part[len(part.rstrip()):]}"
    path.write_text("".join(parts), encoding="utf-8")


@notes_lock(required=False)
def add_note(text: str) -> None:
    """Append a typed note to today's daily file, same layout as the app's own notes."""
    import tools

    now = datetime.now()
    path = tools.notes_dir() / f"{now:%Y-%m-%d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"\n## {now:%H:%M}\n{_clean(text)}\n")


@notes_lock()
def protect_section(stem: str, sid: str) -> None:
    """Encrypt one note into the diary (under its own date and time), then remove it from the notes file."""
    import diary

    path, parts, i = _locate(stem, sid)
    heading, _, body = parts[i].partition("\n")
    m = re.match(r"(\d{1,2}):(\d{2})", heading[3:].strip())
    when = datetime.strptime(f"{stem} {int(m.group(1)):02d}:{m.group(2)}" if m else stem, "%Y-%m-%d %H:%M" if m else "%Y-%m-%d")
    diary.add_entry(COMMENT.sub("", body).strip(), when)  # raises (and keeps the note) if there is no vault or the note is empty
    delete_section(stem, sid)


FIX_PROMPT = """Fix a diary entry that was transcribed from speech. Correct only words that were clearly misheard, plus spelling and
punctuation, and remove filler words (um, uh). Keep the speaker's own wording, tone, language and meaning: do not summarise, add or reorder.
Output the corrected text only: plain text, no markdown, no preamble.

Entry:
"""


def fix_entry(priv, date: str, index: int) -> str:
    """Gemini's corrected version of one diary entry (nothing is saved). The text leaves this PC for this one request."""
    import diary

    entry = diary.entry_at(priv, date, index)
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise ValueError("GEMINI_API_KEY is not set in .env")
    import app
    from google import genai

    fixed = app.ask_gemini(genai.Client(api_key=key), FIX_PROMPT + entry["text"], "format")
    if not fixed:
        raise ValueError("Gemini returned nothing")
    return fixed


@notes_lock()
def unprotect_entry(priv, date: str, index: int) -> None:
    """Decrypt one diary entry, append it to that day's plain notes file, then remove it from the diary."""
    import diary
    import tools

    entry = diary.entry_at(priv, date, index)
    t = entry.get("t") if re.fullmatch(r"\d{2}:\d{2}", str(entry.get("t"))) else "00:00"
    path = tools.notes_dir() / f"{date}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"\n## {t}\n{_clean(entry.get('text', ''))}\n")
    diary.remove_entry(date, index)


# ---------- data ----------
def load_usage(app_log: str) -> list[dict]:
    """Real API requests: usage.jsonl, plus older app requests reconstructed from app.log (flagged legacy)."""
    recs = []
    for line in read(STATE_DIR / "usage.jsonl").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("ts"), (int, float)):
            recs.append(r)
    first = {"app": min((r["ts"] for r in recs if r.get("kind") in APP_KINDS), default=float("inf")),
             "triage": min((r["ts"] for r in recs if r.get("kind") == "triage"), default=float("inf"))}
    for m in HTTPX_LINE.finditer(app_log):
        when, url, code = m.groups()
        group = "triage" if "/chat/completions" in url else "app"
        ts = datetime.strptime(when, "%Y-%m-%d %H:%M:%S").timestamp()
        if ts >= first[group]:
            continue  # real records exist from here on
        provider = "groq" if "groq.com" in url else "gemini" if "googleapis.com" in url else "other"
        model = (re.search(r"models/([^:/]+):", url) or [None, ""])[1] or \
            ("whisper-large-v3-turbo" if "transcriptions" in url else "unknown")
        kind = "transcribe" if "transcriptions" in url else "triage" if group == "triage" else "app"
        recs.append({"ts": ts, "kind": kind, "provider": provider, "model": model, "legacy": True,
                     "status": "ok" if code.startswith("2") else code, "tin": 0, "tout": 0, "ms": 0})
    return recs


def aggregate(recs: list[dict]) -> list[dict]:
    """One row per (provider, model, kind, legacy)."""
    rows: dict[tuple, dict] = {}
    for r in recs:
        key = (r.get("provider", "?"), r.get("model", "?"), r.get("kind", "?"), bool(r.get("legacy")))
        row = rows.setdefault(key, dict(provider=key[0], model=key[1], kind=key[2], legacy=key[3], n=0, ok=0,
                                        status=Counter(), tin=0, tout=0, ms=0, ms_n=0, last=0))
        row["n"] += 1
        status = str(r.get("status", "ok"))
        if status == "ok":
            row["ok"] += 1
        else:
            row["status"][status] += 1
        row["tin"] += int(r.get("tin") or 0)
        row["tout"] += int(r.get("tout") or 0)
        if r.get("ms"):
            row["ms"] += int(r["ms"])
            row["ms_n"] += 1
        row["last"] = max(row["last"], r["ts"])
    return sorted(rows.values(), key=lambda x: -x["n"])


def collect() -> dict:
    import agent
    import tools

    notes_dir = tools.notes_dir()
    notes, categories = [], {}
    for f in sorted(notes_dir.glob("*.md")) if notes_dir.exists() else []:
        if agent.DATE_FILE.fullmatch(f.stem):
            for time_, body, sid in split_sections(read(f)):
                raw = re.search(r"<!-- raw: (.*?) -->", body, re.S)
                notes.append({
                    "date": f.stem, "time": time_, "raw": raw.group(1).strip() if raw else "", "sid": sid,
                    "triaged": agent.MARK in body, "ignored": "ignored" in body.split(agent.MARK)[-1] if agent.MARK in body else False,
                    "text": COMMENT.sub("", body).strip(),
                })
        else:
            categories[f.stem] = split_sections(read(f))
    notes.sort(key=lambda n: (n["date"], n["time"]), reverse=True)

    # triage log: executed actions (local tool calls, NOT API requests) and category per note
    tools_used, note_category, errors, log_rows = Counter(), {}, 0, []
    for line in read(ROOT_DIR / "data" / "agent_log.md").splitlines():
        m = LOG_LINE.match(line)
        if not m:
            continue
        when, note_id, model, tool, args, result = m.groups()
        log_rows.append((when, note_id, model, tool, result))
        tools_used[tool] += 1
        errors += result.startswith("ERROR")
        if tool == "save_note":
            try:
                note_category[note_id] = json.loads(args).get("category", "")
            except ValueError:
                pass
    for n in notes:
        n["category"] = note_category.get(f"{n['date']} {n['time']}", "")

    app_log = read(STATE_DIR / "app.log")
    state = {}
    try:
        state = json.loads(read(STATE_DIR / "state.json"))
    except ValueError:
        pass
    chain = re.findall(r'"((?:groq|gemini):[^"]+)"', (re.search(r"CHAIN = \[(.*?)\]", read(APP_DIR / "router.py"), re.S) or [None, ""])[1])
    return dict(notes=notes, categories=categories, tools=tools_used, errors=errors, log_rows=log_rows,
                recordings=len(re.findall(r"INFO heard: \S", app_log)), recalls=len(re.findall(r"INFO recall answer:", app_log)),
                typed=len(re.findall(r"INFO typed: \S", app_log)), cooldowns=state.get("cooldowns", {}),
                mode=state.get("mode", "show"), chain=chain, usage=load_usage(app_log),
                tasks=[l.strip() for l in read(tools.TASKS_FILE).splitlines() if l.strip().startswith("- [")],
                pending=[(h, b, "- [x]" in b.lower()) for h, b in split_entries(read(tools.PENDING_FILE))],
                notes_dir=str(notes_dir))


# ---------- rendering helpers ----------
def esc(s) -> str:
    return html.escape(str(s), quote=True)


def hue(name: str) -> int:
    return sum(ord(c) * (i + 3) for i, c in enumerate(name)) % 360


def cat_chip(name: str) -> str:
    return f'<span class="cat-chip" style="--h:{hue(name)}">{esc(name)}</span>' if name else ""


def md(text: str) -> str:
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        e = esc(s)
        if s.lower().startswith("- [ ]"):
            out.append(f'<div class="li">&#9744; {e[5:].strip()}</div>')
        elif s.lower().startswith("- [x]"):
            out.append(f'<div class="li done">&#9745; {e[5:].strip()}</div>')
        elif s.startswith("- "):
            out.append(f'<div class="li">&bull; {e[2:]}</div>')
        else:
            out.append(f"<div>{e}</div>")
    return re.sub(r"(?<![\w&#])(#[A-Za-z][\w-]*)", r'<span class="tag">\1</span>', "".join(out))


def fmt_when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def fmt_num(n: int) -> str:
    return f"{n:,}"


def card(label: str, value, sub: str = "", tone: str = "") -> str:
    return (f'<div class="card {tone}"><div class="l">{esc(label)}</div><div class="v">{esc(value)}</div>'
            f'<div class="s">{esc(sub)}</div></div>')


def last_days(n: int = 14) -> list[str]:
    today = date.today()
    return [(today - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


def bar_chart(days: list[str], good: dict, bad: dict | None = None) -> str:
    """Stacked SVG columns, one per day. good/bad: {iso day: count}."""
    bad = bad or {}
    peak = max([good.get(d, 0) + bad.get(d, 0) for d in days] + [1])
    w, h, pad = 560, 150, 22
    col = (w - 2 * pad) / len(days)
    parts = [f'<svg viewBox="0 0 {w} {h + 22}" class="chart" role="img">',
             f'<line x1="{pad}" y1="{h}" x2="{w - pad}" y2="{h}" class="axis"/>']
    for i, d in enumerate(days):
        g, b = good.get(d, 0), bad.get(d, 0)
        x = pad + i * col + col * 0.18
        bw = col * 0.64
        gh, bh = (h - 16) * g / peak, (h - 16) * b / peak
        tip = f"{d}: {g + b}" + (f" ({b} failed)" if b else "")
        parts.append(f"<g><title>{esc(tip)}</title>")
        if g:
            parts.append(f'<rect x="{x:.1f}" y="{h - gh:.1f}" width="{bw:.1f}" height="{gh:.1f}" rx="3" class="b-good"/>')
        if b:
            parts.append(f'<rect x="{x:.1f}" y="{h - gh - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="3" class="b-bad"/>')
        if g + b:
            parts.append(f'<text x="{x + bw / 2:.1f}" y="{h - gh - bh - 4:.1f}" class="val">{g + b}</text>')
        if i % 2 == (len(days) - 1) % 2:
            parts.append(f'<text x="{x + bw / 2:.1f}" y="{h + 15}" class="lbl">{esc(d[5:])}</text>')
        parts.append("</g>")
    return "".join(parts) + "</svg>"


def donut(items: list[tuple[str, int]]) -> str:
    total = sum(v for _, v in items)
    if not total:
        return '<p class="muted">No API requests recorded yet.</p>'
    circles, legend, offset = [], [], 0.0
    for i, (name, v) in enumerate(items):
        color = PALETTE[i % len(PALETTE)]
        pct = 100 * v / total
        circles.append(f'<circle r="15.9155" cx="20" cy="20" fill="none" stroke="{color}" stroke-width="6" '
                       f'stroke-dasharray="{pct:.2f} {100 - pct:.2f}" stroke-dashoffset="{-offset:.2f}"><title>{esc(name)}: {v}</title></circle>')
        legend.append(f'<div class="lg"><i style="background:{color}"></i><code>{esc(name)}</code><b>{v}</b></div>')
        offset += pct
    return (f'<div class="donut-wrap"><svg viewBox="0 0 40 40" class="donut"><g transform="rotate(-90 20 20)">{"".join(circles)}</g>'
            f'<text x="20" y="21.5" class="dtot">{total}</text></svg><div>{"".join(legend)}</div></div>')


def task_html(line: str) -> str:
    m = TASK_LINE.match(line)
    if not m:
        return md(line)
    done, prio, text, due = m.group(1).lower() == "x", m.group(2), m.group(3), m.group(4)
    chips = (f'<span class="prio {prio.lower()}">{esc(prio)}</span>' if prio else "")
    if due:
        late = due < date.today().isoformat() and not done
        chips += f'<span class="due{" late" if late else ""}">due {esc(due)}</span>'
    return f'<div class="task{" done" if done else ""}"><span class="box">{"&#9745;" if done else "&#9744;"}</span><span>{esc(text)}</span>{chips}</div>'


def table(head: list[str], rows: list[list[str]], empty: str) -> str:
    if not rows:
        return f'<p class="muted">{empty}</p>'
    th = "".join(f"<th>{h}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="tbl"><table><tr>{th}</tr>{body}</table></div>'


# ---------- tabs ----------
def render_overview(d: dict, usage_rows: list[dict], days: list[str]) -> str:
    notes = d["notes"]
    triaged = sum(n["triaged"] for n in notes)
    open_tasks = sum(1 for t in d["tasks"] if t.startswith("- [ ]"))
    pending_open = sum(1 for _, _, done in d["pending"] if not done)
    today = date.today().isoformat()
    total = sum(r["n"] for r in usage_rows)
    failed = sum(r["n"] - r["ok"] for r in usage_rows)
    today_n = sum(1 for r in d["usage"] if datetime.fromtimestamp(r["ts"]).date().isoformat() == today)
    cards = "".join([
        card("Notes captured", len(notes), f"{len(set(n['date'] for n in notes))} day(s) - {d['recordings']} voice, {d['typed']} typed"),
        card("Triaged", triaged, f"{len(notes) - triaged} waiting"),
        card("API requests", fmt_num(total), f"{today_n} today", "accent"),
        card("Failed requests", failed, "429 / 5xx / errors (fell over to next model)" if failed else "none", "bad" if failed else ""),
        card("Open tasks", open_tasks, f"{len(d['tasks']) - open_tasks} done"),
        card("Drafts to approve", pending_open, "never sent automatically"),
        card("Categories", len(d["categories"]), f"{d['recalls']} recall question(s)"),
        card("Mode", d["mode"].capitalize(), "Ctrl+Alt+M to toggle"),
    ])
    per_day = Counter(n["date"] for n in notes)
    ok_day, bad_day = Counter(), Counter()
    for r in d["usage"]:
        day = datetime.fromtimestamp(r["ts"]).date().isoformat()
        (ok_day if str(r.get("status", "ok")) == "ok" else bad_day)[day] += 1
    by_model = Counter()
    for r in usage_rows:
        by_model[f"{r['provider']}:{r['model']}"] += r["n"]
    recent = [[esc(w), esc(nid), f"<code>{esc(mo)}</code>", esc(t), esc(res)] for w, nid, mo, t, res in reversed(d["log_rows"][-8:])]
    return (f'<div class="cards">{cards}</div><div class="grid2">'
            f'<section class="panel"><h3>Notes per day</h3>{bar_chart(days, per_day)}</section>'
            f'<section class="panel"><h3>API requests per day <span class="muted">(red = failed)</span></h3>{bar_chart(days, ok_day, bad_day)}</section>'
            f'<section class="panel"><h3>API requests by model</h3>{donut(by_model.most_common())}</section>'
            f'<section class="panel"><h3>Recent triage actions</h3>'
            f'{table(["When", "Note", "Model", "Action", "Result"], recent, "Nothing triaged yet. Run python src\\agent.py.")}</section></div>')


def render_notes_list(d: dict) -> str:
    out = []
    for n in d["notes"]:
        if n["ignored"]:
            status = '<span class="chip">ignored</span>'
        elif n["triaged"]:
            status = '<span class="chip ok">triaged</span>'
        else:
            status = '<span class="chip warn">waiting</span>'
        raw = f'<details><summary class="muted">what you said</summary><div class="raw">{esc(n["raw"])}</div></details>' if n["raw"] else ""
        state = "ignored" if n["ignored"] else "1" if n["triaged"] else "0"
        out.append(f'<article class="note" data-t="{state}" data-c="{esc(n["category"])}"><h4>{esc(n["date"])} {esc(n["time"])} '
                   f'{cat_chip(n["category"])} {status}{del_button(n["date"], n["sid"], n["text"])}</h4>{md(n["text"])}{raw}</article>')
    return "".join(out) or '<p class="muted">No notes yet. Press Ctrl+Alt+N and speak.</p>'


def del_button(stem: str, sid: str, text: str) -> str:
    ids = f'data-f="{esc(stem)}" data-s="{esc(sid)}"'
    return (f'<button class="edit" {ids} data-text="{esc(text)}" title="Edit this note">Edit</button>'
            f'<button class="prot" {ids} title="Encrypt this note into the private diary">&#128274; Protect</button>'
            f'<button class="del" {ids} title="Delete this note">Delete</button>')


def render_categories(d: dict) -> str:
    out = []
    for cat, entries in sorted(d["categories"].items(), key=lambda kv: -len(kv[1])):
        body = "".join(f'<div class="entry"><h4>{esc(h)}{del_button(cat, sid, COMMENT.sub("", b).strip())}</h4>{md(b)}</div>'
                       for h, b, sid in reversed(entries))
        out.append(f'<details class="panel cat"><summary>{cat_chip(cat)} <span class="muted">{len(entries)} note(s)</span></summary>{body}</details>')
    return "".join(out) or '<p class="muted">Nothing categorized yet. Run triage to sort your notes by topic.</p>'


def render_tasks(d: dict) -> tuple[str, str]:
    ordered = sorted(d["tasks"], key=lambda t: t.lower().startswith("- [x]"))
    tasks = "".join(task_html(t) for t in ordered) or '<p class="muted">No tasks yet.</p>'
    pend = "".join(f'<div class="entry{" done" if done else ""}"><h4>{esc(h)} {"&#9745;" if done else ""}</h4>{md(b)}</div>'
                   for h, b, done in reversed(d["pending"])) or '<p class="muted">No drafts waiting.</p>'
    return tasks, pend


def render_usage(d: dict, usage_rows: list[dict]) -> str:
    now = time.time()
    per_model = Counter()
    failed_model = Counter()
    for r in usage_rows:
        per_model[f"{r['provider']}:{r['model']}"] += r["n"]
        failed_model[f"{r['provider']}:{r['model']}"] += r["n"] - r["ok"]
    names = list(d["chain"]) + [m for m in per_model if m not in d["chain"]]
    chain_rows = []
    for name in names:
        until = d["cooldowns"].get(name, 0)
        status = f'<span class="bad">cooling {int((until - now) / 60) + 1} min</span>' if until > now else '<span class="ok">ready</span>'
        chain_rows.append([f"<code>{esc(name)}</code>", status, str(per_model.get(name, 0)), str(failed_model.get(name, 0))])
    detail = []
    for r in usage_rows:
        fails = ", ".join(f"{esc(s)}&times;{c}" for s, c in r["status"].most_common()) or "-"
        avg = f"{r['ms'] // r['ms_n']} ms" if r["ms_n"] else "-"
        kind = f"{esc(r['kind'])}{' <span class=muted>(older, from log)</span>' if r['legacy'] else ''}"
        tokens = f"{fmt_num(r['tin'])} / {fmt_num(r['tout'])}" if r["tin"] or r["tout"] else "-"
        detail.append([esc(r["provider"]), f"<code>{esc(r['model'])}</code>", kind, f"<b>{r['n']}</b>", str(r["ok"]),
                       fails, tokens, avg, fmt_when(r["last"])])
    actions = "".join(f'<span class="chip">{esc(t)}: <b>{c}</b></span>' for t, c in d["tools"].most_common()) or '<span class="muted">none yet</span>'
    return (f'<section class="panel"><h3>Failover chain</h3>'
            f'{table(["Model", "Status", "Requests", "Failed"], chain_rows, "No models configured.")}</section>'
            f'<section class="panel"><h3>Every API request <span class="muted">(provider &middot; model &middot; kind)</span></h3>'
            f'{table(["Provider", "Model", "Kind", "Requests", "OK", "Failed (status)", "Tokens in / out", "Avg latency", "Last used"], detail, "No API requests recorded yet.")}'
            f'<p class="muted">Counted from now on in usage.jsonl, including failed requests. Rows marked "older" are rebuilt from app.log '
            f'(no token or latency data); triage requests from before usage logging cannot be recovered.</p></section>'
            f'<section class="panel"><h3>Triage actions executed <span class="muted">(local file actions, not API requests)</span></h3>'
            f'<p>{actions}</p><p class="muted">{d["errors"]} action error(s) logged.</p></section>')


CSS = """
:root{--bg:#f4f6fb;--p:#fff;--p2:#f0f3f9;--b:#e1e6ef;--t:#1b2433;--m:#677388;--a:#3d6bff;--g:#16a34a;--r:#dc2626;--y:#b7791f;--sh:0 1px 3px rgba(20,30,60,.08)}
[data-theme=dark]{--bg:#0d1117;--p:#161c26;--p2:#1c2430;--b:#273142;--t:#e6edf3;--m:#8a97a9;--a:#6b92ff;--g:#4ade80;--r:#f87171;--y:#fbbf24;--sh:none}
*{box-sizing:border-box}html{color-scheme:light dark}
body{margin:0;background:var(--bg);color:var(--t);font:14.5px/1.55 "Segoe UI Variable","Segoe UI",system-ui,sans-serif}
header{position:sticky;top:0;z-index:5;background:var(--p);border-bottom:1px solid var(--b);box-shadow:var(--sh)}
.bar{max-width:1180px;margin:0 auto;padding:12px 24px;display:flex;align-items:center;gap:20px;flex-wrap:wrap}
h1{font-size:18px;margin:0;display:flex;align-items:center;gap:8px}h1 i{width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,var(--a),#9b6bff);display:inline-block}
nav{display:flex;gap:4px;flex:1;flex-wrap:wrap}nav a{color:var(--m);text-decoration:none;padding:6px 12px;border-radius:8px;font-weight:500}
nav a:hover{background:var(--p2);color:var(--t)}nav a.on{background:var(--a);color:#fff}
.tools{display:flex;align-items:center;gap:8px;color:var(--m);font-size:13px}
button,select,input{font:inherit;color:var(--t);background:var(--p2);border:1px solid var(--b);border-radius:8px;padding:6px 11px}
button{cursor:pointer}button:hover{border-color:var(--a)}
main{max-width:1180px;margin:0 auto;padding:22px 24px 60px}
h3{margin:0 0 12px;font-size:15px}h4{margin:0 0 6px;font-size:13.5px;color:var(--m);font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px;margin-bottom:18px}
.card{background:var(--p);border:1px solid var(--b);border-radius:14px;padding:14px 16px;box-shadow:var(--sh);border-top:3px solid var(--b)}
.card.accent{border-top-color:var(--a)}.card.bad{border-top-color:var(--r)}.card.bad .v{color:var(--r)}
.card .l{color:var(--m);font-size:12.5px;text-transform:uppercase;letter-spacing:.04em}.card .v{font-size:30px;font-weight:650;line-height:1.2}
.card .s,.muted{color:var(--m);font-size:12.5px;font-weight:400}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(400px,1fr));gap:16px}
.panel{background:var(--p);border:1px solid var(--b);border-radius:14px;padding:16px 18px;box-shadow:var(--sh);margin-bottom:16px;min-width:0}
.tbl{overflow-x:auto}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--b);font-size:13.5px;white-space:nowrap}
td:last-child,th:last-child{white-space:normal}th{color:var(--m);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}tr:last-child td{border-bottom:0}
code{background:var(--p2);padding:1px 6px;border-radius:5px;font:12.5px Consolas,monospace}
.chip{display:inline-block;background:var(--p2);border:1px solid var(--b);border-radius:12px;padding:0 9px;font-size:12px;margin:0 6px 4px 0}
.chip.ok,.ok{color:var(--g)}.chip.warn{color:var(--y)}.bad{color:var(--r)}
.cat-chip{display:inline-block;border-radius:12px;padding:0 10px;font-size:12px;font-weight:600;background:hsl(var(--h) 70% 50% / .15);color:hsl(var(--h) 60% 38%)}
[data-theme=dark] .cat-chip{color:hsl(var(--h) 80% 72%)}
.note,.entry{background:var(--p);border:1px solid var(--b);border-radius:12px;padding:12px 16px;margin:10px 0}.entry{background:var(--p2)}
.note .li,.entry .li{padding-left:2px}.done{color:var(--m)}.entry.done{opacity:.65}.tag{color:var(--a);font-weight:500}
.raw{color:var(--m);font-style:italic;padding:6px 0}summary{cursor:pointer}
.note h4,.entry h4{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.edit,.del,.prot,.unprot,.fix{font-size:12px;padding:2px 10px;border-color:transparent;background:transparent}.edit,.fix{margin-left:auto;color:var(--a)}.del{color:var(--r)}.prot,.unprot{color:var(--y)}
.edit:hover,.fix:hover{border-color:var(--a);background:var(--p2)}.del:hover{border-color:var(--r);background:var(--p2)}.prot:hover,.unprot:hover{border-color:var(--y);background:var(--p2)}
button.primary{background:var(--a);color:#fff;border-color:var(--a)}
dialog{background:var(--p);color:var(--t);border:1px solid var(--b);border-radius:14px;width:min(680px,92vw);padding:18px 20px;box-shadow:0 12px 40px rgba(0,0,0,.35)}
dialog::backdrop{background:rgba(0,0,0,.45)}dialog textarea{width:100%;font:14px/1.5 Consolas,"Segoe UI",monospace;background:var(--p2);color:var(--t);border:1px solid var(--b);border-radius:8px;padding:10px;resize:vertical}
.ed-bar{display:flex;gap:8px;justify-content:flex-end;align-items:center}
.dy-text{white-space:pre-wrap}#dy-pass{min-width:280px;font-family:Consolas,monospace}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px}.filters input{flex:1;min-width:220px}
.task{display:flex;gap:8px;align-items:baseline;padding:6px 0;border-bottom:1px solid var(--b)}.task.done span:nth-child(2){text-decoration:line-through;color:var(--m)}
.prio,.due{font-size:11.5px;border-radius:10px;padding:0 8px;border:1px solid var(--b)}.prio.p1{color:var(--r);border-color:var(--r)}.due.late{color:var(--r);border-color:var(--r)}
.chart{width:100%;height:auto}.axis{stroke:var(--b);stroke-width:1}.b-good{fill:var(--a)}.b-bad{fill:var(--r)}
.chart text{fill:var(--m);font-size:10px;text-anchor:middle}.chart .val{fill:var(--t);font-size:10px}
.donut-wrap{display:flex;gap:20px;align-items:center;flex-wrap:wrap}.donut{width:150px;height:150px}.dtot{font-size:7px;font-weight:700;text-anchor:middle;fill:var(--t)}
.lg{display:flex;align-items:center;gap:8px;margin:3px 0}.lg i{width:11px;height:11px;border-radius:3px;display:inline-block}.lg b{margin-left:auto;padding-left:14px}
details.cat summary{display:flex;align-items:center;gap:10px}
.empty{display:none;text-align:center;padding:20px}[hidden]{display:none!important}
@media(max-width:560px){.grid2{grid-template-columns:1fr}}
"""

JS = """
(function(){
var root=document.documentElement,$=function(i){return document.getElementById(i)};
function theme(t){root.setAttribute('data-theme',t);try{localStorage.setItem('vn-theme',t)}catch(e){}}
$('theme').onclick=function(){theme(root.getAttribute('data-theme')==='dark'?'light':'dark')};
function show(){var h=(location.hash||'#overview').slice(1);if(!$('tab-'+h))h='overview';
 if(h!=='diary'&&tok)lockUi();if(h==='diary')dyStatus();
 document.querySelectorAll('.tab').forEach(function(t){t.hidden=t.id!=='tab-'+h});
 document.querySelectorAll('nav a').forEach(function(a){a.classList.toggle('on',a.getAttribute('href')==='#'+h)})}
window.addEventListener('hashchange',show);show();
function filt(){var q=$('q').value.toLowerCase(),s=$('s').value,c=$('c').value,n=0;
 document.querySelectorAll('.note').forEach(function(e){var ok=e.textContent.toLowerCase().indexOf(q)>-1&&(!s||e.dataset.t===s)&&(!c||e.dataset.c===c);e.hidden=!ok;if(ok)n++});
 $('count').textContent=n+' shown'}
['q','s','c'].forEach(function(i){$(i).addEventListener('input',filt)});filt();
function load(auto){fetch(auto?'/?auto=1':'/?r=1').then(function(r){return r.text()}).then(function(h){
 var d=new DOMParser().parseFromString(h,'text/html');
 d.querySelectorAll('[data-live]').forEach(function(n){var c=$(n.id);if(c)c.innerHTML=n.innerHTML});filt()}).catch(function(){})}
$('refresh').onclick=function(){load(false)};
function post(url,o){return fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(o)}).then(function(r){return r.json()})}
var ed=$('ed'),ta=$('ed-text'),ctx=null;
function openEd(title,text,c){ctx=c;$('ed-title').textContent=title;$('ed-err').textContent='';ta.value=text;ed.showModal();ta.focus()}
function saveEd(){var text=ta.value.trim();if(!text){$('ed-err').textContent='Write something first. ';return}
 post(ctx.url,Object.assign({text:text},ctx.body||{})).then(function(j){if(j.ok){ed.close();(ctx.after||function(){load(false)})()}else $('ed-err').textContent=(j.error||'Save failed')+' '})
 .catch(function(){$('ed-err').textContent='Save failed '})}
$('new').onclick=function(){openEd('New note','',{url:'/add'})};
$('ed-save').onclick=saveEd;$('ed-cancel').onclick=function(){ed.close()};
ta.addEventListener('keydown',function(e){if(e.ctrlKey&&e.key==='Enter')saveEd()});
var tok=null,useCode=true,hasProfiles=false;
function dyForm(){var c=hasProfiles&&useCode;$('dy-code-box').hidden=!c;$('dy-pass').hidden=c;$('dy-err').textContent='';
 $('dy-switch').hidden=!hasProfiles;$('dy-switch').textContent=c?'Use recovery passkey instead':'Use authenticator code instead';
 $('dy-count').textContent=$('dy-count').dataset.n+(c?' Enter the 6-digit code from your authenticator app.':' Enter your recovery passkey.')}
function dyStatus(){post('/diary/status',{}).then(function(j){var s=!!j.setup,sel=$('dy-profile');
 $('dy-setup').hidden=s;$('dy-bar').hidden=!s;$('dy-locked').hidden=!s||!!tok;$('dy-lock').hidden=!tok;
 var all=j.profiles||[],here=all.filter(function(p){return p.here});hasProfiles=here.length>0;$('dy-other').hidden=hasProfiles||!all.length;var cur=sel.value;sel.textContent='';
 here.forEach(function(p){var o=document.createElement('option');o.value=p.id;o.textContent=p.user+' @ '+p.env;sel.appendChild(o)});
 if(cur)sel.value=cur;sel.hidden=here.length<2;
 $('dy-count').dataset.n=j.days+' day(s), '+j.entries+' encrypted entr'+(j.entries===1?'y':'ies')+'.';dyForm()}).catch(function(){})}
function lockUi(){var t=tok;tok=null;$('dy-days').textContent='';if(t)post('/diary/lock',{token:t});dyStatus()}
function dyShow(days){var box=$('dy-days');box.textContent='';
 if(!days.length){box.textContent='No entries yet.';return}
 days.forEach(function(d){var s=document.createElement('section');s.className='panel';var h=document.createElement('h3');h.textContent=d.date;s.appendChild(h);
  d.entries.forEach(function(e,i){var p=document.createElement('div');p.className='entry';var t=document.createElement('h4');t.textContent=e.t||'';
   var f=document.createElement('button');f.className='fix';f.textContent='Fix with AI';f.title='Ask Gemini to correct mis-heard words (you review the result first)';f.dataset.d=d.date;f.dataset.i=i;t.appendChild(f);
   var u=document.createElement('button');u.className='unprot';u.textContent='Unprotect';u.title='Move this entry back into your normal notes';u.dataset.d=d.date;u.dataset.i=i;t.appendChild(u);
   var b=document.createElement('div');b.className='dy-text';b.textContent=e.text;p.appendChild(t);p.appendChild(b);s.appendChild(p)});box.appendChild(s)})}
function dyRead(){post('/diary/read',{token:tok}).then(function(j){if(j.ok)dyShow(j.days);else{tok=null;$('dy-days').textContent='';dyStatus();$('dy-err').textContent=j.error||''}}).catch(function(){})}
$('dy-switch').onclick=function(e){e.preventDefault();useCode=!useCode;dyForm()};
$('dy-form').onsubmit=function(e){e.preventDefault();
 var body=useCode?{profile:$('dy-profile').value,code:$('dy-code').value}:{passkey:$('dy-pass').value};
 post('/diary/unlock',body).then(function(j){$('dy-pass').value='';$('dy-code').value='';if(j.ok){tok=j.token;$('dy-err').textContent='';dyStatus();dyRead()}else $('dy-err').textContent=j.error||'Could not unlock'})
 .catch(function(){$('dy-err').textContent='Could not unlock'})};
$('dy-lock').onclick=lockUi;
$('dy-new').onclick=function(){openEd('New diary entry','',{url:'/diary/add',after:function(){dyStatus();if(tok)dyRead()}})};
document.addEventListener('click',function(e){var t=e.target.closest?e.target:e.target.parentElement,b=t&&t.closest('.edit');
 if(b){openEd('Edit note',b.dataset.text,{url:'/edit',body:{file:b.dataset.f,sid:b.dataset.s}});return}
 b=t&&t.closest('.prot');
 if(b){if(!confirm('Protect this note?\\n\\nIt is encrypted into your private diary and removed from your notes, including the original transcript. Anything already filed from it into tasks or categories stays where it is.'))return;
  post('/protect',{file:b.dataset.f,sid:b.dataset.s}).then(function(j){if(j.ok)load(false);else alert(j.error||'Protect failed')}).catch(function(){alert('Protect failed')});return}
 b=t&&t.closest('.unprot');
 if(b){if(!confirm('Unprotect this entry?\\n\\nIt moves back into your normal notes as plain text, where the AI can read and triage it.'))return;
  post('/diary/unprotect',{token:tok,date:b.dataset.d,index:+b.dataset.i}).then(function(j){if(j.ok){dyStatus();dyRead();load(false)}else alert(j.error||'Unprotect failed')}).catch(function(){alert('Unprotect failed')});return}
 b=t&&t.closest('.fix');
 if(b){if(!confirm('Send this entry to Gemini (Google) to fix mis-heard words?\\n\\nThe text leaves this PC for that one request. You can review the result before anything is replaced.'))return;
  var bb=b,ids={token:tok,date:b.dataset.d,index:+b.dataset.i};bb.disabled=true;bb.textContent='Fixing...';
  post('/diary/fix',ids).then(function(j){bb.disabled=false;bb.textContent='Fix with AI';
   if(j.ok)openEd('Review the AI fix (Cancel keeps the original)',j.text,{url:'/diary/edit',body:ids,after:dyRead});else alert(j.error||'Fix failed')})
  .catch(function(){bb.disabled=false;bb.textContent='Fix with AI';alert('Fix failed')});return}
 b=t&&t.closest('.del');if(!b)return;
 if(!confirm('Delete this note permanently? This cannot be undone.'))return;
 post('/delete',{file:b.dataset.f,sid:b.dataset.s}).then(function(j){if(j.ok)load(false);else alert(j.error||'Delete failed')})
 .catch(function(){alert('Delete failed')})});
var timer;function auto(){clearInterval(timer);var s=+$('auto').value;try{localStorage.setItem('vn-auto',s)}catch(e){}if(s)timer=setInterval(function(){load(true)},s*1000)}
try{$('auto').value=localStorage.getItem('vn-auto')||'0'}catch(e){}
$('auto').onchange=auto;auto();
})();
"""

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Voice Notes</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'%3E%3Crect width='10' height='10' rx='2' fill='%234f7cff'/%3E%3C/svg%3E">
<script>try{var t=localStorage.getItem('vn-theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');document.documentElement.setAttribute('data-theme',t)}catch(e){}</script>
<style>__CSS__</style></head><body>
<header><div class="bar"><h1><i></i>Voice Notes</h1>
<nav><a href="#overview">Overview</a><a href="#notes">Notes</a><a href="#categories">Categories</a><a href="#tasks">Tasks &amp; drafts</a><a href="#usage">API usage</a><a href="#diary">&#128274; Diary</a></nav>
<div class="tools"><span id="updated" data-live>updated __TIME__</span>
<select id="auto" title="Auto-refresh"><option value="0">Auto-refresh: off</option><option value="10">every 10 s</option><option value="30">every 30 s</option><option value="60">every minute</option></select>
<button id="refresh">Refresh</button><button id="theme" title="Light / dark">&#9788;/&#9790;</button></div></div></header>
<main>
<div class="tab" id="tab-overview"><div id="live-overview" data-live>__OVERVIEW__</div></div>
<div class="tab" id="tab-notes" hidden><div class="filters"><input id="q" placeholder="Search notes..." aria-label="Search notes">
<select id="s"><option value="">All statuses</option><option value="1">Triaged</option><option value="0">Waiting</option><option value="ignored">Ignored</option></select>
<select id="c"><option value="">All categories</option>__CATOPTS__</select><span class="muted" id="count"></span>
<button id="new" class="primary" title="Write a note by typing">+ New note</button></div>
<div id="live-notes" data-live>__NOTES__</div></div>
<div class="tab" id="tab-categories" hidden><div id="live-categories" data-live>__CATS__</div></div>
<div class="tab" id="tab-tasks" hidden><div class="grid2" id="live-tasks" data-live>
<section class="panel"><h3>Tasks</h3>__TASKS__</section><section class="panel"><h3>Drafts waiting for your approval</h3>__DRAFTS__</section></div></div>
<div class="tab" id="tab-usage" hidden><div id="live-usage" data-live>__USAGE__</div></div>
<div class="tab" id="tab-diary" hidden>
<section class="panel" id="dy-setup" hidden><h3>Private diary</h3><p>Not set up yet. In a terminal run <code>__DIARYCMD__ init</code> to create it and get your recovery passkey,
then <code>__DIARYCMD__ enroll --user YOU --env home</code> to scan a QR code into your phone's authenticator app.
After that, say or type <b>"diary ..."</b> (or press <b>Ctrl+Alt+D</b>) to add entries.</p></section>
<section class="panel" id="dy-locked" hidden><h3>&#128274; Private diary</h3><p class="muted" id="dy-count"></p>
<p class="muted" id="dy-other" hidden>Your authenticator codes were set up on another computer and do not work on this one. To use codes here too, run
<code>__DIARYCMD__ enroll --user YOU --env THIS-COMPUTER</code> in a terminal, in the project folder.</p>
<form id="dy-form"><span id="dy-code-box"><select id="dy-profile" aria-label="User and environment"></select>
<input id="dy-code" inputmode="numeric" maxlength="7" autocomplete="one-time-code" spellcheck="false" placeholder="6-digit code" aria-label="Authenticator code"></span>
<input type="password" id="dy-pass" autocomplete="off" spellcheck="false" placeholder="Recovery passkey" aria-label="Recovery passkey" hidden>
<button class="primary" type="submit">Unlock</button> <a href="#diary" id="dy-switch" hidden></a> <span class="bad" id="dy-err"></span></form></section>
<div class="filters" id="dy-bar" hidden><button id="dy-new" class="primary">+ New diary entry</button><button id="dy-lock" hidden>Lock now</button>
<span class="muted">Entries are encrypted; this page only decrypts them while unlocked, and locks when you leave this tab.</span></div>
<div id="dy-days"></div></div>
<p class="muted">Notes folder: __NOTESDIR__ &middot; this page can add, edit and delete notes, and add or read (after unlock) diary entries &middot; it closes itself after a period of inactivity.</p>
</main>
<dialog id="ed"><h3 id="ed-title">Note</h3><textarea id="ed-text" rows="10" aria-label="Note text"></textarea>
<p class="muted" id="ed-hint">Plain text or markdown: <code>- </code> bullets, <code>- [ ] </code> todos, <code>#tags</code>. Ctrl+Enter saves.</p>
<div class="ed-bar"><span class="bad" id="ed-err"></span><button id="ed-cancel">Cancel</button><button id="ed-save" class="primary">Save</button></div></dialog>
<script>__JS__</script></body></html>"""


def render(d: dict) -> str:
    usage_rows = aggregate(d["usage"])
    tasks, drafts = render_tasks(d)
    cats = sorted({n["category"] for n in d["notes"] if n["category"]})
    values = {
        "__DIARYCMD__": esc(system.DIARY_CMD), "__CSS__": CSS, "__JS__": JS, "__TIME__": datetime.now().strftime("%H:%M:%S"),
        "__OVERVIEW__": render_overview(d, usage_rows, last_days()), "__NOTES__": render_notes_list(d),
        "__CATOPTS__": "".join(f'<option value="{esc(c)}">{esc(c)}</option>' for c in cats),
        "__CATS__": render_categories(d), "__TASKS__": tasks, "__DRAFTS__": drafts,
        "__USAGE__": render_usage(d, usage_rows), "__NOTESDIR__": esc(d["notes_dir"]),
    }
    return re.sub(r"__[A-Z]+__", lambda m: values.get(m.group(0), m.group(0)), PAGE)  # single pass: note text is never re-scanned


# ---------- private diary: decrypted only in this process's memory, only for a browser holding a session token ----------
DIARY_ROUTES = ("/diary/status", "/diary/unlock", "/diary/read", "/diary/lock", "/diary/add", "/diary/unprotect", "/diary/fix", "/diary/edit")
SESSIONS: dict[str, list] = {}  # token -> [private key, last used]
SESSION_TTL = 300  # seconds without a diary request
UNLOCK = {"fails": 0, "strikes": 0, "until": 0.0}


def diary_api(route: str, data: dict) -> dict:
    import diary

    now = time.time()
    for t in [t for t, s in SESSIONS.items() if now - s[1] > SESSION_TTL]:
        del SESSIONS[t]
    token = str(data.get("token", ""))
    if route == "/diary/status":
        return {"ok": True, **diary.status(), "profiles": diary.profiles()}
    if route == "/diary/add":  # writing needs no passkey: entries are encrypted to the vault's public key
        diary.add_entry(str(data.get("text", "")))
        return {"ok": True}
    if route == "/diary/unlock":  # {profile, code} from an authenticator app, or {passkey} (the recovery passkey)
        if UNLOCK["until"] > now:
            raise ValueError(f"too many wrong attempts; try again in {int(UNLOCK['until'] - now) + 1} s")
        try:
            if "code" in data:
                priv = diary.unlock_with_code(str(data["code"]), str(data.get("profile", "")) or None)
            else:
                priv = diary.unlock(str(data.get("passkey", "")))
        except ValueError:
            UNLOCK["fails"] += 1
            if UNLOCK["fails"] >= 5:  # 1 min, then 2, 4, ... up to an hour
                UNLOCK["strikes"] += 1
                UNLOCK.update(fails=0, until=now + min(3600, 60 * 2 ** (UNLOCK["strikes"] - 1)))
            raise
        UNLOCK.update(fails=0, strikes=0)
        token = secrets.token_urlsafe(32)
        SESSIONS[token] = [priv, now]
        return {"ok": True, "token": token}
    if route == "/diary/lock":
        SESSIONS.pop(token, None)
        return {"ok": True}
    session = SESSIONS.get(token)  # /diary/read
    if not session:
        raise ValueError("the diary is locked; unlock it again")
    session[1] = now
    if route == "/diary/unprotect":  # move one entry back into the plain notes (needs the unlocked session)
        unprotect_entry(session[0], str(data.get("date", "")), int(data.get("index", -1)))
        return {"ok": True}
    if route == "/diary/fix":  # ask Gemini to correct one entry; returns the proposal, saves nothing
        return {"ok": True, "text": fix_entry(session[0], str(data.get("date", "")), int(data.get("index", -1)))}
    if route == "/diary/edit":  # save the (reviewed) text over one entry
        diary.replace_entry(session[0], str(data.get("date", "")), int(data.get("index", -1)), str(data.get("text", "")))
        return {"ok": True}
    return {"ok": True, "days": diary.read_days(session[0])}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/":
            self.send_error(404)
            return
        if "auto" not in parse_qs(url.query):  # background auto-refresh must not keep the dashboard alive
            LAST_ACTIVITY[0] = time.time()
        try:
            body = render(collect()).encode("utf-8")
            self.send_response(200)
        except Exception as e:  # show the problem in the browser instead of a blank page
            body = f"<pre>Dashboard error: {esc(e)}</pre>".encode("utf-8")
            self.send_response(500)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        """POST /add, /edit, /delete (notes) and /diary/* (private diary). Same-origin JSON only: a web page you visit can't touch your notes."""
        port = self.server.server_address[1]
        host_ok = self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")
        origin = self.headers.get("Origin")
        origin_ok = origin is None or origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
        json_ok = (self.headers.get("Content-Type") or "").split(";")[0].strip() == "application/json"
        status, reply = 200, {"ok": True}
        try:
            route = urlsplit(self.path).path
            if route not in ("/add", "/edit", "/delete", "/protect", *DIARY_ROUTES) or not (host_ok and origin_ok and json_ok):
                status, reply = 403, {"ok": False, "error": "request refused"}
            else:
                LAST_ACTIVITY[0] = time.time()
                length = int(self.headers.get("Content-Length") or 0)
                if length > 65536:
                    raise ValueError("request too large")
                data = json.loads(self.rfile.read(length) or b"{}")
                file, sid, text = (str(data.get(k, "")) for k in ("file", "sid", "text"))
                if route in DIARY_ROUTES:
                    reply = diary_api(route, data)
                elif route == "/add":
                    add_note(text)
                elif route == "/protect":
                    protect_section(file, sid)
                elif route == "/edit":
                    edit_section(file, sid, text)
                else:
                    delete_section(file, sid)
        except Exception as e:
            status, reply = 400, {"ok": False, "error": str(e)}
        body = json.dumps(reply).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # pythonw has no console
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--idle-minutes", type=float, default=20, help="exit after this long without a manual request")
    args = ap.parse_args()
    load_dotenv(ROOT_DIR / ".env")
    url = f"http://127.0.0.1:{args.port}"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)  # localhost only
    except OSError:  # already running: just open it
        if not args.no_browser:
            webbrowser.open(url)
        return

    def watchdog():
        while time.time() - LAST_ACTIVITY[0] < args.idle_minutes * 60:
            time.sleep(5)
        server.shutdown()

    threading.Thread(target=watchdog, daemon=True).start()
    if not args.no_browser:
        webbrowser.open(url)
    server.serve_forever()


if __name__ == "__main__":
    main()
