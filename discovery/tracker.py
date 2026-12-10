#!/usr/bin/env python3
"""
The applications tracker: one schema, one parser, one CLI.

The tracker (`applications_file` in config.yaml, default `applications.md`) is a
plain markdown file with four sections that share one table layout. Everything
that reads or writes it goes through this module, so the schema lives here and
nowhere else in code:

    STATUSES, SECTIONS, SECTION_FOR_STATUS, COLUMNS, TERMINAL_STATUSES

The prose a fresh tracker starts from (preamble, legend, section intros) lives
in `applications.template.md` at the repo root; tests check it matches this
schema.

Cells are escape-aware: a literal `|` inside a cell is written as `\\|`, so a
role like `Engineer | Platform` never shifts the columns after it.

CLI (run from discovery/, with the venv's python):

    python tracker.py find [QUERY] [--section S] [--status S] [--json]
    python tracker.py add --company C --role R --url U [--status queued] ...
    python tracker.py transition <id> <status> [--note TEXT] [--expect-status S] [--dry-run]
    python tracker.py dup-check <url> <company> <role> [--json]
    python tracker.py match-sender <from-address> [--subject TEXT] [--json]

Every row has a short derived id (a digest of Date, Company, Role and URL, which
never change after the row is written). `find` prints it; `transition` takes it.

File side effects of `transition` follow the retention rule:
  * Queued -> In Process moves the resume and cover letter (.pdf/.tex/.txt) into
    `<output_dir>/applied/` and rewrites their links.
  * Any move into Declined deletes the resume and cover letter files and drops
    their links. The [jd] link and the JD file are never touched.
Every move or delete is contained: the resolved path must sit inside the
configured output_dir and carry an allowlisted extension (.pdf .tex .txt), or
the operation is refused and logged.

Exit codes: 0 ok (dup-check: no duplicate), 1 dup-check found a duplicate,
2 usage or input error (bad id, refused transition, missing tracker).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable, Iterator

from dedup import normalize_company, normalize_title
from url_utils import normalize_url

log = logging.getLogger("tracker")

DISCOVERY_DIR = Path(__file__).resolve().parent
REPO_ROOT = DISCOVERY_DIR.parent
TEMPLATE_PATH = REPO_ROOT / "applications.template.md"

# ---------------------------------------------------------------------------
# Schema - the one place statuses, sections and columns are defined
# ---------------------------------------------------------------------------

COLUMNS: tuple[str, ...] = (
    "Date Applied", "Company", "Role", "Status", "Last Update",
    "Score", "Files", "URL", "Notes",
)

SECTIONS: tuple[str, ...] = ("Queued", "In Process", "Rejected", "Declined")

# Ordered by state-machine position. `withdrawn` is not here: it is a legacy
# alias of `withdrew`, accepted on read and normalized on write.
PIPELINE: tuple[str, ...] = ("queued", "applied", "ack", "screen", "interview", "offer")
STATUSES: tuple[str, ...] = PIPELINE + ("rejected", "withdrew", "declined_anti_target")
STATUS_ALIASES: dict[str, str] = {"withdrawn": "withdrew"}

SECTION_FOR_STATUS: dict[str, str] = {
    "queued": "Queued",
    "applied": "In Process",
    "ack": "In Process",
    "screen": "In Process",
    "interview": "In Process",
    "offer": "In Process",
    "rejected": "Rejected",
    "withdrew": "Declined",
    "declined_anti_target": "Declined",
}

# Terminal statuses: the durable discovery skip-list. Includes the legacy alias
# so hand-edited `withdrawn` rows still count.
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"rejected", "withdrew", "withdrawn", "declined_anti_target"}
)
ALL_STATUSES: frozenset[str] = frozenset(STATUSES) | frozenset(STATUS_ALIASES)

# File containment for anything this module (or migrate_tracker) moves/deletes.
ALLOWED_FILE_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".tex", ".txt"})
GENERATED_LABELS: tuple[str, ...] = ("resume", "cover")

# Sender domains that ATS platforms send candidate mail from. A message from one
# of these is tied to a tracker row only when the subject names a tracked
# company. UNVERIFIED list: extend it when a real ack arrives from a domain not
# listed here. Matching is on a label boundary (`greenhouse.io` covers
# `us.greenhouse.io` but not `greenhouse-mail.io`), so list each base domain.
ATS_SENDER_DOMAINS: frozenset[str] = frozenset({
    "greenhouse.io", "greenhouse-mail.io",
    "lever.co", "hire.lever.co",
    "ashbyhq.com",
    "smartrecruiters.com", "smartrecruiters-mail.com",
    "workable.com", "workablemail.com",
    "myworkday.com", "myworkdayjobs.com", "workday.com",
    "icims.com",
    "jobvite.com",
    "bamboohr.com",
    "recruitee.com",
    "breezy.hr",
    "rippling.com", "rippling-ats.com",
    "teamtailor.com", "teamtailor-mail.com",
    "successfactors.com",
    "taleo.net",
    "gem.com",
})

# Job boards and aggregators: a row whose URL points here says nothing about
# the company's own mail domain.
JOB_BOARD_DOMAINS: frozenset[str] = frozenset({
    "linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com",
    "monster.com", "dice.com", "wellfound.com", "builtin.com", "simplyhired.com",
})

# Free-mail providers never identify a company.
FREE_MAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "me.com", "aol.com", "proton.me",
    "protonmail.com", "gmx.com", "mail.com", "zoho.com",
})


def canonical_status(status: str) -> str:
    s = (status or "").strip().lower()
    return STATUS_ALIASES.get(s, s)


def section_for(status: str) -> str | None:
    return SECTION_FOR_STATUS.get(canonical_status(status))


# ---------------------------------------------------------------------------
# Cell escaping and row splitting
# ---------------------------------------------------------------------------

_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$")
STATS_LINE_RE = re.compile(r"^\*\*Current state:\*\*")


# Characters str.splitlines() treats as line breaks; a cell must contain none.
_LINE_BREAKS_RE = re.compile(r"\s*[\r\n\v\f\x1c\x1d\x1e\x85  ]+\s*")


def flatten(text: str) -> str:
    return _LINE_BREAKS_RE.sub(" ", text or "").strip()


def split_lines(text: str) -> list[str]:
    """Split on `\\n` only (dropping a trailing `\\r`). str.splitlines() would
    also break on U+2028, U+0085 and form feeds inside a cell."""
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def escape_cell(value: object) -> str:
    """Make a value safe for one markdown table cell: escape `|`, flatten line breaks."""
    text = flatten("" if value is None else str(value))
    # Escape every pipe not already escaped.
    return re.sub(r"(?<!\\)\|", r"\\|", text)


def split_row(line: str) -> list[str]:
    """Split a markdown table line into unescaped, stripped cells.

    `\\|` is a literal pipe inside a cell, not a column boundary. The outer
    pipes of `| a | b |` do not produce empty cells.
    """
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    cells: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail or not line.rstrip().endswith("|"):
        cells.append(tail)
    return cells


def is_separator(line: str) -> bool:
    return bool(_SEPARATOR_RE.match(line)) and "-" in line


def extract_url(cell: str) -> str:
    """Strip `<url>` auto-link and `[text](url)` wrappers from a URL cell."""
    url = (cell or "").strip().strip("<>")
    if url.startswith("[") and "](" in url and url.endswith(")"):
        url = url.split("](", 1)[1][:-1]
    return url.strip()


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

@dataclass
class TrackerRow:
    line_no: int                 # 0-based index into the file's lines
    section: str | None          # enclosing `## Section`, None if no heading
    cells: dict[str, str]        # lowercased column name -> unescaped value
    raw: str
    id: str = ""

    def get(self, column: str) -> str:
        return self.cells.get(column.lower(), "")

    @property
    def date(self) -> str: return self.get("Date Applied")
    @property
    def company(self) -> str: return self.get("Company")
    @property
    def role(self) -> str: return self.get("Role")
    @property
    def status(self) -> str: return self.get("Status").lower()
    @property
    def url(self) -> str: return extract_url(self.get("URL"))
    @property
    def files(self) -> str: return self.get("Files")
    @property
    def notes(self) -> str: return self.get("Notes")

    def identity(self) -> tuple[str, str, str, str]:
        url = self.url
        return (self.date, self.company.strip(), self.role.strip(), normalize_url(url) or url)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "section": self.section,
            "line": self.line_no + 1,
            "date": self.date,
            "company": self.company,
            "role": self.role,
            "status": self.status,
            "last_update": self.get("Last Update"),
            "score": self.get("Score"),
            "files": self.files,
            "url": self.url,
            "notes": self.notes,
        }


def row_id(identity: tuple[str, ...]) -> str:
    digest = hashlib.sha1("\x1f".join(identity).encode("utf-8")).hexdigest()
    return digest[:8]


def _header_map(cells: list[str]) -> dict[str, int] | None:
    names = [c.strip().lower() for c in cells]
    if "status" in names and "url" in names:
        return {name: idx for idx, name in enumerate(names) if name}
    return None


def _parse_lines(lines: list[str]) -> list[TrackerRow]:
    """Parse every tracker-table data row in `lines`.

    A tracker table is a markdown table whose header row has both a Status and a
    URL column; other tables (the preamble's routing table) are ignored. Rows
    carry the `## Section` they sit under, or None when there is no heading
    (minimal trackers used by tests and hand-made files).
    """
    rows: list[TrackerRow] = []
    section: str | None = None
    header: dict[str, int] | None = None
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        m = _SECTION_RE.match(line)
        if m:
            section = m.group(1).strip()
            header = None
            i += 1
            continue
        if not line.lstrip().startswith("|"):
            # A blank line or stray text inside a section does not end the
            # table: rows after it still belong to the same header, as the old
            # per-line loaders treated them. Only a heading or a new table does.
            i += 1
            continue
        if i + 1 < n and is_separator(lines[i + 1]) and not is_separator(line):
            # A table starts with a header line followed by a separator line.
            header = _header_map(split_row(line))
            i += 2
            continue
        if header is None or is_separator(line):
            i += 1
            continue
        cells = split_row(line)
        if not any(cells):
            i += 1
            continue
        width = max(header.values()) + 1
        if len(cells) > width:
            # Legacy rows with unescaped pipes in the last column (Notes).
            cells = cells[: width - 1] + [" | ".join(cells[width - 1:])]
        values = {name: (cells[idx] if idx < len(cells) else "") for name, idx in header.items()}
        rows.append(TrackerRow(line_no=i, section=section, cells=values, raw=line))
        i += 1

    seen: dict[str, int] = {}
    for r in rows:
        base = row_id(r.identity())
        seen[base] = seen.get(base, 0) + 1
        r.id = base if seen[base] == 1 else f"{base}-{seen[base]}"
    return rows


def iter_tracker_rows(source: Path | str | None) -> Iterator[TrackerRow]:
    """Yield every tracker row from a file path (or raw markdown text).

    A missing or None path yields nothing.
    """
    if source is None:
        return
    if isinstance(source, Path):
        if not source.exists():
            return
        text = source.read_text(encoding="utf-8")
    else:
        text = source
    yield from _parse_lines(split_lines(text))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class TrackerPaths:
    applications_file: Path
    output_dir: Path
    jd_dir: Path


def resolve_paths(config_path: Path | None = None, env: dict | None = None) -> TrackerPaths:
    """Resolve tracker paths.

    Order: $JOBHUNTER_APPLICATIONS_FILE / $JOBHUNTER_OUTPUT_DIR / $JOBHUNTER_JD_DIR,
    then config.yaml keys (applications_file, output_dir, jd_dir), then
    <repo>/applications.md, <repo>/output, <repo>/jobs.
    """
    env = os.environ if env is None else env
    cfg: dict = {}
    path = config_path or (REPO_ROOT / "config.yaml")
    if path.exists():
        try:
            import yaml
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as e:  # pragma: no cover - malformed config / no yaml
            log.warning("could not parse %s: %s", path, e)

    def pick(env_key: str, cfg_key: str, default: Path) -> Path:
        if env.get(env_key):
            return Path(env[env_key]).expanduser()
        raw = cfg.get(cfg_key)
        return Path(str(raw)).expanduser() if raw else default

    return TrackerPaths(
        applications_file=pick("JOBHUNTER_APPLICATIONS_FILE", "applications_file", REPO_ROOT / "applications.md"),
        output_dir=pick("JOBHUNTER_OUTPUT_DIR", "output_dir", REPO_ROOT / "output"),
        jd_dir=pick("JOBHUNTER_JD_DIR", "jd_dir", REPO_ROOT / "jobs"),
    )


# ---------------------------------------------------------------------------
# File containment
# ---------------------------------------------------------------------------

def link_paths(files_cell: str, label: str, output_dir: Path) -> list[Path]:
    """Paths of the `[label](path)` links in a Files cell, unresolved.

    `~` expands; a relative path is taken relative to output_dir (or to its
    parent when it already starts with `output/`).
    """
    out: list[Path] = []
    for m in re.finditer(rf"\[{re.escape(label)}\]\(([^)]+)\)", files_cell or ""):
        raw = m.group(1).strip().strip("<>")
        p = Path(os.path.expanduser(raw))
        if not p.is_absolute():
            p = (output_dir.parent / raw) if raw.startswith("output/") else (output_dir / raw)
        out.append(p)
    return out


def with_companions(paths: Iterable[Path]) -> list[Path]:
    """Each path plus its `.pdf`/`.tex`/`.txt` siblings at the same basename."""
    out: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        for cand in [p] + [p.with_suffix(ext) for ext in (".pdf", ".tex", ".txt")]:
            key = str(cand).lower()
            if key not in seen:
                seen.add(key)
                out.append(cand)
    return out


def generated_file_paths(files_cell: str, output_dir: Path) -> list[Path]:
    """Resume + cover letter paths (with companions) named in a Files cell."""
    links: list[Path] = []
    for label in GENERATED_LABELS:
        links.extend(link_paths(files_cell, label, output_dir))
    return with_companions(links)


def path_key(p: Path) -> str:
    """Comparable key for a file path (resolved, case-folded on Windows)."""
    try:
        p = p.resolve()
    except OSError:
        pass
    return os.path.normcase(str(p))


def paths_linked_by(rows: Iterable["TrackerRow"], output_dir: Path, exclude_id: str | None = None) -> set[str]:
    """path_key()s of every resume/cover file (with companions) the rows link."""
    keys: set[str] = set()
    for r in rows:
        if exclude_id is not None and r.id == exclude_id:
            continue
        keys.update(path_key(p) for p in generated_file_paths(r.files, output_dir))
    return keys


def check_contained(path: Path, output_dir: Path) -> str | None:
    """Return None if `path` may be moved/deleted, else the refusal reason.

    Rules: the fully resolved path must be inside the resolved output_dir, the
    extension must be allowlisted, the file name must not carry an NTFS stream
    (`:`), and an existing path must be a regular file, not a symlink.
    """
    if ":" in path.name:
        return "file name contains ':' (alternate data stream)"
    if path.suffix.lower() not in ALLOWED_FILE_EXTENSIONS:
        return f"extension {path.suffix or '(none)'!r} not in {sorted(ALLOWED_FILE_EXTENSIONS)}"
    try:
        if path.is_symlink():
            return "path is a symlink"
        resolved = path.resolve()
        root = output_dir.resolve()
    except OSError as e:
        return f"cannot resolve path: {e}"
    if not resolved.is_relative_to(root):
        return f"outside output_dir {root}"
    if resolved == root:
        return "path is output_dir itself"
    if path.exists() and not path.is_file():
        return "not a regular file"
    return None


def safe_delete(path: Path, output_dir: Path, *, dry_run: bool = False) -> str:
    """Delete one generated file if containment allows. Returns an outcome tag:
    'deleted', 'would-delete', 'missing', 'refused', or 'error'."""
    reason = check_contained(path, output_dir)
    if reason:
        log.warning("REFUSED delete %s: %s", path, reason)
        return "refused"
    if not path.exists():
        return "missing"
    if dry_run:
        return "would-delete"
    try:
        path.unlink()
        return "deleted"
    except OSError as e:
        log.warning("could not delete %s: %s", path, e)
        return "error"


def safe_move(path: Path, dest_dir: Path, output_dir: Path, *, dry_run: bool = False) -> tuple[str, Path | None]:
    """Move one generated file into dest_dir (itself inside output_dir).

    Returns (outcome, destination). Outcomes: 'moved', 'would-move', 'missing',
    'already', 'exists' (destination taken; source left alone), 'refused', 'error'.
    """
    reason = check_contained(path, output_dir)
    dest = dest_dir / path.name
    if not reason:
        reason = check_contained(dest, output_dir)
    if reason:
        log.warning("REFUSED move %s: %s", path, reason)
        return "refused", None
    if path.resolve().parent == dest_dir.resolve():
        return "already", path
    if not path.exists():
        return "missing", None
    if dest.exists():
        log.warning("not moving %s: %s already exists", path, dest)
        return "exists", None
    if dry_run:
        return "would-move", dest
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))
        return "moved", dest
    except OSError as e:
        log.warning("could not move %s: %s", path, e)
        return "error", None


def to_tilde(p: Path) -> str:
    """Render a path with `~` for the home dir, forward slashes for portability."""
    try:
        rel = p.resolve().relative_to(Path.home().resolve())
        return "~/" + rel.as_posix()
    except (ValueError, OSError):
        return p.as_posix()


# ---------------------------------------------------------------------------
# Files cell rewriting
# ---------------------------------------------------------------------------

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _files_links(files_cell: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in _LINK_RE.finditer(files_cell or "")]


def build_files_cell(links: list[tuple[str, str]]) -> str:
    return " / ".join(f"[{label}]({target})" for label, target in links)


def files_without_generated(files_cell: str) -> str:
    links = _files_links(files_cell)
    if not links:
        return files_cell
    return build_files_cell([(label, target) for label, target in links if label not in GENERATED_LABELS])


# ---------------------------------------------------------------------------
# Document editing (line surgery: only the target row and its section change)
# ---------------------------------------------------------------------------

class TrackerError(Exception):
    """A refused or impossible tracker operation (exit code 2)."""


def template_sections(template_text: str | None = None) -> tuple[str, dict[str, str]]:
    """Split the template into (preamble, {section: block}). Each block is the
    `## Section` heading, its intro and an empty table, ending in a newline."""
    text = template_text if template_text is not None else TEMPLATE_PATH.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    starts = [i for i, ln in enumerate(lines) if _SECTION_RE.match(ln.rstrip("\n"))
              and _SECTION_RE.match(ln.rstrip("\n")).group(1).strip() in SECTIONS]
    if not starts:
        return text, {}
    preamble = "".join(lines[: starts[0]])
    blocks: dict[str, str] = {}
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else len(lines)
        name = _SECTION_RE.match(lines[s].rstrip("\n")).group(1).strip()
        blocks[name] = "".join(lines[s:e]).rstrip("\n") + "\n"
    return preamble, blocks


def format_row(values: dict[str, str]) -> str:
    return "| " + " | ".join(escape_cell(values.get(c, "")) for c in COLUMNS) + " |"


class TrackerDoc:
    """An editable tracker file. Edits splice single lines; the rest of the
    file (preamble, stats line, hand-written notes) is preserved verbatim."""

    def __init__(self, path: Path, text: str):
        self.path = path
        self.lines = split_lines(text)

    @classmethod
    def load(cls, path: Path, *, create: bool = False) -> "TrackerDoc":
        if path.exists():
            return cls(path, path.read_text(encoding="utf-8"))
        if not create:
            raise TrackerError(f"tracker not found: {path}")
        return cls(path, TEMPLATE_PATH.read_text(encoding="utf-8"))

    def text(self) -> str:
        return "\n".join(self.lines).rstrip("\n") + "\n"

    def rows(self) -> list[TrackerRow]:
        return _parse_lines(self.lines)

    def get(self, rid: str) -> TrackerRow:
        rows = self.rows()
        exact = [r for r in rows if r.id == rid]
        if exact:
            return exact[0]
        pref = [r for r in rows if r.id.startswith(rid)] if len(rid) >= 4 else []
        if len(pref) == 1:
            return pref[0]
        if not pref:
            raise TrackerError(f"no tracker row with id {rid!r}")
        raise TrackerError(f"id {rid!r} is ambiguous: {', '.join(r.id for r in pref)}")

    def _section_table_insert_index(self, section: str) -> int | None:
        """Line index right after the section's table separator (top of table)."""
        in_section = False
        for i, line in enumerate(self.lines):
            m = _SECTION_RE.match(line)
            if m:
                in_section = m.group(1).strip() == section
                continue
            if in_section and is_separator(line) and i > 0 and _header_map(split_row(self.lines[i - 1])):
                return i + 1
        return None

    def ensure_section(self, section: str) -> None:
        if self._section_table_insert_index(section) is not None:
            return
        _, blocks = template_sections()
        block = blocks.get(section)
        if block is None:  # pragma: no cover - template missing a section
            header = "| " + " | ".join(COLUMNS) + " |"
            block = f"## {section}\n\n{header}\n|" + "---|" * len(COLUMNS) + "\n"
        while self.lines and not self.lines[-1].strip():
            self.lines.pop()
        self.lines += [""] + block.rstrip("\n").split("\n")

    def insert_row(self, section: str, line: str) -> None:
        self.ensure_section(section)
        idx = self._section_table_insert_index(section)
        assert idx is not None
        self.lines.insert(idx, line)

    def replace_row(self, row: TrackerRow, new_line: str, new_section: str | None) -> None:
        """Rewrite a row in place, or move it to the top of `new_section`."""
        if new_section is None or row.section == new_section or row.section not in SECTIONS:
            self.lines[row.line_no] = new_line
            return
        del self.lines[row.line_no]
        self.insert_row(new_section, new_line)

    def refresh_stats_line(self) -> None:
        """Keep an existing `**Current state:**` line current (never inserts one)."""
        idx = next((i for i, ln in enumerate(self.lines) if STATS_LINE_RE.match(ln)), None)
        if idx is None:
            return
        counts = {s: 0 for s in SECTIONS}
        for r in self.rows():
            if r.section in counts:
                counts[r.section] += 1
        total = sum(counts.values())
        self.lines[idx] = (
            f"**Current state:** Queued {counts['Queued']} | In Process {counts['In Process']} | "
            f"Rejected {counts['Rejected']} | Declined {counts['Declined']} | "
            f"**Total {total}** | Updated {date.today().isoformat()}"
        )

    def save(self) -> None:
        """Write atomically, keeping the previous version as `<name>.bak`."""
        from fsutil import atomic_write_text
        self.refresh_stats_line()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                shutil.copy2(self.path, self.path.with_name(self.path.name + ".bak"))
            except OSError as e:
                log.warning("could not back up %s: %s", self.path, e)
        atomic_write_text(self.path, self.text())


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def check_transition(old: str, new: str) -> str | None:
    """Return None if old -> new is allowed, else the refusal reason.

    Forward-only along queued -> applied -> ack -> screen -> interview -> offer.
    `rejected` and `withdrew` are reachable from any non-terminal status;
    `declined_anti_target` only from `queued`. Terminal rows never change.
    """
    o, n = canonical_status(old), canonical_status(new)
    if n not in SECTION_FOR_STATUS:
        return f"unknown status {new!r} (valid: {', '.join(STATUSES)})"
    if o in TERMINAL_STATUSES:
        return f"row is terminal ({o}); terminal rows are never changed"
    if o not in SECTION_FOR_STATUS:
        return f"row has unknown status {old!r}; fix it by hand first"
    if n in ("rejected", "withdrew"):
        return None
    if n == "declined_anti_target":
        return None if o == "queued" else "declined_anti_target is only reachable from queued"
    if PIPELINE.index(n) <= PIPELINE.index(o):
        return f"would regress or repeat status ({o} -> {n}); statuses only move forward"
    return None


@dataclass
class TransitionResult:
    row: TrackerRow
    old_status: str
    new_status: str
    old_section: str | None
    new_section: str
    files: list[tuple[str, str]] = field(default_factory=list)  # (outcome, path)
    dry_run: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.row.id, "company": self.row.company, "role": self.row.role,
            "old_status": self.old_status, "new_status": self.new_status,
            "old_section": self.old_section, "new_section": self.new_section,
            "files": [{"outcome": o, "path": p} for o, p in self.files],
            "dry_run": self.dry_run,
        }


def transition(
    doc: TrackerDoc,
    rid: str,
    new_status: str,
    output_dir: Path,
    *,
    note: str | None = None,
    expect_status: str | None = None,
    today: str | None = None,
    keep_files: bool = False,
    dry_run: bool = False,
) -> TransitionResult:
    row = doc.get(rid)
    old = row.status
    if expect_status and canonical_status(old) != canonical_status(expect_status):
        raise TrackerError(f"row {row.id} is {old!r}, expected {expect_status!r}; nothing changed")
    reason = check_transition(old, new_status)
    if reason:
        raise TrackerError(f"refused {row.id} ({row.company} - {row.role}): {reason}")
    new = canonical_status(new_status)
    new_section = SECTION_FOR_STATUS[new]
    old_section = row.section if row.section in SECTIONS else section_for(old)
    today = today or date.today().isoformat()

    values = {c.lower(): row.get(c) for c in COLUMNS}
    values["status"] = new
    values["last update"] = today
    if note:
        clean = flatten(note)
        values["notes"] = f"{values['notes']} {clean}".strip() if values["notes"] else clean

    result = TransitionResult(row, old, new, old_section, new_section, dry_run=dry_run)
    files_cell = values["files"]
    # Files another row still links (a re-application reuses the same file
    # names) are never moved or deleted on this row's behalf.
    shared = paths_linked_by(doc.rows(), output_dir, exclude_id=row.id)

    def is_shared(p: Path) -> bool:
        if path_key(p) in shared:
            log.warning("not touching %s: another tracker row links it", p)
            result.files.append(("shared", str(p)))
            return True
        return False

    if not keep_files and new_section == "Declined":
        for p in generated_file_paths(files_cell, output_dir):
            if is_shared(p):
                continue
            outcome = safe_delete(p, output_dir, dry_run=dry_run)
            if outcome != "missing":
                result.files.append((outcome, str(p)))
        values["files"] = files_without_generated(files_cell)
    elif not keep_files and old_section == "Queued" and new_section == "In Process":
        applied_dir = output_dir / "applied"
        new_links: list[tuple[str, str]] = []
        for label, target in _files_links(files_cell):
            if label not in GENERATED_LABELS:
                new_links.append((label, target))
                continue
            linked = link_paths(f"[{label}]({target})", label, output_dir)
            link_dest: Path | None = None
            for p in with_companions(linked):
                if is_shared(p):
                    continue
                outcome, dest = safe_move(p, applied_dir, output_dir, dry_run=dry_run)
                if outcome != "missing":
                    result.files.append((outcome, str(p)))
                if linked and p == linked[0] and dest is not None:
                    link_dest = dest
            new_links.append((label, to_tilde(link_dest) if link_dest else target))
        if new_links:
            values["files"] = build_files_cell(new_links)

    new_line = format_row({c: values[c.lower()] for c in COLUMNS})
    if not dry_run:
        doc.replace_row(row, new_line, new_section)
        doc.save()
    return result


def add_row(
    doc: TrackerDoc,
    *,
    company: str,
    role: str,
    url: str,
    status: str = "queued",
    date_applied: str | None = None,
    score: str = "",
    resume: str | None = None,
    cover: str | None = None,
    jd: str | None = None,
    notes: str = "",
    dry_run: bool = False,
) -> TrackerRow:
    st = canonical_status(status)
    if st not in SECTION_FOR_STATUS:
        raise TrackerError(f"unknown status {status!r} (valid: {', '.join(STATUSES)})")
    if not company.strip() or not role.strip():
        raise TrackerError("company and role are required")
    today = date.today().isoformat()
    links = [(label, to_tilde(Path(os.path.expanduser(p))))
             for label, p in (("resume", resume), ("cover", cover), ("jd", jd)) if p]
    values = {
        "Date Applied": date_applied or today,
        "Company": company,
        "Role": role,
        "Status": st,
        "Last Update": today,
        "Score": score,
        "Files": build_files_cell(links),
        "URL": url,
        "Notes": notes,
    }
    line = format_row(values)
    section = SECTION_FOR_STATUS[st]
    if dry_run:
        header = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
        row = _parse_lines(header + [line])[0]
        row.section = section
        return row
    doc.insert_row(section, line)
    doc.save()
    # The new row sits at the top of its section; its id may carry a -N suffix.
    return next(r for r in doc.rows() if r.raw == line and r.section == section)


def find_rows(
    rows: list[TrackerRow],
    query: str | None = None,
    *,
    section: str | None = None,
    status: str | None = None,
) -> list[TrackerRow]:
    """Exact (case-insensitive) company matches win; else substring on company
    or role. Section and status filters apply first."""
    pool = rows
    if section:
        pool = [r for r in pool if (r.section or "").lower() == section.lower()]
    if status:
        pool = [r for r in pool if canonical_status(r.status) == canonical_status(status)]
    if not query:
        return pool
    q = query.strip().lower()
    exact = [r for r in pool if r.company.strip().lower() == q]
    if exact:
        return exact
    return [r for r in pool if q in r.company.lower() or q in r.role.lower()]


def dup_check(rows: list[TrackerRow], url: str, company: str, role: str) -> list[tuple[TrackerRow, str]]:
    """Rows matching by normalized URL, or by normalized (company, role)."""
    target_url = normalize_url(extract_url(url)) if url else None
    pair = (normalize_company(company), normalize_title(role)) if company and role else None
    out: list[tuple[TrackerRow, str]] = []
    for r in rows:
        if target_url and r.url and normalize_url(r.url) == target_url:
            out.append((r, "url"))
        elif pair and r.company and r.role and (normalize_company(r.company), normalize_title(r.role)) == pair:
            out.append((r, "company+role"))
    return out


_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


def _domain_of(header: str) -> str:
    """Domain of the one real address in a From header, or '' if there is not
    exactly one plain address. Display names and comments are ignored, so
    `"Acme <hr@acme.com>" <x@evil.example>` yields `evil.example`."""
    from email.utils import getaddresses
    addrs = [a for _, a in getaddresses([header or ""]) if a]
    if len(addrs) != 1 or addrs[0].count("@") != 1:
        return ""
    domain = addrs[0].rsplit("@", 1)[1].strip().lower().rstrip(".")
    return domain if _DOMAIN_RE.match(domain) else ""


def _words(text: str) -> str:
    """Lowercase, punctuation to spaces, collapsed: for word-boundary matching."""
    return " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (text or "").lower())).strip() + " "


def _domain_matches(domain: str, base: str) -> bool:
    return domain == base or domain.endswith("." + base)


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu", "ltd", "plc"}


def _registrable(domain: str) -> str:
    """Approximate registrable domain: `mail.acme.co.uk` -> `acme.co.uk`,
    `us.acme.com` -> `acme.com`. Not a full public-suffix list."""
    labels = [part for part in domain.split(".") if part]
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _host(url: str) -> str:
    m = re.match(r"^[a-z][a-z0-9+.-]*://([^/:?#]+)", (url or "").strip().lower())
    return m.group(1) if m else ""


def match_sender(rows: list[TrackerRow], sender: str, subject: str = "") -> tuple[str, list[TrackerRow]]:
    """Tie a mail sender to tracker rows. Returns (kind, rows).

    kind is one of:
      'company' - the sender's domain is the company's own (a domain label equals
                  the compacted company name, or the row's URL host shares the
                  sender's domain);
      'ats'     - the sender is a known ATS domain AND the subject names a
                  tracked company (rows limited to that company);
      'none'    - no match. A free-mail sender, or a company mentioned only in
                  the body or display name, never ties a message to a row.
    """
    domain = _domain_of(sender)
    if not domain or domain in FREE_MAIL_DOMAINS:
        return "none", []
    if any(_domain_matches(domain, base) for base in ATS_SENDER_DOMAINS):
        subj = _words(subject)
        hits = []
        for r in rows:
            # Whole-word match of the full or suffix-stripped name ("Box" is
            # not in "inbox"); each candidate must itself be 3+ characters.
            names = {_words(r.company).strip(), _words(normalize_company(r.company)).strip()}
            if any(len(n) >= 3 and f" {n} " in subj for n in names):
                hits.append(r)
        return ("ats", hits) if hits else ("none", [])
    # Only the registrable label counts: `acme.com.evil.example` is evil's.
    site = _registrable(domain)
    label = _compact(site.split(".")[0])
    hits = []
    for r in rows:
        names = {_compact(r.company), _compact(normalize_company(r.company))}
        host = _host(r.url)
        same_site = bool(host) and not any(
            _domain_matches(host, b) for b in ATS_SENDER_DOMAINS | JOB_BOARD_DOMAINS
        ) and _registrable(host) == site
        if any(len(n) >= 3 and n == label for n in names) or same_site:
            hits.append(r)
    return ("company", hits) if hits else ("none", [])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_rows(rows: list[TrackerRow], as_json: bool) -> None:
    if as_json:
        print(json.dumps([r.to_dict() for r in rows], indent=2))
        return
    for r in rows:
        print(f"{r.id}\t{r.section or '-'}\t{r.status}\t{r.date}\t{r.company}\t{r.role}\t{r.url}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tracker.py", description="Applications tracker CLI")
    ap.add_argument("--tracker", type=Path, help="applications file (default: config.yaml applications_file)")
    ap.add_argument("--output-dir", type=Path, help="output_dir for generated files (default: config.yaml)")
    ap.add_argument("--config", type=Path, help="framework config.yaml (default: <repo>/config.yaml)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("find", help="list rows, optionally filtered")
    f.add_argument("query", nargs="?", help="company (exact wins) or company/role substring")
    f.add_argument("--section", choices=SECTIONS)
    f.add_argument("--status")
    f.add_argument("--json", action="store_true")

    a = sub.add_parser("add", help="append a row to the top of its status's section")
    a.add_argument("--company", required=True)
    a.add_argument("--role", required=True)
    a.add_argument("--url", required=True)
    a.add_argument("--status", default="queued")
    a.add_argument("--date", dest="date_applied")
    a.add_argument("--score", default="")
    a.add_argument("--resume", help="resume PDF path")
    a.add_argument("--cover", help="cover letter PDF path")
    a.add_argument("--jd", help="JD file path")
    a.add_argument("--notes", default="")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")

    t = sub.add_parser("transition", help="change a row's status, move sections, apply file retention")
    t.add_argument("id")
    t.add_argument("status")
    t.add_argument("--note", help="appended to Notes")
    t.add_argument("--expect-status", help="refuse unless the row currently has this status")
    t.add_argument("--keep-files", action="store_true", help="skip the file move/delete")
    t.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    t.add_argument("--json", action="store_true")

    d = sub.add_parser("dup-check", help="exit 1 if the posting is already tracked")
    d.add_argument("url")
    d.add_argument("company")
    d.add_argument("role")
    d.add_argument("--json", action="store_true")

    m = sub.add_parser("match-sender", help="tie a mail sender to tracker rows (triage)")
    m.add_argument("sender", help="From address, e.g. 'Acme Talent <talent@acme.com>'")
    m.add_argument("--subject", default="")
    m.add_argument("--json", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    # Company and role names carry non-ASCII text; a cp1252 console must not
    # crash the report after the tracker has already been written.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # not a TextIOWrapper (e.g. a test capture)
            pass
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stderr)
    args = build_parser().parse_args(argv)
    paths = resolve_paths(args.config)
    tracker_path = (args.tracker or paths.applications_file).expanduser()
    output_dir = (args.output_dir or paths.output_dir).expanduser()

    try:
        if args.cmd == "find":
            rows = find_rows(list(iter_tracker_rows(tracker_path)), args.query,
                             section=args.section, status=args.status)
            _print_rows(rows, args.json)
            return 0

        if args.cmd == "dup-check":
            hits = dup_check(list(iter_tracker_rows(tracker_path)), args.url, args.company, args.role)
            if args.json:
                print(json.dumps([dict(r.to_dict(), match=kind) for r, kind in hits], indent=2))
            else:
                for r, kind in hits:
                    print(f"{r.id}\t{kind}\t{r.section or '-'}\t{r.status}\t{r.date}\t"
                          f"{r.company}\t{r.role}\t{r.notes}")
                if not hits:
                    print("no duplicate")
            return 1 if hits else 0

        if args.cmd == "match-sender":
            kind, rows = match_sender(list(iter_tracker_rows(tracker_path)), args.sender, args.subject)
            if args.json:
                print(json.dumps({"kind": kind, "rows": [r.to_dict() for r in rows]}, indent=2))
            else:
                print(f"match: {kind}")
                _print_rows(rows, False)
            return 0

        if args.cmd == "add":
            doc = TrackerDoc.load(tracker_path, create=True)
            row = add_row(doc, company=args.company, role=args.role, url=args.url,
                          status=args.status, date_applied=args.date_applied, score=args.score,
                          resume=args.resume, cover=args.cover, jd=args.jd, notes=args.notes,
                          dry_run=args.dry_run)
            if args.json:
                print(json.dumps(row.to_dict(), indent=2))
            else:
                verb = "would add" if args.dry_run else "added"
                print(f"{verb} {row.id} to ## {row.section}: {row.company} - {row.role} ({row.status})")
            return 0

        if args.cmd == "transition":
            doc = TrackerDoc.load(tracker_path)
            res = transition(doc, args.id, args.status, output_dir, note=args.note,
                             expect_status=args.expect_status, keep_files=args.keep_files,
                             dry_run=args.dry_run)
            if args.json:
                print(json.dumps(res.to_dict(), indent=2))
            else:
                prefix = "DRY RUN: would change" if args.dry_run else "changed"
                moved = f" (## {res.old_section} -> ## {res.new_section})" if res.old_section != res.new_section else ""
                print(f"{prefix} {res.row.id} {res.row.company} - {res.row.role}: "
                      f"{res.old_status} -> {res.new_status}{moved}")
                for outcome, p in res.files:
                    print(f"  {outcome}\t{p}")
            refused = [p for o, p in res.files if o in ("refused", "error", "exists", "shared")]
            if refused:
                print(f"WARNING: {len(refused)} file(s) left in place (refused, shared or failed); see above",
                      file=sys.stderr)
            return 0
    except TrackerError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # any crash is exit 2, never dup-check's "found" (1)
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    return 2  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
