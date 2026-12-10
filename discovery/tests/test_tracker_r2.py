"""Regression tests for the round-2 tracker audit (data-loss and integrity bugs).

Each class maps to one audit finding:
  #1 migration erasing rows, #2 decline deleting before the save, #3 lost
  updates under concurrency, #4 partial artifact moves, #5 non-unique row ids,
  #6 reordered destination headers, #7 file names with parentheses,
  #8 containment at operation time, #9 /triage wording, #10 backslash escaping.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import fsutil
import migrate_tracker
import tracker
from tracker import COLUMNS, iter_tracker_rows

DISCOVERY = Path(__file__).resolve().parent.parent
REPO = DISCOVERY.parent

HEADER = "| " + " | ".join(COLUMNS) + " |"
SEP = "|---|---|---|---|---|---|---|---|---|"
WIN = sys.platform == "win32"


def _row(date="2026-04-10", company="Acme", role="Security Engineer", status="queued",
         files="", url="https://boards.greenhouse.io/acme/jobs/1", notes="") -> str:
    return f"| {date} | {company} | {role} | {status} | {date} | 10 | {files} | {url} | {notes} |"


def _sectioned(sections: dict[str, list[str]], template: str | None = None) -> str:
    text = template if template is not None else tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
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


def _find(env, capsys, *args) -> list[dict]:
    capsys.readouterr()
    assert _cli(env, "find", *args, "--json") == 0
    return json.loads(capsys.readouterr().out)


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _leftovers(out: Path) -> list[Path]:
    """Anything a file transaction left behind (staging dirs, journals)."""
    return [p for p in out.rglob("*") if ".tracker-txn" in p.parts and p.is_file()]


# ---------------------------------------------------------------------------
# #10 Escaping: serialize and parse are exact inverses
# ---------------------------------------------------------------------------

class TestEscaping:
    @pytest.mark.parametrize("value", [
        r"QA \| Automation",
        "QA | Automation",
        "trailing backslash \\",
        r"C:\Users\x",
        r"double \\ backslash",
        r"\|\\|",
        "plain",
    ])
    def test_cell_roundtrip(self, value):
        line = tracker.format_row({"Date Applied": "2026-01-01", "Company": "A", "Role": value,
                                   "Status": "queued", "URL": "u", "Notes": value})
        [row] = list(iter_tracker_rows("\n".join([HEADER, SEP, line])))
        assert row.role == value
        assert row.notes == value
        assert row.status == "queued" and row.url == "u"

    def test_cli_add_keeps_literal_backslash_pipe(self, env, capsys):
        assert _cli(env, "add", "--company", "Acme", "--role", r"QA \| Automation", "--url", "u") == 0
        [found] = _find(env, capsys)
        assert found["role"] == r"QA \| Automation"

    def test_legacy_lone_backslash_stays_literal(self):
        [row] = list(iter_tracker_rows("\n".join([HEADER, SEP, _row(files=r"[jd](C:\jobs\JD.md)")])))
        assert row.files == r"[jd](C:\jobs\JD.md)"


# ---------------------------------------------------------------------------
# #7 Links: one parser/serializer that round-trips paths
# ---------------------------------------------------------------------------

class TestLinks:
    @pytest.mark.parametrize("target", [
        "~/output/Resume (Security).pdf",
        "C:/Users/x/Resume (Sec) (2).pdf",
        "path with spaces/Resume.pdf",
        r"C:\Users\x\Resume.pdf",
        "odd<name>.pdf",
        "unbalanced ) paren.pdf",
        "unbalanced ( paren.pdf",
        "plain/Resume-A.pdf",
    ])
    def test_link_roundtrip(self, target):
        cell = tracker.build_files_cell([("resume", target), ("jd", "jobs/JD (x).md")])
        assert [(lk.label, lk.target) for lk in tracker.parse_links(cell)] == [
            ("resume", target), ("jd", "jobs/JD (x).md")]
        # And through a whole tracker row.
        line = tracker.format_row({"Date Applied": "d", "Company": "c", "Role": "r",
                                   "Status": "queued", "Files": cell, "URL": "u"})
        [row] = list(iter_tracker_rows("\n".join([HEADER, SEP, line])))
        assert [lk.target for lk in tracker.parse_links(row.files)][0] == target

    def test_legacy_bare_link_with_balanced_parens(self):
        links = tracker.parse_links("[resume](C:/o/Resume (Security).pdf) / [jd](C:/j/JD.md)")
        assert [(lk.label, lk.target) for lk in links] == [
            ("resume", "C:/o/Resume (Security).pdf"), ("jd", "C:/j/JD.md")]

    def test_decline_deletes_file_with_parentheses(self, env, capsys):
        out = env["out"]
        pdf = _touch(out / "Resume (Security).pdf")
        tex = _touch(out / "Resume (Security).tex")
        assert _cli(env, "add", "--company", "Acme", "--role", "SE", "--url", "u",
                    "--resume", str(pdf)) == 0
        [row] = _find(env, capsys)
        assert _cli(env, "transition", row["id"], "withdrew", "--expect-status", "queued") == 0
        assert not pdf.exists() and not tex.exists()
        [after] = _find(env, capsys)
        assert "resume" not in after["files"]

    def test_legacy_paren_link_is_moved_on_submit(self, env):
        out = env["out"]
        pdf = _touch(out / "Resume (Security).pdf")
        env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({pdf.as_posix()})")]}),
                              encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "applied") == 0
        assert (out / "applied" / "Resume (Security).pdf").exists()
        [after] = list(iter_tracker_rows(env["app"]))
        [link] = [lk for lk in tracker.parse_links(after.files) if lk.label == "resume"]
        assert link.target.endswith("applied/Resume (Security).pdf")


# ---------------------------------------------------------------------------
# #5 Row ids are unique and persisted; transitions bind to a reviewed version
# ---------------------------------------------------------------------------

class TestRowIds:
    def test_saved_id_never_selects_a_new_duplicate(self, env, capsys):
        env["app"].write_text(_sectioned({"Queued": [_row(notes="first")]}), encoding="utf-8")
        [orig] = _find(env, capsys)
        # Same date/company/role/url, different notes: a re-added duplicate.
        assert _cli(env, "add", "--company", "Acme", "--role", "Security Engineer",
                    "--url", "https://boards.greenhouse.io/acme/jobs/1", "--date", "2026-04-10",
                    "--notes", "second") == 0
        rows = _find(env, capsys)
        assert len({r["id"] for r in rows}) == 2
        assert orig["id"] in {r["id"] for r in rows}
        assert _cli(env, "transition", orig["id"], "applied", "--expect-status", "queued",
                    "--keep-files") == 0
        by_notes = {r["notes"]: r for r in _find(env, capsys)}
        assert by_notes["first"]["status"] == "applied"
        assert by_notes["second"]["status"] == "queued"

    def test_ids_survive_reordering(self, env, capsys):
        env["app"].write_text(_sectioned({"Queued": [_row(notes="a"), _row(notes="b"), _row(notes="c")]}),
                              encoding="utf-8")
        before = {r["notes"]: r["id"] for r in _find(env, capsys)}
        # Move the last duplicate first; the others must keep their ids.
        assert _cli(env, "transition", before["c"], "applied", "--keep-files") == 0
        assert _cli(env, "transition", before["a"], "applied", "--keep-files") == 0
        after = {r["notes"]: r["id"] for r in _find(env, capsys)}
        assert after == before

    def test_id_marker_hidden_from_notes(self, env, capsys):
        assert _cli(env, "add", "--company", "Acme", "--role", "SE", "--url", "u", "--notes", "hi") == 0
        [r] = _find(env, capsys)
        assert r["notes"] == "hi"
        assert f"id:{r['id']}" in env["app"].read_text(encoding="utf-8")

    def test_marker_in_cell_text_cannot_set_an_id(self, env, capsys):
        assert _cli(env, "add", "--company", "Victim", "--role", "SE", "--url", "u1") == 0
        [victim] = _find(env, capsys)
        # A company name and a note carrying another row's marker (text from a JD or mail).
        assert _cli(env, "add", "--company", f"X <!-- id:{victim['id']} -->", "--role", "SE",
                    "--url", "u2", "--notes", f"hi <!-- id:{victim['id']} -->") == 0
        rows = {r["url"]: r for r in _find(env, capsys)}
        assert len({r["id"] for r in rows.values()}) == 2
        assert rows["u1"]["id"] == victim["id"]
        assert "<!--" not in rows["u2"]["company"] and "<!--" not in rows["u2"]["notes"]
        assert _cli(env, "transition", rows["u2"]["id"], "applied", "--keep-files",
                    "--note", f"<!-- id:{victim['id']} -->") == 0
        after = {r["url"]: r for r in _find(env, capsys)}
        assert after["u1"]["id"] == victim["id"] and after["u1"]["status"] == "queued"
        assert after["u2"]["id"] == rows["u2"]["id"] and after["u2"]["status"] == "applied"

    def test_marker_outside_notes_tail_is_ignored_on_read(self):
        line = _row(company="Evil <!-- id:deadbeef -->", notes="n")
        [row] = list(iter_tracker_rows("\n".join([HEADER, SEP, line])))
        assert row.id != "deadbeef" and not row.persisted

    def test_duplicate_persisted_id_is_ambiguous(self, env, capsys):
        assert _cli(env, "add", "--company", "Acme", "--role", "SE", "--url", "u") == 0
        text = env["app"].read_text(encoding="utf-8")
        line = next(ln for ln in text.splitlines() if "| Acme |" in ln)
        env["app"].write_text(text.replace(line, line + "\n" + line), encoding="utf-8")
        rows = _find(env, capsys)
        assert len(rows) == 2 and rows[0]["id"] == rows[1]["id"]
        before = env["app"].read_text(encoding="utf-8")
        assert _cli(env, "transition", rows[0]["id"], "applied", "--keep-files") == 2
        assert env["app"].read_text(encoding="utf-8") == before

    def test_expect_version_binds_to_reviewed_row(self, env, capsys):
        env["app"].write_text(_sectioned({"Queued": [_row(notes="v1")]}), encoding="utf-8")
        [r] = _find(env, capsys)
        assert r["version"]
        # The row changes after review (a hand edit to Notes).
        env["app"].write_text(env["app"].read_text(encoding="utf-8").replace("v1", "v2"), encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        assert _cli(env, "transition", r["id"], "applied", "--expect-version", r["version"]) == 2
        assert env["app"].read_text(encoding="utf-8") == before
        [r2] = _find(env, capsys)
        assert r2["id"] == r["id"] and r2["version"] != r["version"]
        assert _cli(env, "transition", r2["id"], "applied", "--expect-version", r2["version"],
                    "--keep-files") == 0

    def test_dry_run_reports_version(self, env, capsys):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        [r] = _find(env, capsys)
        capsys.readouterr()
        assert _cli(env, "transition", r["id"], "applied", "--dry-run", "--json") == 0
        assert json.loads(capsys.readouterr().out)["version"] == r["version"]


# ---------------------------------------------------------------------------
# #6 Destination header order and custom columns
# ---------------------------------------------------------------------------

def _swapped_template() -> str:
    """The template with Status and URL swapped in the In Process header."""
    text = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    i = lines.index("## In Process")
    while not lines[i].startswith("| Date"):
        i += 1
    cells = tracker.split_row(lines[i])
    a, b = cells.index("Status"), cells.index("URL")
    cells[a], cells[b] = cells[b], cells[a]
    lines[i] = "| " + " | ".join(cells) + " |"
    return "\n".join(lines) + "\n"


class TestHeaders:
    def test_reordered_destination_header(self, env):
        env["app"].write_text(_sectioned({"Queued": [_row(url="https://example.test/acme")]},
                                         template=_swapped_template()), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "applied", "--keep-files") == 0
        [after] = list(iter_tracker_rows(env["app"]))
        assert after.section == "In Process"
        assert after.status == "applied"
        assert after.url == "https://example.test/acme"

    def test_reordered_header_in_place_rewrite(self, env):
        text = "\n".join(["| URL | Status | Company | Role | Date Applied | Last Update | Notes |",
                          "|---|---|---|---|---|---|---|",
                          "| https://x.test/1 | applied | Acme | SE | 2026-01-01 | 2026-01-01 | n |"]) + "\n"
        env["app"].write_text(text, encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "ack") == 0
        [after] = list(iter_tracker_rows(env["app"]))
        assert (after.status, after.url, after.company, after.notes) == ("ack", "https://x.test/1", "Acme", "n")

    def test_custom_column_carried_when_destination_has_it(self, env):
        tpl = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
        tpl = tpl.replace("| Notes |\n|---|---|---|---|---|---|---|---|---|",
                          "| Notes | Referral |\n|---|---|---|---|---|---|---|---|---|---|")
        env["app"].write_text(_sectioned({"Queued": [_row()[:-1] + "| Jane |"]}, template=tpl),
                              encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert row.get("Referral") == "Jane"
        assert _cli(env, "transition", row.id, "applied", "--keep-files") == 0
        [after] = list(iter_tracker_rows(env["app"]))
        assert after.section == "In Process" and after.get("Referral") == "Jane"

    def test_incompatible_destination_refused_before_files(self, env):
        tpl = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
        q = tpl.index("\n## Queued\n") + 1
        ip = tpl.index("\n## In Process\n") + 1
        queued_block = tpl[q:ip].replace("| Notes |\n|---|---|---|---|---|---|---|---|---|",
                                         "| Notes | Referral |\n|---|---|---|---|---|---|---|---|---|---|")
        tpl = tpl[:q] + queued_block + tpl[ip:]
        pdf = _touch(env["out"] / "Resume-A.pdf")
        env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({pdf})")[:-1] + "| Jane |"]},
                                         template=tpl), encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "withdrew") == 2
        assert env["app"].read_text(encoding="utf-8") == before
        assert pdf.exists()


# ---------------------------------------------------------------------------
# #3 Concurrency: lock + snapshot check
# ---------------------------------------------------------------------------

def _two_queued(env) -> list[tracker.TrackerRow]:
    env["app"].write_text(_sectioned({"Queued": [
        _row(company="Acme", url="https://x.test/a"),
        _row(company="Baker", url="https://x.test/b"),
    ]}), encoding="utf-8")
    return list(iter_tracker_rows(env["app"]))


class TestConcurrency:
    def test_stale_snapshot_cannot_overwrite(self, env):
        acme, baker = _two_queued(env)
        doc1 = tracker.TrackerDoc.load(env["app"])
        doc2 = tracker.TrackerDoc.load(env["app"])
        tracker.transition(doc1, acme.id, "applied", env["out"], keep_files=True)
        with pytest.raises(tracker.TrackerError):
            tracker.transition(doc2, baker.id, "applied", env["out"], keep_files=True)
        status = {r.company: r.status for r in iter_tracker_rows(env["app"])}
        assert status == {"Acme": "applied", "Baker": "queued"}

    def test_parallel_cli_processes_lose_nothing(self, env):
        n = 6
        env["app"].write_text(_sectioned({"Queued": [
            _row(company=f"Co{i}", url=f"https://x.test/{i}") for i in range(n)]}), encoding="utf-8")
        rows = list(iter_tracker_rows(env["app"]))
        code = ("import sys, tracker; sys.exit(tracker.main(sys.argv[1:]))")
        procs = [subprocess.Popen(
            [sys.executable, "-c", code, "--tracker", str(env["app"]), "--output-dir", str(env["out"]),
             "--config", str(env["tmp"] / "nope.yaml"), "transition", r.id, "applied", "--keep-files"],
            cwd=DISCOVERY, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for r in rows]
        codes = [p.wait(timeout=60) for p in procs]
        assert codes == [0] * n, [p.stderr.read() for p in procs]
        assert {r.status for r in iter_tracker_rows(env["app"])} == {"applied"}

    def test_live_lock_blocks_writer(self, env):
        [acme, _] = _two_queued(env)
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock = Path(str(env["app"]) + ".lock")
            lock.write_text(json.dumps({"pid": holder.pid, "host": tracker._hostname(),
                                        "token": "other", "time": time.time()}), encoding="utf-8")
            before = env["app"].read_text(encoding="utf-8")
            assert _cli(env, "--lock-timeout", "0.3", "transition", acme.id, "applied") == 2
            assert env["app"].read_text(encoding="utf-8") == before
            assert lock.exists()
        finally:
            holder.kill()
            holder.wait()

    def test_stale_lock_from_dead_process_is_broken(self, env):
        [acme, _] = _two_queued(env)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        lock = Path(str(env["app"]) + ".lock")
        lock.write_text(json.dumps({"pid": dead.pid, "host": tracker._hostname(),
                                    "token": "gone", "time": time.time()}), encoding="utf-8")
        assert _cli(env, "--lock-timeout", "2", "transition", acme.id, "applied", "--keep-files") == 0
        assert not lock.exists()

    def test_unwritable_lock_dir_fails_within_timeout(self, env, monkeypatch):
        [acme, _] = _two_queued(env)
        real_open = os.open
        lock = str(env["app"]) + ".lock"

        def denied(path, *a, **k):
            if str(path) == lock:
                raise PermissionError(13, "Access is denied", path)
            return real_open(path, *a, **k)
        monkeypatch.setattr(os, "open", denied)
        start = time.monotonic()
        assert _cli(env, "--lock-timeout", "0.3", "transition", acme.id, "applied") == 2
        assert time.monotonic() - start < 5

    def test_unbreakable_stale_lock_fails_within_timeout(self, env, monkeypatch):
        [acme, _] = _two_queued(env)
        Path(str(env["app"]) + ".lock").write_text(json.dumps(
            {"pid": 0, "host": tracker._hostname(), "token": "dead", "time": 0}), encoding="utf-8")

        def no_rename(*a, **k):
            raise PermissionError(13, "Access is denied")
        monkeypatch.setattr(os, "rename", no_rename)
        start = time.monotonic()
        assert _cli(env, "--lock-timeout", "0.3", "transition", acme.id, "applied", "--keep-files") == 2
        assert time.monotonic() - start < 5

    def test_lock_is_released_after_error(self, env):
        [acme, _] = _two_queued(env)
        assert _cli(env, "transition", acme.id, "hired") == 2
        assert not Path(str(env["app"]) + ".lock").exists()

    def test_stats_hook_skips_when_locked(self, env, monkeypatch):
        import update_tracker_stats as uts
        _two_queued(env)
        text = env["app"].read_text(encoding="utf-8")
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            Path(str(env["app"]) + ".lock").write_text(json.dumps(
                {"pid": holder.pid, "host": tracker._hostname(), "token": "o", "time": time.time()}),
                encoding="utf-8")
            monkeypatch.setattr(uts, "TRACKER_PATH", env["app"])
            monkeypatch.setattr(sys, "argv", ["update_tracker_stats.py"])
            assert uts.main() == 0
            assert env["app"].read_text(encoding="utf-8") == text
        finally:
            holder.kill()
            holder.wait()


# ---------------------------------------------------------------------------
# #2 File operations are staged; a failed save changes nothing
# ---------------------------------------------------------------------------

def _queued_with_files(env, exts=(".pdf", ".tex", ".txt")) -> tuple[tracker.TrackerRow, list[Path]]:
    out = env["out"]
    files = [_touch(out / f"Resume-A{ext}") for ext in exts]
    env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({files[0]})")]}), encoding="utf-8")
    [row] = list(iter_tracker_rows(env["app"]))
    return row, files


def _fail_save(monkeypatch, env):
    """Make only the tracker save fail (another program holds the file)."""
    real = fsutil.atomic_write_text

    def boom(path, text, *a, **k):
        if Path(path) == env["app"]:
            raise PermissionError("tracker locked by another program")
        return real(path, text, *a, **k)
    monkeypatch.setattr(fsutil, "atomic_write_text", boom)


class TestStagedFileOps:
    def test_decline_save_failure_keeps_files(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        before = env["app"].read_text(encoding="utf-8")
        _fail_save(monkeypatch, env)
        assert _cli(env, "transition", row.id, "withdrew", "--expect-status", "queued") == 2
        assert env["app"].read_text(encoding="utf-8") == before
        assert all(p.exists() for p in files)
        assert _leftovers(env["out"]) == []

    def test_submit_save_failure_moves_files_back(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        _fail_save(monkeypatch, env)
        assert _cli(env, "transition", row.id, "applied") == 2
        assert all(p.exists() for p in files)
        assert not (env["out"] / "applied" / "Resume-A.pdf").exists()
        assert _leftovers(env["out"]) == []

    def test_crash_before_commit_is_rolled_back_on_next_run(self, env, monkeypatch):
        row, files = _queued_with_files(env)
        _fail_save(monkeypatch, env)
        monkeypatch.setattr(tracker.FileTxn, "rollback", lambda self: False)  # simulate a hard crash
        assert _cli(env, "transition", row.id, "withdrew") == 2
        assert not files[0].exists(), "precondition: the crash left the file staged"
        monkeypatch.undo()
        # A dry run changes nothing, not even recovery.
        assert _cli(env, "transition", row.id, "withdrew", "--dry-run") == 0
        assert not files[0].exists() and _leftovers(env["out"])
        # The next real write recovers first: the tracker was never committed.
        assert _cli(env, "add", "--company", "B", "--role", "R", "--url", "u2") == 0
        assert all(p.exists() for p in files)
        assert _leftovers(env["out"]) == []
        [acme] = [r for r in iter_tracker_rows(env["app"]) if r.company == "Acme"]
        assert acme.status == "queued"

    def test_crash_after_commit_is_finalized_on_next_run(self, env, monkeypatch, capsys):
        row, files = _queued_with_files(env)
        monkeypatch.setattr(tracker.FileTxn, "finalize", lambda self: [])
        assert _cli(env, "transition", row.id, "withdrew") == 0
        assert _leftovers(env["out"]), "precondition: staged files remain"
        monkeypatch.undo()
        assert _cli(env, "add", "--company", "B", "--role", "R", "--url", "u2") == 0
        assert _leftovers(env["out"]) == []
        assert not any(p.exists() for p in files)
        [declined] = [r for r in iter_tracker_rows(env["app"]) if r.company == "Acme"]
        assert declined.status == "withdrew"

    def test_successful_decline_leaves_no_staging(self, env):
        row, files = _queued_with_files(env)
        assert _cli(env, "transition", row.id, "withdrew") == 0
        assert not any(p.exists() for p in files)
        assert _leftovers(env["out"]) == []


# ---------------------------------------------------------------------------
# #4 Artifact groups move together; a row never adopts a file it didn't own
# ---------------------------------------------------------------------------

class TestArtifactGroups:
    def test_partial_group_is_not_moved(self, env, capsys):
        out = env["out"]
        pdf = _touch(out / "Resume.pdf", "new")
        tex = _touch(out / "Resume.tex", "new")
        old = _touch(out / "applied" / "Resume.tex", "old application")
        env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({pdf})")]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "applied") == 0
        assert pdf.exists() and tex.exists(), "the group stays together"
        assert not (out / "applied" / "Resume.pdf").exists()
        assert old.read_text(encoding="utf-8") == "old application"
        [after] = list(iter_tracker_rows(env["app"]))
        assert "applied/" not in after.files
        capsys.readouterr()
        assert _cli(env, "transition", row.id, "withdrew", "--dry-run") == 0
        plan = capsys.readouterr().out
        doomed = [ln.split("\t", 1)[1] for ln in plan.splitlines() if ln.strip().startswith("would-delete")]
        assert sorted(Path(p).name for p in doomed) == ["Resume.pdf", "Resume.tex"]
        assert all(Path(p).parent == out for p in doomed), "only the row's own group, never applied/"

    def test_conflict_on_missing_extension_still_blocks(self, env):
        out = env["out"]
        pdf = _touch(out / "Resume.pdf")
        _touch(out / "applied" / "Resume.txt", "someone else's")
        env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({pdf})")]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "applied") == 0
        assert pdf.exists() and not (out / "applied" / "Resume.pdf").exists()

    def test_whole_group_moves(self, env):
        row, files = _queued_with_files(env)
        assert _cli(env, "transition", row.id, "applied") == 0
        assert not any(p.exists() for p in files)
        assert all((env["out"] / "applied" / p.name).exists() for p in files)


# ---------------------------------------------------------------------------
# #8 Containment validated on the resolved path, at operation time
# ---------------------------------------------------------------------------

def _mklink_junction(link: Path, target: Path) -> None:
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"cannot create a junction: {r.stdout}{r.stderr}")


def _short_name(p: Path) -> str | None:
    if not WIN:
        return None
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, 1024)
    return buf.value if n else None


class TestContainmentR2:
    @pytest.mark.skipif(not WIN, reason="junctions are Windows-only")
    def test_junction_out_of_output_dir_refused(self, env):
        outside = env["tmp"] / "outside"
        victim = _touch(outside / "Resume-J.pdf")
        _mklink_junction(env["out"] / "jlink", outside)
        assert tracker.check_contained(env["out"] / "jlink" / "Resume-J.pdf", env["out"]) is not None
        env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({env['out'] / 'jlink' / 'Resume-J.pdf'})")]}),
                              encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "withdrew") == 0
        assert victim.exists()

    @pytest.mark.skipif(not WIN, reason="junctions are Windows-only")
    def test_output_dir_itself_behind_a_junction(self, env):
        real = env["tmp"] / "real_out"
        real.mkdir()
        link = env["tmp"] / "out_link"
        _mklink_junction(link, real)
        f = _touch(real / "Resume-K.pdf")
        assert tracker.check_contained(link / "Resume-K.pdf", link) is None
        assert tracker.safe_delete(link / "Resume-K.pdf", link) == "deleted"
        assert not f.exists()

    def test_symlink_file_refused(self, env):
        outside = _touch(env["tmp"] / "secret.pdf")
        link = env["out"] / "Resume-S.pdf"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError) as e:
            pytest.skip(f"cannot create a symlink here: {e}")
        assert tracker.check_contained(link, env["out"]) is not None
        assert tracker.safe_delete(link, env["out"]) == "refused"
        assert outside.exists() and link.is_symlink()

    @pytest.mark.skipif(not WIN, reason="case-insensitive paths are a Windows/macOS default")
    def test_case_variant_of_output_dir_is_inside(self, env):
        f = _touch(env["out"] / "Resume-C.pdf")
        variant = env["out"].parent / env["out"].name.upper() / "RESUME-C.PDF"
        assert tracker.check_contained(variant, env["out"]) is None
        assert tracker.check_contained(env["out"].parent / "OUTPUT_evil" / "x.pdf", env["out"]) is not None
        assert f.exists()

    def test_dotdot_inside_and_outside(self, env):
        assert tracker.check_contained(env["out"] / "sub" / ".." / "Resume.pdf", env["out"]) is None
        assert tracker.check_contained(env["out"] / ".." / "Resume.pdf", env["out"]) is not None

    @pytest.mark.skipif(not WIN, reason="drive-relative paths are Windows-only")
    def test_drive_relative_refused(self, env):
        assert "drive" in tracker.check_contained(Path("Q:Resume.pdf"), env["out"])
        drive = env["out"].drive  # same drive, still relative to that drive's cwd
        assert tracker.check_contained(Path(f"{drive}Resume.pdf"), env["out"]) is not None

    @pytest.mark.skipif(not WIN, reason="UNC paths are Windows-only")
    def test_unc_refused_lexically_and_fast(self, env):
        start = time.monotonic()
        for p in (r"\\nonexistent-host-r2\share\Resume.pdf", r"\\?\C:\x\Resume.pdf",
                  r"\\.\C:\x\Resume.pdf", "//nonexistent-host-r2/share/Resume.pdf"):
            assert tracker.check_contained(Path(p), env["out"]) is not None, p
        assert time.monotonic() - start < 2

    @pytest.mark.parametrize("name", ["Resume.pdf::$DATA", "Resume.pdf:hidden.pdf", "Resume.pdf:$DATA"])
    def test_stream_syntax_refused(self, env, name):
        assert tracker.check_contained(env["out"] / name, env["out"]) is not None

    def test_stream_in_directory_component_refused(self, env):
        assert tracker.check_contained(env["out"] / "dir::$INDEX_ALLOCATION" / "Resume.pdf", env["out"]) is not None

    @pytest.mark.skipif(not WIN, reason="8.3 names are Windows-only")
    def test_8dot3_alias_checked_on_real_name(self, env):
        real = _touch(env["out"] / "evilname.texx")
        short = _short_name(real)
        if not short or Path(short).name.lower() == real.name.lower():
            pytest.skip("8.3 short names are disabled on this volume")
        alias = Path(short)
        assert alias.suffix.lower() == ".tex", "fixture: the alias carries an allowed extension"
        assert alias.resolve().name == real.name, "resolve() expands the 8.3 alias"
        assert tracker.check_contained(alias, env["out"]) is not None
        assert tracker.safe_delete(alias, env["out"]) == "refused"
        assert real.exists()

    @pytest.mark.skipif(not WIN, reason="per-directory case sensitivity is a Windows feature")
    def test_case_sensitive_directory(self, env):
        d = env["out"] / "cs"
        d.mkdir()
        r = subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(d), "enable"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            pytest.skip(f"cannot enable case sensitivity (needs admin/WSL feature): {r.stdout.strip()}")
        a = _touch(d / "Resume.pdf", "a")
        b = _touch(d / "resume.pdf", "b")
        assert tracker.safe_delete(a, env["out"]) == "deleted"
        assert b.exists()


# ---------------------------------------------------------------------------
# #1 Migration accounts for every row and writes atomically
# ---------------------------------------------------------------------------

DASH_SEP = "| - | - | - | - | - | - | - | - | - |"


class TestMigrateR2:
    def _args(self, env, *extra):
        return ["--tracker", str(env["app"]), "--jd-dir", str(env["jobs"]),
                "--output-dir", str(env["out"]), "--config", str(env["tmp"] / "nope.yaml"), *extra]

    def test_single_dash_separator_rows_survive(self, env):
        env["app"].write_text("# Tracker\n\n## Applications\n\n" + HEADER + "\n" + DASH_SEP + "\n"
                              + _row(company="Qco") + "\n" + _row(company="Aco", status="applied") + "\n",
                              encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 0
        rows = {r.company: r.section for r in iter_tracker_rows(env["app"])}
        assert rows == {"Qco": "Queued", "Aco": "In Process"}

    def test_unaccounted_row_refuses_apply(self, env, capsys):
        # Rows under a header with no separator: the parser can't place them.
        env["app"].write_text("## Applications\n\n" + HEADER + "\n" + _row(company="Lost") + "\n",
                              encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 2
        assert env["app"].read_text(encoding="utf-8") == before
        assert "Lost" in capsys.readouterr().err

    def test_rerun_never_overwrites_first_backup(self, env):
        env["app"].write_text("## Applications\n\n" + HEADER + "\n" + SEP + "\n" + _row() + "\n",
                              encoding="utf-8")
        original = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 0
        env["app"].write_text(env["app"].read_text(encoding="utf-8").replace("Acme", "Acme2"),
                              encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 0
        first = env["tmp"] / "applications.md.pre-migrate.bak"
        assert first.read_text(encoding="utf-8") == original

    def test_existing_first_backup_is_kept_and_next_is_numbered(self, env):
        first = env["tmp"] / "applications.md.pre-migrate.bak"
        first.write_text("an earlier tracker's backup\n", encoding="utf-8")
        env["app"].write_text("## Applications\n\n" + HEADER + "\n" + SEP + "\n" + _row() + "\n",
                              encoding="utf-8")
        source = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 0
        assert first.read_text(encoding="utf-8") == "an earlier tracker's backup\n"
        assert (env["tmp"] / "applications.md.pre-migrate_2.bak").read_text(encoding="utf-8") == source

    def test_failed_write_leaves_tracker_intact(self, env, monkeypatch):
        env["app"].write_text("## Applications\n\n" + HEADER + "\n" + SEP + "\n" + _row() + "\n",
                              encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        app = env["app"]
        real_write = Path.write_text

        def short_write(self, data, *a, **k):
            if self == app:
                real_write(self, data[: len(data) // 3], *a, **k)
                raise OSError("disk full")
            return real_write(self, data, *a, **k)

        def boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_text", short_write)
        monkeypatch.setattr(fsutil, "atomic_write_text", boom)
        try:
            migrate_tracker.main(self._args(env, "--apply"))
        except OSError:
            pass
        assert app.read_text(encoding="utf-8") == before

    def test_custom_column_refuses_migration(self, env, capsys):
        env["app"].write_text("## Applications\n\n" + HEADER[:-1] + "| Referral |\n" + SEP + "---|\n"
                              + _row()[:-1] + "| Jane |\n", encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 2
        assert env["app"].read_text(encoding="utf-8") == before

    def test_migration_persists_ids(self, env, capsys):
        env["app"].write_text("## Applications\n\n" + HEADER + "\n" + SEP + "\n"
                              + _row(notes="a") + "\n" + _row(notes="b", status="applied") + "\n",
                              encoding="utf-8")
        before = {r.notes: r.id for r in iter_tracker_rows(env["app"])}
        assert migrate_tracker.main(self._args(env, "--apply")) == 0
        after = {r.notes: r.id for r in iter_tracker_rows(env["app"])}
        assert after == before


# ---------------------------------------------------------------------------
# #9 /triage describes match-sender as plausibility, not verification
# ---------------------------------------------------------------------------

class TestTriageWording:
    def test_triage_says_plausibility_and_prefers_provider_auth(self):
        text = (REPO / ".claude" / "commands" / "triage.md").read_text(encoding="utf-8").lower()
        assert "plausib" in text
        assert "dkim" in text and "authenticat" in text
        assert "does not verify" in text
        assert "--expect-version" in text
        for name in ("decline.md", "submitted.md"):
            assert "--expect-version" in (REPO / ".claude" / "commands" / name).read_text(encoding="utf-8")
