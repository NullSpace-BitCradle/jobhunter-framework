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

Usage:
    python3 discovery/migrate_tracker.py             # dry run (default): prints plan
    python3 discovery/migrate_tracker.py --dry-run   # same, explicit
    python3 discovery/migrate_tracker.py --apply     # write changes to disk
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import tracker
from tracker import (
    COLUMNS, SECTIONS, SECTION_FOR_STATUS, TrackerRow,
    canonical_status, format_row, generated_file_paths, iter_tracker_rows,
    path_key, paths_linked_by, safe_delete, template_sections, to_tilde,
)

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
    if jd_path is None or "[jd](" in base:
        return base
    jd_link = f"[jd]({to_tilde(jd_path)})"
    return f"{base} / {jd_link}" if base else jd_link


def render(by_section: dict[str, list[tuple[TrackerRow, str]]], template_text: str | None = None) -> str:
    """Build the migrated tracker text from the template and the routed rows."""
    preamble, blocks = template_sections(template_text)
    out = [preamble.rstrip("\n") + "\n\n"]
    for section in SECTIONS:
        out.append(blocks[section].rstrip("\n") + "\n")
        for row, files_col in by_section[section]:
            values = {c: row.get(c) for c in COLUMNS}
            values["Status"] = canonical_status(row.status)
            values["Files"] = files_col
            out.append(format_row(values) + "\n")
        out.append("\n")
    return "".join(out).rstrip("\n") + "\n"


def plan(app_file: Path, jobs_dir: Path, output_dir: Path) -> tuple[str, list[Path], dict, list[TrackerRow]]:
    """Compute (new_text, files_to_delete, by_section, unknown_status_rows)."""
    rows = list(iter_tracker_rows(app_file))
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
        if "[jd](" not in r.files:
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
    args = ap.parse_args(argv)

    paths = tracker.resolve_paths(args.config)
    app_file = (args.tracker or paths.applications_file).expanduser()
    jobs_dir = (args.jd_dir or paths.jd_dir).expanduser()
    output_dir = (args.output_dir or paths.output_dir).expanduser()

    if not app_file.exists():
        print(f"Tracker not found at {app_file}", file=sys.stderr)
        return 2

    text = app_file.read_text(encoding="utf-8")
    new_text, to_delete, by_section, unknown = plan(app_file, jobs_dir, output_dir)

    if unknown:
        print(f"\n{len(unknown)} row(s) have an unknown status; fix them by hand, then rerun:",
              file=sys.stderr)
        for r in unknown:
            print(f"  line {r.line_no + 1}: {r.company} - {r.role}: status {r.status!r}", file=sys.stderr)
        return 2

    dry_run = not args.apply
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

    # Distinct from the `<name>.bak` that every tracker.py write refreshes, so
    # the first CLI write after a migration doesn't overwrite this copy.
    backup = app_file.with_name(app_file.name + ".pre-migrate.bak")
    backup.write_text(text, encoding="utf-8")
    app_file.write_text(new_text, encoding="utf-8")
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
