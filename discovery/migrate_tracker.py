"""
One-shot migration script for the jobhunter applications tracker.

Transforms the legacy 2-section layout (## Applications + ## Declined) into the
4-section layout (## Queued, ## In Process, ## Rejected, ## Declined), and:

1. Routes each row into the correct section based on current Status.
2. Adds `[jd](<path>)` link to the Files column where the matching JD file
   exists under jobs/.
3. Deletes resume + cover letter files for rows that land in ## Declined but
   still have generated files lying on disk. JD files are never deleted.
   Every delete is contained: the resolved path must be inside output_dir and
   end in .pdf, .tex or .txt; anything else is refused and logged.

The schema, the row parser and the delete guard come from tracker.py; the
preamble and section intros come from applications.template.md.

Designed to be idempotent: re-running on an already-migrated file is a no-op
(rows already in the correct section stay put; Files column already containing
a [jd] link is untouched).

Safety (it rewrites the whole tracker, so it refuses rather than guesses):
  * Every `|` line in the source must be accounted for: a table header, a
    separator, a parsed tracker row, or a short line of a non-tracker table.
    A row-like line the parser could not place, or a row with a value in a
    column the 4-section layout has no place for, stops the run (exit 2).
  * The rendered text is parsed back and must hold exactly the source rows
    (same ids, dates, companies, roles, URLs and notes).
  * Rows keep the ids they had before the migration (stamped as markers).
  * The write holds the tracker lock and is atomic (temp file + os.replace).
    The first backup, `<name>.pre-migrate.bak`, is never overwritten; a rerun
    on changed content writes `<name>.pre-migrate_2.bak` and so on.

Usage:
    python3 discovery/migrate_tracker.py             # dry run (default): prints plan
    python3 discovery/migrate_tracker.py --dry-run   # same, explicit
    python3 discovery/migrate_tracker.py --apply     # write changes to disk
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import fsutil
import tracker
from tracker import (
    ALL_STATUSES, COLUMNS, SECTIONS, SECTION_FOR_STATUS, TrackerError, TrackerRow,
    canonical_status, format_link, format_row, generated_file_paths, is_separator,
    iter_tracker_rows, parse_links, path_key, paths_linked_by, safe_delete, split_lines,
    split_row, template_sections, to_tilde,
)

_KNOWN_COLUMNS = frozenset(c.lower() for c in COLUMNS)

log = logging.getLogger("migrate_tracker")


def sanitize(name: str) -> str:
    """Mirror the sanitization rule /apply uses for JD filenames."""
    out = name.replace(" ", "_")
    for ch in "/:\\\"'?*<>|,()":
        out = out.replace(ch, "")
    return out


def find_jd_path(row: TrackerRow, jd_index: dict[str, Path]) -> Path | None:
    """Best-effort match of a tracker row to a JD file on disk.

    Strategy:
      1. Build expected filename from sanitized Company + Role.
      2. If direct match, return it.
      3. Otherwise do a fuzzy contains-match on Company+first-few-words-of-role.
    """
    if not row.company or not row.role:
        return None

    direct = f"Job_Description-{sanitize(row.company)}-{sanitize(row.role)}.md"
    if direct in jd_index:
        return jd_index[direct]

    co = sanitize(row.company)
    candidates = [p for fn, p in jd_index.items() if fn.startswith(f"Job_Description-{co}-")]
    if len(candidates) == 1:
        return candidates[0]

    role_tokens = sanitize(row.role).split("_")
    if role_tokens and candidates:
        for n in (4, 3, 2):
            prefix = "_".join(role_tokens[:n])
            matches = [p for fn, p in jd_index.items()
                       if fn.startswith(f"Job_Description-{co}-{prefix}")]
            if len(matches) == 1:
                return matches[0]
    return None


def build_files_column(row: TrackerRow, jd_path: Path | None) -> str:
    """Reassemble the Files cell, preserving existing links and appending a
    [jd](path) link if one is not already present."""
    base = row.files.strip()
    if jd_path is None or any(lk.label == "jd" for lk in parse_links(base)):
        return base
    jd_link = format_link("jd", to_tilde(jd_path))
    return f"{base} / {jd_link}" if base else jd_link


def render(by_section: dict[str, list[tuple[TrackerRow, str]]], template_text: str | None = None) -> str:
    """Build the migrated tracker text from the template and the routed rows.
    Each row carries its pre-migration id as a marker."""
    preamble, blocks = template_sections(template_text)
    out = [preamble.rstrip("\n") + "\n\n"]
    for section in SECTIONS:
        out.append(blocks[section].rstrip("\n") + "\n")
        for row, files_col in by_section[section]:
            values = {c: row.get(c) for c in COLUMNS}
            values["Status"] = canonical_status(row.status)
            values["Files"] = files_col
            out.append(format_row(values, row_id=row.id) + "\n")
        out.append("\n")
    return "".join(out).rstrip("\n") + "\n"


def _row_like(cells: list[str]) -> bool:
    """Would a reader take this table line for an application row?"""
    return len(cells) >= 5 or any(canonical_status(c) in ALL_STATUSES for c in cells)


def account_rows(text: str, rows: list[TrackerRow]) -> list[str]:
    """Problems that make a full rewrite unsafe. Empty list = every `|` line in
    `text` is a header, a separator, a parsed row, an empty line, or a short
    line of a non-tracker table; and no row has a value the new layout drops."""
    lines = split_lines(text)
    parsed = {r.line_no for r in rows}
    problems: list[str] = []
    for i, line in enumerate(lines):
        if not line.lstrip().startswith("|") or is_separator(line):
            continue
        if i + 1 < len(lines) and is_separator(lines[i + 1]):
            continue  # a table header
        if i in parsed:
            continue
        cells = split_row(line)
        if not any(cells):
            continue
        if _row_like(cells):
            problems.append(f"line {i + 1}: not read as a tracker row (no tracker table header above "
                            f"it?): {line.strip()[:120]}")
    for r in rows:
        extra = sorted(k for k, v in r.cells.items() if v.strip() and k not in _KNOWN_COLUMNS)
        if extra:
            problems.append(f"line {r.line_no + 1}: {r.company} - {r.role} has values in column(s) "
                            f"{', '.join(extra)} that the 4-section layout has no place for")
    return problems


def _fingerprint(r: TrackerRow) -> tuple:
    return (r.id, r.date, r.company, r.role, r.url, r.notes, r.get("Score"), r.get("Last Update"))


def verify_render(source_rows: list[TrackerRow], new_text: str) -> list[str]:
    """The rendered text must parse back to exactly the source rows."""
    after = list(iter_tracker_rows(new_text))
    want = sorted(_fingerprint(r) for r in source_rows)
    got = sorted(_fingerprint(r) for r in after)
    if want == got:
        return []
    missing = [f for f in want if f not in got]
    extra = [f for f in got if f not in want]
    return [f"rendered tracker does not match the source: {len(source_rows)} row(s) in, "
            f"{len(after)} out; missing {missing[:3]}, unexpected {extra[:3]}"]


def plan(app_file: Path, jobs_dir: Path, output_dir: Path,
         text: str | None = None) -> tuple[str, list[Path], dict, list[TrackerRow]]:
    """Compute (new_text, files_to_delete, by_section, unknown_status_rows)."""
    rows = list(iter_tracker_rows(text if text is not None else app_file))
    print(f"Parsed {len(rows)} rows from tracker")

    jd_index: dict[str, Path] = {}
    if jobs_dir.is_dir():
        for f in jobs_dir.iterdir():
            if f.is_file() and f.suffix == ".md":
                jd_index[f.name] = f
    print(f"Found {len(jd_index)} JD files under {jobs_dir}")

    by_section: dict[str, list[tuple[TrackerRow, str]]] = {s: [] for s in SECTIONS}
    unknown: list[TrackerRow] = []
    jd_added = 0
    jd_missing = 0
    for r in rows:
        target = SECTION_FOR_STATUS.get(canonical_status(r.status))
        if target is None:
            unknown.append(r)
            continue
        jd = find_jd_path(r, jd_index)
        if not any(lk.label == "jd" for lk in parse_links(r.files)):
            if jd is not None:
                jd_added += 1
            else:
                jd_missing += 1
        by_section[target].append((r, build_files_column(r, jd)))

    print(f"Adding [jd] link to {jd_added} row(s)")
    if jd_missing:
        print(f"  ({jd_missing} row(s) have no matching JD file; leaving Files unchanged)")

    # Files a non-Declined row still links (same file names reused by a
    # re-application) are kept.
    kept_rows = [r for s in SECTIONS if s != "Declined" for r, _ in by_section[s]]
    shared = paths_linked_by(kept_rows, output_dir)
    to_delete: list[Path] = []
    seen: set[str] = set()
    for r, _ in by_section["Declined"]:
        for p in generated_file_paths(r.files, output_dir):
            key = path_key(p)
            if key in shared:
                log.warning("not deleting %s: a row outside Declined links it", p)
                continue
            if key not in seen:
                seen.add(key)
                to_delete.append(p)

    return render(by_section), to_delete, by_section, unknown


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stderr)
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write changes to disk")
    mode.add_argument("--dry-run", action="store_true", help="print the plan only (the default)")
    ap.add_argument("--tracker", type=Path, help="applications file (default: config.yaml)")
    ap.add_argument("--jd-dir", type=Path, help="JD directory (default: config.yaml)")
    ap.add_argument("--output-dir", type=Path, help="output_dir (default: config.yaml)")
    ap.add_argument("--config", type=Path, help="framework config.yaml")
    ap.add_argument("--lock-timeout", type=float, default=tracker.LOCK_TIMEOUT_DEFAULT,
                    help="seconds to wait for another tracker writer")
    args = ap.parse_args(argv)

    paths = tracker.resolve_paths(args.config)
    app_file = (args.tracker or paths.applications_file).expanduser()
    jobs_dir = (args.jd_dir or paths.jd_dir).expanduser()
    output_dir = (args.output_dir or paths.output_dir).expanduser()

    if not app_file.exists():
        print(f"Tracker not found at {app_file}", file=sys.stderr)
        return 2

    if not args.apply:
        return _run(app_file, jobs_dir, output_dir, dry_run=True)
    try:
        # Read, check, back up and write under the tracker lock, so no CLI
        # write can land between the read and the rewrite.
        with tracker.tracker_lock(app_file, args.lock_timeout):
            return _run(app_file, jobs_dir, output_dir, dry_run=False)
    except TrackerError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"ERROR: could not write the migrated tracker ({e}); {app_file} was not changed",
              file=sys.stderr)
        return 2


def write_backup(app_file: Path, text: str) -> Path:
    """Save `text` as the pre-migration backup and return its path.

    The first backup, `<name>.pre-migrate.bak`, is created exclusively and is
    never overwritten. If it exists with other content, the next free
    `<name>.pre-migrate_N.bak` is used. The copy is read back before returning.
    """
    first = app_file.with_name(app_file.name + ".pre-migrate.bak")
    try:
        with open(first, "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        backup = first
    except FileExistsError:
        if first.read_text(encoding="utf-8") == text:
            return first
        backup = fsutil.write_new_text(app_file.parent, app_file.name + ".pre-migrate", text, suffix=".bak")
    if backup.read_text(encoding="utf-8") != text:
        raise OSError(f"backup {backup} does not match the tracker")
    return backup


def _run(app_file: Path, jobs_dir: Path, output_dir: Path, *, dry_run: bool) -> int:
    text = app_file.read_text(encoding="utf-8")
    new_text, to_delete, by_section, unknown = plan(app_file, jobs_dir, output_dir, text)

    if unknown:
        print(f"\n{len(unknown)} row(s) have an unknown status; fix them by hand, then rerun:",
              file=sys.stderr)
        for r in unknown:
            print(f"  line {r.line_no + 1}: {r.company} - {r.role}: status {r.status!r}", file=sys.stderr)
        return 2

    rows = list(iter_tracker_rows(text))
    problems = account_rows(text, rows) or verify_render(rows, new_text)
    if problems:
        print(f"\nRefusing to migrate: {len(problems)} problem(s). Nothing was written.", file=sys.stderr)
        for p in problems:
            print(f"  {p}", file=sys.stderr)
        return 2
    if not rows:
        print("No tracker rows found; nothing to migrate. Nothing was written.")
        return 0

    print(f"{len(to_delete)} resume/cover path(s) referenced by Declined rows")
    if dry_run:
        # Run the containment check now so refusals show up in the plan.
        for p in to_delete:
            outcome = safe_delete(p, output_dir, dry_run=True)
            if outcome != "missing":
                print(f"  {outcome}\t{p}")

    print()
    print("Section counts after migration:")
    for s in SECTIONS:
        print(f"  {s}: {len(by_section[s])} row(s)")

    if dry_run:
        print()
        print("DRY RUN - no changes written. Re-run with --apply to commit.")
        return 0

    if new_text == text:
        print(f"{app_file} is already migrated; tracker not rewritten")
    else:
        # Distinct from the `<name>.bak` that every tracker.py write refreshes,
        # so the first CLI write after a migration doesn't overwrite this copy.
        backup = write_backup(app_file, text)
        fsutil.atomic_write_text(app_file, new_text)
        print(f"Wrote {app_file} (backup at {backup})")

    deleted = refused = 0
    for p in to_delete:
        outcome = safe_delete(p, output_dir)
        if outcome == "deleted":
            deleted += 1
            print(f"  rm  {p}")
        elif outcome in ("refused", "error"):
            refused += 1
    print(f"Deleted {deleted} file(s)" + (f"; refused or failed {refused} (see log)" if refused else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
