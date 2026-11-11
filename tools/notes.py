"""Notes and todos (sub-step 3.4): read-only tools over his notes folder (NOTES_DIR, default data/notes/).

The folder holds plain Markdown files he edits by hand (decision 9). A todo is a Markdown checkbox line in any note
("- [ ] buy chalk", "- [x] email TA"). Every tool here is `side_effect: read` and lane A; nothing writes, renames or
ticks anything (writes arrive in Phase 4 with the confirmation flow). Results go to the model only: never stored,
logged or shown to the extractor (tools/registry.py).

Only `*.md` files inside the folder are read: hidden files and folders, symlinks, and anything that resolves outside
the folder are skipped, and note_show opens a note only by a name that notes_list would list, so a name like
"../.env" can never be opened.
"""
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from tools.registry import ToolContext, ToolError, tool

MAX_NOTES = 200  # files looked at per call
MAX_FILE_BYTES = 200_000  # a bigger file is skipped (and counted), never read
LIST_LIMIT = 50
SEARCH_LIMIT = 20  # matching lines returned
TODO_LIMIT = 50
LINE_CHARS = 200
CHECKBOX = re.compile(r"^\s*[-*+]\s+\[( |x|X)\]\s+(.*\S)\s*$")
HEADING = re.compile(r"^\s*#{1,6}\s+(.*\S)\s*$")

# The pre-check fires these tools only when his current message names notes or todos explicitly.
NOTES_TRIGGERS = (
    r"\bmy notes?\b",
    r"\b(?:in|from|search|check|read|open) (?:the |my )?notes?\b",
    r"\bnotes? (?:folder|file)s?\b",
)
TODO_TRIGGERS = (
    r"\bto-?dos?\b",  # todo, to-do, todos, to-dos
    r"\bto do list\b",
)


@dataclass
class Note:
    name: str  # path relative to the folder, with forward slashes, e.g. "school/cs101.md"
    path: Path
    modified: datetime
    size: int


def _root() -> Path:
    from app.config import get_settings
    return Path(get_settings().notes_dir).expanduser()


def _notes() -> tuple[list[Note], int]:
    """Every readable note, newest first, and how many files were skipped as too big."""
    root = _root()
    if not root.is_dir():
        raise ToolError(f"There's no notes folder yet ({root}/), so there are no notes to read. Nothing was changed.")
    real_root = root.resolve()
    notes, too_big = [], 0
    for p in sorted(root.rglob("*.md")):
        rel = p.relative_to(root)
        if any(part.startswith(".") for part in rel.parts) or p.is_symlink() or not p.is_file():
            continue
        try:
            p.resolve().relative_to(real_root)
        except ValueError:  # a symlinked folder pointing outside
            continue
        st = p.stat()
        if st.st_size > MAX_FILE_BYTES:
            too_big += 1
            continue
        notes.append(Note(rel.as_posix(), p, datetime.fromtimestamp(st.st_mtime), st.st_size))
        if len(notes) >= MAX_NOTES:
            break
    notes.sort(key=lambda n: (n.modified, n.name), reverse=True)
    return notes, too_big


def _read(note: Note) -> str:
    try:
        return note.path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise ToolError(f"Couldn't read the note {note.name} ({type(e).__name__}); nothing was changed.") from e


def _title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if m := HEADING.match(line):
            return _cut(m.group(1))
        if line.strip():
            return _cut(line.strip())
    return fallback


def _cut(s: str, n: int = LINE_CHARS) -> str:
    return s if len(s) <= n else s[:n - 1] + "…"


def _skipped(too_big: int) -> str:
    return f"\n({too_big} note{'s' if too_big != 1 else ''} too large to read, skipped.)" if too_big else ""


class NoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., description="Words to look for in his notes (case doesn't matter)", min_length=1,
                       max_length=100)


class ShowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., description="The note's name exactly as notes_list or notes_search gave it, e.g. "
                      "'school/cs101.md'", min_length=1, max_length=200)


class TodoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_done: bool = Field(False, description="Also list items already ticked off")


@tool(
    name="notes_list",
    description=("List Tanay's notes (his own Markdown files, newest first) with each note's title and last-edited "
                 "date. Read-only: it can't create, edit or delete notes."),
    input_model=NoInput, side_effect="read", timeout_s=5, lane="A", triggers=NOTES_TRIGGERS,
)
async def notes_list(inp: NoInput, ctx: ToolContext) -> str:
    notes, too_big = _notes()
    if not notes:
        return "His notes folder has no notes." + _skipped(too_big)
    lines = [f"- {n.name}: {_title(_read(n), n.name)} (edited {n.modified:%Y-%m-%d})" for n in notes[:LIST_LIMIT]]
    more = f"\n({len(notes) - LIST_LIMIT} older notes not listed.)" if len(notes) > LIST_LIMIT else ""
    return f"{len(notes)} note{'s' if len(notes) != 1 else ''}:\n" + "\n".join(lines) + more + _skipped(too_big)


@tool(
    name="notes_search",
    description=("Search Tanay's notes for words and return the matching lines with the note each is in. Use it "
                 "when he asks what his notes say about something. Read-only."),
    input_model=SearchInput, side_effect="read", timeout_s=5, lane="A", triggers=NOTES_TRIGGERS,
)
async def notes_search(inp: SearchInput, ctx: ToolContext) -> str:
    words = [w for w in inp.query.lower().split() if w]
    notes, too_big = _notes()
    hits, total = [], 0
    for n in notes:
        for i, line in enumerate(_read(n).splitlines(), 1):
            if line.strip() and all(w in line.lower() for w in words):
                total += 1
                if len(hits) < SEARCH_LIMIT:
                    hits.append(f"- {n.name}, line {i}: {_cut(line.strip())}")
    if not hits:
        return f"No note mentions that ({len(notes)} notes searched)." + _skipped(too_big)
    more = f"\n({total - SEARCH_LIMIT} more matching lines not shown.)" if total > SEARCH_LIMIT else ""
    return f"{total} matching line{'s' if total != 1 else ''}:\n" + "\n".join(hits) + more + _skipped(too_big)


@tool(
    name="note_show",
    description=("Show one of Tanay's notes in full, by the name notes_list or notes_search gave. Read-only."),
    input_model=ShowInput, side_effect="read", timeout_s=5, lane="A", triggers=NOTES_TRIGGERS,
)
async def note_show(inp: ShowInput, ctx: ToolContext) -> str:
    notes, _ = _notes()
    want = inp.name.strip().lower()
    match = [n for n in notes if n.name.lower() == want] or \
            [n for n in notes if n.name.lower().removesuffix(".md") == want.removesuffix(".md")]
    if not match:
        return "There's no note with that name. Use notes_list to see the names."
    n = match[0]
    return f"{n.name} (edited {n.modified:%Y-%m-%d}):\n{_read(n)}"


@tool(
    name="todos_list",
    description=("List the to-do items in Tanay's notes (Markdown checkboxes like '- [ ] ...'), open ones by default, "
                 "with the note each is in. Read-only: it can't add, edit or tick off items."),
    input_model=TodoInput, side_effect="read", timeout_s=5, lane="A", triggers=TODO_TRIGGERS,
)
async def todos_list(inp: TodoInput, ctx: ToolContext) -> str:
    notes, too_big = _notes()
    items = []
    for n in notes:
        for line in _read(n).splitlines():
            if (m := CHECKBOX.match(line)) and (inp.include_done or m.group(1) == " "):
                done = " (done)" if m.group(1) != " " else ""
                items.append(f"- {_cut(m.group(2))}{done} [{n.name}]")
    if not items:
        kind = "to-do items" if inp.include_done else "open to-do items"
        return f"No {kind} in his notes ({len(notes)} notes checked)." + _skipped(too_big)
    more = f"\n({len(items) - TODO_LIMIT} more not shown.)" if len(items) > TODO_LIMIT else ""
    label = "to-do items" if inp.include_done else "open to-do items"
    return f"{len(items)} {label}:\n" + "\n".join(items[:TODO_LIMIT]) + more + _skipped(too_big)
