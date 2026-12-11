---
description: Decline a queued application, move the row to Declined, delete generated materials
argument-hint: <company> [role hint] [reason]
---

# /decline - Withdraw a queued application before submission

`/apply` generates the resume + cover letter and stacks the row at `queued`. This command is the counterpart to `/submitted`: use it when the user has decided NOT to pursue a queued role. Common reasons:

- Posting closed before submission ("No Longer Accepting Applications")
- Role turned out to be part-time, contract-only, or otherwise outside scope after closer reading
- Compensation floor not met and recruiter confirmed
- User simply changed their mind

The command:

1. Moves the row from `## Queued` to `## Declined`
2. Sets Status to `withdrew`
3. Deletes the resume + cover letter files (`.tex`, `.pdf`, and the `.txt` export). Keeps the JD file.
4. Appends the decline reason to the row's Notes.

User input: `$ARGUMENTS`

All tracker reads and writes, and every file delete, go through the tracker CLI, which reads `config.yaml` itself. Never edit the tracker file or delete files by hand in this command. Run it from the repository root as:

```bash
cd "$(git rev-parse --show-toplevel)/discovery" && { PY=venv/bin/python; [ -x "$PY" ] || PY=venv/Scripts/python.exe; "$PY" tracker.py <subcommand> <args>; }
```

In the steps below, `tracker.py <args>` is shorthand for that full command. Wrap every argument that comes from the user in single quotes, writing any `'` inside it as `'\''`.

## Step 1 - Parse arguments

`$ARGUMENTS` format: `<company> [role hint] [reason]`.

Simple heuristic: if `$ARGUMENTS` contains the word `because`, everything after it is the reason. Otherwise, treat the first token as company, optional next token(s) as role hint, and any trailing quoted string or clause as reason. If no reason is supplied, prompt the user briefly: "Reason for declining? (e.g., 'posting closed', 'part-time', 'comp below floor', 'changed mind')". Accept whatever they give.

## Step 2 - Find the row

```bash
tracker.py find '<company>' --json
```

Narrow by the role hint if one was given.

- Exactly one row in `Queued` -> use its `id`.
- Several rows in `Queued` -> list them (company + role + date) and ask the user to pick one.
- None in `Queued`:
  - A matching row in `In Process`: stop and tell the user. A submitted application cannot be declined via this command - they should wait for the outcome or edit by hand.
  - A matching row in `Declined` or `Rejected`: stop and tell the user the row is already terminal.
  - No match anywhere: say so plainly and stop.

## Step 3 - Preview, then transition

Preview first, so the user sees exactly which files will be deleted:

```bash
tracker.py transition <id> withdrew --expect-status queued --dry-run --json
```

Show the `would-delete` and any `refused` or `shared` lines, and keep the `version` and `plan` it prints. `plan` names the exact files the preview showed (path and file identity). Then run it for real, bound to both:

```bash
tracker.py transition <id> withdrew --expect-status queued --expect-version <version> --expect-plan <plan> --note 'Declined <YYYY-MM-DD> via /decline: <reason>.'
```

If it refuses because the row or the set of files changed since the preview (a companion file appeared, or a file was replaced), show the new preview and ask before retrying. A lock error means another tracker command is running: wait and retry once.

The CLI, in one step:
- sets Status `withdrew` and Last Update to today, and appends the note to Notes;
- moves the row from `## Queued` to the top of `## Declined`;
- deletes the files behind the row's `[resume]` and `[cover]` links, plus their `.pdf`/`.tex`/`.txt` companions, and drops those two links from Files. A link whose files were refused, are shared with another row, or failed stays in Files. The `[jd]` link and the JD file stay.

**No half-done declines.** The files are first moved into `<output_dir>/.tracker-txn/`, then the tracker is saved with a commit marker for that transaction, and only then are they removed. If the save fails, the files are put back and the row stays `queued` (exit 2, nothing changed). If the run is interrupted, the next tracker command settles it from the journal kept next to the tracker (`<tracker>.txn/`): the marker present, or the row already showing the decline, finishes the delete; the row still in its earlier state puts the files back. If the marker is gone and the row matches neither state (edited by hand), nothing is guessed. A tracker command refuses to write while an interrupted transaction cannot be settled, or was started with a different `--output-dir`, and says what to check.

**Delete containment.** The CLI deletes a file only when its resolved path is inside the configured `output_dir` and its extension is `.pdf`, `.tex` or `.txt`. Anything else (a link pointing outside `output_dir`, a `.md` file, a symlink or junction, a UNC or drive-relative path) is listed as `refused`, logged, and left on disk with its link. Never delete a refused file by hand; report it and let the user decide.

## Step 4 - Report

One-line summary:

```
<Company> - <Role>: queued -> withdrew (Declined). Deleted: <N file(s)>. Reason: <reason>.
```

If there were no files to delete:

```
<Company> - <Role>: queued -> withdrew (Declined). No files to delete. Reason: <reason>.
```

If the CLI listed `refused`, `shared` or `error` lines, add one line naming those files and why.

## Hard constraints

- **Queued rows only.** `--expect-status queued` makes the CLI refuse anything else.
- **Never delete the JD file.** Only the resume and cover letter files are deleted, and only inside `output_dir`.
- **Never delete files by hand.** Every delete goes through the CLI's containment check.
- **Preserve tracker history.** The row moves and gets a note; it is not deleted from the tracker.
