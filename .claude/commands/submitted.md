---
description: Flip a queued application row to `applied` after you submit via the company portal
argument-hint: <company> [role hint]
---

# /submitted - Mark a queued application as actually submitted

`/apply` generates the resume + cover letter and stacks the row under `## Queued`. This command flips its status to `applied`, moves the row from `## Queued` to `## In Process`, and relocates the resume and cover letter (`.pdf`, `.tex`, `.txt`) into `<output_dir>/applied/`. Use it when no ack email is expected (some portals don't send one) or when the ack will take days and the user wants the tracker accurate now.

User input: `$ARGUMENTS`

All tracker reads and writes go through the tracker CLI, which reads `config.yaml` itself. Never edit the tracker file or move files by hand in this command. Run it from the repository root as:

```bash
cd "$(git rev-parse --show-toplevel)/discovery" && { PY=venv/bin/python; [ -x "$PY" ] || PY=venv/Scripts/python.exe; "$PY" tracker.py <subcommand> <args>; }
```

In the steps below, `tracker.py <args>` is shorthand for that full command. Wrap every argument that comes from the user, a JD or mail in single quotes, writing any `'` inside it as `'\''`.

## Step 1 - Find the row

```bash
tracker.py find '<company>' --json
```

The result lists each matching row with its `id`, `version`, `section`, `status`, `date`, `company` and `role`. An exact company match is returned on its own; otherwise it is a substring match on company or role. If the user gave a role hint, narrow by it.

- Exactly one row in `Queued` -> use its `id`.
- Several rows in `Queued` -> list them (company + role + date) and ask the user to pick one.
- None in `Queued` but rows elsewhere -> show their section and status, and ask whether this is a different role. Stop.
- No rows at all -> say so plainly and stop.

## Step 2 - Transition

Pass the `version` from the Step 1 `find --json` row, so the transition applies only to the row the user picked, as it was when they picked it:

```bash
tracker.py transition <id> applied --expect-status queued --expect-version <version>
```

The CLI, in one step:
- sets Status `applied` and Last Update to today, leaving the other cells untouched;
- moves the row from `## Queued` to the top of `## In Process`;
- moves the resume and cover letter files (and their `.tex`/`.txt` companions) into `<output_dir>/applied/` and rewrites those two links. The `[jd]` link and the JD file are never touched.

It refuses (exit 2, nothing changed) if the row is not `queued` or changed since Step 1; show the row again and ask before retrying. A lock error means another tracker command is running: wait and retry once. Every file it touches must resolve inside `output_dir` with a `.pdf`, `.tex` or `.txt` extension; anything else is listed as `refused` and left where it is.

Each link's `.pdf`/`.tex`/`.txt` files move as one group. If any of the three names is already taken in `applied/`, the whole group stays where it is, is listed as `exists`, and the link is unchanged; the row never picks up an older file that happens to share the name. If saving the tracker fails, the moved files are put back and nothing changes.

## Step 3 - Report

Relay the CLI's result in one line:

```
<Company> - <Role>: queued -> applied (<date>). Row moved to ## In Process. Files moved to applied/.
```

If the CLI listed any `refused`, `exists` or `error` file lines, add one line naming those files and say they were left in place. Never move them by hand.

## Hard constraints

- **Never regress status.** The CLI enforces this; if it refuses, tell the user the current status.
- **Never modify rows in `## Rejected` or `## Declined`.** Those are terminal; the CLI refuses them.
- **Never delete or move the JD file.**
- **One row per invocation unless the user explicitly asks for "all queued at X".**
