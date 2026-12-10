"""
One-shot migration script for the jobhunter applications tracker.

Transforms the legacy 2-section layout (## Applications + ## Declined) into the
4-section layout (## Queued, ## In Process, ## Rejected, ## Declined), and:

1. Routes each row into the correct section based on current Status.
2. Adds `[jd](<path>)` link to the Files column where the matching JD file
   exists under jobs/.
3. Deletes nothing unless `--delete-declined-files` is given. A Declined row
   that still has generated files may have kept them on purpose
   (`transition withdrew --keep-files`, or a refused delete), and nothing in
   a legacy tracker records that decision, so the default run keeps every
   file and its link and lists what the flag would delete. With the flag, on
   a legacy-layout source only, the resume + cover letter files of rows that
   land in ## Declined are deleted and their links dropped (a source already
   in the 4-section layout has no deletes even then). JD files are never
   deleted. Every delete goes through tracker.py's retention planner and file
   transaction: contained (the resolved path must be inside output_dir and end
   in .pdf, .tex or .txt), staged, journaled with each row's before/after
   state, and committed with the tracker write.

The schema, the row parser and the file transaction come from tracker.py; the
preamble and section intros come from applications.template.md.

Designed to be idempotent: re-running on an already-migrated file is a no-op
(rows already in the correct section stay put; Files column already containing
a [jd] link is untouched).

Safety (it rewrites the whole tracker, so it refuses rather than guesses):
  * Every table line in the source must be accounted for (tracker.scan_lines):
    a row-like line the parser could not place stops the run (exit 2), and so
    does a value the 4-section layout has no place for (an extra named column,
    or text under an unlabeled header).
  * A row whose header already matches the layout is copied byte for byte
    apart from the cells the migration changes; other rows are rebuilt by
    column name. The rendered text is parsed back and must hold exactly the
    source rows (same ids, dates, companies, roles, URLs and notes).
  * Rows keep the ids they had before the migration (stamped as markers).
  * `--apply` holds the tracker lock for the whole run and first settles any
    file transaction an interrupted tracker.py write left (refusing if one
    cannot be settled), exactly like every other writer. The write is atomic
    (temp file + os.replace) and carries the commit marker of its own file
    transaction. The first backup, `<name>.pre-migrate.bak`, is never
    overwritten; a rerun on changed content writes `<name>.pre-migrate_2.bak`
    and so on.

Usage:
    python3 discovery/migrate_tracker.py             # dry run (default): prints plan
    python3 discovery/migrate_tracker.py --dry-run   # same, explicit
    python3 discovery/migrate_tracker.py --apply     # write changes to disk (keeps all files)
    python3 discovery/migrate_tracker.py --apply --delete-declined-files
                                                     # ...and delete legacy Declined rows' files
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
    DEFAULT_HEADER, SECTIONS, SECTION_FOR_STATUS, FileTxn, TrackerError, TrackerRow,
    canonical_status, commit_marker, format_link, iter_tracker_rows, parse_links,
    paths_linked_by, rewrite_row, scan_lines, split_lines, template_sections, to_tilde,
    with_commit_marker,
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
    if jd_path is None or any(lk.label == "jd" for lk in parse_links(base)):
        return base
    jd_link = format_link("jd", to_tilde(jd_path))
    return f"{base} / {jd_link}" if base else jd_link


def render(by_section: dict[str, list[str]], marker: str | None,
           template_text: str | None = None) -> str:
    """Build the migrated tracker text from the template and the routed row
    lines, ending with the commit marker when there is one."""
    preamble, blocks = template_sections(template_text)
    out = [preamble.rstrip("\n") + "\n\n"]
    for section in SECTIONS:
        out.append(blocks[section].rstrip("\n") + "\n")
        for line in by_section[section]:
            out.append(line + "\n")
        out.append("\n")
    text = "".join(out).rstrip("\n") + "\n"
    if marker:
        text = "\n".join(with_commit_marker(split_lines(text), marker)) + "\n"
    return text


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


def is_legacy_layout(lines: list[str]) -> bool:
    """True unless the source already has all four section headings."""
    headings = {m.group(1).strip() for ln in lines if (m := tracker._SECTION_RE.match(ln))}
    return not set(SECTIONS) <= headings


class Plan:
    def __init__(self) -> None:
        self.text = ""
        self.problems: list[str] = []
        self.unknown: list[TrackerRow] = []
        self.rows: list[TrackerRow] = []
        self.counts: dict[str, int] = {s: 0 for s in SECTIONS}
        self.outcomes: list[tuple[str, str]] = []
        self.txn: FileTxn | None = None
        self.kept: list[str] = []      # files --delete-declined-files would delete


def plan(app_file: Path, jobs_dir: Path, output_dir: Path, text: str, *, dry_run: bool,
         delete_declined: bool = False) -> Plan:
    """Route, check and render. With `delete_declined`, plan the legacy
    Declined deletes into a FileTxn; without it, list them in `kept`."""
    p = Plan()
    output_dir = tracker.canonical(output_dir)
    lines = split_lines(text)
    p.rows, p.problems = scan_lines(lines)
    print(f"Parsed {len(p.rows)} rows from tracker")

    jd_index: dict[str, Path] = {}
    if jobs_dir.is_dir():
        for f in jobs_dir.iterdir():
            if f.is_file() and f.suffix == ".md":
                jd_index[f.name] = f
    print(f"Found {len(jd_index)} JD files under {jobs_dir}")

    routed: list[tuple[str, TrackerRow, str]] = []
    jd_added = jd_missing = 0
    for r in p.rows:
        target = SECTION_FOR_STATUS.get(canonical_status(r.status))
        if target is None:
            p.unknown.append(r)
            continue
        jd = find_jd_path(r, jd_index)
        if not any(lk.label == "jd" for lk in parse_links(r.files)):
            if jd is not None:
                jd_added += 1
            else:
                jd_missing += 1
        routed.append((target, r, build_files_column(r, jd)))
    print(f"Adding [jd] link to {jd_added} row(s)")
    if jd_missing:
        print(f"  ({jd_missing} row(s) have no matching JD file; leaving Files unchanged)")

    txn = FileTxn(output_dir, app_file)
    legacy = is_legacy_layout(lines)
    shared: set[str] = set()
    if legacy:
        # Files a non-Declined row still links (same file names reused by a
        # re-application) are kept.
        shared = paths_linked_by([r for s, r, _ in routed if s != "Declined"], output_dir)
    header = list(DEFAULT_HEADER)
    by_section: dict[str, list[str]] = {s: [] for s in SECTIONS}
    changed: list[str] = []
    for section, r, files_col in routed:
        if legacy and section == "Declined" and delete_declined:
            planned = tracker._plan_files(files_col, "Declined", r.section, output_dir,
                                          shared, txn, dry_run, p.outcomes)
            if planned != files_col:
                changed.append(r.id)
            files_col = planned
        elif legacy and section == "Declined":
            would: list[tuple[str, str]] = []
            tracker._plan_files(files_col, "Declined", r.section, output_dir, shared,
                                FileTxn(output_dir, app_file), True, would)
            p.kept += [path for outcome, path in would if outcome == "would-delete"]
        updates = {"status": canonical_status(r.status), "files": files_col}
        try:
            by_section[section].append(rewrite_row(r, header, updates, r.id))
        except TrackerError as e:
            p.problems.append(f"line {r.line_no + 1}: {r.company} - {r.role}: {e}")
        p.counts[section] += 1

    # The source's own commit marker is kept (so a rerun stays a no-op) unless
    # this run has file operations, whose transaction then commits here.
    p.txn = txn
    p.text = render(by_section, txn.id if txn.ops else commit_marker(lines))
    if txn.ops and not p.problems:
        # Recovery after a crash reads these to tell which side of the commit
        # the tracker is on, even if its commit marker is later removed.
        try:
            txn.evidence = tracker.evidence_for(p.rows, list(iter_tracker_rows(p.text)), changed)
        except TrackerError as e:
            p.problems.append(str(e))
    return p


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
    ap.add_argument("--delete-declined-files", action="store_true",
                    help="legacy layout only: also delete the resume/cover files of rows landing in "
                         "## Declined (default: keep them; they may have been kept on purpose)")
    ap.add_argument("--lock-timeout", type=float, default=tracker.LOCK_TIMEOUT_DEFAULT,
                    help="seconds to wait for another tracker writer")
    args = ap.parse_args(argv)

    paths = tracker.resolve_paths(args.config)
    app_file = tracker.canonical(args.tracker or paths.applications_file)
    jobs_dir = (args.jd_dir or paths.jd_dir).expanduser()
    output_dir = tracker.canonical(args.output_dir or paths.output_dir)
    delete = args.delete_declined_files

    if not app_file.exists():
        print(f"Tracker not found at {app_file}", file=sys.stderr)
        return 2

    if not args.apply:
        return _run(app_file, jobs_dir, output_dir, dry_run=True, delete_declined=delete)
    try:
        # Settle, read, check, back up and write under the tracker lock, so no
        # CLI write can land between the read and the rewrite, and no file
        # transaction an interrupted write left is ever judged against a
        # tracker this run is about to replace.
        with tracker.tracker_lock(app_file, args.lock_timeout):
            tracker.recover_pending(tracker.TrackerDoc.load(app_file), output_dir)
            return _run(app_file, jobs_dir, output_dir, dry_run=False, delete_declined=delete)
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


def _run(app_file: Path, jobs_dir: Path, output_dir: Path, *, dry_run: bool,
         delete_declined: bool = False) -> int:
    text = app_file.read_text(encoding="utf-8")
    p = plan(app_file, jobs_dir, output_dir, text, dry_run=dry_run, delete_declined=delete_declined)

    if p.unknown:
        print(f"\n{len(p.unknown)} row(s) have an unknown status; fix them by hand, then rerun:",
              file=sys.stderr)
        for r in p.unknown:
            print(f"  line {r.line_no + 1}: {r.company} - {r.role}: status {r.status!r}", file=sys.stderr)
        return 2

    problems = p.problems or verify_render(p.rows, p.text)
    if problems:
        print(f"\nRefusing to migrate: {len(problems)} problem(s). Nothing was written.", file=sys.stderr)
        for line in problems:
            print(f"  {line}", file=sys.stderr)
        return 2
    if not p.rows:
        print("No tracker rows found; nothing to migrate. Nothing was written.")
        return 0

    if delete_declined:
        print(f"{len(p.outcomes)} resume/cover file(s) planned for rows landing in Declined")
        for outcome, path in p.outcomes:
            print(f"  {outcome}\t{path}")
    elif p.kept:
        print(f"{len(p.kept)} resume/cover file(s) of rows landing in Declined are kept, with their "
              "links; rerun with --delete-declined-files to delete them:")
        for path in p.kept:
            print(f"  kept\t{path}")
    print()
    print("Section counts after migration:")
    for s in SECTIONS:
        print(f"  {s}: {p.counts[s]} row(s)")

    if dry_run:
        print()
        print("DRY RUN - no changes written. Re-run with --apply to commit.")
        return 0

    if p.text == text:
        print(f"{app_file} is already migrated; tracker not rewritten")
        return 0
    # Distinct from the `<name>.bak` that every tracker.py write refreshes,
    # so the first CLI write after a migration doesn't overwrite this copy.
    backup = write_backup(app_file, text)
    txn = p.txn
    try:
        txn.execute()
        if app_file.read_text(encoding="utf-8") != text:
            raise TrackerError(f"{app_file} changed on disk during the migration; nothing changed")
        fsutil.atomic_write_text(app_file, p.text)
    except BaseException:
        outcome = txn.reconcile() if txn.started else "rolled back"
        if outcome == "pending":
            print("ERROR: some files could not be put back; the next tracker write retries "
                  "(see the log)", file=sys.stderr)
        raise
    print(f"Wrote {app_file} (backup at {backup})")
    errors = txn.finalize()
    deleted = sum(1 for o, _ in p.outcomes if o == "deleted") - len(errors)
    left = sum(1 for o, _ in p.outcomes if o in ("refused", "shared", "error")) + len(errors)
    print(f"Deleted {deleted} file(s)" + (f"; left {left} in place (see above and the log)" if left else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
