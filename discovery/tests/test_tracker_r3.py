"""Regression tests for the round-3 tracker review (Sol's re-review of round 2).

Each class maps to one finding:
  F1 rows without outer pipes / every writer accounts for every row,
  F2 the commit marker decides crash recovery, journal paths are re-validated,
  F3 an OS lock excludes other processes and other threads,
  F4 a write keeps the bytes of everything it was not asked to change,
  F5 the remaining items: order-independent ids, --expect-plan, file identity
     at operation time, migrate and --keep-files, triage wording, the stats hook.
Every test here fails on 9c2403f (the round-2 code) except the few marked
"coverage", which pin behaviour the new design must keep.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import fsutil
import migrate_tracker
import tracker
from tracker import COLUMNS, iter_tracker_rows, split_row

from .lockhelp import hold_lock, release

DISCOVERY = Path(__file__).resolve().parent.parent
REPO = DISCOVERY.parent
HEADER = "| " + " | ".join(COLUMNS) + " |"
SEP = "|---|---|---|---|---|---|---|---|---|"
MARKER_RE = re.compile(r" <!-- id:[0-9a-f]{8}(?:-\d+)? -->")
CLI = "import sys, tracker; sys.exit(tracker.main(sys.argv[1:]))"


def _row(date="2026-04-10", company="Acme", role="Security Engineer", status="queued",
         files="", url="https://boards.greenhouse.io/acme/jobs/1", notes="") -> str:
    return f"| {date} | {company} | {role} | {status} | {date} | 10 | {files} | {url} | {notes} |"


def _template() -> str:
    return tracker.TEMPLATE_PATH.read_text(encoding="utf-8")


def _sectioned(sections: dict[str, list[str]], template: str | None = None) -> str:
    lines = (template if template is not None else _template()).splitlines()
    for section, rows in sections.items():
        i = lines.index(f"## {section}")
        while not lines[i].startswith("|---"):
            i += 1
        lines[i + 1:i + 1] = rows
    return "\n".join(lines) + "\n"


@pytest.fixture
def env(tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    return {"tmp": tmp_path, "out": out, "jobs": jobs, "app": tmp_path / "applications.md"}


def _cli(env, *args) -> int:
    return tracker.main(["--tracker", str(env["app"]), "--output-dir", str(env["out"]),
                         "--config", str(env["tmp"] / "nope.yaml"), *args])


def _cli_args(env, *args) -> list[str]:
    return [sys.executable, "-c", CLI, "--tracker", str(env["app"]), "--output-dir", str(env["out"]),
            "--config", str(env["tmp"] / "nope.yaml"), *args]


def _add(env, company: str) -> int:
    return _cli(env, "add", "--company", company, "--role", "R", "--url", f"https://x.test/{company}")


def _migrate(env, *extra) -> int:
    return migrate_tracker.main(["--tracker", str(env["app"]), "--jd-dir", str(env["jobs"]),
                                 "--output-dir", str(env["out"]),
                                 "--config", str(env["tmp"] / "nope.yaml"), *extra])


def _find(env, capsys) -> list[dict]:
    capsys.readouterr()
    assert _cli(env, "find", "--json") == 0
    return json.loads(capsys.readouterr().out)


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read(env) -> str:
    return env["app"].read_text(encoding="utf-8")


def _lines(env) -> list[str]:
    return _read(env).split("\n")


def _leftovers(out: Path) -> list[Path]:
    # Staged files under <output_dir>/.tracker-txn, and journals in the
    # tracker-scoped <tracker>.txn/ (round 4; the tracker sits in out.parent).
    return ([p for p in out.rglob("*") if ".tracker-txn" in p.parts and p.is_file()]
            + [p for p in out.parent.glob("*.txn/*") if p.is_file()])


def _queued_with_files(env, exts=(".pdf", ".tex", ".txt")) -> tuple[tracker.TrackerRow, list[Path]]:
    files = [_touch(env["out"] / f"Resume-A{ext}") for ext in exts]
    env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({files[0]})")]}), encoding="utf-8")
    [row] = list(iter_tracker_rows(env["app"]))
    return row, files


def _stats_hook(monkeypatch, env) -> int:
    import update_tracker_stats as uts
    monkeypatch.setattr(uts, "TRACKER_PATH", env["app"])
    monkeypatch.setattr(sys, "argv", ["update_tracker_stats.py"])
    return uts.main()


# ---------------------------------------------------------------------------
# F1 Optional outer pipes; every writer accounts for every row
# ---------------------------------------------------------------------------

class TestOuterPipes:
    def test_row_without_outer_pipes_is_read(self, env):
        second = _row(company="Baker", url="https://x.test/b", notes="b-notes").strip("|").strip()
        env["app"].write_text(_sectioned({"Queued": [_row(), second]}), encoding="utf-8")
        rows = list(iter_tracker_rows(env["app"]))
        assert [r.company for r in rows] == ["Acme", "Baker"]
        assert (rows[1].url, rows[1].notes) == ("https://x.test/b", "b-notes")

    def test_migration_keeps_row_without_outer_pipes(self, env):
        second = _row(company="Baker", url="https://x.test/b", notes="kept").strip("|").strip()
        env["app"].write_text(_sectioned({"Queued": [_row(), second]}), encoding="utf-8")
        assert _migrate(env, "--apply") == 0
        rows = {r.company: r for r in iter_tracker_rows(env["app"])}
        assert set(rows) == {"Acme", "Baker"} and rows["Baker"].notes == "kept"


class TestUnaccountedRows:
    """A pipe-less row after a blank line has left its table (GFM). No writer
    may save while such a row exists: it would be dropped or ignored unseen."""

    def _orphan(self, env) -> str:
        acme = _row(url="https://x.test/a")
        orphan = _row(company="Lost", url="https://x.test/lost", notes="n").strip("|").strip()
        text = _sectioned({"Queued": [acme, "", orphan]})
        env["app"].write_text(text, encoding="utf-8")
        return text

    def test_add_refuses(self, env, capsys):
        before = self._orphan(env)
        assert _add(env, "New") == 2
        assert _read(env) == before
        assert "Lost" in capsys.readouterr().err

    def test_transition_refuses(self, env):
        before = self._orphan(env)
        [acme] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", acme.id, "applied", "--keep-files") == 2
        assert _read(env) == before

    def test_migrate_refuses(self, env):
        before = self._orphan(env)
        assert _migrate(env, "--apply") == 2
        assert _read(env) == before

    def test_stats_hook_skips(self, env, monkeypatch):
        before = self._orphan(env)
        assert _stats_hook(monkeypatch, env) == 0
        assert _read(env) == before

    def test_other_tables_do_not_block_writes(self, env):
        # coverage: a wide table that is not an applications table is fine.
        contacts = ("| Contact | Company | Email | Phone | Next step |\n|---|---|---|---|---|\n"
                    "| Jane | Acme | jane@example.test | 555 | queued |\n\n## Status legend")
        env["app"].write_text(_sectioned({"Queued": [_row()]}).replace("## Status legend", contacts, 1),
                              encoding="utf-8")
        assert _add(env, "New") == 0
        assert "| Jane | Acme | jane@example.test | 555 | queued |" in _lines(env)


# ---------------------------------------------------------------------------
# F2 The commit marker decides recovery; journal paths are never trusted
# ---------------------------------------------------------------------------

class TestCommitMarker:
    def test_interrupt_after_tracker_commit_rolls_forward(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        real = fsutil.atomic_write_text

        def write_then_interrupt(path, text):
            real(path, text)
            if Path(path) == env["app"]:
                raise KeyboardInterrupt
        monkeypatch.setattr(fsutil, "atomic_write_text", write_then_interrupt)
        with pytest.raises(KeyboardInterrupt):
            _cli(env, "transition", row.id, "applied")
        monkeypatch.setattr(fsutil, "atomic_write_text", real)

        [after] = list(iter_tracker_rows(env["app"]))
        moved = [env["out"] / "applied" / f.name for f in files]
        assert after.status == "applied" and "applied/Resume-A.pdf" in after.files
        assert all(p.exists() for p in moved), "a committed move is never undone"
        assert not any(f.exists() for f in files)
        assert _add(env, "Next") == 0
        assert all(p.exists() for p in moved)
        assert not _leftovers(env["out"])

    def test_interrupt_before_tracker_commit_rolls_back(self, env, monkeypatch):
        # coverage: the other side of the marker.
        row, files = _queued_with_files(env)
        before = _read(env)

        def interrupt(path, text):
            raise KeyboardInterrupt
        monkeypatch.setattr(fsutil, "atomic_write_text", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _cli(env, "transition", row.id, "withdrew")
        assert _read(env) == before
        assert all(f.exists() for f in files)

    def test_pending_finalize_then_migrate_keeps_the_committed_delete(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        _touch(env["jobs"] / "Job_Description-Acme-Security_Engineer.md")
        with monkeypatch.context() as m:
            m.setattr(tracker.FileTxn, "finalize", lambda self: [])  # crash before cleanup
            assert _cli(env, "transition", row.id, "withdrew") == 0
        assert _leftovers(env["out"])
        assert _migrate(env, "--apply") == 0     # rewrites the row (adds a [jd] link)
        assert _add(env, "Next") == 0
        assert not any(f.exists() for f in files), "a committed delete is never undone"
        assert not _leftovers(env["out"])
        [acme] = [r for r in iter_tracker_rows(env["app"]) if r.company == "Acme"]
        assert acme.section == "Declined" and "[resume]" not in acme.files and "[jd]" in acme.files

    def test_marker_is_written_with_file_ops_and_kept_by_other_writes(self, env):
        row, _ = _queued_with_files(env)
        assert _cli(env, "transition", row.id, "withdrew") == 0
        marker = tracker.commit_marker(_lines(env))
        assert marker
        assert _add(env, "Next") == 0
        assert tracker.commit_marker(_lines(env)) == marker

    def test_migrate_rerun_is_a_no_op_after_a_file_transaction(self, env):
        # coverage: the marker line must not break migrate's idempotence.
        row, _ = _queued_with_files(env)
        assert _cli(env, "transition", row.id, "withdrew") == 0
        assert _migrate(env, "--apply") == 0
        text = _read(env)
        assert _migrate(env, "--apply") == 0
        assert _read(env) == text


class TestJournalIsNotTrusted:
    def _journal(self, env, kind: str) -> tuple[Path, Path]:
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        txn_dir = env["out"] / ".tracker-txn" / "1-deadbeef"
        outside = env["tmp"] / "elsewhere" / "victim.pdf"
        if kind == "delete":
            # Rolling back would plant the staged file outside output_dir.
            dst = _touch(txn_dir / "0-victim.pdf", "staged")
            src = outside
        else:
            # Rolling back would pull a file from outside into output_dir.
            dst = _touch(outside, "secret")
            src = env["out"] / "Resume-X.pdf"
        st = os.lstat(dst)
        journal = {"txn": "1-deadbeef", "tracker": str(env["app"]),
                   "row_id": "00000000", "new_status": "applied", "new_files": "",
                   "ops": [{"kind": kind, "src": str(src), "dst": str(dst),
                            "ident": [st.st_ino, st.st_size, st.st_mtime_ns]}]}
        txn_dir.mkdir(parents=True, exist_ok=True)
        (txn_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
        return src, dst

    @pytest.mark.parametrize("kind", ["delete", "move"])
    def test_rollback_revalidates_journal_paths(self, env, kind):
        src, dst = self._journal(env, kind)
        before = _read(env)
        assert _add(env, "New") == 2
        assert _read(env) == before
        assert dst.exists() and not src.exists()

    def test_unreadable_journal_blocks_writes(self, env):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        _touch(env["out"] / ".tracker-txn" / "1-deadbeef" / "journal.json", "{not json")
        before = _read(env)
        assert _add(env, "New") == 2
        assert _read(env) == before


# ---------------------------------------------------------------------------
# F3 OS lock: other processes and other threads wait; the owner re-enters
# ---------------------------------------------------------------------------

class TestOsLock:
    def test_aged_lock_held_by_live_process_still_blocks(self, env):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        holder = hold_lock(env["app"])
        try:
            os.utime(Path(str(env["app"]) + ".lock"), (0, 0))
            before = _read(env)
            r = subprocess.run(_cli_args(env, "--lock-timeout", "0.5", "transition", row.id,
                                         "applied", "--keep-files"),
                               cwd=DISCOVERY, capture_output=True, text=True, timeout=120)
            assert r.returncode == 2, r.stderr
            assert _read(env) == before
        finally:
            release(holder)

    def test_threads_in_one_process_never_share_the_lock(self, env, monkeypatch):
        env["app"].write_text(_sectioned({}), encoding="utf-8")
        real = fsutil.atomic_write_text
        gate = threading.Barrier(2, timeout=2)
        inside = threading.Event()

        def gated(path, text):
            # Both writers meet here only if both hold the lock at once.
            if Path(path) == env["app"]:
                inside.set()
                try:
                    gate.wait()
                except threading.BrokenBarrierError:
                    pass
            real(path, text)
        monkeypatch.setattr(fsutil, "atomic_write_text", gated)
        codes: dict[str, int] = {}
        threads = [threading.Thread(target=lambda n=n: codes.__setitem__(n, _add(env, n)))
                   for n in ("One", "Two")]
        threads[0].start()
        assert inside.wait(30)  # One holds the lock and is about to save
        threads[1].start()
        for t in threads:
            t.join(60)
        assert codes == {"One": 0, "Two": 0}
        assert {r.company for r in iter_tracker_rows(env["app"])} == {"One", "Two"}

    def test_lock_is_reentrant_for_its_own_thread_only(self, env):
        app = env["app"]
        got: list[str] = []

        def other():
            try:
                with tracker.tracker_lock(app, timeout=0.2):
                    got.append("acquired")
            except tracker.TrackerError:
                got.append("refused")
        with tracker.tracker_lock(app, timeout=1):
            with tracker.tracker_lock(app, timeout=1):
                t = threading.Thread(target=other)
                t.start()
                t.join(10)
        t = threading.Thread(target=other)
        t.start()
        t.join(10)
        assert got == ["refused", "acquired"]

    def test_parallel_add_processes_lose_nothing(self, env):
        # coverage: many processes, one OS lock.
        env["app"].write_text(_sectioned({}), encoding="utf-8")
        names = [f"Co{i}" for i in range(5)]
        procs = [subprocess.Popen(_cli_args(env, "add", "--company", n, "--role", "R",
                                            "--url", f"https://x.test/{n}"),
                                  cwd=DISCOVERY, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for n in names]
        codes = [p.wait(timeout=120) for p in procs]
        assert codes == [0] * len(names), [p.stderr.read() for p in procs]
        assert sorted(r.company for r in iter_tracker_rows(env["app"])) == names

    def test_failed_write_does_not_wedge_the_lock(self, env, monkeypatch):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        real = os.fsync

        def broken(fd):
            raise OSError(5, "I/O error")
        monkeypatch.setattr(os, "fsync", broken)
        assert _cli(env, "--lock-timeout", "0.5", "add", "--company", "One", "--role", "R",
                    "--url", "https://x.test/1") == 2
        monkeypatch.setattr(os, "fsync", real)
        assert _cli(env, "--lock-timeout", "0.5", "add", "--company", "Two", "--role", "R",
                    "--url", "https://x.test/2") == 0


# ---------------------------------------------------------------------------
# F4 A write keeps the bytes of everything it was not asked to change
# ---------------------------------------------------------------------------

class TestUntouchedBytes:
    LEGACY = [
        "|  2026-01-01 |   Acme   | Engineer \\| Platform | applied | 2026-01-02 | 7 |  | https://x.test/1 "
        "| Ticket quotes the literal Markdown `<!-- id:deadbeef -->` for reference.   |",
        "| 2026-01-03 | Baker | Analyst | applied | 2026-01-04 |  |  | https://x.test/2 "
        "| path C:\\jobs\\x and a\\\\b |",
        "2026-01-05 | Cole | SRE | applied | 2026-01-06 | 9 |  | https://x.test/3 | no outer pipes",
    ]

    def test_first_write_only_inserts_id_markers(self, env):
        env["app"].write_text(_sectioned({"In Process": self.LEGACY}), encoding="utf-8")
        assert _add(env, "New") == 0
        after = _lines(env)
        for line in self.LEGACY:
            stamped = [ln for ln in after if MARKER_RE.sub("", ln) == line]
            assert len(stamped) == 1 and MARKER_RE.search(stamped[0]), line
        rows = {r.company: r for r in iter_tracker_rows(env["app"])}
        assert "`<!-- id:deadbeef -->`" in rows["Acme"].notes
        assert rows["Acme"].role == "Engineer | Platform"
        assert rows["Baker"].notes == "path C:\\jobs\\x and a\\b"

    def test_transition_changes_only_its_cells(self, env):
        env["app"].write_text(_sectioned({"In Process": self.LEGACY}), encoding="utf-8")
        acme = next(r for r in iter_tracker_rows(env["app"]) if r.company == "Acme")
        assert _cli(env, "transition", acme.id, "ack", "--keep-files") == 0
        [line] = [ln for ln in _lines(env) if "Acme" in ln]
        want = self.LEGACY[0].replace("| applied | 2026-01-02 |", "| ack | {today} |")
        today = next(r for r in iter_tracker_rows(env["app"]) if r.company == "Acme").get("Last Update")
        assert MARKER_RE.sub("", line) == want.format(today=today)

    def test_value_under_unlabeled_header_survives(self, env):
        template = _template().replace(" | Score | ", " |  | ")
        env["app"].write_text(_sectioned({"Queued": [_row(company="Keep")]}, template), encoding="utf-8")
        assert _add(env, "New") == 0
        [raw] = [ln for ln in _lines(env) if "| Keep |" in ln]
        assert split_row(raw)[5] == "10"

    def test_same_header_transition_keeps_unlabeled_value(self, env):
        template = _template().replace(" | Score | ", " |  | ")
        env["app"].write_text(_sectioned({"Queued": [_row(company="Keep")]}, template), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "applied", "--keep-files") == 0
        [raw] = [ln for ln in _lines(env) if "| Keep |" in ln]
        assert split_row(raw)[3] == "applied" and split_row(raw)[5] == "10"

    def test_transition_refuses_to_drop_an_unlabeled_value(self, env):
        template = _template().replace(" | Score | ", " |  | ", 1)  # the Queued table only
        env["app"].write_text(_sectioned({"Queued": [_row(company="Keep")]}, template), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        before = _read(env)
        assert _cli(env, "transition", row.id, "applied", "--keep-files") == 2
        assert _read(env) == before


# ---------------------------------------------------------------------------
# F5 Remaining findings
# ---------------------------------------------------------------------------

class TestRowIdsIgnoreOrder:
    def test_hand_reorder_keeps_each_rows_id(self, env, capsys):
        a, b = _row(notes="first"), _row(notes="second")  # same date, company, role and URL
        env["app"].write_text(_sectioned({"Queued": [a, b]}), encoding="utf-8")
        ids = {r["notes"]: r["id"] for r in _find(env, capsys)}
        env["app"].write_text(_sectioned({"Queued": [b, a]}), encoding="utf-8")
        assert {r["notes"]: r["id"] for r in _find(env, capsys)} == ids


class TestExpectPlan:
    def _review(self, env, capsys, row) -> dict:
        capsys.readouterr()
        assert _cli(env, "transition", row.id, "withdrew", "--dry-run", "--json") == 0
        return json.loads(capsys.readouterr().out)

    def _apply(self, env, row, review) -> int:
        return _cli(env, "transition", row.id, "withdrew", "--expect-version", review["version"],
                    "--expect-plan", review["plan"])

    def test_companion_that_appears_after_review_refuses(self, env, capsys):
        row, [pdf] = _queued_with_files(env, exts=(".pdf",))
        review = self._review(env, capsys, row)
        tex = _touch(env["out"] / "Resume-A.tex")
        assert self._apply(env, row, review) == 2
        assert pdf.exists() and tex.exists()
        assert [r.status for r in iter_tracker_rows(env["app"])] == ["queued"]

    def test_file_replaced_after_review_refuses(self, env, capsys):
        row, [pdf] = _queued_with_files(env, exts=(".pdf",))
        review = self._review(env, capsys, row)
        pdf.unlink()
        _touch(pdf, "a different file under the reviewed name")
        assert self._apply(env, row, review) == 2
        assert pdf.read_text(encoding="utf-8") == "a different file under the reviewed name"

    def test_unchanged_plan_applies(self, env, capsys):
        row, files = _queued_with_files(env)
        review = self._review(env, capsys, row)
        assert self._apply(env, row, review) == 0
        assert not any(f.exists() for f in files)


class TestFileIdentityAtOperationTime:
    def test_file_swapped_after_planning_is_not_touched(self, env, monkeypatch):
        row, [pdf] = _queued_with_files(env, exts=(".pdf",))
        real = tracker.FileTxn.execute

        def swap_then_execute(self):
            pdf.unlink()
            _touch(pdf, "an unrelated file that took its name")
            return real(self)
        monkeypatch.setattr(tracker.FileTxn, "execute", swap_then_execute)
        before = _read(env)
        assert _cli(env, "transition", row.id, "withdrew") == 2
        assert pdf.read_text(encoding="utf-8") == "an unrelated file that took its name"
        assert _read(env) == before
        assert not _leftovers(env["out"])


class TestMigrateKeepFiles:
    def test_migrate_keeps_files_a_keep_files_decline_kept(self, env):
        row, files = _queued_with_files(env)
        assert _cli(env, "transition", row.id, "withdrew", "--keep-files") == 0
        assert _migrate(env, "--apply") == 0
        assert all(f.exists() for f in files)


class TestTriageIdentityWording:
    def test_triage_says_what_dkim_proves(self):
        text = (REPO / ".claude" / "commands" / "triage.md").read_text(encoding="utf-8").lower()
        assert "sender domain authenticated" in text
        assert "proves only that the signing domain sent the message" in text
        assert "not which employer" in text
        assert "--expect-plan" in text
        decline = (REPO / ".claude" / "commands" / "decline.md").read_text(encoding="utf-8")
        assert "--expect-plan" in decline


class TestStatsHook:
    def test_line_separator_inside_a_cell_survives(self, env, monkeypatch):
        env["app"].write_text(_sectioned({"Queued": [_row(notes="a\u2028b")]}), encoding="utf-8")
        assert _stats_hook(monkeypatch, env) == 0
        [row] = list(iter_tracker_rows(env["app"]))
        assert row.notes == "a\u2028b"
        assert "**Current state:** Queued 1 |" in _read(env)

    def test_stats_line_stays_single_and_current_over_writes(self, env, monkeypatch):
        # coverage
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        assert _stats_hook(monkeypatch, env) == 0
        assert _add(env, "Two") == 0
        assert _add(env, "Three") == 0
        text = _read(env)
        assert text.count("**Current state:**") == 1 and "Queued 3 |" in text
