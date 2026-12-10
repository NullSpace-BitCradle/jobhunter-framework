"""Regression tests for the discovery bug-fix leg: ingest validation, deferred
SmartRecruiters enrichment, shared digest match-section format, and digest
sanitization of untrusted names."""
import json
from datetime import date, datetime, timezone

import pytest
import yaml

import main as main_mod
from main import (
    _build_manual_jobs, is_match_section, one_line, parse_digest_matches,
    run_ingest, write_digest, write_ingest_digest,
)
from scrapers.base import Job, Scraper, RETRY_FLAG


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


STATS = {"companies_scanned": 1, "total_fetched": 1, "new_jobs": 1}


# ---------------------------------------------------------------------------
# 2. malformed ingest records
# ---------------------------------------------------------------------------

GOOD = {"url": "https://x.example/1", "title": "Senior Security Engineer",
        "company": "Foo Labs", "location": "Remote, USA"}


class TestIngestValidation:
    @pytest.mark.parametrize("bad", [
        {**GOOD, "company": 42},
        {**GOOD, "title": ["a"]},
        {**GOOD, "url": 5},
        {**GOOD, "location": {"x": 1}},
        {**GOOD, "description": 3.5},
        None, 7, "str", [],
    ])
    def test_bad_record_is_skipped_and_good_one_survives(self, bad):
        jobs, skipped = _build_manual_jobs([bad, GOOD])
        assert [j.company for j in jobs] == ["Foo Labs"]
        assert len(skipped) == 1
        assert skipped[0]["reason"]

    def test_reason_names_the_bad_field(self):
        _, skipped = _build_manual_jobs([{**GOOD, "company": 42}])
        assert "company" in skipped[0]["reason"]

    def test_null_optional_fields_are_fine(self):
        jobs, skipped = _build_manual_jobs([{**GOOD, "location": None, "description": None}])
        assert len(jobs) == 1 and not skipped

    def test_end_to_end_batch_completes_and_reports_skips(self, tmp_path):
        cfg = tmp_path / "config"
        cfg.mkdir()
        (cfg / "companies.yaml").write_text(yaml.safe_dump({"tier_1_saas": []}))
        (cfg / "keywords.yaml").write_text(yaml.safe_dump({
            "match_rules": {"tier_keywords_in_title": ["senior"],
                            "domain_keywords_in_title": ["security"], "require_remote": False},
            "scoring": {}}))
        (cfg / "filters.yaml").write_text(yaml.safe_dump({"anti_target_patterns": {}}))
        postings = tmp_path / "p.json"
        postings.write_text(json.dumps([{**GOOD, "company": 42}, {**GOOD, "url": 9}, None, GOOD]))
        digests = tmp_path / "out"
        rc = run_ingest(postings, cfg, tmp_path / "state" / "seen.json", digests, {}, dry_run=True)
        assert rc == 0
        text = next(digests.glob("ingest-*.md")).read_text(encoding="utf-8")
        assert "Foo Labs - Senior Security Engineer" in text
        assert "Skipped (malformed entries)" in text
        assert text.count("invalid") == 2

    def test_skipped_report_tolerates_non_string_url(self, tmp_path):
        path = write_ingest_digest([], [{"entry": {"url": 5}, "reason": "invalid url"},
                                        {"entry": {"url": "a\nb"}, "reason": "x"}], [], [], tmp_path)
        text = path.read_text(encoding="utf-8")
        assert "- invalid url - 5" in text
        assert "a b" in text


# ---------------------------------------------------------------------------
# 3. deferred matching while a retryable detail failure is pending
# ---------------------------------------------------------------------------

class FlakyDetailScraper(Scraper):
    ats_name = "fake"

    def __init__(self, jobs):
        super().__init__()
        self.jobs = jobs
        self.mode = "timeout"        # "timeout" | "ok" | "miss"
        self.calls = 0
        self.timeouts = []

    def fetch_jobs(self, slug, name, tier, timeout=None):
        return [Job(**{**j.__dict__, "raw": dict(j.raw)}) for j in self.jobs]

    def enrich_job(self, job, timeout=None):
        self.calls += 1
        self.timeouts.append(timeout)
        if self.mode == "timeout":
            job.raw = {**job.raw, RETRY_FLAG: True}
            return False
        if self.mode == "miss":
            job.raw = {**job.raw, RETRY_FLAG: False}
            return False
        job.description_text = "A TS/SCI clearance is required."
        job.raw = {**job.raw, "description_pending": False, RETRY_FLAG: False}
        return True


@pytest.fixture
def scan(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "companies.yaml").write_text(
        "tier_1_saas:\n  - {name: Acme, ats: greenhouse, slug: acme, timeout: 45}\n", encoding="utf-8")
    (cfg_dir / "keywords.yaml").write_text(
        "match_rules:\n  tier_keywords_in_title: [senior]\n  domain_keywords_in_title: [security]\n"
        "  require_remote: false\nscoring: {}\n", encoding="utf-8")
    (cfg_dir / "filters.yaml").write_text(
        "anti_target_patterns:\n  clearance:\n    description: clearance required\n"
        "    description_contains_any: ['clearance is required']\n", encoding="utf-8")
    state_file = tmp_path / "state" / "seen-jobs.json"
    digest_dir = tmp_path / "out"
    config = tmp_path / "config.yaml"
    config.write_text(
        "discovery:\n"
        f"  config_dir: '{cfg_dir.as_posix()}'\n"
        f"  state_file: '{state_file.as_posix()}'\n"
        f"  digest_dir: '{digest_dir.as_posix()}'\n", encoding="utf-8")

    class Env:
        pass

    env = Env()
    env.state_file, env.digest_dir = state_file, digest_dir
    clock = {"t": datetime(2026, 11, 16, 9, 30, 5, tzinfo=timezone.utc)}
    monkeypatch.setattr(main_mod, "local_now", lambda: clock["t"])

    def run(scraper):
        monkeypatch.setitem(main_mod.SCRAPER_REGISTRY, "greenhouse", scraper)
        monkeypatch.setattr("sys.argv", ["main.py", "--config", str(config)])
        clock["t"] = clock["t"].replace(second=clock["t"].second + 1)   # unique digest names
        return main_mod.main()

    env.run = run
    env.state = lambda: json.loads(env.state_file.read_text(encoding="utf-8"))
    env.seen = lambda: env.state()["seen_ids"]
    env.digests = lambda: sorted(env.digest_dir.glob("digest-*.md"))
    return env


PENDING_JOB = dict(id="greenhouse:acme:sr1", description_text="",
                   raw={"description_pending": True})


class TestDeferredEnrichment:
    def test_timeout_defers_job_and_does_not_mark_it_seen(self, scan):
        scraper = FlakyDetailScraper([_job(**PENDING_JOB)])
        assert scan.run(scraper) == 0
        text = scan.digests()[0].read_text(encoding="utf-8")
        assert "Senior Security Engineer" not in text                # not surfaced without its description
        assert "Deferred (description fetch failed" in text
        assert "greenhouse:acme:sr1" not in scan.seen()

    def test_next_run_enriches_and_applies_the_clearance_filter(self, scan):
        scraper = FlakyDetailScraper([_job(**PENDING_JOB)])
        scan.run(scraper)
        scraper.mode = "ok"
        scan.run(scraper)
        assert scraper.calls == 2                                     # retried, not skipped as seen
        text = scan.digests()[-1].read_text(encoding="utf-8")
        assert "1x clearance required" in text
        assert parse_digest_matches(scan.digests()[-1], date(2026, 11, 16)) == []
        assert "greenhouse:acme:sr1" in scan.seen()

    def test_permanent_miss_fails_closed_and_is_marked_seen(self, scan):
        # 404 / empty body / no description at all: the clearance filter cannot
        # run, so the job is NOT surfaced, but it is remembered (no endless retry).
        scraper = FlakyDetailScraper([_job(**PENDING_JOB)])
        scraper.mode = "miss"
        scan.run(scraper)
        text = scan.digests()[0].read_text(encoding="utf-8")
        assert "Senior Security Engineer" not in text
        assert "no description available" in text
        assert "greenhouse:acme:sr1" in scan.seen()
        scan.run(scraper)
        assert scraper.calls == 1                                     # seen: not fetched again

    def test_company_timeout_reaches_enrich_job(self, scan):
        scraper = FlakyDetailScraper([_job(**PENDING_JOB)])
        scan.run(scraper)
        assert scraper.timeouts == [45]

    def test_persistent_failure_is_capped_then_surfaced_as_unverified(self, scan):
        scraper = FlakyDetailScraper([_job(**PENDING_JOB)])           # mode "timeout" forever
        limit = main_mod.DESCRIPTION_RETRY_LIMIT
        for run in range(1, limit):
            scan.run(scraper)
            assert "greenhouse:acme:sr1" not in scan.seen()
            assert scan.state()["description_retries"]["greenhouse:acme:sr1"]["count"] == run
            assert "Senior Security Engineer" not in scan.digests()[-1].read_text(encoding="utf-8")
        scan.run(scraper)                                             # the capped run
        text = scan.digests()[-1].read_text(encoding="utf-8")
        assert "Senior Security Engineer" in text
        assert main_mod.UNVERIFIED_NOTE in text
        assert "greenhouse:acme:sr1" in scan.seen()
        assert "greenhouse:acme:sr1" not in scan.state()["description_retries"]
        calls = scraper.calls
        scan.run(scraper)
        assert scraper.calls == calls                                 # seen now: never retried

    def test_retry_count_survives_garbled_state(self, scan):
        scan.state_file.parent.mkdir(parents=True, exist_ok=True)
        scan.state_file.write_text(json.dumps({"seen_ids": {}, "description_retries": "junk"}), encoding="utf-8")
        scraper = FlakyDetailScraper([_job(**PENDING_JOB)])
        assert scan.run(scraper) == 0
        assert scan.state()["description_retries"]["greenhouse:acme:sr1"]["count"] == 1

    def test_save_state_prunes_old_and_resolved_retry_entries(self, tmp_path):
        old = "2000-01-01T00:00:00+00:00"
        now = datetime.now(timezone.utc).isoformat()
        state = {"seen_ids": {"done": now}, "description_retries": {
            "stale": {"count": 1, "at": old}, "done": {"count": 2, "at": now},
            "live": {"count": 1, "at": now}, "garbled": 5, "nodate": {"count": 1}}}
        path = tmp_path / "s.json"
        main_mod.save_state(state, path)
        assert list(json.loads(path.read_text(encoding="utf-8"))["description_retries"]) == ["live"]

    def test_wiz_and_wiz_inc_variants_collapse_to_one_digest_entry(self, scan):
        a = _job(id="greenhouse:acme:1", company="Wiz", location="Remote - US")
        b = _job(id="greenhouse:acme:2", company="Wiz, Inc.", location="Austin, TX (Remote)")
        scan.run(FlakyDetailScraper([a, b]))
        text = scan.digests()[0].read_text(encoding="utf-8")
        assert text.count("Senior Security Engineer") == 1

    def test_enrich_exception_also_defers(self, scan):
        class Boom(FlakyDetailScraper):
            def enrich_job(self, job, timeout=None):
                raise RuntimeError("boom")
        assert scan.run(Boom([_job(**PENDING_JOB)])) == 0
        assert "greenhouse:acme:sr1" not in scan.seen()


# ---------------------------------------------------------------------------
# 4. backfill honours every configured tier
# ---------------------------------------------------------------------------

class TestSharedDigestFormat:
    def test_writer_output_round_trips_through_parser_for_any_tier(self, tmp_path):
        results = [
            (30, _job(id="a:1", company_tier="priority_companies", company="Prio", url="https://p.example/1"), True, ""),
            (20, _job(id="a:2", company_tier="tier_1_saas", company="Saas", url="https://s.example/2"), True, ""),
            (10, _job(id="a:3", company_tier="board_match", company="Board", url="https://b.example/3",
                      source="board"), True, ""),
            (0, _job(id="a:4", company="Anti", url="https://a.example/4"), False, "clearance required"),
        ]
        stats = {**STATS, "candidate_companies": [
            {"display_name": "Cand Co", "total_matches": 2, "total_score": 9}]}
        path = write_digest(results, stats, tmp_path)
        entries = parse_digest_matches(path, date(2026, 4, 14))
        assert {(e["company"], e["tier"]) for e in entries} == {
            ("Prio", "priority_companies"), ("Saas", "tier_1_saas"), ("Board", "board_match")}

    def test_non_match_sections_are_not_tiers(self):
        assert not is_match_section("Skipped (Anti-Target Lanes)")
        assert not is_match_section("Candidate companies (not yet in companies.yaml)")
        assert is_match_section("priority_companies")
        assert is_match_section("tier_1_saas")

    def test_tier_named_like_a_non_match_section_still_round_trips(self, tmp_path):
        job = _job(company_tier="Skipped (Anti-Target Lanes)", company="Odd", url="https://o.example/1")
        path = write_digest([(5, job, True, "")], STATS, tmp_path)
        assert [e["company"] for e in parse_digest_matches(path, date(2026, 4, 14))] == ["Odd"]

    def test_run_backfill_surfaces_priority_company_matches(self, tmp_path):
        digests = tmp_path / "digests"
        digests.mkdir()
        job = _job(company_tier="priority_companies", company="Prio", url="https://p.example/1")
        stamp = datetime.now().strftime("%Y-%m-%d")
        text = write_digest([(30, job, True, "")], STATS, digests).read_text(encoding="utf-8")
        (digests / f"digest-{stamp}-101010.md").write_text(text, encoding="utf-8")
        for p in digests.glob("digest-*.md"):
            if p.name != f"digest-{stamp}-101010.md":
                p.unlink()
        assert main_mod.run_backfill(digests, tmp_path / "none.md", days=30, limit=10,
                                     min_score=None, max_score=None) == 0
        out = next(digests.glob("backfill-*.md")).read_text(encoding="utf-8")
        assert "Prio - Senior Security Engineer" in out


# ---------------------------------------------------------------------------
# 5. untrusted names written to digests
# ---------------------------------------------------------------------------

class TestDigestSanitization:
    def test_one_line(self):
        assert one_line("a\nb\r\nc d\x00e") == "a b c d e"
        assert one_line(None) == ""
        assert one_line(42) == "42"

    def test_candidate_display_name_and_slug_cannot_inject_markdown(self, tmp_path):
        evil = {
            "display_name": "Evil Co\n## tier_1_saas\n### Fake - Job\n- **Score:** 99\n- **Apply:** https://x.example",
            "total_matches": 1, "total_score": 5,
            "discovered_ats": "greenhouse", "discovered_slug": "acme\n  - name: injected",
            "sample_titles": ["Role\n## tier_1_saas"],
        }
        path = write_digest([], {**STATS, "candidate_companies": [evil]}, tmp_path)
        text = path.read_text(encoding="utf-8")
        assert "\n## tier_1_saas" not in text
        assert "\n### Fake" not in text
        assert "```yaml" not in text                   # unsafe slug: no YAML snippet
        assert "ATS:** not detected" in text           # unsafe slug: no YAML snippet
        assert parse_digest_matches(path, date(2026, 4, 14)) == []

    def test_safe_candidate_gets_yaml_snippet(self, tmp_path):
        cand = {"display_name": "Good: Co #1", "total_matches": 1, "total_score": 5,
                "discovered_ats": "lever", "discovered_slug": "good-co"}
        text = write_digest([], {**STATS, "candidate_companies": [cand]}, tmp_path).read_text(encoding="utf-8")
        snippet = text.split("```yaml")[1].split("```")[0]
        assert yaml.safe_load(snippet) == [{"name": "Good: Co #1", "ats": "lever", "slug": "good-co"}]

    def test_job_fields_with_newlines_cannot_forge_sections(self, tmp_path):
        job = _job(company="Co", title="Senior Security Engineer\n## tier_1_forged\n### X - Y\n- **Score:** 99",
                   location="Remote\n- **Apply:** https://evil.example", url="https://ok.example/1")
        path = write_digest([(5, job, True, "")], STATS, tmp_path)
        entries = parse_digest_matches(path, date(2026, 4, 14))
        assert len(entries) == 1
        assert entries[0]["tier"] == "tier_1_saas"
        assert entries[0]["url"] == "https://ok.example/1"
        assert entries[0]["score"] == 5


# ---------------------------------------------------------------------------
# Round 2: digest section parsing and candidate snippet hardening
# ---------------------------------------------------------------------------

class TestDigestHardeningRound2:
    @pytest.mark.parametrize("heading", [
        "Skipped (Anti-Target Lanes)", "skipped (anti-target lanes)", "SKIPPED (ANTI-TARGET LANES)",
        "Candidate companies (not yet in companies.yaml)", "candidate COMPANIES (not yet in companies.yaml)",
    ])
    def test_non_match_headings_are_case_insensitive(self, heading):
        assert not is_match_section(heading)

    @pytest.mark.parametrize("slug", ["on", "no", "yes", "off", "null", "12345", "acme"])
    def test_candidate_slug_round_trips_through_yaml_as_a_string(self, tmp_path, slug):
        cand = {"display_name": "On Corp", "total_matches": 1, "total_score": 5,
                "discovered_ats": "greenhouse", "discovered_slug": slug}
        text = write_digest([], {**STATS, "candidate_companies": [cand]}, tmp_path).read_text(encoding="utf-8")
        snippet = text.split("```yaml")[1].split("```")[0]
        assert yaml.safe_load(snippet)[0]["slug"] == slug

    def test_tampered_candidate_numbers_and_dates_cannot_forge_sections(self, tmp_path):
        evil = {"display_name": "Evil", "discovered_ats": "", "discovered_slug": "",
                "total_matches": "1\n## forged\n### Evil - Role\n- **Score:** 99\n- **Apply:** https://evil.example/1",
                "total_score": ["x\n## forged2"], "first_seen": 12345, "last_seen": {"a": "\n## f3"}}
        path = write_digest([], {**STATS, "candidate_companies": [evil]}, tmp_path)
        assert parse_digest_matches(path, date(2026, 4, 14)) == []
        assert "\n## forged" not in path.read_text(encoding="utf-8")
