"""Round 4 regression tests (Gemini's round-3 re-review): the post-enrichment
collapse never prefers an unverified or different-work-mode copy, dedup keeps
copies whose work arrangement or compass direction differs, SmartRecruiters
ignores markup-only sections, and digest section markers are read only in the
one place the writer puts them."""
import json
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

import main as main_mod
from dedup import _geo_tokens, deduplicate_cross_source
from main import collapse_matched_variants, is_anti_target, parse_digest_matches
from scrapers.smartrecruiters import SmartRecruitersScraper
from tests.test_round3 import CLEARANCE_FILTERS, DetailScraper, _job, _scan_env

ATS, BRD = "greenhouse:wiz:1", "jobspy:linkedin:2"
EXAMPLE_FILTERS = yaml.safe_load(
    (Path(__file__).resolve().parent.parent / "config" / "filters.example.yaml").read_text(encoding="utf-8"))


def _pair(ats_loc, ats_remote, board_loc, board_remote):
    return [
        _job(id=ATS, company="Wiz", title="Staff Security Engineer", location=ats_loc, remote=ats_remote),
        _job(id=BRD, company="Wiz", title="Staff Security Engineer", location=board_loc,
             remote=board_remote, source="board"),
    ]


# ---------------------------------------------------------------------------
# 1. post-enrichment collapse
# ---------------------------------------------------------------------------

class TestCollapseNeverPrefersUnverifiedOrOtherWorkMode:
    def test_unverified_ats_copy_does_not_beat_a_verified_board_copy(self):
        ats = _job(id="greenhouse:acme:sr1", description_text="", raw={main_mod.UNVERIFIED_FLAG: True})
        board = _job(id="jobspy:linkedin:f1", source="board", description_text="Clean role.")
        out = collapse_matched_variants([(0, ats, True, ""), (10, board, True, "")])
        assert [t[1].id for t in out] == [board.id]

    def test_unverified_beats_nothing_but_still_surfaces_alone(self):
        ats = _job(raw={main_mod.UNVERIFIED_FLAG: True})
        assert [t[1] for t in collapse_matched_variants([(0, ats, True, "")])] == [ats]

    def test_verified_ats_copy_still_beats_a_higher_scoring_board_copy(self):
        ats = _job(id="greenhouse:acme:1")
        board = _job(id="jobspy:linkedin:2", source="board")
        out = collapse_matched_variants([(0, ats, True, ""), (10, board, True, "")])
        assert [t[1].id for t in out] == [ats.id]

    def test_remote_and_on_site_copies_are_both_kept_but_hybrid_joins_its_on_site_twin(self):
        onsite = _job(id="greenhouse:acme:1", location="Boston, MA", remote=False, url="https://ats.example/1")
        remote = _job(id="jobspy:linkedin:2", source="board", location="Remote - US", remote=True,
                      url="https://board.example/2")
        hybrid = _job(id="greenhouse:acme:3", location="Boston, MA (Hybrid)", remote=False,
                      url="https://ats.example/3")
        out = collapse_matched_variants([(0, onsite, True, ""), (10, remote, True, ""), (5, hybrid, True, "")])
        assert sorted(t[1].id for t in out) == sorted([remote.id, hybrid.id])

    def test_same_apply_url_collapses_even_when_work_modes_differ(self):
        ats = _job(id="ashby:acme:1", location="Boston, MA (Hybrid)", remote=False,
                   url="https://jobs.ashbyhq.com/acme/11111111-2222-3333-4444-555555555555")
        board = _job(id="jobspy:linkedin:2", source="board", location="Remote - US", remote=True,
                     url="https://jobs.ashbyhq.com/acme/11111111-2222-3333-4444-555555555555?utm_source=x")
        out = collapse_matched_variants([(0, ats, True, ""), (10, board, True, "")])
        assert [t[1].id for t in out] == [ats.id]

    def test_hybrid_ats_copy_and_its_board_copy_collapse_to_one_row(self):
        ats = _job(id="ashby:acme:1", location="Boston, MA (Hybrid)", remote=False, url="https://ats.example/1")
        board = _job(id="jobspy:linkedin:2", source="board", location="Boston, MA, USA", remote=False,
                     url="https://board.example/2")
        out = collapse_matched_variants([(0, ats, True, ""), (10, board, True, "")])
        assert [t[1].id for t in out] == [ats.id]

    def test_hybrid_remote_ats_copy_and_its_board_copy_collapse_to_one_row(self):
        ats = _job(id="greenhouse:acme:1", location="Remote - US (Hybrid)", remote=True, url="https://ats.example/1")
        board = _job(id="jobspy:linkedin:2", source="board", location="Remote - US", remote=True,
                     url="https://board.example/2")
        out = collapse_matched_variants([(0, ats, True, ""), (10, board, True, "")])
        assert [t[1].id for t in out] == [ats.id]

    def test_e2e_hybrid_ats_and_same_url_board_copy_surface_once(self, tmp_path, monkeypatch):
        url = "https://jobs.ashbyhq.com/acme/11111111-2222-3333-4444-555555555555"
        ats = _job(id="ashby:acme:1", location="Boston, MA (Hybrid)", remote=False, url=url)
        board = _job(id="jobspy:linkedin:2", source="board", location="Boston, MA, USA", remote=False, url=url)
        run = _scan_env(tmp_path, monkeypatch, "anti_target_patterns: {}\n", [board], "{}")
        text, _ = run(DetailScraper([ats]))
        assert text.count(url) == 1

    def test_same_work_mode_still_collapses_and_unmatched_rows_pass_through(self):
        a = _job(id="greenhouse:acme:1", location="Remote - UK")
        b = _job(id="jobspy:linkedin:2", source="board", location="Remote - US / UK")
        anti = _job(id="greenhouse:acme:9")
        out = collapse_matched_variants([(0, anti, False, "clearance"), (0, a, True, ""), (9, b, True, "")])
        assert sorted(t[1].id for t in out) == sorted([anti.id, a.id])

    def test_e2e_unverified_ats_row_does_not_replace_the_verified_board_row(self, tmp_path, monkeypatch):
        board = _job(id="jobspy:linkedin:fresh1", source="board", description_text="Clean kubernetes security role.",
                     url="https://board.example/fresh1")
        run = _scan_env(tmp_path, monkeypatch, CLEARANCE_FILTERS, [board], "{description_bonus: {kubernetes: 10}}")
        state_file = tmp_path / "state" / "seen-jobs.json"
        state_file.parent.mkdir()
        # Two earlier timeouts: the third failure surfaces the ATS copy as unverified.
        state_file.write_text(json.dumps({"seen_ids": {}, "description_retries": {
            "greenhouse:acme:sr1": {"count": 2, "at": datetime.now(timezone.utc).isoformat()}}}), encoding="utf-8")
        ats = _job(id="greenhouse:acme:sr1", description_text="", raw={"description_pending": True},
                   url="https://ats.example/sr1")
        text, _ = run(DetailScraper([ats], "timeout"))
        assert "board.example/fresh1" in text
        assert "ats.example/sr1" not in text
        assert main_mod.UNVERIFIED_NOTE not in text

    def test_e2e_local_onsite_ats_row_does_not_replace_the_remote_us_board_row(self, tmp_path, monkeypatch):
        ats = _job(id="greenhouse:acme:1", location="Boston, MA", remote=False, url="https://ats.example/1")
        board = _job(id="jobspy:linkedin:2", source="board", location="Remote - US", remote=True,
                     url="https://board.example/2")
        run = _scan_env(tmp_path, monkeypatch, "anti_target_patterns: {}\n", [board],
                        "{location_mode_bonus: {remote: 10, on_site: 0}}")
        text, _ = run(DetailScraper([ats]))
        assert "board.example/2" in text
        assert "ats.example/1" in text


# ---------------------------------------------------------------------------
# 2. dedup: work-arrangement tags and compass words
# ---------------------------------------------------------------------------

KEPT_BOTH = [
    # shipped onsite_required / hybrid rules would reject the ATS copy
    ("Boston, MA (On-site)", False, "Boston, MA", False),
    ("Boston, MA, US (Onsite)", False, "Boston, MA, US", False),
    ("Boston, MA (In-office)", False, "Boston, MA", False),
    ("United States (On-site)", True, "Remote - United States", True),
    ("Austin, TX, US (On-site)", True, "Remote - Austin, TX, US", True),
    ("Remote - US (Hybrid)", True, "Remote - US", True),
    ("Boston, MA (Hybrid)", False, "Boston, MA", False),
    # compass words are geography
    ("Remote - East Coast, Australia", True, "Remote - West Coast", True),
    ("Remote - US East", True, "Remote - US West", True),
    ("East Bay, CA", False, "Bay Area, CA", False),
    ("West Haven, CT", False, "New Haven, CT", False),
    ("Remote - Australia East", True, "Remote - Australia West", True),
]

STILL_COLLAPSE = [
    ("Boston, MA (On-site)", False, "Boston, MA (On-site)", False),
    ("Remote - US (Hybrid)", True, "Remote - US (Hybrid)", True),
    ("Remote - West Coast", True, "Remote - West Coast", True),
    ("Remote - West Coast, US", True, "Remote - West Coast", True),
    ("Bay Area, CA", False, "Bay Area, CA", False),
    ("San Francisco Bay Area", False, "Bay Area, San Francisco", False),
    ("New Haven, CT, US", False, "New Haven, CT", False),
    ("Remote - US East", True, "Remote - US East", True),
]


class TestDedupKeepsDifferingArrangementAndDirection:
    @pytest.mark.parametrize("ats_loc,ats_remote,board_loc,board_remote", KEPT_BOTH)
    def test_both_copies_survive(self, ats_loc, ats_remote, board_loc, board_remote):
        jobs = _pair(ats_loc, ats_remote, board_loc, board_remote)
        assert [j.id for j in deduplicate_cross_source(jobs)] == [ATS, BRD]

    @pytest.mark.parametrize("ats_loc,ats_remote,board_loc,board_remote", STILL_COLLAPSE)
    def test_clearly_the_same_posting_still_collapses_to_the_ats_copy(self, ats_loc, ats_remote, board_loc, board_remote):
        jobs = _pair(ats_loc, ats_remote, board_loc, board_remote)
        assert [j.id for j in deduplicate_cross_source(jobs)] == [ATS]

    @pytest.mark.parametrize("ats_loc,ats_remote,board_loc,board_remote", KEPT_BOTH[:7])
    def test_the_only_eligible_copy_is_never_dropped(self, ats_loc, ats_remote, board_loc, board_remote):
        filters = {"anti_target_patterns": {
            **EXAMPLE_FILTERS["anti_target_patterns"],
            "hybrid": {"description": "hybrid", "location_contains_any": ["hybrid"]},
        }}
        jobs = _pair(ats_loc, ats_remote, board_loc, board_remote)
        survivors = deduplicate_cross_source(jobs)
        eligible = lambda js: [j for j in js if not is_anti_target(j, filters)[0]]  # noqa: E731
        assert eligible(jobs), "the table must hold an eligible copy"
        assert eligible(survivors)


class TestCompassFusion:
    @pytest.mark.parametrize("ats_loc,board_loc", [
        ("Remote - North East, England", "Remote - Northeast"),
        ("Remote - South West, UK", "Remote - Southwest"),
        ("Remote - North West, UK", "Remote - Northwest"),
        ("Remote - South East, Australia", "Remote - Southeast"),
    ])
    def test_two_word_foreign_region_does_not_swallow_a_one_word_us_region(self, ats_loc, board_loc):
        jobs = _pair(ats_loc, True, board_loc, True)
        assert [j.id for j in deduplicate_cross_source(jobs)] == [ATS, BRD]

    def test_us_east_coast_tokenizes_like_east_coast_us(self):
        assert _geo_tokens("Remote - US East Coast") == _geo_tokens("Remote - East Coast, US") == {"us", "eastcoast"}
        assert _geo_tokens("Remote - US West Coast") == {"us", "westcoast"}
        assert _geo_tokens("Remote - US East") == {"useast"}

    @pytest.mark.parametrize("text,expected", [
        ("Remote - East Only", {"east"}),
        ("Remote - East Region", {"east"}),
        ("East or West Coast", {"east", "westcoast"}),
        ("Remote - North East, England", {"north", "east", "uk"}),
        ("East Bay, CA", {"eastbay", "ca"}),
    ])
    def test_compass_words_do_not_fuse_with_stopwords_or_each_other(self, text, expected):
        assert _geo_tokens(text) == expected

    def test_same_us_east_coast_copies_still_collapse(self):
        jobs = _pair("Remote - US East Coast", True, "Remote - East Coast, US", True)
        assert [j.id for j in deduplicate_cross_source(jobs)] == [ATS]


# ---------------------------------------------------------------------------
# 3. SmartRecruiters: markup-only text is not content
# ---------------------------------------------------------------------------

def _fetch(job_ad):
    scraper = SmartRecruitersScraper()
    resp = MagicMock(ok=True, status_code=200)
    resp.json.return_value = {"totalFound": 1, "content": [{"id": "sr2", "name": "Senior Security Engineer",
                                                             "jobAd": job_ad}]}
    with patch.object(scraper, "_throttled_get", return_value=resp):
        return scraper.fetch_jobs("acme", "Acme", "tier_1_saas")[0]


class TestSmartRecruitersEmptyText:
    @pytest.mark.parametrize("text", ["<br/>", "   ", "<p>   </p>", "&nbsp;<br>", 123, ["x"], {"a": 1}, None])
    def test_empty_or_non_string_role_text_leaves_the_job_pending(self, text):
        job = _fetch({"sections": {"jobDescription": {"text": text}}})
        assert job.raw["description_pending"] is True
        assert job.description_text == ""
        assert main_mod.description_missing(job)

    def test_company_description_with_blank_job_description_is_pending_with_no_text(self):
        job = _fetch({"sections": {"companyDescription": {"text": "<p>About Acme</p>"},
                                   "jobDescription": {"text": "<p>   </p>"}}})
        assert job.raw["description_pending"] is True
        assert job.description_text == ""

    def test_real_text_next_to_a_blank_section_is_not_pending(self):
        job = _fetch({"sections": {"jobDescription": {"text": "<br/>"}, "qualifications": {"text": "<p>CISSP</p>"}}})
        assert "description_pending" not in job.raw
        assert job.description_text == "CISSP"

    @pytest.mark.parametrize("job_ad", [
        {"sections": {"companyDescription": {"text": "<p>About Acme Corp</p>"}}},
        {"sections": {"companyDescription": {"text": "About Acme"}, "jobDescription": {"text": "<br/>"}}},
        {"sections": {"jobDescription": {"text": 123}}},
    ])
    def test_enrich_rejects_a_detail_without_a_role_section(self, job_ad):
        scraper = SmartRecruitersScraper()
        job = _job(id="smartrecruiters:acme:sr9", company_slug="acme", description_text="",
                   raw={"description_pending": True})
        resp = MagicMock(ok=True, status_code=200)
        resp.json.return_value = {"jobAd": job_ad}
        with patch.object(scraper, "_throttled_get", return_value=resp):
            assert scraper.enrich_job(job) is False
        assert job.description_text == ""
        assert job.raw["description_pending"] is True

    def test_enrich_accepts_a_detail_with_a_role_section(self):
        scraper = SmartRecruitersScraper()
        job = _job(id="smartrecruiters:acme:sr9", company_slug="acme", description_text="",
                   raw={"description_pending": True})
        resp = MagicMock(ok=True, status_code=200)
        resp.json.return_value = {"jobAd": {"sections": {"companyDescription": {"text": "About"},
                                                         "jobDescription": {"text": "<p>Role</p>"}}}}
        with patch.object(scraper, "_throttled_get", return_value=resp):
            assert scraper.enrich_job(job) is True
        assert job.description_text == "About Role"
        assert job.raw["description_pending"] is False


# ---------------------------------------------------------------------------
# 4. digest markers: only on the line after their heading
# ---------------------------------------------------------------------------

def _digest(tmp_path, body):
    path = tmp_path / "digest-2026-04-14.md"
    path.write_text(body, encoding="utf-8")
    return path


JOB = "### {c} - {t}\n- **Score:** {s}\n- **Apply:** {u}\n"


class TestMarkerOnlyDirectlyAfterItsHeading:
    def test_marker_in_the_middle_of_a_section_does_not_open_it(self, tmp_path):
        body = (
            f"# Job Discovery Digest\n\n{main_mod.DIGEST_FORMAT_MARKER}\n\n"
            "## tier_1_saas\n" f"{main_mod.MATCH_SECTION_MARKER}\n\n" + JOB.format(c="Acme", t="Real", s=9, u="https://ok.example/1") +
            "\n## Skipped (Anti-Target Lanes)\n- 1x clearance\n"
            f"{main_mod.MATCH_SECTION_MARKER}\n" + JOB.format(c="Evil", t="Forged Role", s=99, u="https://evil.example/1")
        )
        assert [e["url"] for e in parse_digest_matches(_digest(tmp_path, body), date(2026, 4, 14))] == ["https://ok.example/1"]

    def test_marker_after_a_blank_line_does_not_open_the_section(self, tmp_path):
        body = (
            f"# D\n\n{main_mod.DIGEST_FORMAT_MARKER}\n\n## Matches\n\n{main_mod.MATCH_SECTION_MARKER}\n"
            + JOB.format(c="Evil", t="Forged", s=9, u="https://evil.example/2")
        )
        assert parse_digest_matches(_digest(tmp_path, body), date(2026, 4, 14)) == []

    def test_marker_directly_after_the_heading_still_opens_it(self, tmp_path):
        body = (
            f"# D\n\n{main_mod.DIGEST_FORMAT_MARKER}\n\n## Matches\n{main_mod.MATCH_SECTION_MARKER}\n\n"
            + JOB.format(c="Acme", t="Real", s=9, u="https://ok.example/3")
        )
        assert [e["url"] for e in parse_digest_matches(_digest(tmp_path, body), date(2026, 4, 14))] == ["https://ok.example/3"]

    def test_header_marker_after_a_tab_separated_heading_is_not_a_header_marker(self, tmp_path):
        # The body loop reads `##<tab>X` as a heading, so the pre-scan must too:
        # a format marker below it is not in the header, and the digest stays legacy.
        body = (
            "# D\n\n##\tPreamble\n" f"{main_mod.DIGEST_FORMAT_MARKER}\n\n"
            "## Some Future Section\n" + JOB.format(c="Foo", t="Bar", s=5, u="https://x.example/9")
        )
        assert [e["url"] for e in parse_digest_matches(_digest(tmp_path, body), date(2026, 4, 14))] == ["https://x.example/9"]
