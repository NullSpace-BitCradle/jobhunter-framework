"""Regression tests for the round-4 tracker review (Sol's re-review of round 3).

One class per High finding:
  F1 a fenced Markdown example must not receive a moved row; every edit is
     read back before any file is staged,
  F2 application-shaped rows under a renamed tracker header are unaccounted,
  F3 a missing commit marker is settled from journaled row evidence, or blocks,
  F4 pending transactions are registered per tracker, not per output dir,
  F5 journals hold canonical paths and are kept until every file is accounted for,
  F6 migration deletes nothing without --delete-declined-files.
Every test here fails on 7356ecc except the few marked "coverage".
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import tracker

from .test_tracker_r3 import (
    HEADER, SEP, _add, _cli, _leftovers, _migrate, _queued_with_files, _read, _row,
    _sectioned, _touch,
)

DISCOVERY = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    return {"tmp": tmp_path, "out": out, "jobs": jobs, "app": tmp_path / "applications.md"}

# Runs the CLI and dies (os._exit) at the tracker save: "before" the
# atomic replace, or right "after" it.
CRASH = """
import os, sys
from pathlib import Path
import tracker
point = sys.argv.pop(1)
real = tracker.fsutil.atomic_write_text
def kill_at_save(path, text):
    if Path(path).name == 'applications.md':
        if point == 'after':
            real(path, text)
        os._exit(77)
    return real(path, text)
tracker.fsutil.atomic_write_text = kill_at_save
sys.exit(tracker.main(sys.argv[1:]))
"""


def _rows(env) -> list[tracker.TrackerRow]:
    return list(tracker.iter_tracker_rows(env["app"]))


def _acme(env) -> tracker.TrackerRow:
    return next(r for r in _rows(env) if r.company == "Acme")


def _journals(env) -> list[Path]:
    reg = env["app"].with_name(env["app"].name + ".txn")
    return sorted(reg.glob("*.json")) if reg.is_dir() else []


def _crash(env, point: str, *args: str, output: str | None = None, cwd: Path = DISCOVERY) -> None:
    pyenv = dict(os.environ)
    pyenv["PYTHONPATH"] = os.pathsep.join(filter(None, [str(DISCOVERY), pyenv.get("PYTHONPATH")]))
    cmd = [sys.executable, "-c", CRASH, point, "--tracker", str(env["app"]),
           "--output-dir", output or str(env["out"]), "--config", str(env["tmp"] / "nope.yaml"), *args]
    r = subprocess.run(cmd, cwd=cwd, env=pyenv, capture_output=True, text=True, timeout=120)
    assert r.returncode == 77, r.stderr


def _strip_marker(env) -> None:
    app = env["app"]
    app.write_text("\n".join(ln for ln in app.read_text(encoding="utf-8").split("\n")
                             if not ln.startswith("<!-- tracker-txn:")), encoding="utf-8")


# ---------------------------------------------------------------------------
# F1 Fenced examples; read-back before staging
# ---------------------------------------------------------------------------

class TestFencedExample:
    EXAMPLE = f"```markdown\n## In Process\n{HEADER}\n{SEP}\n```\n\n"

    def test_transition_skips_a_fenced_section_table(self, env):
        row, files = _queued_with_files(env)
        env["app"].write_text(self.EXAMPLE + _read(env), encoding="utf-8")
        assert _cli(env, "transition", row.id, "applied") == 0
        text = _read(env)
        assert text.startswith(self.EXAMPLE), "the fenced example is untouched"
        acme = _acme(env)
        assert acme.section == "In Process" and acme.status == "applied"
        assert all((p.parent / "applied" / p.name).exists() for p in files)

    def test_add_skips_a_fenced_section_table(self, env):
        env["app"].write_text("```\n## Queued\n" + HEADER + "\n" + SEP + "\n```\n\n"
                              + _sectioned({}), encoding="utf-8")
        assert _add(env, "Baker") == 0
        [baker] = _rows(env)
        assert baker.company == "Baker" and baker.section == "Queued"

    def test_an_edit_that_does_not_read_back_stages_nothing(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        before = _read(env)
        # A misplaced insert: the row lands where no table can read it.
        monkeypatch.setattr(tracker.TrackerDoc, "insert_row",
                            lambda self, section, line: self.lines.insert(0, line))
        assert _cli(env, "transition", row.id, "withdrew") == 2
        assert _read(env) == before
        assert all(p.exists() for p in files)
        assert not _leftovers(env["out"]) and not _journals(env)


# ---------------------------------------------------------------------------
# F2 Rows under a renamed tracker header are unaccounted
# ---------------------------------------------------------------------------

class TestRenamedHeader:
    def _damaged(self, env) -> str:
        template = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
        standard = f"{HEADER}\n{SEP}\n"
        damaged = standard.replace(" | Status | ", " | State | ").replace(" | URL | ", " | Posting | ")
        text = template.replace(standard, damaged + _row(company="Acme") + "\n", 1)
        index = text.index(standard, text.index("## In Process")) + len(standard)
        text = text[:index] + _row(company="Baker", status="applied") + "\n" + text[index:]
        env["app"].write_text(text, encoding="utf-8")
        return text

    def test_scan_reports_the_row(self, env):
        text = self._damaged(env)
        problems = tracker.scan_lines(tracker.split_lines(text))[1]
        assert len(problems) == 1 and "Acme" in problems[0]

    def test_migration_refuses(self, env, capsys):
        text = self._damaged(env)
        assert _migrate(env, "--apply") == 2
        assert _read(env) == text
        assert "Acme" in capsys.readouterr().err

    def test_cli_writer_refuses(self, env):
        text = self._damaged(env)
        assert _add(env, "Next") == 2
        assert _read(env) == text

    def test_template_tables_are_not_flagged(self):
        # coverage: the routing table and legend stay someone else's table.
        text = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
        assert tracker.scan_lines(tracker.split_lines(text)) == ([], [])


# ---------------------------------------------------------------------------
# F3 Missing marker: decide from evidence, or block
# ---------------------------------------------------------------------------

class TestMissingMarker:
    def test_stripped_marker_rolls_a_committed_move_forward(self, env):
        row, files = _queued_with_files(env)
        _crash(env, "after", "transition", row.id, "applied")
        _strip_marker(env)
        assert _add(env, "Next") == 0
        acme = _acme(env)
        assert acme.status == "applied" and "applied/Resume-A.pdf" in acme.files
        assert all((p.parent / "applied" / p.name).exists() and not p.exists() for p in files)
        assert not _leftovers(env["out"]) and not _journals(env)

    def test_stripped_marker_keeps_staged_deletes_and_blocks(self, env):
        # Round 5 (Sol R2): row fields can be typed by hand, so without the
        # marker staged files are never unlinked; the write blocks instead.
        row, files = _queued_with_files(env)
        _crash(env, "after", "transition", row.id, "withdrew")
        _strip_marker(env)
        staged = [p for p in _leftovers(env["out"]) if ".tracker-txn" in p.parts]
        assert len(staged) == len(files)
        assert _add(env, "Next") == 2
        acme = _acme(env)
        assert acme.section == "Declined" and "[resume]" not in acme.files
        assert all(p.exists() for p in staged)
        assert len(_journals(env)) == 1

    def test_stripped_marker_and_edited_row_blocks(self, env, capsys):
        row, files = _queued_with_files(env)
        _crash(env, "after", "transition", row.id, "applied")
        _strip_marker(env)
        # Neither the before nor the after state: the row is back to queued
        # but still links applied/.
        env["app"].write_text(_read(env).replace("| applied |", "| queued |"), encoding="utf-8")
        before = _read(env)
        assert _add(env, "Next") == 2
        assert _read(env) == before
        assert "commit marker" in capsys.readouterr().err
        assert all((p.parent / "applied" / p.name).exists() for p in files), "nothing is guessed"
        assert len(_journals(env)) == 1

    def test_uncommitted_crash_still_rolls_back(self, env):
        # coverage: the evidence agrees with the marker's absence.
        row, files = _queued_with_files(env)
        _crash(env, "before", "transition", row.id, "withdrew")
        assert _add(env, "Next") == 0
        assert _acme(env).status == "queued"
        assert all(p.exists() for p in files)
        assert not _leftovers(env["out"]) and not _journals(env)


# ---------------------------------------------------------------------------
# F4 Pending transactions are tracker-scoped
# ---------------------------------------------------------------------------

class TestOtherOutputDir:
    def test_other_output_dir_cannot_overwrite_a_pending_commit(self, env, capsys):
        row, files = _queued_with_files(env, exts=(".pdf",))
        _crash(env, "after", "transition", row.id, "applied")
        other = env["tmp"] / "other_output"
        baker = _touch(other / "Baker.pdf")
        before = _read(env)
        assert tracker.main(["--tracker", str(env["app"]), "--output-dir", str(other),
                             "--config", str(env["tmp"] / "nope.yaml"), "add", "--company", "Baker",
                             "--role", "R", "--url", "https://x.test/b", "--resume", str(baker)]) == 2
        assert _read(env) == before
        assert str(env["out"].resolve()) in capsys.readouterr().err
        # The writer using the recorded output dir settles it forward.
        assert _add(env, "Next") == 0
        acme = _acme(env)
        assert acme.status == "applied" and "applied/Resume-A.pdf" in acme.files
        assert (env["out"] / "applied" / files[0].name).exists() and not files[0].exists()
        assert not _journals(env)

    def test_execute_refuses_while_another_transaction_is_registered(self, env):
        row, _ = _queued_with_files(env, exts=(".pdf",))
        _crash(env, "after", "transition", row.id, "applied")
        other = env["tmp"] / "other_output"
        f = _touch(other / "x.pdf").resolve()
        txn = tracker.FileTxn(other, env["app"])
        txn.add_delete(f)
        with pytest.raises(tracker.TrackerError, match="pending"):
            txn.execute()
        assert f.exists()


# ---------------------------------------------------------------------------
# F5 Canonical journal paths; journals kept until every file is accounted for
# ---------------------------------------------------------------------------

class TestCanonicalJournal:
    def test_relative_output_dir_then_other_cwd_restores_files(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        _crash(env, "before", "transition", row.id, "withdrew", output="output", cwd=env["tmp"])
        monkeypatch.chdir(env["jobs"])
        assert _add(env, "Next") == 0
        assert _acme(env).status == "queued"
        assert all(p.exists() for p in files)
        assert not _leftovers(env["out"]) and not _journals(env)

    def test_journal_paths_are_absolute(self, env, monkeypatch):
        row, _ = _queued_with_files(env)
        _crash(env, "before", "transition", row.id, "withdrew", output="output", cwd=env["tmp"])
        import json
        [journal] = _journals(env)
        data = json.loads(journal.read_text(encoding="utf-8"))
        assert Path(data["output_dir"]).is_absolute() and Path(data["tracker"]).is_absolute()
        assert all(Path(op["src"]).is_absolute() and Path(op["dst"]).is_absolute() for op in data["ops"])

    def test_source_gone_before_staging_does_not_wedge(self, env, monkeypatch):
        # coverage (no regression from F5): this process knows the rename
        # never ran, so the missing file is not the transaction's doing.
        row, files = _queued_with_files(env)
        real = tracker.FileTxn.execute

        def vanish_then_execute(self):
            files[0].unlink()
            return real(self)
        monkeypatch.setattr(tracker.FileTxn, "execute", vanish_then_execute)
        before = _read(env)
        assert _cli(env, "transition", row.id, "withdrew") == 2
        monkeypatch.setattr(tracker.FileTxn, "execute", real)
        assert _read(env) == before
        assert all(p.exists() for p in files[1:])
        assert not _leftovers(env["out"]) and not _journals(env)
        assert _add(env, "Next") == 0

    def test_unaccounted_file_keeps_the_journal(self, env, capsys):
        row, files = _queued_with_files(env)
        _crash(env, "before", "transition", row.id, "withdrew")
        staged = [p for p in _leftovers(env["out"]) if p.suffix == ".pdf"]
        assert staged
        staged[0].unlink()   # the file is now at neither end
        assert _add(env, "Next") == 2
        assert len(_journals(env)) == 1, "the journal is the only record of what happened"
        assert "could not be" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# F6 Migration deletes nothing without explicit authorization
# ---------------------------------------------------------------------------

class TestMigrationKeepsFiles:
    def _flat(self, env) -> tuple[Path, tracker.TrackerRow]:
        resume = _touch(env["out"] / "Resume.pdf")
        env["app"].write_text(f"{HEADER}\n{SEP}\n{_row(files=f'[resume]({resume})')}\n", encoding="utf-8")
        [row] = _rows(env)
        assert _cli(env, "transition", row.id, "withdrew", "--keep-files") == 0
        return resume, row

    def test_legacy_keep_files_survives_migration(self, env):
        resume, _ = self._flat(env)
        assert _migrate(env, "--apply") == 0
        assert resume.exists()
        [row] = _rows(env)
        assert row.section == "Declined" and "[resume]" in row.files

    def test_dry_run_names_what_the_flag_would_delete(self, env, capsys):
        resume, _ = self._flat(env)
        assert _migrate(env) == 0
        out = capsys.readouterr().out
        assert "--delete-declined-files" in out and "Resume.pdf" in out
        assert resume.exists()

    def test_failed_migration_save_restores_the_deletes(self, env, monkeypatch):
        resume, _ = self._flat(env)
        before = _read(env)
        real = tracker.fsutil.atomic_write_text

        def fail_tracker(path, text):
            if Path(path) == env["app"].resolve():
                raise OSError("disk full")
            return real(path, text)
        monkeypatch.setattr(tracker.fsutil, "atomic_write_text", fail_tracker)
        assert _migrate(env, "--apply", "--delete-declined-files") == 2
        monkeypatch.setattr(tracker.fsutil, "atomic_write_text", real)
        assert _read(env) == before
        assert resume.exists()
        assert not _leftovers(env["out"]) and not _journals(env)

    def test_flag_authorizes_the_legacy_delete(self, env):
        resume, _ = self._flat(env)
        assert _migrate(env, "--apply", "--delete-declined-files") == 0
        assert not resume.exists()
        assert "[resume]" not in _rows(env)[0].files
        assert not _leftovers(env["out"]) and not _journals(env)
