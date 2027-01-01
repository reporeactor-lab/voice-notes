"""Safe local actions the triage agent may call. Nothing here contacts the outside world."""
import difflib
import os
import re
from datetime import date, datetime
from pathlib import Path

from notelock import notes_lock

APP_DIR = Path(__file__).parent.parent  # project root
TASKS_FILE = APP_DIR / "data" / "tasks.md"
PENDING_FILE = APP_DIR / "data" / "pending_actions.md"


def notes_dir() -> Path:
    return Path(os.getenv("NOTES_DIR") or APP_DIR / "data" / "notes").expanduser()


def _line(text) -> str:
    return " ".join(str(text).split())  # one line, so model output can't inject headings


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", str(text).lower()).strip("-")


def _append(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with notes_lock(required=False), open(path, "a", encoding="utf-8") as f:
        f.write(text)


def _norm(text) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(text).lower()).split())


def _similar(a, b, cutoff: float = 0.85) -> bool:
    a, b = _norm(a), _norm(b)
    return bool(a) and (a == b or difflib.SequenceMatcher(None, a, b).ratio() >= cutoff)


def categories() -> list[str]:
    """Existing topic files in the notes folder (everything that isn't a YYYY-MM-DD daily file)."""
    folder = notes_dir()
    return sorted(f.stem for f in folder.glob("*.md") if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", f.stem)) \
        if folder.exists() else []


TASK_LINE = re.compile(r"^- \[( |x)\] (?:\[(P\d)\] )?(.*?)(?: \(due \d{4}-\d{2}-\d{2}\))?\s*$")


def open_tasks() -> list[str]:
    try:
        lines = TASKS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [m.group(3) for m in map(TASK_LINE.match, (l.strip() for l in lines)) if m and m.group(1) == " "]


def _pending() -> list[tuple[str, str]]:
    """Existing drafts as (target, draft text)."""
    try:
        text = PENDING_FILE.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for entry in re.split(r"(?m)^## ", text)[1:]:
        head, _, body = entry.partition("\n")
        out.append((head.rpartition("->")[2].strip(), " ".join(l[1:].strip() for l in body.splitlines() if l.startswith(">"))))
    return out


def save_note(category, title, bullets, tags=None):
    slug = _slug(category) or "general"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", slug):  # keep daily capture files untouched
        slug = f"cat-{slug}"
    slug = (difflib.get_close_matches(slug, categories(), n=1, cutoff=0.8) or [slug])[0]  # reuse a near-identical topic
    path = notes_dir() / f"{slug}.md"
    tag_line = " ".join(f"#{_slug(t)}" for t in (tags or []) if _slug(t))
    body = "\n".join(f"- {re.sub(r'^[-*•]\s*', '', _line(b))}" for b in bullets)
    _append(path, f"\n## {datetime.now():%Y-%m-%d %H:%M} - {_line(title)}\n{body}\n{tag_line}\n")
    return f"saved to {path.name}"


def add_task(task, due_date=None, priority="P2"):
    if priority not in ("P1", "P2"):
        priority = "P2"
    due, note = "", ""
    if due_date:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(due_date)):
            raise ValueError(f"due_date must be YYYY-MM-DD, got {due_date!r}")
        if str(due_date) < date.today().isoformat():  # a date in the past is a model mistake, not a deadline
            note = f" (ignored past due date {due_date})"
        else:
            due = f" (due {due_date})"
    same = next((t for t in open_tasks() if _similar(t, task)), None)
    if same:
        return f"skipped, similar open task already exists: {same}"
    _append(TASKS_FILE, f"- [ ] [{priority}] {_line(task)}{due}\n")
    return f"task added to {TASKS_FILE.name}{note}"


def queue_external_action(action_type, target, draft):
    if any(_norm(t) == _norm(target) and _similar(d, draft, 0.8) for t, d in _pending()):
        return f"skipped, a similar draft for {target} is already queued"
    quoted = "\n".join(f"> {l}" for l in str(draft).splitlines() or [""])
    _append(
        PENDING_FILE,
        f"\n## {datetime.now():%Y-%m-%d %H:%M} - {_line(action_type)} -> {_line(target)}\n"
        f"{quoted}\n\n- [ ] Approved and sent manually\n",
    )
    return f"queued in {PENDING_FILE.name} (NOT executed)"


FUNCTIONS = {"save_note": save_note, "add_task": add_task, "queue_external_action": queue_external_action}

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "save_note",
        "description": "File a cleaned-up note under a topic category (e.g. work, personal, ideas, health).",
        "parameters": {"type": "object", "properties": {
            "category": {"type": "string", "description": "Short lowercase topic, becomes notes/<category>.md"},
            "title": {"type": "string"},
            "bullets": {"type": "array", "items": {"type": "string"}},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "1-2 tags, no '#'"},
        }, "required": ["category", "title", "bullets", "tags"]}}},
    {"type": "function", "function": {
        "name": "add_task",
        "description": "Add one action item to the to-do list. Call once per action item.",
        "parameters": {"type": "object", "properties": {
            "task": {"type": "string"},
            "due_date": {"type": ["string", "null"], "description": "YYYY-MM-DD, only if the note states or implies one"},
            "priority": {"type": ["string", "null"], "enum": ["P1", "P2", None],
                         "description": "P1 = urgent/important, P2 = normal"},
        }, "required": ["task"]}}},
    {"type": "function", "function": {
        "name": "queue_external_action",
        "description": "Draft an email, message or Jira update for the user to approve later. Never sends anything.",
        "parameters": {"type": "object", "properties": {
            "action_type": {"type": "string", "enum": ["email", "message", "jira_update", "other"]},
            "target": {"type": "string", "description": "Recipient, channel or ticket"},
            "draft": {"type": "string", "description": "Full draft text"},
        }, "required": ["action_type", "target", "draft"]}}},
]


def run_tool(name: str, args: dict) -> str:
    if name not in FUNCTIONS:
        raise ValueError(f"unknown tool {name!r}")
    return FUNCTIONS[name](**args)
