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

Cells are escape-aware: a literal `|` inside a cell is written as `\\|` and a
literal backslash as `\\\\`, so a role like `Engineer | Platform` never shifts
the columns after it and every value reads back exactly as written. A lone
backslash before any other character (a hand-typed `C:\\jobs`) stays literal.
Files-cell links use one codec (`parse_links` / `format_link`): a target with
spaces, parentheses, `<`, `>` or backslashes is written in angle brackets.

CLI (run from discovery/, with the venv's python):

    python tracker.py find [QUERY] [--section S] [--status S] [--json]
    python tracker.py add --company C --role R --url U [--status queued] ...
    python tracker.py transition <id> <status> [--note TEXT] [--expect-status S]
                                 [--expect-version V] [--dry-run]
    python tracker.py dup-check <url> <company> <role> [--json]
    python tracker.py match-sender <from-address> [--subject TEXT] [--json]

Row ids are persisted in the row as a hidden `<!-- id:XXXXXXXX -->` marker at
the end of the Notes cell (stripped from `notes` on read). `add` mints an id
unique in the file; the first write to a legacy file stamps every unmarked row
with the id it had when read, so ids never shift when rows move. `find --json`
and `transition --dry-run --json` also print a `version` (a digest of the row's
current content); `transition --expect-version` refuses if the row changed
since it was reviewed. Two rows carrying the same id are refused as ambiguous.

Writers (`add`, `transition`, migrate_tracker, update_tracker_stats) hold an
exclusive `<tracker>.lock` file for the whole load-validate-fileops-save cycle,
and a save refuses if the file changed on disk since it was read. A lock left
by a dead process on this host (or older than LOCK_STALE_SECONDS) is broken.

File side effects of `transition` follow the retention rule:
  * Queued -> In Process moves the resume and cover letter (.pdf/.tex/.txt) into
    `<output_dir>/applied/` and rewrites their links. Each link's .pdf/.tex/.txt
    group moves together or not at all (any destination name taken -> `exists`).
  * Any move into Declined deletes the resume and cover letter files and drops
    their links. A group that is refused, shared or fails keeps its link. The
    [jd] link and the JD file are never touched.
File operations are a transaction: deletes are first staged into
`<output_dir>/.tracker-txn/<txn>/` (with a journal), moves are recorded there,
the tracker is saved, and only then are staged files removed. A failed save
puts every file back; an interrupted run is recovered (rolled back or
finalized, by checking the tracker row) at the start of the next write.
Every move or delete is contained: the path is refused lexically if it is UNC,
device or drive-relative or has `:` in any component, then resolved (symlinks,
junctions and 8.3 aliases expand) and the resolved path must sit inside the
resolved output_dir, carry an allowlisted extension (.pdf .tex .txt) and be a
regular file, not a link or reparse point. The check runs again immediately
before each rename/unlink, which acts on the resolved path.

Exit codes: 0 ok (dup-check: no duplicate), 1 dup-check found a duplicate,
2 usage or input error (bad id, refused transition, missing tracker).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import secrets
import shutil
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable, Iterator

import fsutil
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

# GFM accepts one dash per delimiter cell (`| - | - |`); legacy trackers used it.
_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
# Only a marker at the very end of the Notes cell (the last cell if a table has
# no Notes) counts; any id-marker-like text inside a value is stripped on write,
# so a company, role or note taken from a JD or mail can never set a row's id.
_ID_MARKER_RE = re.compile(r"\s*<!--\s*id:([0-9a-f]{8}(?:-\d+)?)\s*-->\s*$")
_ANY_MARKER_RE = re.compile(r"<!--\s*id:.*?-->", re.IGNORECASE | re.DOTALL)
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
    """Make a value safe for one markdown table cell: flatten line breaks, then
    write `\\` as `\\\\` and `|` as `\\|`. split_row() is the exact inverse."""
    text = flatten("" if value is None else str(value))
    return text.replace("\\", "\\\\").replace("|", "\\|")


def split_row(line: str) -> list[str]:
    """Split a markdown table line into unescaped, stripped cells.

    `\\|` is a literal pipe inside a cell, not a column boundary, and `\\\\` is
    a literal backslash. A backslash before anything else stays as written.
    The outer pipes of `| a | b |` do not produce empty cells.
    """
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    cells: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in "|\\":
            buf.append(s[i + 1])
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
    return bool(_SEPARATOR_RE.match(line)) and "-" in line and "|" in line


def extract_url(cell: str) -> str:
    """Strip `<url>` auto-link and `[text](url)` wrappers from a URL cell."""
    url = (cell or "").strip().strip("<>")
    if url.startswith("[") and "](" in url and url.endswith(")"):
        url = url.split("](", 1)[1][:-1]
    return url.strip()


# ---------------------------------------------------------------------------
# Files-cell links: one parser and one serializer
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Link:
    label: str
    target: str
    raw: str = ""   # the link exactly as it appeared in the cell ("" if built)


_ANGLE_NEEDED_RE = re.compile(r"[\s()<>\\]")


def format_link(label: str, target: str) -> str:
    """`[label](target)`, or `[label](<target>)` when the target has spaces,
    parentheses, `<`, `>` or backslashes. In the angle form `\\`, `<` and `>`
    are backslash-escaped. parse_links() is the exact inverse."""
    if target and not _ANGLE_NEEDED_RE.search(target):
        return f"[{label}]({target})"
    esc = target.replace("\\", "\\\\").replace("<", "\\<").replace(">", "\\>")
    return f"[{label}](<{esc}>)"


def parse_links(cell: str) -> list[Link]:
    """Every `[label](target)` link in a Files cell.

    Reads the angle form written by format_link() and the legacy bare form,
    where a target may contain balanced parentheses (`Resume (Security).pdf`).
    In a bare target a backslash is literal (hand-typed Windows paths).
    """
    s = cell or ""
    out: list[Link] = []
    i = 0
    while True:
        j = s.find("[", i)
        if j < 0:
            break
        k = s.find("](", j)
        if k < 0:
            break
        label = s[j + 1:k]
        if "[" in label or "]" in label:
            i = j + 1
            continue
        p = k + 2
        if p < len(s) and s[p] == "<":
            q = p + 1
            buf: list[str] = []
            while q < len(s) and s[q] != ">":
                if s[q] == "\\" and q + 1 < len(s) and s[q + 1] in "<>\\":
                    buf.append(s[q + 1])
                    q += 2
                    continue
                buf.append(s[q])
                q += 1
            if q + 1 < len(s) and s[q] == ">" and s[q + 1] == ")":
                out.append(Link(label, "".join(buf), s[j:q + 2]))
                i = q + 2
                continue
            i = j + 1
            continue
        depth = 0
        q = p
        while q < len(s):
            if s[q] == "(":
                depth += 1
            elif s[q] == ")":
                if depth == 0:
                    break
                depth -= 1
            q += 1
        if q >= len(s):
            i = j + 1
            continue
        out.append(Link(label, s[p:q].strip(), s[j:q + 1]))
        i = q + 1
    return out


def build_files_cell(links: Iterable[Link | tuple[str, str]]) -> str:
    """Join links with ` / `. A parsed Link keeps its original text; a
    (label, target) pair is serialized with format_link()."""
    parts = []
    for lk in links:
        if isinstance(lk, Link):
            parts.append(lk.raw or format_link(lk.label, lk.target))
        else:
            parts.append(format_link(*lk))
    return " / ".join(parts)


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
    header: list[str] = field(default_factory=list)  # this table's lowercased column order
    persisted: bool = False      # id came from a stored marker, not derived

    @property
    def version(self) -> str:
        """Digest of the row's current content: changes when any cell changes."""
        body = "\x1f".join(f"{k}={v}" for k, v in sorted(self.cells.items()))
        return hashlib.sha1(f"{self.id}\x1e{body}".encode("utf-8")).hexdigest()[:10]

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
            "version": self.version,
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


def _header_names(cells: list[str]) -> list[str] | None:
    names = [c.strip().lower() for c in cells]
    return names if "status" in names and "url" in names else None


def _header_map(cells: list[str]) -> dict[str, int] | None:
    names = _header_names(cells)
    if names is None:
        return None
    return {name: idx for idx, name in enumerate(names) if name}


def _assign_ids(rows: list[TrackerRow]) -> None:
    """Persisted ids are kept. Unmarked rows get the identity digest, with a
    `-N` suffix for the Nth unmarked row sharing it; an id a marker already
    claims is skipped, so stamping one row never renumbers the others."""
    claimed = {r.id for r in rows if r.persisted}
    taken = set(claimed)
    seen: dict[str, int] = {}
    for r in rows:
        if r.persisted:
            continue
        base = row_id(r.identity())
        n = seen.get(base, 0) + 1
        cand = base if n == 1 else f"{base}-{n}"
        while cand in taken:
            n += 1
            cand = f"{base}-{n}"
        seen[base] = n
        taken.add(cand)
        r.id = cand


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
    names: list[str] = []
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
            names = _header_names(split_row(line)) or []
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
        marker = None
        named = [n for n in names if n]
        id_col = "notes" if "notes" in header else (named[-1] if named else None)
        m = _ID_MARKER_RE.search(values.get(id_col, "")) if id_col else None
        if m:
            marker = m.group(1)
            values[id_col] = values[id_col][: m.start()].strip()
        rows.append(TrackerRow(line_no=i, section=section, cells=values, raw=line,
                               id=marker or "", header=list(names), persisted=bool(marker)))
        i += 1

    _assign_ids(rows)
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

class TrackerError(Exception):
    """A refused or impossible tracker operation (exit code 2)."""


def link_path(target: str, output_dir: Path) -> Path:
    """Filesystem path of one link target. `~` expands; a relative path is
    taken relative to output_dir (or to its parent when it already starts with
    `output/`). Drive-relative and UNC targets are returned as written, for
    check_contained() to refuse."""
    raw = (target or "").strip()
    p = Path(os.path.expanduser(raw))
    if p.is_absolute() or p.drive or str(p).startswith(("\\\\", "//")):
        return p
    return (output_dir.parent / raw) if raw.startswith("output/") else (output_dir / raw)


def link_paths(files_cell: str, label: str, output_dir: Path) -> list[Path]:
    """Paths of the `[label](path)` links in a Files cell, unresolved."""
    return [link_path(lk.target, output_dir) for lk in parse_links(files_cell) if lk.label == label]


GROUP_EXTENSIONS: tuple[str, ...] = (".pdf", ".tex", ".txt")


def with_companions(paths: Iterable[Path]) -> list[Path]:
    """Each path plus its `.pdf`/`.tex`/`.txt` siblings at the same basename."""
    out: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        for cand in [p] + [p.with_suffix(ext) for ext in GROUP_EXTENSIONS]:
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


def _is_unc_or_device(p: Path | str) -> bool:
    s = str(p)
    return s.startswith(("\\\\", "//"))


def path_key(p: Path) -> str:
    """Comparable key for a file path (resolved, case-folded on Windows)."""
    if not _is_unc_or_device(p):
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


def _lexical_refusal(path: Path, output_dir: Path) -> str | None:
    """Refusals decided from the path text alone, before any filesystem call
    (a UNC path could block on a network timeout)."""
    if _is_unc_or_device(path) and not _is_unc_or_device(output_dir):
        return "UNC or device path"
    if path.drive and not path.root:
        return "drive-relative path"
    if not path.is_absolute():
        return "relative path"
    for part in path.parts[1:]:
        if ":" in part:
            return "':' in path (alternate data stream)"
    if path.suffix.lower() not in ALLOWED_FILE_EXTENSIONS:
        return f"extension {path.suffix or '(none)'!r} not in {sorted(ALLOWED_FILE_EXTENSIONS)}"
    return None


def _is_link_or_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def resolve_contained(path: Path, output_dir: Path) -> tuple[Path | None, str | None]:
    """Validate `path` for a move/delete and return (resolved_path, None), or
    (None, refusal_reason).

    Rules: no UNC/device/drive-relative path and no `:` in any component; the
    path is not itself a symlink or reparse point; the fully resolved path
    (symlinks, junctions and 8.3 aliases expanded) is inside the resolved
    output_dir, keeps an allowlisted extension and, if it exists, is a regular
    file. Callers act on the returned resolved path.
    """
    reason = _lexical_refusal(path, output_dir)
    if reason:
        return None, reason
    try:
        try:
            if _is_link_or_reparse(os.lstat(path)):
                return None, "path is a symlink or reparse point"
        except FileNotFoundError:
            pass
        resolved = path.resolve()
        root = output_dir.resolve()
    except OSError as e:
        return None, f"cannot resolve path: {e}"
    for part in resolved.parts[1:]:
        if ":" in part:
            return None, "':' in resolved path (alternate data stream)"
    if resolved.suffix.lower() not in ALLOWED_FILE_EXTENSIONS:
        return None, f"resolves to {resolved.name!r}, extension not allowed"
    if not resolved.is_relative_to(root):
        return None, f"outside output_dir {root}"
    if resolved == root:
        return None, "path is output_dir itself"
    try:
        st = os.lstat(resolved)
    except FileNotFoundError:
        return resolved, None
    except OSError as e:
        return None, f"cannot stat path: {e}"
    if _is_link_or_reparse(st):
        return None, "resolved path is a symlink or reparse point"
    if not stat.S_ISREG(st.st_mode):
        return None, "not a regular file"
    return resolved, None


def check_contained(path: Path, output_dir: Path) -> str | None:
    """Return None if `path` may be moved/deleted, else the refusal reason."""
    return resolve_contained(path, output_dir)[1]


def _rename_noclobber(src: Path, dst: Path) -> None:
    """Rename without ever replacing an existing destination. os.rename refuses
    an existing target on Windows; POSIX checks first."""
    if os.name != "nt" and os.path.lexists(dst):
        raise FileExistsError(f"{dst} exists")
    os.rename(src, dst)


def safe_delete(path: Path, output_dir: Path, *, dry_run: bool = False) -> str:
    """Delete one generated file if containment allows. Returns an outcome tag:
    'deleted', 'would-delete', 'missing', 'refused', or 'error'. Used by
    migrate_tracker after its tracker write; transition() stages instead."""
    resolved, reason = resolve_contained(path, output_dir)
    if reason:
        log.warning("REFUSED delete %s: %s", path, reason)
        return "refused"
    assert resolved is not None
    if not resolved.exists():
        return "missing"
    if dry_run:
        return "would-delete"
    try:
        resolved.unlink()
        return "deleted"
    except OSError as e:
        log.warning("could not delete %s: %s", path, e)
        return "error"


def safe_move(path: Path, dest_dir: Path, output_dir: Path, *, dry_run: bool = False) -> tuple[str, Path | None]:
    """Move one generated file into dest_dir (itself inside output_dir).

    Returns (outcome, destination). Outcomes: 'moved', 'would-move', 'missing',
    'already', 'exists' (destination taken; source left alone), 'refused', 'error'.
    """
    src, reason = resolve_contained(path, output_dir)
    dest = None
    if not reason:
        dest, reason = resolve_contained(dest_dir / path.name, output_dir)
    if reason:
        log.warning("REFUSED move %s: %s", path, reason)
        return "refused", None
    assert src is not None and dest is not None
    if src.parent == dest.parent:
        return "already", src
    if not src.exists():
        return "missing", None
    if os.path.lexists(dest):
        log.warning("not moving %s: %s already exists", path, dest)
        return "exists", None
    if dry_run:
        return "would-move", dest
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _rename_noclobber(src, dest)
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


def files_without_generated(files_cell: str) -> str:
    links = parse_links(files_cell)
    if not links:
        return files_cell
    return build_files_cell([lk for lk in links if lk.label not in GENERATED_LABELS])


# ---------------------------------------------------------------------------
# File transactions: stage, commit the tracker, then finalize
# ---------------------------------------------------------------------------

TXN_DIRNAME = ".tracker-txn"
JOURNAL_NAME = "journal.json"


class FileTxn:
    """Reversible file operations around one tracker save.

    `delete` ops move the file into `<output_dir>/.tracker-txn/<txn>/` (same
    volume, a rename); `move` ops rename the file to its destination. The
    journal is written before the first rename and records what a committed
    save looks like (row id, status, Files cell), so an interrupted run can be
    finalized or rolled back by recover_pending().
    """

    def __init__(self, output_dir: Path, *, tracker_path: Path, row_id: str,
                 new_status: str, new_files: str, txn_dir: Path | None = None,
                 ops: list[dict] | None = None):
        self.output_dir = output_dir
        self.dir = txn_dir or (output_dir / TXN_DIRNAME / f"{int(time.time())}-{secrets.token_hex(4)}")
        self.tracker_path = tracker_path
        self.row_id = row_id
        self.new_status = new_status
        self.new_files = new_files
        self.ops: list[dict] = ops or []

    # -- planning ----------------------------------------------------------
    def add_delete(self, src: Path) -> None:
        staged = self.dir / f"{len(self.ops)}-{src.name}"
        self.ops.append({"kind": "delete", "src": str(src), "dst": str(staged)})

    def add_move(self, src: Path, dst: Path) -> None:
        self.ops.append({"kind": "move", "src": str(src), "dst": str(dst)})

    # -- journal -----------------------------------------------------------
    def _journal(self) -> dict:
        return {"tracker": str(self.tracker_path), "row_id": self.row_id,
                "new_status": self.new_status, "new_files": self.new_files, "ops": self.ops}

    @classmethod
    def load(cls, txn_dir: Path, output_dir: Path) -> "FileTxn":
        data = json.loads((txn_dir / JOURNAL_NAME).read_text(encoding="utf-8"))
        return cls(output_dir, tracker_path=Path(data["tracker"]), row_id=data["row_id"],
                   new_status=data["new_status"], new_files=data["new_files"],
                   txn_dir=txn_dir, ops=list(data["ops"]))

    def _cleanup(self) -> None:
        try:
            (self.dir / JOURNAL_NAME).unlink()
        except FileNotFoundError:
            pass
        for d in (self.dir, self.dir.parent):
            try:
                d.rmdir()
            except OSError:
                pass

    # -- execution ---------------------------------------------------------
    def execute(self) -> None:
        """Perform every rename, re-validating each source and destination at
        operation time. Raises on the first failure (the caller rolls back)."""
        if not self.ops:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        fsutil.atomic_write_json(self.dir / JOURNAL_NAME, self._journal())
        for op in self.ops:
            src, dst = Path(op["src"]), Path(op["dst"])
            now, reason = resolve_contained(src, self.output_dir)
            if reason or now != src:
                raise TrackerError(f"{src} changed before it could be moved: {reason or 'path now resolves elsewhere'}")
            if op["kind"] == "move":
                dnow, reason = resolve_contained(dst, self.output_dir)
                if reason or dnow != dst:
                    raise TrackerError(f"destination {dst} refused: {reason or 'path now resolves elsewhere'}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            _rename_noclobber(src, dst)

    def rollback(self) -> bool:
        """Put every file back where it was. Returns True if fully restored
        (the journal is then removed); False leaves the journal for recovery."""
        ok = True
        for op in reversed(self.ops):
            src, dst = Path(op["src"]), Path(op["dst"])
            if os.path.lexists(dst) and not os.path.lexists(src):
                try:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    _rename_noclobber(dst, src)
                except OSError as e:
                    ok = False
                    log.error("could not restore %s from %s: %s", src, dst, e)
            elif os.path.lexists(dst):
                ok = False
                log.error("cannot restore %s: both it and %s exist", src, dst)
        if ok:
            self._cleanup()
        return ok

    def finalize(self) -> list[tuple[str, str]]:
        """After the tracker is saved: remove staged deletes. Each staged file
        is re-checked (inside this txn dir, allowlisted, a regular file)."""
        outcomes: list[tuple[str, str]] = []
        all_ok = True
        stage_root = self.dir.resolve() if self.dir.exists() else self.dir
        for op in self.ops:
            if op["kind"] != "delete":
                continue
            staged = Path(op["dst"])
            try:
                st = os.lstat(staged)
            except FileNotFoundError:
                continue
            ok = (not _is_link_or_reparse(st) and stat.S_ISREG(st.st_mode)
                  and staged.suffix.lower() in ALLOWED_FILE_EXTENSIONS
                  and staged.resolve().parent == stage_root)
            if not ok:
                all_ok = False
                log.error("REFUSED final delete of staged %s", staged)
                outcomes.append(("error", op["src"]))
                continue
            try:
                staged.unlink()
            except OSError as e:
                all_ok = False
                log.error("could not remove staged %s: %s (kept; retried on next write)", staged, e)
                outcomes.append(("error", op["src"]))
        if all_ok:
            self._cleanup()
        return outcomes


def recover_pending(doc: "TrackerDoc", output_dir: Path) -> list[str]:
    """Finish or undo file transactions an interrupted run left behind.

    A transaction whose tracker row shows the journaled status and Files cell
    was committed: its staged deletes are removed. Otherwise its files are put
    back. Only journals for this tracker are touched. Returns log messages.
    """
    base = output_dir / TXN_DIRNAME
    if not base.is_dir():
        return []
    msgs: list[str] = []
    rows = {r.id: r for r in doc.rows()}
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        try:
            txn = FileTxn.load(d, output_dir)
        except (OSError, ValueError, KeyError) as e:
            msgs.append(f"unreadable transaction journal in {d}: {e}; left for manual review")
            continue
        if path_key(txn.tracker_path) != path_key(doc.path):
            continue
        row = rows.get(txn.row_id)
        committed = (row is not None and canonical_status(row.status) == txn.new_status
                     and row.files == txn.new_files)
        if committed:
            txn.finalize()
            msgs.append(f"finished an interrupted transaction for row {txn.row_id}")
        elif txn.rollback():
            msgs.append(f"rolled back an interrupted transaction for row {txn.row_id}")
        else:
            msgs.append(f"could not fully roll back {d}; see the log")
    for m in msgs:
        log.warning("%s", m)
    return msgs


# ---------------------------------------------------------------------------
# Locking: one writer at a time across processes
# ---------------------------------------------------------------------------

LOCK_TIMEOUT_DEFAULT = 15.0
LOCK_STALE_SECONDS = 600.0
_held_locks: dict[str, int] = {}


def _hostname() -> str:
    import socket
    return socket.gethostname()


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists. Never signals it: on Windows
    os.kill(pid, 0) would terminate the process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lock_path_for(tracker_path: Path) -> Path:
    return tracker_path.with_name(tracker_path.name + ".lock")


def _lock_is_stale(text: str, age: float) -> bool:
    try:
        info = json.loads(text)
        pid, host = int(info["pid"]), str(info["host"])
    except (ValueError, KeyError, TypeError):
        # Unreadable: a writer may be between create and write. Give it time.
        return age > 5.0
    if host == _hostname() and not _pid_alive(pid):
        return True
    return age > LOCK_STALE_SECONDS


def _break_if_stale(lock: Path) -> bool:
    """Remove a stale lock. Returns True if the caller should retry at once."""
    try:
        text = lock.read_text(encoding="utf-8")
        age = time.time() - lock.stat().st_mtime
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not _lock_is_stale(text, age):
        return False
    # Rename first so two breakers cannot both win; then confirm we took the
    # lock we judged stale, and put it back if a fresh one slipped in.
    aside = lock.with_name(f"{lock.name}.stale-{secrets.token_hex(4)}")
    try:
        os.rename(lock, aside)
    except OSError:
        return True
    try:
        taken = aside.read_text(encoding="utf-8")
    except OSError:
        taken = text
    if taken != text:
        try:
            _rename_noclobber(aside, lock)
        except OSError:
            log.warning("a tracker lock changed hands while being broken; left at %s", aside)
        return True
    try:
        aside.unlink()
    except OSError:
        pass
    log.warning("broke a stale tracker lock (%s)", text.strip()[:200])
    return True


@contextmanager
def tracker_lock(tracker_path: Path, timeout: float | None = None):
    """Hold `<tracker>.lock` (created exclusively) for the body. Re-entrant
    within one process. Raises TrackerError if another live writer holds it
    past `timeout` seconds."""
    key = os.path.normcase(os.path.abspath(tracker_path))
    if key in _held_locks:
        _held_locks[key] += 1
        try:
            yield
        finally:
            _held_locks[key] -= 1
        return
    lock = lock_path_for(Path(tracker_path))
    lock.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(8)
    payload = json.dumps({"pid": os.getpid(), "host": _hostname(), "token": token, "time": time.time()})
    deadline = time.monotonic() + (LOCK_TIMEOUT_DEFAULT if timeout is None else timeout)
    denied: OSError | None = None
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            fd = None
        except PermissionError as e:
            # On Windows an old lock that is mid-delete raises this; with no
            # lock file at all it means the directory is not writable.
            fd = None
            denied = None if os.path.lexists(lock) else e
        if fd is not None:
            break
        # The deadline is checked on every pass, so neither a lock that can't
        # be broken nor an unwritable directory can spin forever.
        if time.monotonic() >= deadline:
            if denied is not None:
                raise TrackerError(f"cannot create the tracker lock {lock}: {denied}; nothing changed") from None
            try:
                holder = lock.read_text(encoding="utf-8").strip()
            except OSError:
                holder = "unknown"
            raise TrackerError(
                f"tracker is locked by another writer ({holder}); nothing changed. Retry, or "
                f"delete {lock} if no tracker command is running") from None
        if denied is None and os.path.lexists(lock) and _break_if_stale(lock):
            continue
        time.sleep(0.02 + random.random() * 0.08)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    try:
        if json.loads(lock.read_text(encoding="utf-8")).get("token") != token:
            raise TrackerError(f"lost the tracker lock {lock} to another writer; nothing changed")
    except (OSError, ValueError) as e:
        raise TrackerError(f"cannot verify the tracker lock {lock}: {e}") from None
    _held_locks[key] = 1
    try:
        yield
    finally:
        del _held_locks[key]
        try:
            if json.loads(lock.read_text(encoding="utf-8")).get("token") == token:
                lock.unlink()
        except (OSError, ValueError):
            pass


# ---------------------------------------------------------------------------
# Document editing (line surgery: only the target row and its section change)
# ---------------------------------------------------------------------------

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


DEFAULT_HEADER: tuple[str, ...] = tuple(c.lower() for c in COLUMNS)


def format_row(values: dict[str, str], header: Iterable[str] | None = None,
               row_id: str | None = None) -> str:
    """One table line in `header`'s column order (default: COLUMNS). Keys of
    `values` match column names case-insensitively. With `row_id`, the hidden
    id marker ends the Notes cell (or the last cell if there is no Notes)."""
    names = list(header) if header is not None else list(DEFAULT_HEADER)
    vals = {k.lower(): _ANY_MARKER_RE.sub("", v or "").strip() for k, v in values.items()}
    cells = [escape_cell(vals.get(n, "")) if n else "" for n in names]
    if row_id:
        named = [i for i, n in enumerate(names) if n]
        idx = names.index("notes") if "notes" in names else (named[-1] if named else len(names) - 1)
        marker = f"<!-- id:{row_id} -->"
        cells[idx] = f"{cells[idx]} {marker}" if cells[idx] else marker
    return "| " + " | ".join(cells) + " |"


def _missing_columns(values: dict[str, str], header: list[str]) -> list[str]:
    """Columns with a value that `header` has no place for."""
    return [k for k, v in values.items() if (v or "").strip() and k not in header]


_UNCHECKED = object()


class TrackerDoc:
    """An editable tracker file. Edits splice single lines; the rest of the
    file (preamble, stats line, hand-written notes) is preserved verbatim.

    `load()` remembers the text it read; check_fresh() and save() refuse if the
    file on disk has changed since, so two stale snapshots cannot overwrite
    each other's updates."""

    def __init__(self, path: Path, text: str, *, disk_text: object = _UNCHECKED):
        self.path = path
        self.lines = split_lines(text)
        self.disk_text = disk_text  # str, None (file absent), or _UNCHECKED

    @classmethod
    def load(cls, path: Path, *, create: bool = False) -> "TrackerDoc":
        if path.exists():
            text = path.read_text(encoding="utf-8")
            return cls(path, text, disk_text=text)
        if not create:
            raise TrackerError(f"tracker not found: {path}")
        return cls(path, TEMPLATE_PATH.read_text(encoding="utf-8"), disk_text=None)

    def check_fresh(self) -> None:
        if self.disk_text is _UNCHECKED:
            return
        try:
            now: str | None = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            now = None
        if now != self.disk_text:
            raise TrackerError(f"{self.path} changed on disk since it was read; nothing changed. "
                               "Rerun the command against the current file.")

    def text(self) -> str:
        return "\n".join(self.lines).rstrip("\n") + "\n"

    def rows(self) -> list[TrackerRow]:
        return _parse_lines(self.lines)

    def get(self, rid: str) -> TrackerRow:
        rows = self.rows()
        exact = [r for r in rows if r.id == rid]
        if len(exact) > 1:
            where = ", ".join(str(r.line_no + 1) for r in exact)
            raise TrackerError(f"id {rid!r} is carried by {len(exact)} rows (lines {where}); "
                               "a row was copied by hand. Give one of them a new id marker first.")
        if exact:
            return exact[0]
        pref = [r for r in rows if r.id.startswith(rid)] if len(rid) >= 4 else []
        if len(pref) == 1:
            return pref[0]
        if not pref:
            raise TrackerError(f"no tracker row with id {rid!r}")
        raise TrackerError(f"id {rid!r} is ambiguous: {', '.join(r.id for r in pref)}")

    def stamp_ids(self) -> None:
        """Write each unmarked row's current id into it, so later moves cannot
        renumber rows that share an identity. Run before any other edit."""
        for r in self.rows():
            if not r.persisted:
                self.lines[r.line_no] = format_row(r.cells, r.header, r.id)

    def _section_table(self, section: str) -> tuple[int, list[str]] | None:
        """(line index right after the section's table separator, header)."""
        in_section = False
        for i, line in enumerate(self.lines):
            m = _SECTION_RE.match(line)
            if m:
                in_section = m.group(1).strip() == section
                continue
            if in_section and is_separator(line) and i > 0:
                names = _header_names(split_row(self.lines[i - 1]))
                if names:
                    return i + 1, names
        return None

    def _section_table_insert_index(self, section: str) -> int | None:
        found = self._section_table(section)
        return found[0] if found else None

    def section_header(self, section: str) -> list[str]:
        """The header a row inserted into `section` would be written under."""
        found = self._section_table(section)
        if found:
            return found[1]
        _, blocks = template_sections()
        for ln in (blocks.get(section) or "").splitlines():
            names = _header_names(split_row(ln)) if ln.lstrip().startswith("|") else None
            if names:
                return names
        return list(DEFAULT_HEADER)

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
        """Write atomically, keeping the previous version as `<name>.bak`.
        Refuses if the file changed on disk since it was read."""
        self.check_fresh()
        self.refresh_stats_line()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                shutil.copy2(self.path, self.path.with_name(self.path.name + ".bak"))
            except OSError as e:
                log.warning("could not back up %s: %s", self.path, e)
        text = self.text()
        fsutil.atomic_write_text(self.path, text)
        self.disk_text = text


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
    recovered: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.row.id, "version": self.row.version,
            "company": self.row.company, "role": self.row.role,
            "old_status": self.old_status, "new_status": self.new_status,
            "old_section": self.old_section, "new_section": self.new_section,
            "files": [{"outcome": o, "path": p} for o, p in self.files],
            "dry_run": self.dry_run,
            "recovered": self.recovered,
        }


def _group_members(link_target: Path) -> list[Path]:
    """The link's file and its .pdf/.tex/.txt siblings (one artifact group)."""
    return with_companions([link_target])


def _plan_files(row: TrackerRow, files_cell: str, new_section: str, old_section: str | None,
                output_dir: Path, shared: set[str], txn: FileTxn, dry_run: bool,
                result: TransitionResult) -> str:
    """Plan the retention-rule file ops for one transition into `txn` and
    return the new Files cell. Each link's artifact group is handled as a
    unit: every member passes, or the whole group is left in place and keeps
    its link."""
    declining = new_section == "Declined"
    submitting = old_section == "Queued" and new_section == "In Process"
    if not (declining or submitting):
        return files_cell
    links = parse_links(files_cell)
    if not links:
        return files_cell
    applied_dir = output_dir / "applied"
    new_links: list[Link | tuple[str, str]] = []
    for lk in links:
        if lk.label not in GENERATED_LABELS:
            new_links.append(lk)
            continue
        target = link_path(lk.target, output_dir)
        members = _group_members(target)
        existing = [m for m in members if not _is_unc_or_device(m) and os.path.lexists(m)]
        if any(path_key(m) in shared for m in members):
            for m in existing or [target]:
                log.warning("not touching %s: another tracker row links it", m)
                result.files.append(("shared", str(m)))
            new_links.append(lk)
            continue
        if not existing:
            # Nothing on disk: a declined row drops the dead link; a submitted
            # row keeps it as written.
            if declining:
                reason = _lexical_refusal(target, output_dir)
                if reason:
                    log.warning("REFUSED %s: %s", target, reason)
                    result.files.append(("refused", str(target)))
                    new_links.append(lk)
                continue
            new_links.append(lk)
            continue
        resolved: list[Path] = []
        refused = False
        for m in existing:
            rp, reason = resolve_contained(m, output_dir)
            if reason:
                log.warning("REFUSED %s: %s", m, reason)
                result.files.append(("refused", str(m)))
                refused = True
            else:
                resolved.append(rp)
        if refused:
            new_links.append(lk)
            continue
        if declining:
            for m, rp in zip(existing, resolved):
                txn.add_delete(rp)
                result.files.append(("would-delete" if dry_run else "deleted", str(m)))
            continue
        # Submitting: move the group into applied/ only if every destination
        # name (for all three extensions) is free.
        try:
            already = target.resolve().parent == applied_dir.resolve()
        except OSError:
            already = False
        if already:
            for m in existing:
                result.files.append(("already", str(m)))
            new_links.append(lk)
            continue
        taken = [applied_dir / m.name for m in members if os.path.lexists(applied_dir / m.name)]
        dests: list[Path] = []
        bad = False
        for m in existing:
            dp, reason = resolve_contained(applied_dir / m.name, output_dir)
            if reason:
                log.warning("REFUSED move %s: destination %s", m, reason)
                bad = True
            dests.append(dp)
        if taken or bad:
            for t in taken:
                log.warning("not moving the %s group: %s already exists", target.stem, t)
            for m in existing:
                result.files.append(("exists" if taken else "refused", str(m)))
            new_links.append(lk)
            continue
        for m, rp, dp in zip(existing, resolved, dests):
            txn.add_move(rp, dp)
            result.files.append(("would-move" if dry_run else "moved", str(m)))
        new_links.append((lk.label, to_tilde(applied_dir / target.name)))
    return build_files_cell(new_links)


def transition(
    doc: TrackerDoc,
    rid: str,
    new_status: str,
    output_dir: Path,
    *,
    note: str | None = None,
    expect_status: str | None = None,
    expect_version: str | None = None,
    today: str | None = None,
    keep_files: bool = False,
    dry_run: bool = False,
    lock_timeout: float | None = None,
) -> TransitionResult:
    """Change one row's status under the tracker lock.

    Order: lock, check the snapshot is current, recover leftover file
    transactions, validate, plan file ops, stage them, save, finalize. Any
    failure before the save completes restores the files and the document.
    """
    with tracker_lock(doc.path, lock_timeout):
        doc.check_fresh()
        # A dry run changes nothing, so it leaves interrupted transactions for
        # the next real write to recover.
        recovered = [] if dry_run else recover_pending(doc, output_dir)
        row = doc.get(rid)
        old = row.status
        if expect_status and canonical_status(old) != canonical_status(expect_status):
            raise TrackerError(f"row {row.id} is {old!r}, expected {expect_status!r}; nothing changed")
        if expect_version and row.version != expect_version:
            raise TrackerError(f"row {row.id} changed since it was reviewed (version {row.version}, "
                               f"expected {expect_version}); nothing changed. Review it again.")
        reason = check_transition(old, new_status)
        if reason:
            raise TrackerError(f"refused {row.id} ({row.company} - {row.role}): {reason}")
        new = canonical_status(new_status)
        new_section = SECTION_FOR_STATUS[new]
        old_section = row.section if row.section in SECTIONS else section_for(old)
        today = today or date.today().isoformat()

        values = dict(row.cells)
        values["status"] = new
        values["last update"] = today
        if note:
            clean = flatten(note)
            values["notes"] = f"{values.get('notes', '')} {clean}".strip()

        moves_section = new_section != row.section and row.section in SECTIONS
        dest_header = doc.section_header(new_section) if moves_section else row.header
        missing = _missing_columns(values, dest_header)
        if missing:
            raise TrackerError(
                f"refused {row.id}: the destination table has no column for {', '.join(missing)}; "
                "align the section headers first. Nothing changed.")

        result = TransitionResult(row, old, new, old_section, new_section, dry_run=dry_run,
                                  recovered=recovered)
        files_cell = values.get("files", "")
        txn = FileTxn(output_dir, tracker_path=doc.path, row_id=row.id, new_status=new, new_files="")
        if not keep_files:
            # Files another row still links (a re-application reuses the same
            # file names) are never moved or deleted on this row's behalf.
            shared = paths_linked_by(doc.rows(), output_dir, exclude_id=row.id)
            new_files = _plan_files(row, files_cell, new_section, old_section, output_dir,
                                    shared, txn, dry_run, result)
            if "files" in values:
                values["files"] = new_files
        txn.new_files = values.get("files", "")
        new_line = format_row(values, dest_header, row.id)
        if dry_run:
            return result

        snapshot = list(doc.lines)
        try:
            txn.execute()
            doc.stamp_ids()
            doc.replace_row(doc.get(row.id), new_line, new_section)
            doc.save()
        except BaseException as e:
            doc.lines = snapshot
            restored = txn.rollback()
            if isinstance(e, OSError):
                state = "files restored" if restored else "files NOT fully restored; see the log"
                raise TrackerError(f"could not update the tracker ({e}); nothing changed, {state}") from e
            raise
        for outcome, path in txn.finalize():
            result.files.append((outcome, path))
        return result


def _new_row_id(identity: tuple[str, ...], taken: set[str]) -> str:
    base = row_id(identity)
    cand, n = base, 1
    while cand in taken:
        n += 1
        cand = f"{base}-{n}"
    return cand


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
    output_dir: Path | None = None,
    lock_timeout: float | None = None,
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
    section = SECTION_FOR_STATUS[st]
    with tracker_lock(doc.path, lock_timeout):
        doc.check_fresh()
        if output_dir is not None and not dry_run:
            recover_pending(doc, output_dir)
        rows = doc.rows()
        probe = _parse_lines(["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS),
                              format_row(values)])[0]
        rid = _new_row_id(probe.identity(), {r.id for r in rows})
        header = doc.section_header(section)
        missing = _missing_columns({k.lower(): v for k, v in values.items()}, header)
        if missing:
            raise TrackerError(f"the ## {section} table has no column for {', '.join(missing)}; "
                               "align its header with the template first")
        line = format_row(values, header, rid)
        if dry_run:
            probe.id, probe.section = rid, section
            return probe
        doc.stamp_ids()
        doc.insert_row(section, line)
        doc.save()
        return next(r for r in doc.rows() if r.id == rid)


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
        print(f"{r.id}\t{r.section or '-'}\t{r.status}\t{r.date}\t{r.company}\t{r.role}\t{r.url}\t{r.version}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tracker.py", description="Applications tracker CLI")
    ap.add_argument("--tracker", type=Path, help="applications file (default: config.yaml applications_file)")
    ap.add_argument("--output-dir", type=Path, help="output_dir for generated files (default: config.yaml)")
    ap.add_argument("--config", type=Path, help="framework config.yaml (default: <repo>/config.yaml)")
    ap.add_argument("--lock-timeout", type=float, default=LOCK_TIMEOUT_DEFAULT,
                    help=f"seconds to wait for another writer's lock (default {LOCK_TIMEOUT_DEFAULT:g})")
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
    t.add_argument("--expect-version",
                   help="refuse unless the row is unchanged since it was reviewed (the `version` from find/--dry-run)")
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
            # Load inside the lock, so a writer that waited reads the newest file.
            with tracker_lock(tracker_path, args.lock_timeout):
                doc = TrackerDoc.load(tracker_path, create=True)
                row = add_row(doc, company=args.company, role=args.role, url=args.url,
                              status=args.status, date_applied=args.date_applied, score=args.score,
                              resume=args.resume, cover=args.cover, jd=args.jd, notes=args.notes,
                              dry_run=args.dry_run, output_dir=output_dir)
            if args.json:
                print(json.dumps(row.to_dict(), indent=2))
            else:
                verb = "would add" if args.dry_run else "added"
                print(f"{verb} {row.id} to ## {row.section}: {row.company} - {row.role} ({row.status})")
            return 0

        if args.cmd == "transition":
            if not tracker_path.exists():
                raise TrackerError(f"tracker not found: {tracker_path}")
            with tracker_lock(tracker_path, args.lock_timeout):
                doc = TrackerDoc.load(tracker_path)
                res = transition(doc, args.id, args.status, output_dir, note=args.note,
                                 expect_status=args.expect_status, expect_version=args.expect_version,
                                 keep_files=args.keep_files, dry_run=args.dry_run)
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
