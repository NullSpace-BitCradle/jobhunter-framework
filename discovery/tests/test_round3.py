"""Round 3 regression tests: cross-source dedup that never hides the only
eligible copy, fail-closed enrichment that no longer swallows board twins or
runs without description filters, URL-detection false positives, retry-state
caps and explicitly marked digest sections."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

import main as main_mod
from dedup import deduplicate_cross_source, is_remote_posting
from main import match_location, parse_digest_matches, write_digest, write_ingest_digest
from scrapers.base import GONE_FLAG, Job, Scraper, RETRY_FLAG
from scrapers.smartrecruiters import SmartRecruitersScraper
from url_utils import detect_ats_from_url


def _job(**kw) -> Job:
    d = dict(
        id="greenhouse:acme:1", company="Acme", company_slug="acme",
        company_tier="tier_1_saas", title="Senior Security Engineer",
        location="Remote - US", remote=True, url="https://example.com/jobs/1",
        posted_at=datetime(2026, 4, 10, tzinfo=timezone.utc),
        description_text="Build secure systems.", source="ats",
    )
    d.update(kw)
    return Job(**d)


# ---------------------------------------------------------------------------
# 1. dedup then match_location: an eligible copy always survives
# ---------------------------------------------------------------------------

# The example config's US-remote rule, plus an on-site allow list for Boston.
RULES = {
    "require_remote": True,
    "required_location_regex": r"\b(united states|usa|u\.?s\.?a?\.?|americas|north america)\b"
                               r"|(?:^|[,\s\-/])us(?=$|[,\s\-/])",
    "local_location_regex": r"\bboston\b",
}

# (ATS location, ATS remote, board location, board remote, ids that must survive)
ATS, BRD = "greenhouse:wiz:1", "jobspy:linkedin:2"
PAIRS = [
    # multi-region remote board copy next to a narrower non-US ATS copy
    ("Remote - UK", True, "Remote - US / UK", True, [ATS, BRD]),
    ("Remote - EMEA", True, "Remote - EMEA / US", True, [ATS, BRD]),
    ("Remote - Canada", True, "Remote - US / Canada", True, [ATS, BRD]),
    ("Remote - Global", True, "Remote - Global (US)", True, [ATS, BRD]),
    # the reverse: the ATS copy names everything the board copy does
    ("Remote - US / UK", True, "Remote - UK", True, [ATS]),
    # cross-city on-site / hybrid copies
    ("San Francisco, CA, United States", False, "Boston, MA, United States", False, [ATS, BRD]),
    ("San Francisco, CA, United States (Hybrid)", False, "Boston, MA, United States (Hybrid)", False, [ATS, BRD]),
    # the remote predicate is the one match_location uses
    ("Boston, MA, United States", False, "Remote - Boston, MA, United States (Hybrid)", False, [ATS, BRD]),
    ("Remote - Boston, MA, United States (Hybrid)", False, "Boston, MA, United States", False, [ATS, BRD]),
    # countryless two-letter codes and shared filler words
    ("Remote - Toronto, CA", True, "Remote - San Francisco, CA, US", True, [ATS, BRD]),
    ("Remote - Toronto, CA", True, "Remote - San Francisco, CA", True, [ATS, BRD]),
    ("Remote - Berlin, DE", True, "Remote - Wilmington, DE, US", True, [ATS, BRD]),
    ("Remote - East Coast, Australia", True, "Remote - West Coast, US", True, [ATS, BRD]),
    ("Remote - UK", True, "Remote", True, [ATS, BRD]),
    ("Remote", True, "Remote - US", True, [ATS, BRD]),
    ("", None, "Remote - US", True, [ATS, BRD]),
    # clearly the same posting still collapses to the ATS copy
    ("Remote - US", True, "Remote - US", True, [ATS]),
    ("Remote - United States", True, "Remote, US", True, [ATS]),
    ("Remote - US / UK", True, "Remote - US", True, [ATS]),
    ("Boston, MA, US", False, "Boston, MA", False, [ATS]),
    ("Remote", True, "Remote", True, [ATS]),
]


def _pair(ats_loc, ats_remote, board_loc, board_remote):
    return [
        _job(id=ATS, company="Wiz", title="Staff Security Engineer", location=ats_loc, remote=ats_remote),
        _job(id=BRD, company="Wiz", title="Staff Security Engineer", location=board_loc,
             remote=board_remote, source="board"),
    ]


class TestDedupThenLocationFilter:
    @pytest.mark.parametrize("ats_loc,ats_remote,board_loc,board_remote,expected", PAIRS)
    def test_survivors(self, ats_loc, ats_remote, board_loc, board_remote, expected):
        jobs = _pair(ats_loc, ats_remote, board_loc, board_remote)
        assert [j.id for j in deduplicate_cross_source(jobs)] == expected

    @pytest.mark.parametrize("ats_loc,ats_remote,board_loc,board_remote,expected", PAIRS)
    def test_an_eligible_copy_always_survives(self, ats_loc, ats_remote, board_loc, board_remote, expected):
        jobs = _pair(ats_loc, ats_remote, board_loc, board_remote)
        survivors = deduplicate_cross_source(jobs)
        if any(match_location(j, RULES) for j in jobs):
            assert any(match_location(j, RULES) for j in survivors), (ats_loc, board_loc)

    def test_the_table_exercises_cases_where_only_one_copy_is_eligible(self):
        """Guard against a vacuous table: several rows must have exactly one eligible copy."""
        lone = [
            p for p in PAIRS
            if sum(match_location(j, RULES) for j in _pair(*p[:4])) == 1
        ]
        assert len(lone) >= 6

    def test_dedup_and_match_location_share_one_remote_predicate(self):
        for loc, remote in [("Remote - Boston (Hybrid)", False), ("Boston", True), ("", None),
                            ("Remote", None), ("Boston, MA", False), ("Hybrid", True)]:
            j = _job(location=loc, remote=remote)
            rules = {"require_remote": True}
            assert match_location(j, rules) is is_remote_posting(j)


class TestPendingAtsCopyDoesNotSwallowBoardCopy:
    def test_unenriched_ats_copy_keeps_a_board_copy_with_a_description(self):
        ats = _job(id="smartrecruiters:acme:sr1", description_text="", raw={"description_pending": True})
        board = _job(id="jobspy:linkedin:abc", source="board", description_text="Full clean description.")
        assert [j.id for j in deduplicate_cross_source([ats, board])] == [ats.id, board.id]

    def test_enriched_or_descriptionless_cases_still_collapse(self):
        ats_done = _job(id="smartrecruiters:acme:sr1", raw={"description_pending": False})
        board = _job(id="jobspy:linkedin:abc", source="board", description_text="Full clean description.")
        assert [j.id for j in deduplicate_cross_source([ats_done, board])] == [ats_done.id]
        ats_pending = _job(id="smartrecruiters:acme:sr1", description_text="", raw={"description_pending": True})
        board_empty = _job(id="jobspy:linkedin:abc", source="board", description_text="")
        assert [j.id for j in deduplicate_cross_source([ats_pending, board_empty])] == [ats_pending.id]


# ---------------------------------------------------------------------------
# 2. main(): fail-closed enrichment x dedup, and no description filters
# ---------------------------------------------------------------------------

class DetailScraper(Scraper):
    ats_name = "fake"

    def __init__(self, jobs, mode="miss"):
        super().__init__()
        self.jobs, self.mode, self.calls = jobs, mode, 0

    def fetch_jobs(self, slug, name, tier, timeout=None):
        return [Job(**{**j.__dict__, "raw": dict(j.raw)}) for j in self.jobs]

    def enrich_job(self, job, timeout=None):
        self.calls += 1
        job.raw = {**job.raw, RETRY_FLAG: self.mode == "timeout"}
        if self.mode == "gone":
            job.raw[GONE_FLAG] = True
        return False


class FakeBoard:
    jobs: list[Job] = []

    def fetch_jobs_by_search(self, config, rules):
        return [Job(**{**j.__dict__, "raw": dict(j.raw)}) for j in FakeBoard.jobs]


def _scan_env(tmp_path, monkeypatch, filters_yaml, board_jobs=(), scoring_yaml="{}"):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "companies.yaml").write_text(
        "tier_1_saas:\n  - {name: Acme, ats: greenhouse, slug: acme}\n", encoding="utf-8")
    jobspy = "jobspy:\n  enabled: true\n" if board_jobs else ""
    (cfg_dir / "keywords.yaml").write_text(
        "match_rules:\n  tier_keywords_in_title: [senior]\n  domain_keywords_in_title: [security]\n"
        f"  require_remote: false\nscoring: {scoring_yaml}\n" + jobspy, encoding="utf-8")
    (cfg_dir / "filters.yaml").write_text(filters_yaml, encoding="utf-8")
    state_file, digest_dir = tmp_path / "state" / "seen-jobs.json", tmp_path / "out"
    config = tmp_path / "config.yaml"
    config.write_text(
        "discovery:\n"
        f"  config_dir: '{cfg_dir.as_posix()}'\n"
        f"  state_file: '{state_file.as_posix()}'\n"
        f"  digest_dir: '{digest_dir.as_posix()}'\n", encoding="utf-8")
    monkeypatch.setattr(main_mod, "local_now", lambda: datetime(2026, 11, 16, 9, 30, 5, tzinfo=timezone.utc))
    FakeBoard.jobs = list(board_jobs)
    monkeypatch.setattr(main_mod, "JobspyScraper", FakeBoard)

    def run(scraper):
        monkeypatch.setitem(main_mod.SCRAPER_REGISTRY, "greenhouse", scraper)
        monkeypatch.setattr("sys.argv", ["main.py", "--config", str(config)])
        assert main_mod.main() == 0
        text = next(digest_dir.glob("digest-*.md")).read_text(encoding="utf-8")
        state = json.loads(state_file.read_text(encoding="utf-8"))
        for p in digest_dir.glob("digest-*.md"):
            p.unlink()
        return text, state

    return run


CLEARANCE_FILTERS = (
    "anti_target_patterns:\n  clearance:\n    description: clearance required\n"
    "    description_contains_any: ['clearance is required']\n"
)
PENDING = dict(id="greenhouse:acme:sr1", description_text="", raw={"description_pending": True})


class TestBoardTwinSurvivesFailedClosedAtsCopy:
    @pytest.mark.parametrize("mode", ["miss", "timeout"])
    def test_board_copy_with_full_description_is_surfaced(self, tmp_path, monkeypatch, mode):
        board = _job(id="jobspy:linkedin:abc123", source="board", description_text="Full clean description.",
                     url="https://linkedin.example/abc123")
        run = _scan_env(tmp_path, monkeypatch, CLEARANCE_FILTERS, [board])
        text, state = run(DetailScraper([_job(**PENDING)], mode))
        assert "Senior Security Engineer" in text
        assert "linkedin.example/abc123" in text


BOARD_BONUS = "{description_bonus: {fantastic: 9}}"


class TestKeptTwinsCollapseInMain:
    """Dedup keeps a twin unless it is clearly the same posting, so `main`'s
    collapse is where kept ATS/board twins meet."""

    @staticmethod
    def _twins(ats_desc="A plain role.", board_desc="A fantastic role."):
        ats = _job(id="greenhouse:acme:1", location="Remote - UK", description_text=ats_desc,
                   url="https://ats.example/1")
        board = _job(id="jobspy:linkedin:2", source="board", location="Remote - US / UK",
                     description_text=board_desc, url="https://board.example/2")
        return ats, board

    def test_ats_copy_beats_a_higher_scoring_board_twin(self, tmp_path, monkeypatch):
        ats, board = self._twins()
        run = _scan_env(tmp_path, monkeypatch, "anti_target_patterns: {}\n", [board], BOARD_BONUS)
        text, _ = run(DetailScraper([ats]))
        assert "ats.example/1" in text
        assert "board.example/2" not in text
        assert text.count("Senior Security Engineer") == 1

    def test_board_twin_wins_only_when_it_is_the_only_match(self, tmp_path, monkeypatch):
        ats, board = self._twins(ats_desc="A clearance is required role.")
        run = _scan_env(tmp_path, monkeypatch, CLEARANCE_FILTERS, [board])
        text, _ = run(DetailScraper([ats]))
        # Policy: every copy is judged on its own text. The ATS copy is an
        # anti-target hit; the board twin (not clearly the same posting, thinner
        # description) is judged on its own and surfaces.
        assert "board.example/2" in text
        assert "ats.example/1" not in text
        assert "1x clearance required" in text

    def test_both_copies_anti_target_are_both_counted(self, tmp_path, monkeypatch):
        ats, board = self._twins(board_desc="A clearance is required role.", ats_desc="A clearance is required role.")
        run = _scan_env(tmp_path, monkeypatch, CLEARANCE_FILTERS, [board])
        text, _ = run(DetailScraper([ats]))
        assert "Senior Security Engineer" not in text
        assert "2x clearance required" in text


class TestPostingGone:
    @pytest.mark.parametrize("filters_yaml", ["anti_target_patterns: {}\n", CLEARANCE_FILTERS])
    def test_404_is_dropped_with_or_without_description_filters(self, tmp_path, monkeypatch, filters_yaml):
        run = _scan_env(tmp_path, monkeypatch, filters_yaml)
        text, state = run(DetailScraper([_job(**PENDING)], "gone"))
        assert "Senior Security Engineer" not in text
        assert "posting no longer available" in text
        assert "greenhouse:acme:sr1" in state["seen_ids"]

    @pytest.mark.parametrize("status,gone", [(404, True), (410, True), (403, False), (500, False)])
    def test_smartrecruiters_flags_only_404_and_410_as_gone(self, status, gone):
        from unittest.mock import MagicMock, patch
        scraper = SmartRecruitersScraper()
        job = _job(id="smartrecruiters:acme:sr9", company_slug="acme", description_text="",
                   raw={"description_pending": True})
        resp = MagicMock(ok=False, status_code=status)
        with patch.object(scraper, "_throttled_get", return_value=resp):
            assert scraper.enrich_job(job) is False
        assert job.raw.get(GONE_FLAG, False) is gone

    def test_empty_job_ad_is_not_gone(self):
        from unittest.mock import MagicMock, patch
        scraper = SmartRecruitersScraper()
        job = _job(id="smartrecruiters:acme:sr9", company_slug="acme", description_text="",
                   raw={"description_pending": True})
        resp = MagicMock(ok=True, status_code=200)
        resp.json.return_value = {"jobAd": {}}
        with patch.object(scraper, "_throttled_get", return_value=resp):
            scraper.enrich_job(job)
        assert GONE_FLAG not in job.raw


class TestBoardTwinThenDeferredAtsCopy:
    def test_board_copy_surfaces_first_and_the_ats_copy_follows_once_it_resolves(self, tmp_path, monkeypatch):
        # Documented behaviour: while the SmartRecruiters copy is deferred its
        # board twin (which has a full description) is not held back. The same
        # role can therefore appear once via the board and later via the ATS.
        board = _job(id="jobspy:linkedin:abc123", source="board", description_text="Full clean description.",
                     url="https://board.example/abc123")
        run = _scan_env(tmp_path, monkeypatch, CLEARANCE_FILTERS, [board])
        scraper = DetailScraper([_job(**PENDING, url="https://ats.example/sr1")], "timeout")
        text1, _ = run(scraper)
        assert "board.example/abc123" in text1 and "ats.example/sr1" not in text1
        text2, state2 = run(scraper)
        assert "Senior Security Engineer" not in text2             # board copy is seen; ATS copy deferred
        assert state2["description_retries"]["greenhouse:acme:sr1"]["count"] == 2
        text3, _ = run(scraper)
        assert "ats.example/sr1" in text3 and main_mod.UNVERIFIED_NOTE in text3


class TestNoDescriptionFilters:
    @pytest.mark.parametrize("filters_yaml", [
        "anti_target_patterns: {}\n",
        "anti_target_patterns:\n  lane:\n    description: lane\n    title_contains_any: ['sales']\n",
    ])
    @pytest.mark.parametrize("mode", ["miss", "timeout"])
    def test_empty_description_job_is_surfaced_not_failed_closed(self, tmp_path, monkeypatch, filters_yaml, mode):
        run = _scan_env(tmp_path, monkeypatch, filters_yaml)
        text, state = run(DetailScraper([_job(**PENDING)], mode))
        assert "Senior Security Engineer" in text
        assert "no description available" not in text
        assert "Deferred" not in text
        assert main_mod.UNVERIFIED_NOTE not in text
        assert "greenhouse:acme:sr1" in state["seen_ids"]
        assert not state.get("description_retries")

    def test_a_description_rule_still_fails_closed(self, tmp_path, monkeypatch):
        run = _scan_env(tmp_path, monkeypatch, CLEARANCE_FILTERS)
        text, _ = run(DetailScraper([_job(**PENDING)], "miss"))
        assert "Senior Security Engineer" not in text
        assert "no description available" in text

    def test_filters_read_description(self):
        f = main_mod.filters_read_description
        assert not f({}) and not f(None) and not f({"anti_target_patterns": None})
        assert not f({"anti_target_patterns": {"a": {"title_contains_any": ["x"]}}})
        assert f({"anti_target_patterns": {"a": {"description_contains_any": ["x"]}}})
        assert f({"anti_target_patterns": {"a": {"description_contains_all": ["x"]}}})


class TestSmartRecruitersCompanyDescriptionOnly:
    @staticmethod
    def _fetch(job_ad):
        from unittest.mock import MagicMock, patch
        scraper = SmartRecruitersScraper()
        resp = MagicMock(ok=True, status_code=200)
        resp.json.return_value = {"totalFound": 1, "content": [{"id": "sr2", "name": "Senior Security Engineer",
                                                                 "jobAd": job_ad}]}
        with patch.object(scraper, "_throttled_get", return_value=resp):
            return scraper.fetch_jobs("acme", "Acme", "tier_1_saas")[0]

    def test_company_description_alone_is_still_pending(self):
        job = self._fetch({"sections": {"companyDescription": {"text": "<p>About Acme Corp</p>"}}})
        assert job.raw["description_pending"] is True
        assert job.description_text == ""      # boilerplate is not a description: enrichment must run

    @pytest.mark.parametrize("section", ["jobDescription", "qualifications", "additionalInformation"])
    def test_a_role_section_is_not_pending(self, section):
        job = self._fetch({"sections": {"companyDescription": {"text": "About"}, section: {"text": "<p>Role</p>"}}})
        assert "description_pending" not in job.raw
        assert "Role" in job.description_text


# ---------------------------------------------------------------------------
# 3. URL detection false positives
# ---------------------------------------------------------------------------

class TestUrlFalsePositives:
    @pytest.mark.parametrize("url", [
        "https://boards.greenhouse.io/embed.js",
        "https://boards.greenhouse.io/robots.txt",
        "https://jobs.ashbyhq.com/sitemap.xml",
        "https://boards.greenhouse.io/favicon.ico",
        "https://jobs.lever.co/styles.css",
        "https://apply.workable.com/signin",
        "https://apply.workable.com/login",
        "https://apply.workable.com/v3/accounts/acme",
        "https://jobs.lever.co/v0/postings/acme",
        "https://jobs.smartrecruiters.com/oneclick-ui",
        "https://boards.greenhouse.io/V3",
    ])
    def test_not_a_company_slug(self, url):
        assert detect_ats_from_url(url) is None

    @pytest.mark.parametrize("url,expected", [
        ("https://jobs.smartrecruiters.com/oneclick-ui/company/AcmeCorp/publication/12345",
         ("smartrecruiters", "AcmeCorp")),
        ("https://boards.greenhouse.io/cal.com/jobs/1", ("greenhouse", "cal.com")),
        ("https://jobs.lever.co/box.com", ("lever", "box.com")),
        ("https://jobs.ashbyhq.com/fly.io/abc", ("ashby", "fly.io")),
        ("https://jobs.lever.co/pdf", ("lever", "pdf")),
        ("https://boards.greenhouse.io/v2x", ("greenhouse", "v2x")),
    ])
    def test_real_slugs_still_detected(self, url, expected):
        assert detect_ats_from_url(url) == expected


# ---------------------------------------------------------------------------
# 4. retry-state caps
# ---------------------------------------------------------------------------

class TestRetryStateCaps:
    def test_count_is_capped_keeping_the_newest(self, tmp_path):
        base = datetime.now(timezone.utc)
        n = main_mod.RETRY_MAX_COUNT + 5
        retries = {f"smartrecruiters:acme:{i}": {"count": 1, "at": (base - timedelta(seconds=n - i)).isoformat()}
                   for i in range(n)}
        path = tmp_path / "s.json"
        main_mod.save_state({"seen_ids": {}, "description_retries": retries}, path)
        saved = json.loads(path.read_text(encoding="utf-8"))["description_retries"]
        assert len(saved) == main_mod.RETRY_MAX_COUNT
        assert f"smartrecruiters:acme:{n - 1}" in saved          # newest kept
        assert "smartrecruiters:acme:0" not in saved              # oldest dropped

    def test_entries_for_vanished_postings_expire_before_the_seen_id_window(self, tmp_path):
        stale = (datetime.now(timezone.utc) - timedelta(days=main_mod.RETRY_MAX_AGE_DAYS + 5)).isoformat()
        fresh = datetime.now(timezone.utc).isoformat()
        assert main_mod.RETRY_MAX_AGE_DAYS < main_mod.SEEN_ID_MAX_AGE_DAYS
        path = tmp_path / "s.json"
        main_mod.save_state({"seen_ids": {}, "description_retries": {
            "gone": {"count": 2, "at": stale}, "live": {"count": 1, "at": fresh}}}, path)
        assert list(json.loads(path.read_text(encoding="utf-8"))["description_retries"]) == ["live"]


# ---------------------------------------------------------------------------
# 5. digest sections are marked, not guessed
# ---------------------------------------------------------------------------

FORGED_TAIL = "\n## Some Future Section\n### Foo - Bar\n- **Score:** 5\n- **Apply:** https://x.example/9\n"


class TestExplicitMatchSections:
    def test_writer_marks_the_header_and_every_match_section(self, tmp_path):
        text = write_digest([(5, _job(), True, ""), (6, _job(id="b:2", company_tier="priority_companies",
                                                            url="https://p.example/2"), True, "")],
                            {"companies_scanned": 1, "total_fetched": 2, "new_jobs": 2}, tmp_path
                            ).read_text(encoding="utf-8")
        assert text.count(main_mod.DIGEST_FORMAT_MARKER) == 1
        assert text.count(main_mod.MATCH_SECTION_MARKER) == 2
        for chunk in text.split("\n## ")[1:]:
            assert chunk.splitlines()[1] == main_mod.MATCH_SECTION_MARKER

    def test_marked_digest_ignores_unmarked_sections_whatever_they_are_called(self, tmp_path):
        path = write_digest([(5, _job(url="https://ok.example/1"), True, "")],
                            {"companies_scanned": 1, "total_fetched": 1, "new_jobs": 1}, tmp_path)
        path.write_text(path.read_text(encoding="utf-8") + FORGED_TAIL, encoding="utf-8")
        assert [e["url"] for e in parse_digest_matches(path, date(2026, 4, 14))] == ["https://ok.example/1"]

    @pytest.mark.parametrize("heading", [
        "Anti-target hits", "Filtered (no match)", "Previously declined in tracker",
        "anti-TARGET hits", "New candidate companies", "Skipped (malformed entries)",
    ])
    def test_unmarked_legacy_digest_does_not_parse_non_match_headings_as_tiers(self, tmp_path, heading):
        assert not main_mod.is_match_section(heading)
        legacy = tmp_path / "digest-2026-04-14.md"
        legacy.write_text(
            f"# Job Discovery Digest\n\n## tier_1_saas\n\n### Acme - Real Role\n- **Score:** 9\n"
            f"- **Apply:** https://real.example/1\n\n## {heading}\n\n### Foo - Bar\n- **Score:** 5\n"
            f"- **Apply:** https://x.example/9\n", encoding="utf-8")
        assert [e["url"] for e in parse_digest_matches(legacy, date(2026, 4, 14))] == ["https://real.example/1"]

    def test_unmarked_legacy_digest_still_parses_any_configured_tier(self, tmp_path):
        legacy = tmp_path / "digest-2026-04-14.md"
        legacy.write_text("# D\n\n## priority_companies\n\n### Prio - Role\n- **Score:** 9\n"
                          "- **Apply:** https://p.example/1\n", encoding="utf-8")
        assert [e["tier"] for e in parse_digest_matches(legacy, date(2026, 4, 14))] == ["priority_companies"]

    def test_ingest_digest_marks_only_its_matches_section(self, tmp_path):
        anti = (0, _job(url="https://a.example/1"), False, "clearance", "")
        ok = (7, _job(url="https://ok.example/2"), True, "", "")
        text = write_ingest_digest([ok, anti], [], [_job(url="https://d.example/3")], [], tmp_path
                                   ).read_text(encoding="utf-8")
        assert text.count(main_mod.MATCH_SECTION_MARKER) == 1
        assert text.index(main_mod.MATCH_SECTION_MARKER) > text.index("## Matches")
        assert text.index(main_mod.MATCH_SECTION_MARKER) < text.index("## Anti-target hits")

    def test_job_text_cannot_forge_a_marker(self, tmp_path):
        evil = _job(company="Co", title=f"Senior Security Engineer\n{main_mod.MATCH_SECTION_MARKER}\n## x",
                    location=f"Remote\n{main_mod.DIGEST_FORMAT_MARKER}", url="https://ok.example/1")
        text = write_digest([(5, evil, True, "")], {"companies_scanned": 1, "total_fetched": 1, "new_jobs": 1},
                            tmp_path).read_text(encoding="utf-8")
        lines = [ln.strip() for ln in text.splitlines()]
        # Forged text is flattened into the middle of a `###` / `- **` line;
        # only the writer's own lines are markers.
        assert lines.count(main_mod.DIGEST_FORMAT_MARKER) == 1
        assert lines.count(main_mod.MATCH_SECTION_MARKER) == 1
        assert not any(ln.startswith("## x") for ln in lines)
