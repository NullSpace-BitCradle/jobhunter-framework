"""Regression tests for the two data-loss regressions in Sol's final round-5
review of the tracker (both fail on e10e49f, pass after):

  P1 `absolute()` must not collapse `link/..` lexically before the
     filesystem follows `link` (it named a different directory, so withdraw
     deleted an unrelated Resume.pdf),
  P2 recovery removes only the temp files a dead journal write leaves
     (`.<txn>.json.<rand>.tmp`), never another file in `<tracker>.txn/`.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import tracker

from .test_tracker_r3 import _add


@pytest.fixture
def env(tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    return {"tmp": tmp_path, "out": out, "app": tmp_path / "applications.md"}


def test_absolute_keeps_dotdot_after_a_symlink(tmp_path):
    physical = tmp_path / "physical" / "nested"
    physical.mkdir(parents=True)
    (tmp_path / "physical" / "output").mkdir()
    lexical = tmp_path / "lexical"
    lexical.mkdir()
    (lexical / "output").mkdir()
    try:
        os.symlink(physical, lexical / "jump", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a directory symlink here")
    given = lexical / "jump" / ".." / "output"
    got = tracker.absolute(given)
    assert ".." not in got.parts, "absolute() left '..' unresolved"
    # Whatever the OS itself means by the path (POSIX follows `jump` first and
    # lands in physical/; Win32 collapses `..` before following links), the
    # tracker must mean the same file, never the other directory's.
    assert tracker.canonical(got) == Path(os.path.realpath(given))


def test_absolute_makes_relative_paths_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert tracker.absolute("output") == tmp_path / "output"
    assert tracker.absolute(tmp_path) == tmp_path


def test_unrelated_tmp_file_in_txn_dir_is_never_deleted(env):
    assert _add(env, "Acme") == 0
    reg = tracker.journal_dir_for(env["app"])
    reg.mkdir(exist_ok=True)
    notes = reg / ".notes.tmp"
    notes.write_text("mine", encoding="utf-8")
    _add(env, "Baker")          # may refuse; must not delete
    assert notes.read_text(encoding="utf-8") == "mine"


def test_dead_journal_write_tmp_is_still_cleaned(env):
    assert _add(env, "Acme") == 0
    reg = tracker.journal_dir_for(env["app"])
    reg.mkdir(exist_ok=True)
    stale = reg / ".123-abcdef.json.k3j_x9q2.tmp"
    stale.write_text("{", encoding="utf-8")
    assert _add(env, "Baker") == 0
    assert not stale.exists()


def test_journal_tmp_pattern_matches_fsutil_names():
    assert tracker._JOURNAL_TMP_RE.fullmatch(".1733870000-0a1b2c.json.abc_123.tmp")
    for name in (".notes.tmp", ".x.json.y.tmp", "1-a.json", ".1-a.json.tmp",
                 ".123-abcdef.json.k3j_x9q2.tmp\n"):
        assert not tracker._JOURNAL_TMP_RE.fullmatch(name), repr(name)


def test_trailing_dotdot_output_dir_means_the_parent(tmp_path):
    out = tmp_path / "output"
    (out / "child").mkdir(parents=True)
    assert tracker.absolute(out / "child" / "..") == out.resolve()


def test_dotdot_keeps_a_linked_output_name_after_it(tmp_path, monkeypatch):
    storage = tmp_path / "storage" / "resumes"
    storage.mkdir(parents=True)
    (tmp_path / "work").mkdir()
    try:
        os.symlink(storage, tmp_path / "output", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a directory symlink here")
    monkeypatch.chdir(tmp_path / "work")
    got = tracker.absolute("../output")
    assert got.name == "output", "the alias after '..' was resolved away"
    assert got == tmp_path.resolve() / "output"


def test_relative_dotdot_resolves_against_cwd(tmp_path, monkeypatch):
    (tmp_path / "a" / "b").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "a" / "b")
    assert tracker.absolute("../out") == (tmp_path / "a" / "out").resolve()
