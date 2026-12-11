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
                                 [--expect-version V] [--expect-plan P] [--dry-run]
    python tracker.py dup-check <url> <company> <role> [--json]
    python tracker.py match-sender <from-address> [--subject TEXT] [--json]

Tables follow GFM: outer pipes are optional on every line. A row with a
leading `|` belongs to the tracker table above it even after a blank line; a
row without one must follow its table directly. Fenced code blocks are never
read as rows or tables, and rows are inserted only into tables the scanner
reads. Every writer refuses while any line looks like an application row but
is not read as one (scan_lines), including a row under a tracker-like header
whose Status or URL column was renamed, so a row is never dropped or skipped
unseen. Every edit is read back before any file is touched.

Row ids are persisted in the row as a hidden `<!-- id:XXXXXXXX -->` marker at
the end of the Notes cell (stripped from `notes` on read). An unmarked row's
id is a digest of its section and every cell, so reordering rows by hand never
moves an id to another row; the first write stamps every unmarked row with
that id by inserting only the marker (every other byte of the row is kept).
`add` mints an id unique in the file. Writes splice only the cells they change,
so text they were not asked to change (quoted comments, cells under an
unlabeled header) survives exactly. `find --json` and `transition --dry-run`
print a `version` (a digest of the row's current content) and `transition
--dry-run` a `plan` (a digest of the file operations it would perform);
`--expect-version` and `--expect-plan` refuse if either changed since review.
Two rows carrying the same id are refused as ambiguous.

Writers (`add`, `transition`, migrate_tracker, update_tracker_stats) hold an
OS lock (msvcrt.locking / fcntl.flock) on the stable file `<tracker>.lock` for
the whole load-validate-fileops-save cycle. The OS releases it when the holder
exits, so no lock is ever stale; it is re-entrant for the owning thread only.
A save also refuses if the file changed on disk since it was read.

File side effects of `transition` follow the retention rule:
  * Queued -> In Process moves the resume and cover letter (.pdf/.tex/.txt) into
    `<output_dir>/applied/` and rewrites their links. Each link's .pdf/.tex/.txt
    group moves together or not at all (any destination name taken -> `exists`).
  * Any move into Declined deletes the resume and cover letter files and drops
    their links. A group that is refused, shared or fails keeps its link. The
    [jd] link and the JD file are never touched.
File operations are a transaction: a journal is written to the
tracker-scoped `<tracker>.txn/<txn>.json` (canonical paths, the output_dir,
and each changed row's before/after section, status and Files), deletes are
staged into `<output_dir>/.tracker-txn/<txn>/`, then the tracker is saved
carrying a `<!-- tracker-txn: <txn> -->` line in the same atomic write, and
only then are staged files removed and the journal last. Recovery: the marker
naming the transaction means finished; without it, rows all in their before
state mean every file is put back, rows all in their after state finish a
transaction with no staged deletes left (staged files are never unlinked
without the marker), and anything else blocks without guessing. A round-3
journal is finished by its marker, rolled back with no marker, and blocks when
another transaction's marker is there. A rename an interrupt may have cut
short is settled only by finding its file, by identity, at one end. A journal
is removed only when every file it lists is accounted for. Recovery runs under the lock at the
start of every write (migrate_tracker included), whatever --output-dir the
write was given (a journal recorded for another output_dir blocks, naming
it), re-validates every journal path and file identity before touching it,
and the write refuses while any transaction is left unsettled.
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
import threading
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


def _raw_cells(line: str) -> tuple[str, list[str], str]:
    """Split a table line into (lead, parts, tail) so that
    `lead + "|".join(parts) + tail == line` exactly.

    `lead` is the leading whitespace plus the opening pipe, if any; `tail` is
    the closing pipe plus trailing whitespace, if any; each part is one cell's
    raw text between pipes. Outer pipes are optional (`a | b` is a row).
    `\\|` and `\\\\` are escapes, never boundaries. Reading (split_row) and
    line surgery (_splice) both use this, so they always agree on the cells.
    """
    body = line.lstrip()
    lead = line[: len(line) - len(body)]
    if body.startswith("|"):
        lead += "|"
        body = body[1:]
    parts: list[str] = []
    start = i = 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body) and body[i + 1] in "|\\":
            i += 2
            continue
        if body[i] == "|":
            parts.append(body[start:i])
            start = i + 1
        i += 1
    rest = body[start:]
    if parts and not rest.strip():
        return lead, parts, "|" + rest
    return lead, parts + [rest], ""


def _unescape(raw: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(raw):
        if raw[i] == "\\" and i + 1 < len(raw) and raw[i + 1] in "|\\":
            out.append(raw[i + 1])
            i += 2
            continue
        out.append(raw[i])
        i += 1
    return "".join(out)


def split_row(line: str) -> list[str]:
    """Split a markdown table line into unescaped, stripped cells.

    `\\|` is a literal pipe inside a cell, not a column boundary, and `\\\\` is
    a literal backslash. A backslash before anything else stays as written.
    The outer pipes of `| a | b |` are optional and never produce empty cells.
    """
    lead, parts, tail = _raw_cells(line)
    if not parts or (parts == [""] and not tail):
        return []
    return [_unescape(p).strip() for p in parts]


def _has_pipe(line: str) -> bool:
    """Whether a line has an unescaped pipe, i.e. could be a table line."""
    lead, parts, tail = _raw_cells(line)
    return lead.endswith("|") or bool(tail) or len(parts) > 1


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
    values: list[str] = field(default_factory=list)  # positional values, one per header column

    def _content(self) -> str:
        return "\x1f".join(f"{n}={v}" for n, v in zip(self.header, self.values))

    @property
    def version(self) -> str:
        """Digest of the row's current content: changes when any cell changes."""
        return hashlib.sha1(f"{self.id}\x1e{self._content()}".encode("utf-8")).hexdigest()[:10]

    @property
    def unlabeled(self) -> list[tuple[int, str]]:
        """(column index, value) of non-empty cells under an unlabeled header."""
        return [(k, v) for k, (n, v) in enumerate(zip(self.header, self.values)) if not n and v]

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


def _id_index(names: list[str]) -> int:
    """Column that carries the id marker: Notes, else the last named column."""
    named = [k for k, n in enumerate(names) if n]
    notes = [k for k, n in enumerate(names) if n == "notes"]
    return notes[-1] if notes else (named[-1] if named else len(names) - 1)


def _assign_ids(rows: list[TrackerRow]) -> None:
    """Persisted ids are kept. An unmarked row's id is a digest of its section
    and every cell, so it never depends on row order: reordering rows by hand
    cannot make a reviewed id select a different row. Only rows identical in
    every cell share a digest; they get `-2`, `-3`, ... An id a marker already
    claims is skipped, so stamping one row never renumbers the others."""
    taken = {r.id for r in rows if r.persisted}
    seen: dict[str, int] = {}
    for r in rows:
        if r.persisted:
            continue
        base = row_id((r.section or "", r._content()))
        n = seen.get(base, 0) + 1
        cand = base if n == 1 else f"{base}-{n}"
        while cand in taken:
            n += 1
            cand = f"{base}-{n}"
        seen[base] = n
        taken.add(cand)
        r.id = cand


_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _row_like(cells: list[str]) -> bool:
    """Would a reader take this table line for an application row?"""
    return len(cells) >= 5 or any(canonical_status(c) in ALL_STATUSES for c in cells)


def _make_row(i: int, section: str | None, names: list[str], line: str, cells: list[str]) -> TrackerRow:
    width = len(names)
    if len(cells) > width:
        # Legacy rows with unescaped pipes in the last column (Notes).
        cells = cells[: width - 1] + [" | ".join(cells[width - 1:])]
    values = cells + [""] * (width - len(cells))
    k = _id_index(names)
    m = _ID_MARKER_RE.search(values[k])
    if m:
        values[k] = values[k][: m.start()].strip()
    named = {n: values[idx] for idx, n in enumerate(names) if n}
    return TrackerRow(line_no=i, section=section, cells=named, raw=line, id=m.group(1) if m else "",
                      header=list(names), persisted=bool(m), values=values)


@dataclass(frozen=True)
class TableLoc:
    """Where one tracker table sits: its `## Section`, the line index of its
    separator and its lowercased header. Rows are inserted at `sep + 1`."""
    section: str | None
    sep: int
    names: tuple[str, ...]


# A foreign table whose header shares this many column names with the tracker
# header is a damaged tracker table (a renamed Status or URL column), not
# someone else's table.
_TRACKER_LIKE_OVERLAP = 2


def _scan(lines: list[str]) -> tuple[list[TrackerRow], list[str], list[TableLoc]]:
    rows: list[TrackerRow] = []
    problems: list[str] = []
    tables: list[TableLoc] = []
    section: str | None = None
    names: list[str] | None = None   # the current table's header, if a tracker table
    in_table = False                  # a table header has been seen in this section
    foreign = False                   # ...and it is not an applications table
    tracker_like = False              # ...but its header looks like a damaged tracker header
    contiguous = False                # the previous line belongs to a table
    fence: str | None = None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if fence:
            if line.strip().startswith(fence):
                fence = None
            i += 1
            continue
        fm = _FENCE_RE.match(line)
        if fm:
            fence, contiguous = fm.group(1), False
            i += 1
            continue
        m = _SECTION_RE.match(line)
        if m:
            section, names, in_table, foreign, contiguous = m.group(1).strip(), None, False, False, False
            i += 1
            continue
        if not _has_pipe(line) or STATS_LINE_RE.match(line):
            contiguous = False
            i += 1
            continue
        if is_separator(line):
            i += 1
            continue
        if i + 1 < n and is_separator(lines[i + 1]):
            # A table starts with a header line followed by a separator line.
            head = split_row(line)
            lowered = {c.lower() for c in head}
            names = _header_names(head)
            foreign = names is None and not {"status", "url"} & lowered
            tracker_like = foreign and (section in SECTIONS
                                        or len(lowered & set(DEFAULT_HEADER)) >= _TRACKER_LIKE_OVERLAP)
            if names is not None:
                tables.append(TableLoc(section, i + 1, tuple(names)))
            in_table = contiguous = True
            i += 2
            continue
        cells = split_row(line)
        if not any(cells):
            i += 1
            continue
        belongs = in_table and (contiguous or line.lstrip().startswith("|"))
        if belongs and names is not None:
            rows.append(_make_row(i, section, names, line, cells))
            contiguous = True
        elif belongs and foreign and contiguous and not (tracker_like and _row_like(cells)):
            pass  # a line of someone else's table
        elif belongs and foreign and contiguous:
            problems.append(f"line {i + 1}: a row under a table header without both a Status and a URL "
                            f"column (renamed?), so the tracker cannot read it: {line.strip()[:120]}")
        elif _row_like(cells):
            problems.append(f"line {i + 1}: a row the tracker cannot read (no tracker table header "
                            f"above it, or cut off from its table by a blank line without a "
                            f"leading `|`): {line.strip()[:120]}")
        i += 1
    _assign_ids(rows)
    return rows, problems, tables


def scan_lines(lines: list[str]) -> tuple[list[TrackerRow], list[str]]:
    """Parse every tracker row in `lines` and account for every table line.

    A tracker table is a markdown table whose header has both a Status and a
    URL column. A table whose header has neither is someone else's table (the
    preamble's routing table): its lines yield no rows and are no problem,
    unless the table sits under a tracker section or its header shares two or
    more column names with the tracker header (a renamed Status or URL
    column), in which case its application-shaped rows are problems. Lines
    inside fenced code blocks are never rows or tables. Rows carry the
    `## Section` they sit under, or None when there is no heading.
    Outer pipes are optional on the header, the separator and the rows. A row
    that starts with `|` belongs to the table above it even after a blank line
    or stray text (as hand-edited trackers have it); a row without the leading
    pipe must follow the table directly, as in GFM.

    Returns (rows, problems). A problem is a line that looks like an
    application row (5+ cells, or a cell that is a status) but is not read as
    one. Writers refuse while there are problems, so no row is ever dropped or
    ignored without the user seeing it.
    """
    rows, problems, _ = _scan(lines)
    return rows, problems


def scan_tables(lines: list[str]) -> list[TableLoc]:
    """Every tracker table the row scanner reads, in file order (fenced
    examples excluded). Writers insert rows only at these locations."""
    return _scan(lines)[2]


def _parse_lines(lines: list[str]) -> list[TrackerRow]:
    return scan_lines(lines)[0]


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
    'deleted', 'would-delete', 'missing', 'refused', or 'error'. Tracker
    writes never call this: they stage deletes through FileTxn."""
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


def to_tilde(p: Path) -> str:
    """Render a path with `~` for the home dir, forward slashes for portability."""
    try:
        rel = p.resolve().relative_to(Path.home().resolve())
        return "~/" + rel.as_posix()
    except (ValueError, OSError):
        return p.as_posix()


# ---------------------------------------------------------------------------
# File transactions: stage, commit the tracker, then finalize
# ---------------------------------------------------------------------------

TXN_DIRNAME = ".tracker-txn"
JOURNAL_NAME = "journal.json"          # round-3 journals: <output_dir>/.tracker-txn/<txn>/journal.json
JOURNAL_VERSION = 2
_TXN_ID_RE = re.compile(r"^[0-9]+-[0-9a-f]+$")
# The temp file fsutil.atomic_write_json leaves when a journal write dies
# (mkstemp: prefix ".<id>.json.", suffix ".tmp"). Only these are ours to remove.
_JOURNAL_TMP_RE = re.compile(r"\.[0-9]+-[0-9a-f]+\.json\.[A-Za-z0-9_]+\.tmp")   # use fullmatch


def canonical(p: Path | str) -> Path:
    """Absolute, `~`-expanded and (where possible) resolved form of a path,
    so a journal never depends on the working directory it was written from."""
    p = Path(os.path.expanduser(str(p)))
    try:
        return p.resolve()
    except OSError:
        return Path(os.path.abspath(p))


def absolute(p: Path | str) -> Path:
    """Absolute, `~`-expanded form of a path, NOT resolved. An output_dir that
    is (or sits under) a junction or symlink keeps the name it was given, so
    relative links (`output/Resume.pdf`) are read against that name, as the
    user wrote them. Comparison, containment and journaling resolve their own
    paths (path_key, resolve_contained, canonical).

    A path containing `..` is resolved instead (canonical): os.path.abspath
    would collapse `a/link/../b` to `a/b` lexically, before POSIX follows
    `link`, naming a different directory; and keeping `..` unresolved leaves
    links that break when a directory along the way goes away. Without `..`,
    abspath only normalizes `.` and separators, so the given name survives.
    Only the part up to the LAST `..` is resolved; the names after it are kept
    as given, so `../output` still names an `output` junction or symlink."""
    q = Path(os.path.expanduser(str(p)))
    if ".." not in q.parts:
        return Path(os.path.abspath(q))
    last = max(i for i, part in enumerate(q.parts) if part == "..")
    head = canonical(Path(*q.parts[:last + 1]))
    return Path(os.path.abspath(head.joinpath(*q.parts[last + 1:])))


def journal_dir_for(tracker_path: Path) -> Path:
    """The tracker-scoped directory that holds pending transactions' journals
    (`<tracker>.txn/`), whatever output_dir each one used."""
    t = canonical(tracker_path)
    return t.with_name(t.name + ".txn")


def file_identity(path: Path) -> list[int]:
    """(inode / file index, size, mtime) of a file, not following links."""
    st = os.lstat(path)
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def _dir_refusal(d: Path, parent: Path) -> str | None:
    """Why directory `d` (meant to sit directly in `parent`) must not be used
    (a link, or resolving elsewhere), or None."""
    try:
        if _is_link_or_reparse(os.lstat(d)):
            return f"{d} is a symlink or reparse point"
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"cannot stat {d}: {e}"
    try:
        if d.resolve().parent != parent.resolve():
            return f"{d} resolves outside {parent}"
    except OSError as e:
        return f"cannot resolve {d}: {e}"
    return None


def _txn_base_refusal(output_dir: Path) -> str | None:
    """Why `<output_dir>/.tracker-txn` must not be used, or None."""
    return _dir_refusal(output_dir / TXN_DIRNAME, output_dir)


def row_evidence(row: TrackerRow) -> list[str]:
    """What a file transaction changes about a row: its section, status and
    Files cell. Journaled before and after, so recovery can tell from the
    tracker itself which side of the commit it is on."""
    return [row.section or "", canonical_status(row.status), row.files]


def evidence_for(before: list[TrackerRow], after: list[TrackerRow], ids: Iterable[str]) -> list[dict]:
    def one(rows: list[TrackerRow], rid: str) -> list[str]:
        hits = [r for r in rows if r.id == rid]
        if len(hits) != 1:
            raise TrackerError(f"row {rid} is not exactly one row; nothing changed")
        return row_evidence(hits[0])
    return [{"id": rid, "pre": one(before, rid), "post": one(after, rid)} for rid in ids]


class FileTxn:
    """Reversible file operations committed together with one tracker save.

    `delete` ops rename the file into `<output_dir>/.tracker-txn/<id>/` (same
    volume); `move` ops rename it to its destination. The journal lives next
    to the tracker, in `<tracker>.txn/<id>.json` (journal_dir_for), so every
    writer of that tracker finds it whatever output_dir it was given. It holds
    canonical (absolute, resolved) paths, the output_dir, and the before/after
    evidence of every row the transaction changes, and is written before the
    first rename and removed last.

    The commit is the tracker save itself: it carries a
    `<!-- tracker-txn: <id> -->` line (with_commit_marker) in the same atomic
    write as the row change. reconcile() settles against the tracker on disk:
    the marker naming this transaction means committed (roll forward). With
    no such marker the rows decide: every row in its before state means not
    committed (put every file back); every row in its after state finishes
    the transaction only when no staged delete is left to unlink (a hand
    edit can produce the after state, so staged files are never removed
    without the marker), otherwise it blocks; anything else is ambiguous and
    blocks, never a guess. A round-3 journal (no evidence) blocks when the
    tracker carries another transaction's marker. Every
    path in a journal is re-validated before it is touched, and every file's
    identity (inode, size, mtime) is checked against the one planned.
    """

    def __init__(self, output_dir: Path, tracker_path: Path, *, txn_id: str | None = None,
                 ops: list[dict] | None = None, evidence: list[dict] | None = None,
                 journal_path: Path | None = None):
        self.output_dir = canonical(output_dir)
        self.tracker_path = canonical(tracker_path)
        self.id = txn_id or f"{int(time.time())}-{secrets.token_hex(4)}"
        self.dir = self.output_dir / TXN_DIRNAME / self.id
        self.journal_path = journal_path or journal_dir_for(self.tracker_path) / f"{self.id}.json"
        self.ops: list[dict] = ops or []
        self.evidence: list[dict] | None = evidence   # None: a round-3 journal (marker only)
        self.started = False                          # the journal has been written
        self.done: int | None = None                  # renames this process performed (None: loaded)
        self.inflight: int | None = None              # op whose rename was called but not counted
        self.why = ""                               # why reconcile() left it pending

    @property
    def legacy(self) -> bool:
        return self.journal_path.name == JOURNAL_NAME

    # -- planning ----------------------------------------------------------
    def _planned(self, src: Path) -> bool:
        return any(path_key(Path(op["src"])) == path_key(src) for op in self.ops)

    def add_delete(self, src: Path) -> None:
        """Plan a delete of `src` (already resolved and contained)."""
        if not self._planned(src):
            self.ops.append({"kind": "delete", "src": str(canonical(src)),
                             "dst": str(self.dir / f"{len(self.ops)}-{src.name}"),
                             "ident": file_identity(src)})

    def add_move(self, src: Path, dst: Path) -> None:
        if not self._planned(src):
            self.ops.append({"kind": "move", "src": str(canonical(src)), "dst": str(canonical(dst)),
                             "ident": file_identity(src)})

    def plan_key(self) -> list:
        """What a reviewer approved: each op's kind, source, destination (for
        moves) and file identity. Staging names (random) are left out."""
        return sorted([op["kind"], os.path.normcase(op["src"]),
                       os.path.normcase(op["dst"]) if op["kind"] == "move" else "", op["ident"]]
                      for op in self.ops)

    # -- journal -----------------------------------------------------------
    @classmethod
    def load(cls, journal: Path) -> "FileTxn":
        """Read a journal: `<tracker>.txn/<id>.json`, or a round-3
        `<output_dir>/.tracker-txn/<id>/journal.json`. Raises ValueError (or
        KeyError/TypeError) on anything malformed, including a relative path:
        a journal whose paths depend on a working directory cannot say where
        its files are."""
        data = json.loads(journal.read_text(encoding="utf-8"))
        txn = str(data["txn"])
        if not _TXN_ID_RE.match(txn):
            raise ValueError(f"bad transaction id {txn!r}")
        legacy = journal.name == JOURNAL_NAME
        if legacy:
            if txn != journal.parent.name:
                raise ValueError(f"journal names transaction {txn!r}, not {journal.parent.name!r}")
            output_dir = journal.parent.parent.parent
            evidence = None
        else:
            if txn != journal.stem:
                raise ValueError(f"journal names transaction {txn!r}, not {journal.stem!r}")
            if data.get("version") != JOURNAL_VERSION:
                raise ValueError(f"unknown journal version {data.get('version')!r}")
            output_dir = Path(str(data["output_dir"]))
            evidence = list(data["evidence"])
            for ev in evidence:
                if not (isinstance(ev["id"], str) and isinstance(ev["pre"], list)
                        and isinstance(ev["post"], list)):
                    raise ValueError(f"bad evidence {ev!r}")
        tracker_path = Path(str(data["tracker"]))
        ops = list(data["ops"])
        for op in ops:
            if op["kind"] not in ("delete", "move") or not isinstance(op["ident"], list):
                raise ValueError(f"bad op {op!r}")
            for end in (op["src"], op["dst"]):
                if not Path(str(end)).is_absolute():
                    raise ValueError(f"relative path {end!r} in journal")
        for p in (output_dir, tracker_path):
            if not p.is_absolute():
                raise ValueError(f"relative path {str(p)!r} in journal")
        txn_obj = cls(output_dir, tracker_path, txn_id=txn, ops=ops, evidence=evidence,
                      journal_path=journal)
        txn_obj.started = True
        return txn_obj

    def _write_journal(self) -> None:
        reg = self.journal_path.parent
        refusal = _dir_refusal(reg, self.tracker_path.parent)
        if refusal:
            raise TrackerError(f"{refusal}; nothing changed")
        others = [p for p in reg.glob("*.json") if p.name != self.journal_path.name] if reg.is_dir() else []
        if others:
            raise TrackerError("another file transaction on this tracker is pending ("
                               + ", ".join(str(p) for p in others)
                               + "); nothing changed. Run any tracker write to settle it first.")
        reg.mkdir(parents=True, exist_ok=True)
        fsutil.atomic_write_json(self.journal_path, {
            "version": JOURNAL_VERSION, "txn": self.id, "tracker": str(self.tracker_path),
            "output_dir": str(self.output_dir), "ops": self.ops, "evidence": self.evidence or []})
        self.started = True

    def _cleanup(self) -> None:
        """Remove the staging directory, then the journal (last: it is the
        only record of the transaction)."""
        if self.legacy:
            try:
                self.journal_path.unlink()
            except FileNotFoundError:
                pass
        for d in (self.dir, self.dir.parent):
            try:
                d.rmdir()
            except OSError:
                pass
        if not self.legacy:
            try:
                self.journal_path.unlink()
            except FileNotFoundError:
                pass
            try:
                self.journal_path.parent.rmdir()
            except OSError:
                pass

    # -- validation --------------------------------------------------------
    def _staged_ok(self, staged: Path) -> bool:
        """A staged delete sits directly in this transaction's directory."""
        try:
            return path_key(staged.resolve().parent) == path_key(self.dir)
        except OSError:
            return False

    def _check_end(self, path: Path, op: dict, *, staged: bool, must_exist: bool) -> str | None:
        """Re-validate one end of an op before acting on it. Journal paths
        are never trusted: a journal can be edited, and a directory swapped."""
        if staged:
            if not self._staged_ok(path):
                return "staged file is not inside its transaction directory"
        else:
            now, reason = resolve_contained(path, self.output_dir)
            if reason or os.path.normcase(str(now)) != os.path.normcase(str(path)):
                return reason or "path now resolves elsewhere"
        if must_exist:
            try:
                st = os.lstat(path)
            except OSError as e:
                return f"cannot stat: {e}"
            if _is_link_or_reparse(st) or not stat.S_ISREG(st.st_mode):
                return "not a regular file"
            if path.suffix.lower() not in ALLOWED_FILE_EXTENSIONS:
                return "extension not allowed"
            if [st.st_ino, st.st_size, st.st_mtime_ns] != op["ident"]:
                return "file changed since it was planned"
        return None

    # -- execution ---------------------------------------------------------
    def execute(self) -> None:
        """Write the journal, then perform every rename, re-validating each
        source (path and identity) and destination at operation time. Raises
        on the first failure; the caller reconciles. Refuses while another
        transaction on this tracker is pending, so a commit marker is never
        replaced before the transaction it names is settled."""
        if not self.ops:
            return
        if any(op["kind"] == "delete" for op in self.ops):
            refusal = _txn_base_refusal(self.output_dir)
            if refusal:
                raise TrackerError(f"{refusal}; nothing changed")
        self._write_journal()
        self.done = 0
        for op in self.ops:
            src, dst = Path(op["src"]), Path(op["dst"])
            reason = self._check_end(src, op, staged=False, must_exist=True)
            if not reason:
                reason = self._check_end(dst, op, staged=op["kind"] == "delete", must_exist=False)
            if not reason and os.path.lexists(dst):
                reason = "destination exists"
            if reason:
                raise TrackerError(f"{src} could not be {op['kind']}d: {reason}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            # From here until `done` advances the rename may or may not have
            # happened (an interrupt can land right after it): rollback()
            # checks this op at both ends instead of assuming either.
            self.inflight = self.done
            _rename_noclobber(src, dst)
            self.done += 1
            self.inflight = None

    def rollback(self) -> bool:
        """Put every file back where it was. True if every file is accounted
        for at its original path (the journal is then removed); False leaves
        the journal for recovery. An op this process never called rename for
        is accounted for wherever its file is. The op whose rename was in
        flight is uncertain: it is settled only if its file is found, by
        identity, still at its source or at its destination. After a crash
        nothing is known, so every file must be found at one end."""
        ok = True
        for k in reversed(range(len(self.ops))):
            op = self.ops[k]
            src, dst = Path(op["src"]), Path(op["dst"])
            if self.done is not None and k >= self.done:
                if k != self.inflight:
                    continue  # rename never called by this process
                if self._check_end(src, op, staged=False, must_exist=True) is None:
                    continue  # the planned file is still at its source: the rename did not happen
                if not os.path.lexists(dst) or self._check_end(
                        dst, op, staged=op["kind"] == "delete", must_exist=True):
                    ok = False
                    self.why = (f"{src}: an interrupted rename left the planned file at neither "
                                f"{src} nor {dst}")
                    log.error("cannot account for %s by identity at either end", src)
                    continue
            if not os.path.lexists(dst):
                if os.path.lexists(src):
                    continue  # never moved, or already put back
                ok = False
                self.why = f"{src} is neither at its original path nor at {dst}"
                log.error("cannot account for %s: it is neither there nor at %s", src, dst)
                continue
            reason = (self._check_end(dst, op, staged=op["kind"] == "delete", must_exist=True)
                      or self._check_end(src, op, staged=False, must_exist=False))
            if not reason and os.path.lexists(src):
                reason = "both it and the original path exist"
            if reason:
                ok = False
                self.why = f"{src} could not be restored from {dst}: {reason}"
                log.error("REFUSED restore of %s from %s: %s", src, dst, reason)
                continue
            try:
                src.parent.mkdir(parents=True, exist_ok=True)
                _rename_noclobber(dst, src)
            except OSError as e:
                ok = False
                self.why = f"{src} could not be restored from {dst}: {e}"
                log.error("could not restore %s from %s: %s", src, dst, e)
        if ok:
            self._cleanup()
        return ok

    def finalize(self) -> list[tuple[str, str]]:
        """After the commit: remove staged deletes, each re-checked (inside
        this transaction's directory, a regular allowlisted file, the planned
        identity). Returns ("error", original path) for each one left."""
        errors: list[tuple[str, str]] = []
        for op in self.ops:
            if op["kind"] != "delete":
                continue
            staged = Path(op["dst"])
            if not os.path.lexists(staged):
                continue
            reason = self._check_end(staged, op, staged=True, must_exist=True)
            if reason:
                log.error("REFUSED final delete of staged %s: %s", staged, reason)
                errors.append(("error", op["src"]))
                continue
            try:
                staged.unlink()
            except OSError as e:
                log.error("could not remove staged %s: %s (kept; retried on next write)", staged, e)
                errors.append(("error", op["src"]))
        if errors:
            self.why = "staged files could not be removed (see the log)"
        else:
            self._cleanup()
        return errors

    def _evidence_state(self, lines: list[str]) -> str:
        """'post' if every row this transaction changed is in its after
        state, 'pre' if every one is in its before state, else 'ambiguous'."""
        if not self.evidence:
            return "ambiguous"
        rows = scan_lines(lines)[0]
        states: set[str] = set()
        for ev in self.evidence:
            hits = [r for r in rows if r.id == ev["id"]]
            if len(hits) != 1:
                return "ambiguous"
            now = row_evidence(hits[0])
            if now == ev["post"] and now != ev["pre"]:
                states.add("post")
            elif now == ev["pre"] and now != ev["post"]:
                states.add("pre")
            else:
                return "ambiguous"
        return states.pop() if len(states) == 1 else "ambiguous"

    def reconcile(self) -> str:
        """Settle this transaction against the tracker on disk: 'finished'
        (committed, staged deletes removed), 'rolled back' (not committed,
        files restored) or 'pending' (left for the next run; `why` says why)."""
        try:
            text = self.tracker_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        except (OSError, ValueError) as e:
            self.why = f"cannot read the tracker: {e}"
            return "pending"
        lines = split_lines(text)
        marker = commit_marker(lines)
        if marker == self.id:
            return "pending" if self.finalize() else "finished"
        if self.evidence is None:   # a round-3 journal: the marker alone decides
            if marker is not None:
                # Another transaction's marker replaced this one's (a newer
                # version wrote with a different --output-dir): it may have
                # committed, so nothing is rolled back on a guess.
                self.why = (f"the tracker's commit marker names transaction {marker}, not this "
                            "older-format one, so it is unknown whether it committed; nothing was "
                            "guessed. The journal lists every file (src = original path, dst = where "
                            "it went): put the files where the tracker row says they are, then "
                            "delete the transaction directory")
                log.error("transaction %s: %s", self.id, self.why)
                return "pending"
            return "rolled back" if self.rollback() else "pending"
        state = self._evidence_state(lines)
        if state == "post":
            staged = [op["dst"] for op in self.ops
                      if op["kind"] == "delete" and os.path.lexists(op["dst"])]
            if staged:
                # Row fields can be typed by hand; only the marker is durable
                # evidence of a commit, so staged files are never unlinked
                # without it.
                self.why = ("the tracker's commit marker for this transaction is missing; its rows "
                            "show the change, but a hand edit can do that too, so the staged files "
                            "were kept: " + ", ".join(staged) + ". Delete them and then the journal "
                            "if the change is wanted; otherwise move each back to its src (listed in "
                            "the journal) and delete the journal")
                log.error("transaction %s: %s", self.id, self.why)
                return "pending"
            log.warning("the tracker's commit marker for transaction %s is missing, but every row "
                        "it changed shows the change and it has no staged deletes: finishing it",
                        self.id)
            return "pending" if self.finalize() else "finished"
        if state == "pre":
            return "rolled back" if self.rollback() else "pending"
        self.why = ("the tracker's commit marker for this transaction is missing and its rows "
                    "match neither the state before nor the state after it (edited by hand?), so "
                    "it is unknown whether it committed; nothing was guessed. The journal lists "
                    "every file (src = original path, dst = where it went): put the files where "
                    "the tracker row says they are, then delete the journal")
        log.error("transaction %s: %s", self.id, self.why)
        return "pending"


def _clear_unstarted(d: Path) -> bool:
    """Remove a round-3 transaction directory that a crash left before its
    journal was written (empty, or holding only the journal's temp file)."""
    try:
        entries = list(d.iterdir())
        if any(not (e.name.startswith(f".{JOURNAL_NAME}.") and e.name.endswith(".tmp")) for e in entries):
            return False
        for e in entries:
            e.unlink()
        d.rmdir()
        return True
    except OSError:
        return False


def _settle(txn: FileTxn, where: Path, msgs: list[str], left: list[str]) -> None:
    outcome = txn.reconcile()
    if outcome == "pending":
        left.append(f"{where}: could not be finished or rolled back: {txn.why or 'see the log above'}")
    else:
        msgs.append(f"{outcome} an interrupted file transaction ({txn.id})")


def recover_pending(doc: "TrackerDoc", output_dir: Path) -> list[str]:
    """Settle file transactions an interrupted run left behind, before any
    writer edits the tracker.

    Every journal in the tracker's own `<tracker>.txn/` is reconciled
    (FileTxn.reconcile), whatever output_dir this run was given; a journal
    recorded for another output_dir blocks, naming it, rather than being
    judged with paths contained in a different root. Then
    `<output_dir>/.tracker-txn/` is checked: a round-3 journal for this
    tracker is reconciled, and staged files no journal owns block.

    Raises TrackerError if anything is left unsettled: no writer proceeds over
    an unsettled transaction, so at most one transaction is ever pending.
    Returns log messages.
    """
    out = canonical(output_dir)
    trk = canonical(doc.path)
    msgs: list[str] = []
    left: list[str] = []
    owned: set[str] = set()

    reg = journal_dir_for(trk)
    if os.path.lexists(reg):
        refusal = _dir_refusal(reg, trk.parent)
        if refusal:
            raise TrackerError(f"{refusal}; nothing changed. Remove it by hand.")
        for f in sorted(reg.iterdir()):
            if _JOURNAL_TMP_RE.fullmatch(f.name):
                try:   # a journal write that never completed: no file was touched yet
                    f.unlink()
                except OSError as e:
                    left.append(f"{f}: {e}")
                continue
            if f.suffix != ".json" or not f.is_file():
                left.append(f"{f}: not a transaction journal")
                continue
            try:
                txn = FileTxn.load(f)
            except (OSError, ValueError, KeyError, TypeError) as e:
                left.append(f"{f}: unreadable journal ({e})")
                continue
            owned.add(txn.id)
            if path_key(txn.tracker_path) != path_key(trk):
                left.append(f"{f}: journal names another tracker ({txn.tracker_path})")
                continue
            if path_key(txn.output_dir) != path_key(out):
                left.append(f"{f}: an interrupted transaction in output_dir {txn.output_dir}; rerun "
                            f"this command with --output-dir {txn.output_dir} to settle it")
                continue
            _settle(txn, f, msgs, left)
        try:
            reg.rmdir()
        except OSError:
            pass

    base = out / TXN_DIRNAME
    if os.path.lexists(base):
        refusal = _txn_base_refusal(out)
        if refusal:
            raise TrackerError(f"{refusal}; nothing changed. Remove it by hand.")
        for d in sorted(base.iterdir()):
            try:
                if _is_link_or_reparse(os.lstat(d)):
                    left.append(f"{d}: a symlink or reparse point")
                    continue
            except OSError as e:
                left.append(f"{d}: {e}")
                continue
            if not d.is_dir() or d.name in owned:
                continue
            journal = d / JOURNAL_NAME
            if not journal.exists():
                if not _clear_unstarted(d):
                    left.append(f"{d}: staged files that no journal of this tracker accounts for")
                continue
            try:
                txn = FileTxn.load(journal)
            except (OSError, ValueError, KeyError, TypeError) as e:
                left.append(f"{d}: unreadable journal ({e})")
                continue
            if path_key(txn.tracker_path) != path_key(trk):
                continue   # another tracker's round-3 transaction
            _settle(txn, d, msgs, left)
        try:
            base.rmdir()
        except OSError:
            pass

    for m in msgs:
        log.warning("%s", m)
    if left:
        raise TrackerError("an earlier tracker command left file changes that could not be settled; "
                           "nothing changed. Check these by hand, then move them aside:\n  "
                           + "\n  ".join(left))
    return msgs


# ---------------------------------------------------------------------------
# Locking: one writer at a time across processes and threads
# ---------------------------------------------------------------------------

LOCK_TIMEOUT_DEFAULT = 15.0


@dataclass
class _PathLock:
    mutex: threading.RLock = field(default_factory=threading.RLock)
    depth: int = 0
    fd: int | None = None


_lock_registry: dict[str, _PathLock] = {}
_lock_registry_guard = threading.Lock()


def lock_path_for(tracker_path: Path) -> Path:
    return tracker_path.with_name(tracker_path.name + ".lock")


def _os_trylock(fd: int) -> bool:
    """Take the OS lock on byte 0 of the lock file without blocking."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:  # haven't verified on POSIX in this environment (Windows-only test runs)
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _os_unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass  # closing the descriptor releases it as well
    finally:
        os.close(fd)


@contextmanager
def tracker_lock(tracker_path: Path, timeout: float | None = None):
    """Hold the writer lock for `tracker_path` for the body.

    The lock is an OS byte-range lock (msvcrt.locking on Windows,
    fcntl.flock elsewhere) on the stable file `<tracker>.lock`. The OS drops
    it when the holder exits or dies, so there is nothing stale to break, and
    the file itself is never deleted. Re-entrant for the owning thread only;
    another thread or process waits up to `timeout` seconds and then gets a
    TrackerError.
    """
    lock = lock_path_for(Path(tracker_path))
    key = os.path.normcase(os.path.abspath(lock))
    with _lock_registry_guard:
        held = _lock_registry.setdefault(key, _PathLock())
    wait = LOCK_TIMEOUT_DEFAULT if timeout is None else max(timeout, 0.0)
    deadline = time.monotonic() + wait
    busy = (f"tracker is locked by another writer ({lock}); nothing changed. "
            "Retry when the other tracker command has finished.")
    if not (held.mutex.acquire(timeout=wait) if wait > 0 else held.mutex.acquire(blocking=False)):
        raise TrackerError(busy)
    try:
        if held.depth == 0:
            lock.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
            except OSError as e:
                raise TrackerError(f"cannot open the tracker lock {lock}: {e}; nothing changed") from None
            while not _os_trylock(fd):
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise TrackerError(busy)
                time.sleep(0.02 + random.random() * 0.08)
            held.fd = fd
        held.depth += 1
        try:
            yield
        finally:
            held.depth -= 1
            if held.depth == 0 and held.fd is not None:
                fd, held.fd = held.fd, None
                _os_unlock(fd)
    finally:
        held.mutex.release()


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


def strip_markers(text: str) -> str:
    """Remove id-marker-like comments from NEW input (add values, --note), so
    text taken from a JD or an email can never plant or hide a row id.
    Existing cell text is never filtered: writes keep it exactly."""
    return _ANY_MARKER_RE.sub("", text or "").strip()


def format_row(values: dict[str, str], header: Iterable[str] | None = None,
               row_id: str | None = None) -> str:
    """One table line in `header`'s column order (default: COLUMNS). Keys of
    `values` match column names case-insensitively. With `row_id`, the hidden
    id marker ends the Notes cell (or the last cell if there is no Notes);
    only that trailing marker is ever read as the row's id."""
    names = list(header) if header is not None else list(DEFAULT_HEADER)
    vals = {k.lower(): (v or "").strip() for k, v in values.items()}
    cells = [escape_cell(vals.get(n, "")) if n else "" for n in names]
    if row_id:
        idx = _id_index(names)
        marker = f"<!-- id:{row_id} -->"
        cells[idx] = f"{cells[idx]} {marker}" if cells[idx] else marker
    return "| " + " | ".join(cells) + " |"


def _splice(line: str, names: list[str], updates: dict[str, str], row_id: str) -> str:
    """`line` with the cells named in `updates` replaced and the id marker set.
    Every other cell keeps its exact text, so a write never re-serializes (and
    never loses) content it was not asked to change."""
    lead, parts, tail = _raw_cells(line)
    width = len(names)
    if len(parts) > width:
        parts = parts[: width - 1] + ["|".join(parts[width - 1:])]
    pos = {n: k for k, n in enumerate(names) if n}
    k_id = _id_index(names)
    need = max([pos[n] for n in updates] + [k_id])
    parts += [" "] * (need + 1 - len(parts))
    for n, v in updates.items():
        parts[pos[n]] = f" {escape_cell(v)} "
    # The marker goes right after the cell's text; the cell's own padding
    # stays after it, so an aligned table stays aligned byte for byte.
    cell = parts[k_id]
    pad = cell[len(cell.rstrip()):]
    m = _ID_MARKER_RE.search(cell)
    body = (cell[: m.start()] if m else cell).rstrip()
    parts[k_id] = f"{body} <!-- id:{row_id} -->{pad}"
    return lead + "|".join(parts) + tail


def _missing_columns(values: dict[str, str], header: list[str]) -> list[str]:
    """Columns with a value that `header` has no place for."""
    return [k for k, v in values.items() if (v or "").strip() and k not in header]


def rewrite_row(row: TrackerRow, dest: list[str], updates: dict[str, str], row_id: str) -> str:
    """The row's line for a table with header `dest`, with `updates` (keyed by
    lowercased column name) applied and its id marker set.

    Under the row's own header the line is spliced: cells not changed keep
    their exact text, including text under unlabeled columns. Under another
    header the row is rebuilt by column name, and refused (TrackerError) if a
    value would be lost: a named column `dest` lacks, or any text under an
    unlabeled column."""
    same = dest == row.header
    values = dict(updates) if same else {**row.cells, **updates}
    lost = _missing_columns(values, dest)
    if not same:
        lost += [f"column {k + 1} (no header name)" for k, _ in row.unlabeled]
    if lost:
        raise TrackerError(
            f"refused {row.id}: the destination table has no place for "
            f"{', '.join(lost)}; align the section headers first. Nothing changed.")
    if same:
        changed = {n: v for n, v in updates.items() if row.cells.get(n, "") != v}
        return _splice(row.raw, dest, changed, row_id)
    return format_row(values, dest, row_id)


# The tracker side of a file transaction's commit (see FileTxn): the id of the
# last transaction whose tracker save completed. It is written in the same
# atomic save as the row change, so "marker == journal id" means committed.
_COMMIT_RE = re.compile(r"^<!--\s*tracker-txn:\s*([0-9]+-[0-9a-f]+)\b.*-->\s*$")


def commit_marker(lines: list[str]) -> str | None:
    for line in reversed(lines):
        m = _COMMIT_RE.match(line)
        if m:
            return m.group(1)
    return None


def with_commit_marker(lines: list[str], txn_id: str) -> list[str]:
    """`lines` with one commit-marker line, naming `txn_id`, as the last line."""
    out = [ln for ln in lines if not _COMMIT_RE.match(ln)]
    while out and not out[-1].strip():
        out.pop()
    return out + ["", f"<!-- tracker-txn: {txn_id} (last file transaction; kept by tracker.py, "
                      "do not edit) -->"]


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

    def check_accounted(self) -> None:
        """Refuse (TrackerError) while any line looks like a row the parser
        does not read: a write must never act on a tracker it half-reads."""
        problems = scan_lines(self.lines)[1]
        if problems:
            raise TrackerError(f"{self.path} has {len(problems)} line(s) that look like application rows "
                               "but are not read as tracker rows; nothing changed. Fix them by hand "
                               "(add the leading `|`, or move them under a table header with Status and "
                               "URL columns):\n  " + "\n  ".join(problems))

    def set_commit_marker(self, txn_id: str) -> None:
        self.lines = with_commit_marker(self.lines, txn_id)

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
        """Write each unmarked row's current id into it, so ids never shift
        once a row has been written. Only the marker is inserted; every cell
        keeps its exact text. Run before any other edit."""
        for r in self.rows():
            if not r.persisted:
                self.lines[r.line_no] = _splice(r.raw, r.header, {}, r.id)

    def _section_table(self, section: str) -> tuple[int, list[str]] | None:
        """(line index right after the section's first tracker table separator,
        header), from the row scanner, so a table inside a fenced example is
        never a target."""
        for t in scan_tables(self.lines):
            if t.section == section:
                return t.sep + 1, list(t.names)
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
    plan: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.row.id, "version": self.row.version, "plan": self.plan,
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


def _plan_files(files_cell: str, new_section: str, old_section: str | None, output_dir: Path,
                shared: set[str], txn: FileTxn, dry_run: bool,
                outcomes: list[tuple[str, str]]) -> str:
    """Plan the retention-rule file ops for one row into `txn`, append an
    (outcome, path) per file to `outcomes`, and return the new Files cell.
    Each link's artifact group is handled as a unit: every member passes, or
    the whole group is left in place and keeps its link."""
    declining = new_section == "Declined"
    submitting = old_section == "Queued" and new_section == "In Process"
    if not (declining or submitting):
        return files_cell
    links = parse_links(files_cell)
    if not links:
        return files_cell
    verb = "delete" if declining else "move"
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
                outcomes.append(("shared", str(m)))
            new_links.append(lk)
            continue
        if not existing:
            # Nothing on disk: a declined row drops the dead link; a submitted
            # row keeps it as written.
            if declining:
                reason = _lexical_refusal(target, output_dir)
                if reason:
                    log.warning("REFUSED %s %s: %s", verb, target, reason)
                    outcomes.append(("refused", str(target)))
                    new_links.append(lk)
                continue
            new_links.append(lk)
            continue
        resolved: list[Path] = []
        refused = False
        for m in existing:
            rp, reason = resolve_contained(m, output_dir)
            if reason:
                log.warning("REFUSED %s %s: %s", verb, m, reason)
                outcomes.append(("refused", str(m)))
                refused = True
            else:
                resolved.append(rp)
        if refused:
            new_links.append(lk)
            continue
        if declining:
            for m, rp in zip(existing, resolved):
                txn.add_delete(rp)
                outcomes.append(("would-delete" if dry_run else "deleted", str(m)))
            continue
        # Submitting: move the group into applied/ only if every destination
        # name (for all three extensions) is free.
        try:
            already = target.resolve().parent == applied_dir.resolve()
        except OSError:
            already = False
        if already:
            for m in existing:
                outcomes.append(("already", str(m)))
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
                outcomes.append(("exists" if taken else "refused", str(m)))
            new_links.append(lk)
            continue
        for m, rp, dp in zip(existing, resolved, dests):
            txn.add_move(rp, dp)
            outcomes.append(("would-move" if dry_run else "moved", str(m)))
        new_links.append((lk.label, to_tilde(applied_dir / target.name)))
    return build_files_cell(new_links)


def _prepare_write(doc: TrackerDoc, output_dir: Path, dry_run: bool) -> list[str]:
    """What every writer does under the lock before it edits the tracker:
    refuse a stale snapshot, refuse a tracker with rows it cannot read, and
    settle file transactions an interrupted run left (a dry run changes
    nothing, so it leaves them for the next real write)."""
    doc.check_fresh()
    doc.check_accounted()
    return [] if dry_run else recover_pending(doc, output_dir)


def _verify_edit(lines: list[str], before: list[TrackerRow], target_id: str, section: str | None,
                 line: str, added: bool) -> list[TrackerRow]:
    """Read the edited tracker back before anything is staged: every row the
    file had is still read (plus the added one), no line became unaccounted,
    and the target row is read exactly once, in `section`, as `line`.
    Returns the rows; raises TrackerError (nothing changed) otherwise."""
    after, problems = scan_lines(lines)
    want = sorted([r.id for r in before] + ([target_id] if added else []))
    hits = [r for r in after if r.id == target_id]
    if problems or sorted(r.id for r in after) != want or len(hits) != 1 \
            or hits[0].section != section or hits[0].raw != line:
        raise TrackerError(f"the edited tracker does not read back as intended (row {target_id} "
                           f"should be in ## {section}); nothing changed. Is a section heading or "
                           "table inside an unclosed code fence, or duplicated?")
    return after


def _commit(doc: TrackerDoc, txn: FileTxn, edit, *, target_id: str, section: str | None, line: str,
            added: bool = False) -> list[tuple[str, str]]:
    """Apply `edit` to the document, read it back (_verify_edit), run the file
    ops, and save, as one transaction: the journal records the target row's
    before/after evidence and the save carries the transaction's commit
    marker, so any failure is settled by FileTxn.reconcile() against what
    reached the disk (committed: roll forward; not committed: files and
    document restored). Returns finalize() outcomes."""
    snapshot = list(doc.lines)
    before = scan_lines(snapshot)[0]
    try:
        edit()
        if txn.ops:
            doc.set_commit_marker(txn.id)
        after = _verify_edit(doc.lines, before, target_id, section, line, added)
        if txn.ops:
            txn.evidence = evidence_for(before, after, [target_id])
        txn.execute()
        doc.save()
    except BaseException as e:
        outcome = txn.reconcile() if txn.started else "rolled back"
        if outcome != "finished":
            doc.lines = snapshot
        if isinstance(e, OSError):
            state = {"finished": "the tracker WAS updated",
                     "rolled back": "nothing changed, files restored",
                     "pending": "files NOT fully restored; the next write retries (see the log)"}[outcome]
            raise TrackerError(f"could not update the tracker ({e}); {state}") from e
        raise
    return txn.finalize()


def transition(
    doc: TrackerDoc,
    rid: str,
    new_status: str,
    output_dir: Path,
    *,
    note: str | None = None,
    expect_status: str | None = None,
    expect_version: str | None = None,
    expect_plan: str | None = None,
    today: str | None = None,
    keep_files: bool = False,
    dry_run: bool = False,
    lock_timeout: float | None = None,
) -> TransitionResult:
    """Change one row's status under the tracker lock.

    Order: lock; check the snapshot is current and every row is readable;
    settle leftover file transactions; validate; plan file ops; then stage
    them and save with the commit marker (_commit); finalize. `expect_plan`
    binds a confirmation to the exact file ops a dry run showed.
    """
    output_dir = absolute(output_dir)
    with tracker_lock(doc.path, lock_timeout):
        recovered = _prepare_write(doc, output_dir, dry_run)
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
        updates = {"status": new, "last update": today or date.today().isoformat()}
        clean = strip_markers(flatten(note or ""))
        if clean:
            updates["notes"] = f"{row.notes} {clean}".strip()
        moves_section = new_section != row.section and row.section in SECTIONS
        dest_header = doc.section_header(new_section) if moves_section else row.header

        result = TransitionResult(row, old, new, old_section, new_section, dry_run=dry_run,
                                  recovered=recovered)
        txn = FileTxn(output_dir, doc.path)
        if not keep_files and "files" in row.cells:
            # Files another row still links (a re-application reuses the same
            # file names) are never moved or deleted on this row's behalf.
            shared = paths_linked_by(doc.rows(), output_dir, exclude_id=row.id)
            new_files = _plan_files(row.files, new_section, old_section, output_dir,
                                    shared, txn, dry_run, result.files)
            if new_files != row.files:
                updates["files"] = new_files
        new_line = rewrite_row(row, dest_header, updates, row.id)  # refuses before any file op
        result.plan = hashlib.sha1(json.dumps(
            [row.id, row.version, new, txn.plan_key()]).encode("utf-8")).hexdigest()[:10]
        if expect_plan and expect_plan != result.plan:
            raise TrackerError(f"the file changes for {row.id} differ from the reviewed plan (plan "
                               f"{result.plan}, expected {expect_plan}); nothing changed. Run --dry-run "
                               "again and review it.")
        if dry_run:
            return result

        def edit() -> None:
            doc.stamp_ids()
            doc.replace_row(doc.get(row.id), new_line, new_section)

        result.files += _commit(doc, txn, edit, target_id=row.id,
                                section=new_section if moves_section else row.section, line=new_line)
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
    output_dir: Path,
    status: str = "queued",
    date_applied: str | None = None,
    score: str = "",
    resume: str | None = None,
    cover: str | None = None,
    jd: str | None = None,
    notes: str = "",
    dry_run: bool = False,
    lock_timeout: float | None = None,
) -> TrackerRow:
    st = canonical_status(status)
    if st not in SECTION_FOR_STATUS:
        raise TrackerError(f"unknown status {status!r} (valid: {', '.join(STATUSES)})")
    company, role, url, score, notes = (strip_markers(v) for v in (company, role, url, score, notes))
    if not company or not role:
        raise TrackerError("company and role are required")
    today = date.today().isoformat()
    links = [(label, to_tilde(Path(os.path.expanduser(p))))
             for label, p in (("resume", resume), ("cover", cover), ("jd", jd)) if p]
    values = {
        "Date Applied": strip_markers(date_applied or today),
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
    output_dir = absolute(output_dir)
    with tracker_lock(doc.path, lock_timeout):
        _prepare_write(doc, output_dir, dry_run)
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

        def edit() -> None:
            doc.stamp_ids()
            doc.insert_row(section, line)

        _commit(doc, FileTxn(output_dir, doc.path), edit, target_id=rid, section=section, line=line,
                added=True)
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
    t.add_argument("--expect-plan",
                   help="refuse unless the file changes match the reviewed plan (the `plan` from --dry-run)")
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
    # Absolute paths: a journal written now must still name the same files
    # when the next command runs from another working directory. output_dir
    # is not resolved, so relative links are read against the name given.
    tracker_path = canonical(args.tracker or paths.applications_file)
    output_dir = absolute(args.output_dir or paths.output_dir)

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
                                 expect_plan=args.expect_plan, keep_files=args.keep_files,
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
                if args.dry_run:
                    print(f"  version\t{res.row.version}\n  plan\t{res.plan}")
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
