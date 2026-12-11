"""Tests for tracker.py (schema, parser, CLI, file containment) and
migrate_tracker.py (dry run, contained deletes)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import migrate_tracker
import tracker
from tracker import (
    COLUMNS, SECTIONS, STATUSES, SECTION_FOR_STATUS,
    check_contained, escape_cell, iter_tracker_rows, safe_delete, split_row,
)

HEADER = "| " + " | ".join(COLUMNS) + " |"
SEP = "|---|---|---|---|---|---|---|---|---|"


def _row(date="2026-04-10", company="Acme", role="Security Engineer", status="queued",
         files="", url="https://boards.greenhouse.io/acme/jobs/1", notes="") -> str:
    return f"| {date} | {company} | {role} | {status} | {date} | 10 | {files} | {url} | {notes} |"


def _sectioned(sections: dict[str, list[str]]) -> str:
    """A tracker built from the real template with rows dropped into sections."""
    text = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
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
    app = tmp_path / "applications.md"
    return {"tmp": tmp_path, "out": out, "jobs": jobs, "app": app}


def _cli(env, *args) -> int:
    return tracker.main(["--tracker", str(env["app"]), "--output-dir", str(env["out"]),
                         "--config", str(env["tmp"] / "nope.yaml"), *args])


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

class TestSchema:
    def test_every_status_has_a_section(self):
        assert set(SECTION_FOR_STATUS) == set(STATUSES)
        assert set(SECTION_FOR_STATUS.values()) == set(SECTIONS)

    def test_template_matches_schema(self):
        """applications.template.md must carry exactly the schema's sections,
        columns and statuses, so the prose and the code cannot drift."""
        text = tracker.TEMPLATE_PATH.read_text(encoding="utf-8")
        _, blocks = tracker.template_sections(text)
        assert list(blocks) == list(SECTIONS)
        for section, block in blocks.items():
            header = next(ln for ln in block.splitlines() if ln.startswith("| Date"))
            assert split_row(header) == list(COLUMNS), section
        legend = re.findall(r"^- `([a-z_]+)` - ", text, re.M)
        assert legend == list(STATUSES)
        routing = {}
        for m in re.finditer(r"^\| `## ([A-Za-z ]+)` \| (.+) \|$", text, re.M):
            routing[m.group(1)] = re.findall(r"`([a-z_]+)`", m.group(2))
        for status, section in SECTION_FOR_STATUS.items():
            assert status in routing[section]

    def test_main_aliases_follow_schema(self):
        import main
        assert main._TRACKER_TERMINAL_STATUSES == {"withdrew", "withdrawn", "rejected", "declined_anti_target"}
        assert "queued" in main._TRACKER_ALL_STATUSES


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

class TestParser:
    def test_escaped_pipe_does_not_shift_columns(self):
        text = "\n".join([HEADER, SEP, _row(role=r"Engineer \| Platform", status="applied")])
        [row] = list(iter_tracker_rows(text))
        assert row.role == "Engineer | Platform"
        assert row.status == "applied"
        assert row.url == "https://boards.greenhouse.io/acme/jobs/1"

    def test_escape_roundtrip(self):
        value = "Engineer | Platform"
        line = tracker.format_row({"Date Applied": "2026-01-01", "Company": "A|B", "Role": value,
                                   "Status": "queued", "URL": "u"})
        [row] = list(iter_tracker_rows("\n".join([HEADER, SEP, line])))
        assert row.company == "A|B"
        assert row.role == value
        assert escape_cell("a\nb | c") == r"a b \| c"

    def test_legacy_unescaped_pipe_in_notes_folds_into_notes(self):
        text = "\n".join([HEADER, SEP, _row(notes="first | second")])
        [row] = list(iter_tracker_rows(text))
        assert row.notes == "first | second"

    def test_sections_tracked_and_other_tables_ignored(self):
        text = _sectioned({
            "Queued": [_row(company="Q")],
            "In Process": [_row(company="P", status="applied")],
            "Declined": [_row(company="D", status="withdrew")],
        })
        rows = list(iter_tracker_rows(text))
        assert [(r.company, r.section) for r in rows] == [
            ("Q", "Queued"), ("P", "In Process"), ("D", "Declined")]
        # The preamble's `| Section | Statuses |` routing table yields no rows.
        assert all(r.section in SECTIONS for r in rows)

    def test_no_sections_and_markdown_urls(self):
        text = "\n".join([HEADER, SEP,
                          _row(url="<https://x.example/jobs/1>"),
                          _row(url="[link](https://x.example/jobs/2)")])
        rows = list(iter_tracker_rows(text))
        assert [r.section for r in rows] == [None, None]
        assert [r.url for r in rows] == ["https://x.example/jobs/1", "https://x.example/jobs/2"]

    def test_ids_are_stable_and_unique(self):
        text = "\n".join([HEADER, SEP, _row(), _row(), _row(company="Other")])
        rows = list(iter_tracker_rows(text))
        assert len({r.id for r in rows}) == 3
        assert rows[1].id == rows[0].id + "-2"
        # Round 3: an unmarked row's id is a digest of its content (so a hand
        # reorder can never hand a reviewed id to another row), and every
        # write stamps it as a marker. A persisted id survives status changes.
        stamped = "\n".join([HEADER, SEP, _row(status="applied", notes=f"<!-- id:{rows[0].id} -->")])
        moved = list(iter_tracker_rows(stamped))
        assert moved[0].id == rows[0].id and moved[0].persisted

    def test_blank_line_or_text_between_rows_keeps_the_table(self):
        text = "\n".join([HEADER, SEP, _row(company="A"), "", "stray note", _row(company="B")])
        assert [r.company for r in iter_tracker_rows(text)] == ["A", "B"]

    def test_unicode_line_separators_stay_inside_the_cell(self):
        text = "\n".join([HEADER, SEP, _row(company="A", notes="one two\x85three\x0cfour"),
                          _row(company="B")])
        rows = list(iter_tracker_rows(text))
        assert [r.company for r in rows] == ["A", "B"]
        assert escape_cell("one two\x85three") == "one two three"

    def test_missing_file_yields_nothing(self, tmp_path):
        assert list(iter_tracker_rows(tmp_path / "missing.md")) == []
        assert list(iter_tracker_rows(None)) == []

    def test_main_loaders_use_escape_aware_parser(self, tmp_path):
        from main import load_repeat_decline_pairs, load_tracker_identity_keys
        path = tmp_path / "applications.md"
        rows = [_row(company="Fivetran", role=r"Sales \| Engineer", status="declined_anti_target",
                     url=f"https://boards.greenhouse.io/f/jobs/{i}") for i in range(3)]
        path.write_text("\n".join([HEADER, SEP, *rows]) + "\n", encoding="utf-8")
        urls, pairs = load_tracker_identity_keys(path)
        assert "https://boards.greenhouse.io/f/jobs/2" in urls
        assert len(load_repeat_decline_pairs(path, threshold=3)) == 1


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------

class TestContainment:
    def test_inside_with_allowed_extension_ok(self, env):
        assert check_contained(env["out"] / "Resume-A.pdf", env["out"]) is None
        assert check_contained(env["out"] / "applied" / "Resume-A.TXT", env["out"]) is None

    @pytest.mark.parametrize("rel", [
        "../outside.pdf",                 # traversal
        "../output_evil/Resume.pdf",      # sibling sharing the prefix
    ])
    def test_outside_output_dir_refused(self, env, rel):
        assert "outside output_dir" in check_contained(env["out"] / rel, env["out"])

    @pytest.mark.parametrize("name", ["Resume.md", "Resume", "Resume.pdf.exe", "notes.docx"])
    def test_wrong_extension_refused(self, env, name):
        assert "extension" in check_contained(env["out"] / name, env["out"])

    def test_stream_name_refused(self, env):
        assert check_contained(env["out"] / "Resume.pdf:evil.pdf", env["out"]) is not None

    def test_safe_delete_refuses_and_keeps_file(self, env, caplog):
        victim = _touch(env["tmp"] / "precious.pdf")
        jd = _touch(env["out"] / "Job_Description-A-B.md")
        assert safe_delete(victim, env["out"]) == "refused"
        assert safe_delete(jd, env["out"]) == "refused"
        assert victim.exists() and jd.exists()
        assert "REFUSED delete" in caplog.text

    def test_safe_delete_dry_run_keeps_file(self, env):
        f = _touch(env["out"] / "Resume-A.pdf")
        assert safe_delete(f, env["out"], dry_run=True) == "would-delete"
        assert f.exists()
        assert safe_delete(f, env["out"]) == "deleted"
        assert not f.exists()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestCli:
    def test_add_creates_tracker_from_template_and_find(self, env, capsys):
        rc = _cli(env, "add", "--company", "Acme", "--role", "Engineer | Platform",
                  "--url", "https://boards.greenhouse.io/acme/jobs/9", "--score", "12")
        assert rc == 0
        text = env["app"].read_text(encoding="utf-8")
        assert r"Engineer \| Platform" in text
        [row] = list(iter_tracker_rows(env["app"]))
        assert (row.section, row.status, row.role) == ("Queued", "queued", "Engineer | Platform")
        capsys.readouterr()
        assert _cli(env, "find", "acme", "--json") == 0
        found = json.loads(capsys.readouterr().out)
        assert [r["id"] for r in found] == [row.id]

    def test_add_declined_anti_target_routes_to_declined(self, env):
        _cli(env, "add", "--company", "Acme", "--role", "SE", "--url", "u",
             "--status", "declined_anti_target", "--notes", "sales lane")
        [row] = list(iter_tracker_rows(env["app"]))
        assert row.section == "Declined"

    def test_find_exact_company_beats_substring(self, env, capsys):
        env["app"].write_text(_sectioned({"Queued": [_row(company="Acme"), _row(company="Acme Labs")]}),
                              encoding="utf-8")
        _cli(env, "find", "Acme", "--json")
        assert [r["company"] for r in json.loads(capsys.readouterr().out)] == ["Acme"]
        _cli(env, "find", "labs", "--json")
        assert [r["company"] for r in json.loads(capsys.readouterr().out)] == ["Acme Labs"]

    def test_submitted_moves_row_and_files(self, env, capsys):
        out = env["out"]
        for ext in (".pdf", ".tex", ".txt"):
            _touch(out / f"Resume-A{ext}")
            _touch(out / f"Cover-A{ext}")
        jd = _touch(env["jobs"] / "Job_Description-Acme-SE.md")
        files = f"[resume]({out / 'Resume-A.pdf'}) / [cover]({out / 'Cover-A.pdf'}) / [jd]({jd})"
        env["app"].write_text(_sectioned({"Queued": [_row(files=files)]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))

        assert _cli(env, "transition", row.id, "applied", "--expect-status", "queued") == 0
        [after] = list(iter_tracker_rows(env["app"]))
        assert (after.section, after.status) == ("In Process", "applied")
        for ext in (".pdf", ".tex", ".txt"):
            assert (out / "applied" / f"Resume-A{ext}").exists()
            assert not (out / f"Resume-A{ext}").exists()
        assert "applied/Resume-A.pdf" in after.files
        assert "[jd](" in after.files and jd.exists()

    def test_decline_deletes_only_contained_generated_files(self, env):
        out = env["out"]
        for ext in (".pdf", ".tex", ".txt"):
            _touch(out / f"Resume-A{ext}")
        victim = _touch(env["tmp"] / "elsewhere" / "Cover-A.pdf")
        jd = _touch(env["jobs"] / "Job_Description-Acme-SE.md")
        files = f"[resume]({out / 'Resume-A.pdf'}) / [cover]({victim}) / [jd]({jd})"
        env["app"].write_text(_sectioned({"Queued": [_row(files=files)]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))

        assert _cli(env, "transition", row.id, "withdrew", "--note", "Declined via /decline: closed.") == 0
        [after] = list(iter_tracker_rows(env["app"]))
        assert (after.section, after.status) == ("Declined", "withdrew")
        assert not any((out / f"Resume-A{ext}").exists() for ext in (".pdf", ".tex", ".txt"))
        assert victim.exists(), "a cover link outside output_dir must never be deleted"
        assert jd.exists()
        # The resume link goes with its files; the refused cover keeps its
        # link, because that file is still on disk.
        assert after.files == f"[cover]({victim}) / [jd]({jd})"
        assert after.notes.endswith("Declined via /decline: closed.")

    def test_files_linked_by_another_row_are_never_touched(self, env, capsys):
        """A re-application reuses the file names; declining one row must not
        delete the files the other row still links."""
        out = env["out"]
        f = _touch(out / "Resume-A.pdf")
        files = f"[resume]({f})"
        env["app"].write_text(_sectioned({
            "Queued": [_row(date="2026-05-01", files=files)],
            "In Process": [_row(date="2026-04-01", status="applied", files=files)],
        }), encoding="utf-8")
        queued = next(r for r in iter_tracker_rows(env["app"]) if r.section == "Queued")
        assert _cli(env, "transition", queued.id, "withdrew") == 0
        assert f.exists()
        assert "shared" in capsys.readouterr().out
        # The shared file is also not moved to applied/ for the other row's sibling.
        env["app"].write_text(_sectioned({
            "Queued": [_row(date="2026-05-01", files=files), _row(date="2026-05-02", files=files)],
        }), encoding="utf-8")
        first = list(iter_tracker_rows(env["app"]))[0]
        assert _cli(env, "transition", first.id, "applied") == 0
        assert f.exists() and not (out / "applied" / "Resume-A.pdf").exists()

    def test_write_keeps_a_backup(self, env):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "applied", "--keep-files") == 0
        assert (env["tmp"] / "applications.md.bak").read_text(encoding="utf-8") == before

    def test_unexpected_error_is_exit_2_not_duplicate(self, env):
        env["app"].mkdir()  # a directory where the tracker file should be
        assert _cli(env, "dup-check", "https://x.example/1", "A", "B") == 2

    def test_non_ascii_names_roundtrip(self, env, capsys):
        assert _cli(env, "add", "--company", "Łódź Labs", "--role", "Ingénieur 🔐", "--url", "u") == 0
        [row] = list(iter_tracker_rows(env["app"]))
        assert (row.company, row.role) == ("Łódź Labs", "Ingénieur 🔐")
        assert _cli(env, "transition", row.id, "applied") == 0

    def test_transition_dry_run_changes_nothing(self, env, capsys):
        f = _touch(env["out"] / "Resume-A.pdf")
        env["app"].write_text(_sectioned({"Queued": [_row(files=f"[resume]({f})")]}), encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "withdrew", "--dry-run") == 0
        assert env["app"].read_text(encoding="utf-8") == before
        assert f.exists()
        assert "would-delete" in capsys.readouterr().out

    @pytest.mark.parametrize("old,new", [
        ("applied", "queued"),           # regression
        ("screen", "ack"),               # regression
        ("ack", "ack"),                  # repeat
        ("rejected", "interview"),       # terminal
        ("withdrawn", "applied"),        # legacy terminal alias
        ("applied", "declined_anti_target"),
        ("queued", "hired"),             # unknown
    ])
    def test_refused_transitions(self, env, old, new):
        env["app"].write_text("\n".join([HEADER, SEP, _row(status=old)]) + "\n", encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, new) == 2
        assert env["app"].read_text(encoding="utf-8") == before

    def test_expect_status_mismatch_refused(self, env):
        env["app"].write_text(_sectioned({"In Process": [_row(status="applied")]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "withdrew", "--expect-status", "queued") == 2

    def test_triage_fast_forward_and_rejection(self, env):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        assert _cli(env, "transition", row.id, "ack") == 0
        assert _cli(env, "transition", row.id[:6], "rejected", "--note", "not a fit") == 0
        [after] = list(iter_tracker_rows(env["app"]))
        assert (after.section, after.status) == ("Rejected", "rejected")

    def test_unknown_id(self, env):
        env["app"].write_text(_sectioned({"Queued": [_row()]}), encoding="utf-8")
        assert _cli(env, "transition", "deadbeef", "applied") == 2

    def test_stats_line_refreshed(self, env):
        text = _sectioned({"Queued": [_row()]}).replace(
            "## Status legend", "**Current state:** stale\n\n## Status legend", 1)
        env["app"].write_text(text, encoding="utf-8")
        [row] = list(iter_tracker_rows(env["app"]))
        _cli(env, "transition", row.id, "applied", "--keep-files")
        assert "Queued 0 | In Process 1 |" in env["app"].read_text(encoding="utf-8")

    def test_dup_check(self, env, capsys):
        env["app"].write_text(_sectioned({
            "Rejected": [_row(status="rejected", url="https://www.linkedin.com/jobs/view/42?trk=a")],
        }), encoding="utf-8")
        assert _cli(env, "dup-check", "https://www.linkedin.com/jobs/view/42?trk=b", "X", "Y") == 1
        assert "\turl\t" in capsys.readouterr().out
        assert _cli(env, "dup-check", "https://other.example/1", "Acme", "Security Engineer (Remote)") == 1
        assert "company+role" in capsys.readouterr().out
        assert _cli(env, "dup-check", "https://other.example/1", "Acme", "Product Manager") == 0


# ---------------------------------------------------------------------------
# match-sender (triage)
# ---------------------------------------------------------------------------

class TestMatchSender:
    ROWS_TEXT = "\n".join([
        HEADER, SEP,
        _row(company="Acme Corp", url="https://careers.acme.com/jobs/1"),
        _row(company="Wiz", url="https://boards.greenhouse.io/wiz/jobs/2"),
        _row(company="Globex", url="https://www.linkedin.com/jobs/view/3"),
    ])

    def _rows(self):
        return list(iter_tracker_rows(self.ROWS_TEXT))

    def test_company_domain(self):
        kind, rows = tracker.match_sender(self._rows(), "Talent <talent@mail.acme.com>")
        assert kind == "company" and [r.company for r in rows] == ["Acme Corp"]
        kind, rows = tracker.match_sender(self._rows(), "jobs@acmecorp.io")
        assert [r.company for r in rows] == ["Acme Corp"]

    def test_ats_sender_needs_company_in_subject(self):
        kind, rows = tracker.match_sender(self._rows(), "no-reply@us.greenhouse.io",
                                          "Thank you for applying to Wiz")
        assert kind == "ats" and [r.company for r in rows] == ["Wiz"]
        assert tracker.match_sender(self._rows(), "no-reply@greenhouse.io", "Thanks!") == ("none", [])

    def test_mention_alone_never_matches(self):
        # Free-mail sender naming a company, display-name spoofing, and lookalike domains.
        assert tracker.match_sender(self._rows(), "recruiter@gmail.com", "Acme Corp role") == ("none", [])
        assert tracker.match_sender(self._rows(), "Acme Corp <hr@evil.example>", "Acme Corp") == ("none", [])
        assert tracker.match_sender(self._rows(), "hr@acme.com.evil.example") == ("none", [])

    @pytest.mark.parametrize("header", [
        '"Acme <hr@acme.com>" <x@evil.example>',   # address inside the display name
        "x@evil.example (hr@acme.com)",            # address inside a comment
        "hr@acme.com, x@evil.example",             # more than one address
        "hr@acme.com@evil.example",                # malformed
    ])
    def test_display_name_and_comment_spoofing(self, header):
        assert tracker.match_sender(self._rows(), header) == ("none", [])

    def test_ats_subject_match_is_whole_word(self):
        rows = list(iter_tracker_rows("\n".join([HEADER, SEP, _row(company="Box")])))
        assert tracker.match_sender(rows, "no-reply@greenhouse.io", "Check your inbox") == ("none", [])
        kind, hits = tracker.match_sender(rows, "no-reply@greenhouse.io", "Your application to Box")
        assert kind == "ats" and len(hits) == 1

    def test_job_board_url_does_not_vouch_for_board_mail(self):
        assert tracker.match_sender(self._rows(), "jobs-noreply@linkedin.com", "Globex") == ("none", [])


# ---------------------------------------------------------------------------
# migrate_tracker
# ---------------------------------------------------------------------------

LEGACY_HEADER = "## Applications\n\n" + HEADER + "\n" + SEP + "\n"


class TestMigrate:
    def _setup(self, env):
        out = env["out"]
        inside = [_touch(out / f"Resume-D{ext}") for ext in (".pdf", ".tex", ".txt")]
        outside = _touch(env["tmp"] / "keep" / "Cover-D.pdf")
        wrong_ext = _touch(out / "Resume-E.md")
        _touch(env["jobs"] / "Job_Description-Dco-Role.md")
        legacy = (
            "# Applications Tracker\n\n" + LEGACY_HEADER
            + _row(company="Qco", role="Role") + "\n"
            + _row(company="Aco", role="Role", status="applied") + "\n\n"
            + "## Declined\n\n" + HEADER + "\n" + SEP + "\n"
            + _row(company="Dco", role="Role", status="withdrew",
                   files=f"[resume]({inside[0]}) / [cover]({outside})") + "\n"
            + _row(company="Eco", role="Role", status="declined_anti_target",
                   files=f"[resume]({wrong_ext})") + "\n"
        )
        env["app"].write_text(legacy, encoding="utf-8")
        return inside, outside, wrong_ext

    def _args(self, env, *extra):
        return ["--tracker", str(env["app"]), "--jd-dir", str(env["jobs"]),
                "--output-dir", str(env["out"]), "--config", str(env["tmp"] / "nope.yaml"), *extra]

    # The legacy Declined delete needs --delete-declined-files since round 4
    # (a Declined row may have kept its files on purpose); these tests cover
    # the delete planner, so they pass it.
    @pytest.mark.parametrize("flags", [(), ("--dry-run",)])
    def test_dry_run_changes_nothing(self, env, capsys, flags):
        inside, outside, wrong_ext = self._setup(env)
        before = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, *flags, "--delete-declined-files")) == 0
        assert env["app"].read_text(encoding="utf-8") == before
        assert all(p.exists() for p in inside + [outside, wrong_ext])
        assert not list(env["tmp"].glob("applications.md*.bak"))
        out = capsys.readouterr().out
        assert "DRY RUN" in out and "refused" in out

    def test_dry_run_and_apply_are_exclusive(self, env):
        self._setup(env)
        with pytest.raises(SystemExit):
            migrate_tracker.main(self._args(env, "--dry-run", "--apply"))

    def test_apply_routes_rows_and_contains_deletes(self, env, caplog):
        inside, outside, wrong_ext = self._setup(env)
        assert migrate_tracker.main(self._args(env, "--apply", "--delete-declined-files")) == 0
        rows = {r.company: r for r in iter_tracker_rows(env["app"])}
        assert rows["Qco"].section == "Queued"
        assert rows["Aco"].section == "In Process"
        assert rows["Dco"].section == "Declined"
        assert "[jd](" in rows["Dco"].files
        assert not any(p.exists() for p in inside), "contained resume files are deleted"
        assert outside.exists(), "a link outside output_dir is refused"
        assert wrong_ext.exists(), "a non-allowlisted extension is refused"
        assert "REFUSED delete" in caplog.text
        # Output starts from the template preamble.
        assert "## Status legend" in env["app"].read_text(encoding="utf-8")

    def test_apply_keeps_files_linked_outside_declined_and_its_own_backup(self, env):
        f = _touch(env["out"] / "Resume-S.pdf")
        env["app"].write_text(
            LEGACY_HEADER
            + _row(company="Sco", status="applied", files=f"[resume]({f})") + "\n"
            + _row(company="Sco", date="2026-05-01", status="withdrew", files=f"[resume]({f})") + "\n",
            encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply", "--delete-declined-files")) == 0
        assert f.exists()
        assert (env["tmp"] / "applications.md.pre-migrate.bak").read_text(encoding="utf-8") == before

    def test_unknown_status_aborts_without_writing(self, env):
        env["app"].write_text(LEGACY_HEADER + _row(status="aplied") + "\n", encoding="utf-8")
        before = env["app"].read_text(encoding="utf-8")
        assert migrate_tracker.main(self._args(env, "--apply")) == 2
        assert env["app"].read_text(encoding="utf-8") == before
