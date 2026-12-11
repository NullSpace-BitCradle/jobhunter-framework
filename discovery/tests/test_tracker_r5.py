"""Regression tests for the round-5 tracker review (Sol's re-review of round 4).

Three High regressions round 4 introduced against 7356ecc, plus the PARTLY on
round-4 finding 4, each with Sol's inputs:
  R1 an output_dir junction must not defeat shared-file protection,
  R2 a hand edit that matches a transaction's after state never unlinks its
     staged files without the commit marker,
  R3 an interrupt right after a successful rename keeps (or settles) the
     journal by checking both ends by identity,
  R4 a round-3 journal facing another transaction's marker blocks for review.
Every test here fails on dac743a (the round-4 code) except the one marked
"coverage".
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

import tracker

from .test_tracker_r3 import _add, _cli, _leftovers, _queued_with_files, _read, _row, _sectioned, _touch
from .test_tracker_r4 import _acme, _crash, _journals, _rows


@pytest.fixture
def env(tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    return {"tmp": tmp_path, "out": out, "jobs": jobs, "app": tmp_path / "applications.md"}


def _link_dir(link: Path, target: Path) -> None:
    """A directory junction on Windows (no privilege needed), a symlink elsewhere."""
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, text=True, check=True)
    else:
        os.symlink(target, link, target_is_directory=True)


# ---------------------------------------------------------------------------
# R1 output_dir through a junction
# ---------------------------------------------------------------------------

def test_junction_output_dir_keeps_a_shared_file(env):
    env["out"].rmdir()
    real = env["tmp"] / "storage" / "resumes"
    pdf = _touch(real / "Resume.pdf", "same file")
    _link_dir(env["out"], real)
    assert (env["out"] / pdf.name).samefile(pdf)
    env["app"].write_text(_sectioned({"Queued": [
        _row(files=f"[resume]({pdf})"),
        _row(company="Baker", url="https://x.test/b", files="[resume](output/Resume.pdf)"),
    ]}), encoding="utf-8")
    acme = _acme(env)
    assert _cli(env, "transition", acme.id, "withdrew") == 0
    assert pdf.exists(), "Baker still links the same file through the junction"
    baker = next(r for r in _rows(env) if r.company == "Baker")
    assert baker.files == "[resume](output/Resume.pdf)"
    assert not _leftovers(env["out"]) and not _journals(env)


# ---------------------------------------------------------------------------
# R2 a hand edit that looks like the commit
# ---------------------------------------------------------------------------

def test_hand_edit_matching_after_state_keeps_staged_files(env, capsys):
    row, [pdf] = _queued_with_files(env, exts=(".pdf",))
    before = _read(env)
    _crash(env, "before", "transition", row.id, "withdrew")
    assert _read(env) == before and not pdf.exists()
    [staged] = [p for p in _leftovers(env["out"]) if p.suffix == ".pdf"]
    # By hand: the row moved to Declined as withdrew, Files cleared; no marker.
    moved = _row(status="withdrew", notes=f"Manual update. <!-- id:{row.id} -->")
    env["app"].write_text(_sectioned({"Declined": [moved]}), encoding="utf-8")
    assert _rows(env)[0].id == row.id
    edited = _read(env)
    assert _add(env, "Next") == 2
    assert staged.exists(), "a staged file is never unlinked without the commit marker"
    assert len(_journals(env)) == 1
    assert _read(env) == edited
    assert "commit marker" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# R3 interrupt right after a successful rename
# ---------------------------------------------------------------------------

def test_interrupt_after_rename_restores_the_file(env, monkeypatch):
    row, [pdf] = _queued_with_files(env, exts=(".pdf",))
    real = tracker._rename_noclobber

    def interrupt_after_rename(src, dst):
        real(src, dst)
        if tracker.path_key(Path(src)) == tracker.path_key(pdf):
            raise KeyboardInterrupt("fault injection immediately after a successful rename")
    monkeypatch.setattr(tracker, "_rename_noclobber", interrupt_after_rename)
    with pytest.raises(KeyboardInterrupt):
        _cli(env, "transition", row.id, "applied")
    monkeypatch.setattr(tracker, "_rename_noclobber", real)
    assert _acme(env).status == "queued"
    assert pdf.exists() and not (env["out"] / "applied" / pdf.name).exists()
    assert not _leftovers(env["out"]) and not _journals(env)
    assert _add(env, "Next") == 0


def test_interrupt_after_rename_with_unaccounted_file_keeps_the_journal(env, monkeypatch):
    # The renamed file then vanishes: neither end has it, so nothing is
    # known and the journal stays.
    row, [pdf] = _queued_with_files(env, exts=(".pdf",))
    real = tracker._rename_noclobber

    def rename_then_lose(src, dst):
        real(src, dst)
        if tracker.path_key(Path(src)) == tracker.path_key(pdf):
            Path(dst).unlink()
            raise KeyboardInterrupt("fault injection")
    monkeypatch.setattr(tracker, "_rename_noclobber", rename_then_lose)
    with pytest.raises(KeyboardInterrupt):
        _cli(env, "transition", row.id, "applied")
    monkeypatch.setattr(tracker, "_rename_noclobber", real)
    assert len(_journals(env)) == 1
    assert _add(env, "Next") == 2


# ---------------------------------------------------------------------------
# R4 a round-3 journal carried across the upgrade
# ---------------------------------------------------------------------------

def _as_round3_journal(env) -> Path:
    """Turn the pending round-4 journal into the round-3 layout
    (`<output_dir>/.tracker-txn/<txn>/journal.json`, marker only)."""
    [journal] = _journals(env)
    data = json.loads(journal.read_text(encoding="utf-8"))
    legacy = env["out"].resolve() / tracker.TXN_DIRNAME / data["txn"] / tracker.JOURNAL_NAME
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({"txn": data["txn"], "tracker": data["tracker"], "ops": data["ops"]}),
                      encoding="utf-8")
    journal.unlink()
    journal.parent.rmdir()
    return legacy


def test_round3_journal_with_another_marker_blocks(env, capsys):
    row, [pdf] = _queued_with_files(env, exts=(".pdf",))
    _crash(env, "after", "transition", row.id, "applied")
    applied = env["out"] / "applied" / pdf.name
    assert applied.exists()
    legacy = _as_round3_journal(env)
    # A write with another output dir cannot see that journal and replaces
    # the tracker's marker with its own.
    alt = dict(env, out=env["tmp"] / "other")
    baker_pdf = _touch(alt["out"] / "Baker.pdf")
    assert _cli(alt, "add", "--company", "Baker", "--role", "R", "--url", "https://x.test/b",
                "--resume", str(baker_pdf)) == 0
    baker = next(r for r in _rows(env) if r.company == "Baker")
    assert _cli(alt, "transition", baker.id, "applied") == 0
    before = _read(env)
    capsys.readouterr()
    assert _add(env, "Next") == 2
    assert _read(env) == before
    assert applied.exists() and not pdf.exists(), "the committed move is not rolled back on a guess"
    assert legacy.exists()
    acme = _acme(env)
    assert acme.status == "applied" and "applied/Resume-A.pdf" in acme.files
    assert "commit marker names transaction" in capsys.readouterr().err


def test_round3_journal_without_any_marker_still_rolls_back(env):
    # coverage: with no marker at all, round 3's rule (roll back) is unchanged.
    row, [pdf] = _queued_with_files(env, exts=(".pdf",))
    _crash(env, "before", "transition", row.id, "withdrew")
    legacy = _as_round3_journal(env)
    assert "tracker-txn:" not in _read(env)
    assert _add(env, "Next") == 0
    assert pdf.exists() and not legacy.exists()
    assert _acme(env).status == "queued"
