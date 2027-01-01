"""Autonomous triage: sort new voice notes, extract tasks, queue external drafts.

Usage: python agent.py [--dry-run]     (or: python app.py --triage [--dry-run])
Reads notes/YYYY-MM-DD.md sections not yet marked '<!-- triaged ... -->' and marks them when done.
"""
import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from notelock import notes_lock

APP_DIR = Path(__file__).parent.parent  # project root: .env, data/
LOG_FILE = APP_DIR / "data" / "agent_log.md"
SECTION = re.compile(r"^## (\d{2}:\d{2})[ \t]*$", re.M)
DATE_FILE = re.compile(r"\d{4}-\d{2}-\d{2}")
RAW_COMMENT = re.compile(r"<!-- raw:.*?-->", re.S)
MARK = "<!-- triaged"

MAX_TURNS = 5
SYSTEM = """You triage voice notes for one person. Today is {today}.
Calendar: {calendar}
Existing categories (reuse one whenever it fits; invent a short lowercase one only if none does): {categories}
Open tasks already on the list (never add these again):
{tasks}

For the note you receive, use the tools:
1. save_note exactly once. Title: 3-7 specific words (never generic like "Note" or "Daily tasks").
   2-6 concise bullets that keep every name, number and date. 1-3 lowercase tags.
2. add_task once for EACH action the user must do themselves: one clear verb-first sentence.
   due_date: resolve relative dates ("tomorrow", "Friday", "next week") with the calendar above; only when stated or clearly implied.
   priority P1 only if urgent, due within 2 days, or the user stresses its importance; otherwise P2.
3. queue_external_action for EACH email, message or Jira update that someone else should receive, including when
   the note says the user must "email X" or "tell X". Write a complete, polite, ready-to-send draft.
Make all the calls you need together in one response. When everything is done, reply with the single word DONE."""

NUDGE = ("Check once more: does anything in the note require contacting someone (email, message, Jira update)? "
         "If yes, call queue_external_action with a full draft now. If not, reply NONE.")
OUTBOUND = re.compile(r"\b(e-?mail|mail|message|text|slack|teams|ping|jira|ticket|tell|send|notify|reply|follow[- ]?up)\b", re.I)
FILLER = {"thank", "thanks", "you", "okay", "ok", "bye", "hello", "hi", "hey", "test", "testing", "yes", "no", "yeah",
          "hmm", "um", "uh", "so", "the", "a", "please"}  # speech-to-text often "hears" these in silence


def is_noise(text: str) -> bool:
    """Too short and made only of filler words, e.g. Whisper's 'Thank you.' on a silent recording."""
    words = re.findall(r"[a-z']+", text.lower())
    return len(words) <= 4 and all(w in FILLER for w in words)


def unprocessed(file: Path) -> list[dict]:
    """Return untriaged sections of a daily note file: {time, text, end} (end = insert offset for the marker)."""
    text = file.read_text(encoding="utf-8")
    found = list(SECTION.finditer(text))
    sections = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        body = text[m.end():end]
        if MARK in body:
            continue
        raw = re.search(r"<!-- raw:(.*?)-->", body, re.S)
        sections.append({
            "time": m.group(1),
            "raw": raw.group(1).strip() if raw else "",
            "text": RAW_COMMENT.sub("", body).strip(),
            "end": m.start() + len(text[m.start():end].rstrip()),
        })
    return sections


def _find_again(file: Path, section: dict) -> dict | None:
    """The same note as it is now: it may have been formatted, edited, moved or deleted during the model call."""
    same = [s for s in unprocessed(file) if s["time"] == section["time"] and s["raw"] == section["raw"]]
    exact = [s for s in same if s["text"] == section["text"]]
    if exact:
        return exact[0]
    return same[0] if same and (section["raw"] or len(same) == 1) else None


def mark_done(file: Path, section: dict, why: str = "") -> bool:
    """Add the triaged marker. False if the note is no longer there."""
    marker = f"\n{MARK} {datetime.now():%Y-%m-%d %H:%M}{f' ({why})' if why else ''} -->"
    with notes_lock():
        now = _find_again(file, section) if file.exists() else None
        if not now:
            return False
        text = file.read_text(encoding="utf-8")
        file.write_text(text[:now["end"]] + marker + text[now["end"]:], encoding="utf-8")
    return True


def log_action(note_id: str, model: str, name: str, args: dict, result: str) -> None:
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"- {datetime.now():%Y-%m-%d %H:%M} | note {note_id} | {model} | "
                f"{name}({json.dumps(args, ensure_ascii=False)}) -> {result}\n")


def triage_note(note_id: str, text: str, raw: str, dry_run: bool) -> bool:
    import openai
    import router
    import tools

    today = datetime.now()
    system = SYSTEM.format(
        today=f"{today:%Y-%m-%d (%A)}",
        calendar=", ".join(f"{today + timedelta(days=d):%a %Y-%m-%d}" for d in range(8)),
        categories=", ".join(tools.categories()) or "(none yet)",
        tasks="\n".join(f"- {t}" for t in tools.open_tasks()[-25:]) or "(none)",
    )
    original = f"\n\nOriginal wording: {raw}" if raw else ""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": f"Note {note_id}:\n{text}{original}"}]
    ok, total, queued, nudged = True, 0, False, False
    for _ in range(MAX_TURNS):
        for _attempt in range(3):  # models sometimes emit an invalid tool call (400); resampling usually fixes it
            try:
                response, model = router.chat_with_failover(messages, tools=tools.TOOL_SCHEMAS)
                break
            except openai.BadRequestError as e:
                last_error = e
        else:
            print(f"  model kept returning invalid tool calls: {last_error}")
            return False
        msg = response.choices[0].message
        if not msg.tool_calls:
            if not nudged and not queued and OUTBOUND.search(raw or text):  # models often forget the draft
                nudged = True
                messages += [{"role": "assistant", "content": msg.content or "DONE"}, {"role": "user", "content": NUDGE}]
                continue
            break
        messages.append(msg.model_dump(exclude_none=True))
        for call in msg.tool_calls:
            total += 1
            name = call.function.name
            queued = queued or name == "queue_external_action"
            try:
                args = json.loads(call.function.arguments or "{}")
                if dry_run:
                    result = "ok (dry-run, nothing written)"
                    print(f"  [dry-run] [{model}] {name}({json.dumps(args, ensure_ascii=False)})")
                else:
                    result = tools.run_tool(name, args)
                    print(f"  [{model}] {name} -> {result}")
                    log_action(note_id, model, name, args, result)
            except Exception as e:
                ok, result = False, f"ERROR {e}"
                print(f"  [{model}] {name} -> {result}")
                if not dry_run:
                    log_action(note_id, model, name, {}, result)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
    if not total:
        print("  no tool calls returned - note left untriaged")
    return ok and total > 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Triage new voice notes.")
    parser.add_argument("--dry-run", action="store_true", help="print planned actions, change no files")
    args = parser.parse_args(argv)

    if sys.stdout:  # the Windows console is cp1252; never crash on model output
        sys.stdout.reconfigure(errors="replace")
    load_dotenv(APP_DIR / ".env")
    import router
    import tools

    router.PERSIST = not args.dry_run  # dry-run must not even write cooldowns to state.json
    files = sorted(f for f in tools.notes_dir().glob("*.md") if DATE_FILE.fullmatch(f.stem))
    done = ignored = 0
    for file in files:
        skip = 0  # notes that failed this run; try the rest
        while True:
            sections = unprocessed(file) if file.exists() else []  # deleting the last note removes the file
            if skip >= len(sections):
                break
            sec = sections[skip]
            note_id = f"{file.stem} {sec['time']}"
            print(f"Triage {note_id}")
            if is_noise(sec["raw"] or sec["text"]):
                print("  too short / only filler words - skipped without calling a model")
                if args.dry_run:
                    skip += 1
                else:
                    if not mark_done(file, sec, "ignored: too short"):
                        skip += 1
                        continue
                    log_action(note_id, "local", "skip_noise", {}, "ignored, no model call")
                    ignored += 1
                continue
            try:
                ok = triage_note(note_id, sec["text"], sec["raw"], args.dry_run)
            except RuntimeError as e:  # every model unavailable: stop, keep notes untriaged
                print(f"Stopping: {e}", file=sys.stderr)
                return 1
            if ok and not args.dry_run:
                done += 1
                if not mark_done(file, sec):
                    print("  the note was changed or deleted meanwhile - not marked")
                    skip += 1
            else:
                skip += 1
    print(f"Done. {done} note(s) triaged, {ignored} ignored." if not args.dry_run else "Dry run complete; no files changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
