"""Unit tests for ATS scrapers. Mocks HTTP responses to test field mapping and error handling."""
import json
from datetime import datetime
from unittest.mock import patch, MagicMock, PropertyMock

import pytest

from scrapers.greenhouse import GreenhouseScraper
from scrapers.lever import LeverScraper
from scrapers.ashby import AshbyScraper
from scrapers.smartrecruiters import SmartRecruitersScraper
from scrapers.workable import WorkableScraper
from scrapers.base import Job

import requests


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mock_response(status_code=200, json_data=None, text="", raise_exc=None):
    """Build a mock requests.Response."""
    if raise_exc:
        m = MagicMock()
        m.side_effect = raise_exc
        return m
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.json.return_value = json_data
    resp.text = text
    return resp


def _patch_session(scraper, return_value=None, side_effect=None):
    """Patch a scraper's _throttled_get method."""
    return patch.object(scraper, "_throttled_get",
                        return_value=return_value,
                        side_effect=side_effect)


COMPANY = ("testco", "Test Company", "tier_1_saas")


# ---------------------------------------------------------------------------
# Greenhouse
# ---------------------------------------------------------------------------

GREENHOUSE_RESPONSE = {
    "jobs": [
        {
            "id": 12345,
            "title": "Principal Security Engineer",
            "location": {"name": "Remote - US"},
            "absolute_url": "https://boards.greenhouse.io/testco/jobs/12345",
            "updated_at": "2026-04-01T12:00:00Z",
            "content": "<p>Build secure systems.</p>",
        },
        {
            "id": 67890,
            "title": "Staff Engineer",
            "location": {"name": "New York, NY (On-site)"},
            "absolute_url": "https://boards.greenhouse.io/testco/jobs/67890",
            "updated_at": "2026-03-28T08:00:00Z",
            "content": "<b>Design</b> stuff.",
        },
    ]
}


class TestGreenhouseScraper:
    def test_happy_path(self):
        scraper = GreenhouseScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=GREENHOUSE_RESPONSE)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 2
        j = jobs[0]
        assert j.id == "greenhouse:testco:12345"
        assert j.title == "Principal Security Engineer"
        assert j.location == "Remote - US"
        assert j.remote is True
        assert j.url == "https://boards.greenhouse.io/testco/jobs/12345"
        assert j.posted_at == datetime.fromisoformat("2026-04-01T12:00:00+00:00")
        assert "Build secure systems" in j.description_text
        # Second job: on-site
        assert jobs[1].remote is False

    def test_posted_date_prefers_first_publish_over_updated_at(self):
        """An edited old posting must not look fresh: updated_at moves on every edit."""
        for first_key in ("first_published_at", "first_published"):
            data = {"jobs": [{
                "id": 1, "title": "Staff Security Engineer",
                "location": {"name": "Remote - US"},
                "absolute_url": "https://boards.greenhouse.io/testco/jobs/1",
                first_key: "2026-01-02T00:00:00Z",
                "updated_at": "2026-04-20T00:00:00Z",
                "content": "",
            }]}
            scraper = GreenhouseScraper()
            with _patch_session(scraper, return_value=_mock_response(json_data=data)):
                j = scraper.fetch_jobs(*COMPANY)[0]
            assert j.posted_at == datetime.fromisoformat("2026-01-02T00:00:00+00:00"), first_key

    def test_posted_date_falls_back_to_updated_at(self):
        """The documented list response only has updated_at; still better than None."""
        scraper = GreenhouseScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=GREENHOUSE_RESPONSE)):
            j = scraper.fetch_jobs(*COMPANY)[0]
        assert j.posted_at == datetime.fromisoformat("2026-04-01T12:00:00+00:00")

    def test_404(self):
        scraper = GreenhouseScraper()
        with _patch_session(scraper, return_value=_mock_response(404)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert jobs == []

    def test_timeout(self):
        scraper = GreenhouseScraper()
        with _patch_session(scraper, side_effect=requests.Timeout("timed out")):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert jobs == []

    def test_empty_board(self):
        scraper = GreenhouseScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data={"jobs": []})):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert jobs == []


# ---------------------------------------------------------------------------
# Lever
# ---------------------------------------------------------------------------

LEVER_RESPONSE = [
    {
        "id": "aaa-bbb-ccc",
        "text": "Senior Security Architect",
        "categories": {"location": "Remote, US", "commitment": "Full-time"},
        "workplaceType": "remote",
        "hostedUrl": "https://jobs.lever.co/testco/aaa-bbb-ccc",
        "createdAt": 1743465600000,  # 2025-04-01 in ms
        "descriptionPlain": "Design architecture for cloud security.",
    }
]


class TestLeverScraper:
    def test_happy_path(self):
        scraper = LeverScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=LEVER_RESPONSE)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 1
        j = jobs[0]
        assert j.id == "lever:testco:aaa-bbb-ccc"
        assert j.title == "Senior Security Architect"
        assert j.remote is True
        assert "cloud security" in j.description_text

    def test_404(self):
        scraper = LeverScraper()
        with _patch_session(scraper, return_value=_mock_response(404)):
            assert scraper.fetch_jobs(*COMPANY) == []

    def test_unexpected_shape(self):
        scraper = LeverScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data={"error": "bad"})):
            assert scraper.fetch_jobs(*COMPANY) == []


# ---------------------------------------------------------------------------
# Ashby
# ---------------------------------------------------------------------------

# Documented shape (developers.ashbyhq.com Public Job Posting API): `location`,
# `publishedAt`, `workplaceType`, and NO `id` (the posting uuid is in `jobUrl`).
ASHBY_RESPONSE = {
    "jobs": [
        {
            "title": "Staff Threat Researcher",
            "location": "United States",
            "isRemote": True,
            "workplaceType": "Remote",
            "isListed": True,
            "jobUrl": "https://jobs.ashbyhq.com/testco/5a1b2c3d-0000-4000-8000-000000000001",
            "applyUrl": "https://jobs.ashbyhq.com/testco/5a1b2c3d-0000-4000-8000-000000000001/application",
            "publishedAt": "2026-04-05T00:00:00.000+00:00",
            "descriptionPlain": "Hunt threats across the ecosystem.",
        },
        {
            "title": "Principal Detection Engineer",
            "location": "Austin, TX",
            "isRemote": True,           # Ashby sets this for Hybrid too
            "workplaceType": "Hybrid",
            "jobUrl": "https://jobs.ashbyhq.com/testco/5a1b2c3d-0000-4000-8000-000000000002",
            "publishedAt": "2026-04-06T00:00:00.000+00:00",
            "descriptionPlain": "Detect things.",
        },
        {
            "title": "Staff SRE",
            "location": "Denver, CO",
            "isRemote": False,
            "workplaceType": "OnSite",
            "jobUrl": "https://jobs.ashbyhq.com/testco/5a1b2c3d-0000-4000-8000-000000000003",
        },
    ]
}

# Legacy shape this scraper originally read (id / locationName / publishedDate).
ASHBY_LEGACY_RESPONSE = {
    "jobs": [
        {
            "id": "ash-001",
            "title": "Staff Threat Researcher",
            "locationName": "United States",
            "isRemote": True,
            "jobUrl": "https://jobs.ashbyhq.com/testco/ash-001",
            "publishedDate": "2026-04-05T00:00:00Z",
            "descriptionPlain": "Hunt threats across the ecosystem.",
        }
    ]
}


class TestAshbyScraper:
    def test_documented_shape(self):
        scraper = AshbyScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=ASHBY_RESPONSE)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 3
        j = jobs[0]
        # No `id` in the documented shape: derived from the jobUrl uuid.
        assert j.id == "ashby:testco:5a1b2c3d-0000-4000-8000-000000000001"
        assert j.title == "Staff Threat Researcher"
        assert j.location == "United States"          # from `location`, not locationName
        assert j.remote is True
        assert j.posted_at == datetime.fromisoformat("2026-04-05T00:00:00+00:00")  # publishedAt
        assert j.url.endswith("000000000001")

    def test_documented_shape_survives_the_location_filter(self):
        """Regression: reading `locationName` left location empty, so Ashby jobs
        failed required_location_regex and dropped silently."""
        import re
        scraper = AshbyScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=ASHBY_RESPONSE)):
            j = scraper.fetch_jobs(*COMPANY)[0]
        assert re.search(r"\b(united states|usa)\b", j.location.lower())

    def test_hybrid_is_not_remote_and_is_marked(self):
        from main import classify_work_mode
        scraper = AshbyScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=ASHBY_RESPONSE)):
            jobs = scraper.fetch_jobs(*COMPANY)
        hybrid, onsite = jobs[1], jobs[2]
        assert hybrid.remote is False          # despite isRemote: true
        assert "Hybrid" in hybrid.location
        assert classify_work_mode(hybrid) == "hybrid"
        assert onsite.remote is False
        assert classify_work_mode(onsite) == "on_site"
        assert classify_work_mode(jobs[0]) == "remote"

    def test_legacy_shape_still_parses(self):
        scraper = AshbyScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=ASHBY_LEGACY_RESPONSE)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 1
        j = jobs[0]
        assert j.id == "ashby:testco:ash-001"
        assert j.location == "United States"
        assert j.remote is True
        assert j.posted_at == datetime.fromisoformat("2026-04-05T00:00:00+00:00")

    def test_posting_without_id_or_url_is_skipped_not_fatal(self):
        data = {"jobs": [{"title": "Ghost"}, ASHBY_RESPONSE["jobs"][0]]}
        scraper = AshbyScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            assert len(scraper.fetch_jobs(*COMPANY)) == 1

    def test_timeout(self):
        scraper = AshbyScraper()
        with _patch_session(scraper, side_effect=requests.ReadTimeout("read timed out")):
            assert scraper.fetch_jobs(*COMPANY) == []


# ---------------------------------------------------------------------------
# SmartRecruiters
# ---------------------------------------------------------------------------

# Documented list shape: summaries only, NO `jobAd` (it comes from the detail endpoint).
SMARTRECRUITERS_RESPONSE = {
    "totalFound": 1,
    "content": [
        {
            "id": "sr-001",
            "uuid": "00000000-0000-4000-8000-000000000001",
            "name": "Principal VM Engineer",
            "location": {"city": "Denver", "region": "CO", "country": "US", "remote": True},
            "releasedDate": "2026-04-02T10:00:00Z",
            "ref": "https://api.smartrecruiters.com/v1/companies/testco/postings/sr-001",
        }
    ],
}

# Detail endpoint (/postings/{id}) carries the job ad.
SMARTRECRUITERS_DETAIL = {
    "id": "sr-001",
    "jobAd": {"sections": {
        "jobDescription": {"title": "Job Description", "text": "<p>Manage vulnerability programs.</p>"},
        "qualifications": {"title": "Qualifications", "text": "<ul><li>CISSP is required</li></ul>"},
    }},
}

# Legacy shape this scraper originally assumed (jobAd inline in the list).
SMARTRECRUITERS_LEGACY_RESPONSE = {
    "totalFound": 1,
    "content": [
        {
            "id": "sr-001",
            "name": "Principal VM Engineer",
            "location": {"city": "Denver", "region": "CO", "country": "US", "remote": True},
            "releasedDate": "2026-04-02T10:00:00Z",
            "jobAd": {"sections": {"jobDescription": {"text": "<p>Manage vulnerability programs.</p>"}}},
        }
    ],
}


class TestSmartRecruitersScraper:
    def test_list_shape_has_no_description_and_is_flagged_pending(self):
        scraper = SmartRecruitersScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_RESPONSE)) as get:
            jobs = scraper.fetch_jobs(*COMPANY)
        assert get.call_count == 1                      # no per-job detail call at list time
        assert len(jobs) == 1
        j = jobs[0]
        assert j.id == "smartrecruiters:testco:sr-001"
        assert j.title == "Principal VM Engineer"
        assert j.remote is True
        assert "Denver" in j.location
        assert "Remote" in j.location
        assert j.description_text == ""
        assert j.raw["description_pending"] is True

    def test_legacy_inline_jobad_still_read(self):
        scraper = SmartRecruitersScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_LEGACY_RESPONSE)):
            j = scraper.fetch_jobs(*COMPANY)[0]
        assert "vulnerability programs" in j.description_text
        assert not j.raw.get("description_pending")

    def test_enrich_job_fetches_detail(self):
        scraper = SmartRecruitersScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_RESPONSE)):
            j = scraper.fetch_jobs(*COMPANY)[0]
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_DETAIL)) as get:
            assert scraper.enrich_job(j) is True
        assert get.call_args[0][0] == "https://api.smartrecruiters.com/v1/companies/testco/postings/sr-001"
        assert "vulnerability programs" in j.description_text
        assert "CISSP is required" in j.description_text
        assert j.raw["description_pending"] is False

    def test_enrich_job_failure_leaves_job_unchanged(self):
        scraper = SmartRecruitersScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_RESPONSE)):
            j = scraper.fetch_jobs(*COMPANY)[0]
        with _patch_session(scraper, return_value=_mock_response(500)):
            assert scraper.enrich_job(j) is False
        with _patch_session(scraper, side_effect=requests.ReadTimeout("t")):
            assert scraper.enrich_job(j) is False
        assert j.description_text == ""

    def test_empty_slug(self):
        scraper = SmartRecruitersScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data={"totalFound": 0, "content": []})):
            assert scraper.fetch_jobs(*COMPANY) == []


# ---------------------------------------------------------------------------
# Workable
# ---------------------------------------------------------------------------

WORKABLE_RESPONSE = {
    "jobs": [
        {
            "id": "wk-001",
            "shortcode": "ABC123",
            "title": "Lead Security Engineer",
            "city": "Austin",
            "region": "TX",
            "country": "US",
            "telecommuting": True,
            "url": "https://apply.workable.com/testco/j/ABC123/",
            "created_at": "2026-04-03T14:00:00Z",
            "description": "<div>Defend the perimeter.</div>",
        }
    ]
}


class TestWorkableScraper:
    def test_happy_path(self):
        scraper = WorkableScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=WORKABLE_RESPONSE)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 1
        j = jobs[0]
        assert j.id == "workable:testco:wk-001"
        assert j.title == "Lead Security Engineer"
        assert j.remote is True
        assert "Austin" in j.location
        assert "Defend the perimeter" in j.description_text

    def test_empty_jobs(self):
        scraper = WorkableScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data={"jobs": []})):
            assert scraper.fetch_jobs(*COMPANY) == []

    def test_connection_error(self):
        scraper = WorkableScraper()
        with _patch_session(scraper, side_effect=requests.ConnectionError("refused")):
            assert scraper.fetch_jobs(*COMPANY) == []


# ---------------------------------------------------------------------------
# Retry behavior (base Scraper class)
# ---------------------------------------------------------------------------

class TestRetryBehavior:
    """Verify _throttled_get retries on transient errors with exponential backoff.

    All time.sleep calls are patched so tests run fast. We use GreenhouseScraper
    as the concrete test vehicle since all ATS scrapers share the same base
    _throttled_get implementation.
    """

    @patch("scrapers.base.time.sleep")
    def test_retries_on_503_then_succeeds(self, mock_sleep):
        scraper = GreenhouseScraper()
        responses = [_mock_response(503), _mock_response(json_data=GREENHOUSE_RESPONSE)]
        with patch.object(scraper.session, "get", side_effect=responses):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 2  # succeeded on second try
        # Verify we slept once between attempts
        assert mock_sleep.called

    @patch("scrapers.base.time.sleep")
    def test_retries_on_5xx_up_to_max(self, mock_sleep):
        scraper = GreenhouseScraper()
        # 3 consecutive 503s - exhausts retries, returns last response
        responses = [_mock_response(503), _mock_response(503), _mock_response(503)]
        with patch.object(scraper.session, "get", side_effect=responses):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert jobs == []  # scraper sees last 503 as not-ok and returns empty

    @patch("scrapers.base.time.sleep")
    def test_retries_on_timeout_then_succeeds(self, mock_sleep):
        scraper = GreenhouseScraper()
        # First call times out, second succeeds
        with patch.object(
            scraper.session, "get",
            side_effect=[requests.Timeout("t"), _mock_response(json_data=GREENHOUSE_RESPONSE)],
        ):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 2

    @patch("scrapers.base.time.sleep")
    def test_timeout_exhausted_raises(self, mock_sleep):
        """After MAX_RETRIES timeouts, the exception propagates and the scraper catches it."""
        scraper = GreenhouseScraper()
        with patch.object(
            scraper.session, "get",
            side_effect=[requests.Timeout("t")] * 3,
        ):
            jobs = scraper.fetch_jobs(*COMPANY)
        # scraper's try/except RequestException catches the final raise
        assert jobs == []

    @patch("scrapers.base.time.sleep")
    def test_honors_retry_after_header(self, mock_sleep):
        """429 with Retry-After should drive the sleep duration."""
        scraper = GreenhouseScraper()
        rate_limited = _mock_response(429)
        rate_limited.headers = {"Retry-After": "3"}
        ok_resp = _mock_response(json_data=GREENHOUSE_RESPONSE)
        with patch.object(scraper.session, "get", side_effect=[rate_limited, ok_resp]):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 2
        # First sleep arg should include the 3s Retry-After (vs. default 1s backoff)
        sleep_calls = [c.args[0] for c in mock_sleep.call_args_list if c.args]
        assert any(s >= 3 for s in sleep_calls)

    @patch("scrapers.base.time.sleep")
    def test_retry_after_cap(self, mock_sleep):
        """Retry-After cap prevents absurdly long waits."""
        scraper = GreenhouseScraper()
        rate_limited = _mock_response(429)
        rate_limited.headers = {"Retry-After": "9999"}
        ok_resp = _mock_response(json_data=GREENHOUSE_RESPONSE)
        with patch.object(scraper.session, "get", side_effect=[rate_limited, ok_resp]):
            scraper.fetch_jobs(*COMPANY)
        sleep_calls = [c.args[0] for c in mock_sleep.call_args_list if c.args]
        # cap is 10.0 - no sleep should exceed that
        assert max(sleep_calls) <= 10.0


# ---------------------------------------------------------------------------
# Per-company timeout override
# ---------------------------------------------------------------------------

class TestTimeoutOverride:
    def test_timeout_override_used_when_provided(self):
        scraper = GreenhouseScraper()  # default self.timeout=10
        captured = {}

        def capture(url, **kwargs):
            captured.update(kwargs)
            return _mock_response(json_data={"jobs": []})

        with patch.object(scraper, "_throttled_get", side_effect=capture):
            scraper.fetch_jobs(*COMPANY, timeout=45)
        assert captured.get("timeout") == 45

    def test_falls_back_to_self_timeout_when_none(self):
        scraper = GreenhouseScraper()
        captured = {}

        def capture(url, **kwargs):
            captured.update(kwargs)
            return _mock_response(json_data={"jobs": []})

        with patch.object(scraper, "_throttled_get", side_effect=capture):
            scraper.fetch_jobs(*COMPANY)  # no timeout override
        assert captured.get("timeout") == scraper.timeout  # 10

    def test_ashby_default_timeout(self):
        """Ashby scraper in main.py's SCRAPER_REGISTRY is instantiated with timeout=20."""
        scraper = AshbyScraper(timeout=20)
        captured = {}

        def capture(url, **kwargs):
            captured.update(kwargs)
            return _mock_response(json_data={"jobs": []})

        with patch.object(scraper, "_throttled_get", side_effect=capture):
            scraper.fetch_jobs(*COMPANY)
        assert captured.get("timeout") == 20


# ---------------------------------------------------------------------------
# Malformed-record robustness: one bad record never aborts the scan
# ---------------------------------------------------------------------------

_BAD_RECORDS = [None, 42, "oops", [], {"id": None}, {"id": {"nested": 1}, "title": 7}]


class TestMalformedRecords:
    def test_greenhouse_null_item_does_not_abort(self):
        scraper = GreenhouseScraper()
        data = {"jobs": [None, *_BAD_RECORDS,
                         {"id": 7, "title": 99, "location": "Remote", "absolute_url": 5},
                         GREENHOUSE_RESPONSE["jobs"][0]]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        ids = [j.id for j in jobs]
        # Exactly the two good records survive: the {"id": {"nested": 1}} record
        # is skipped, not stringified into a Job id.
        assert sorted(ids) == ["greenhouse:testco:12345", "greenhouse:testco:7"]
        assert all(isinstance(j.title, str) and isinstance(j.url, str) for j in jobs)

    @pytest.mark.parametrize("payload", [None, [], "x", 3, {"jobs": "nope"}, {"jobs": {"a": 1}}])
    def test_greenhouse_odd_top_level_shapes_return_empty(self, payload):
        scraper = GreenhouseScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=payload)):
            assert scraper.fetch_jobs(*COMPANY) == []

    def test_lever_bad_items_skipped(self):
        scraper = LeverScraper()
        data = [None, 5, "x", {"id": "a1", "text": 12, "categories": "bad", "hostedUrl": 3},
                LEVER_RESPONSE[0]]
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert LEVER_RESPONSE[0]["id"] in [j.id.split(":", 2)[2] for j in jobs]

    def test_ashby_bad_items_skipped(self):
        scraper = AshbyScraper()
        data = {"jobs": [None, 5, {"title": 9, "jobUrl": 3, "address": "x"},
                         ASHBY_RESPONSE["jobs"][0]]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) == 1

    @pytest.mark.parametrize("payload", [None, [], "x"])
    def test_ashby_non_dict_payload(self, payload):
        scraper = AshbyScraper()
        with _patch_session(scraper, return_value=_mock_response(json_data=payload)):
            assert scraper.fetch_jobs(*COMPANY) == []

    def test_workable_bad_items_skipped(self):
        scraper = WorkableScraper()
        data = {"jobs": [None, 5, {"id": "w1", "title": 3, "city": 4, "shortcode": ["x"]},
                         WORKABLE_RESPONSE["jobs"][0]]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert len(jobs) >= 1
        assert all(isinstance(j.location, str) for j in jobs)
        assert [j.id for j in jobs if "[" in j.id or "{" in j.id] == []

    def test_workable_non_scalar_shortcode_without_id_is_skipped(self):
        scraper = WorkableScraper()
        data = {"jobs": [{"shortcode": ["x"], "title": "Senior Security Engineer"},
                         {"id": {"a": 1}, "title": "Senior Security Engineer"},
                         {"id": {"a": 1}, "shortcode": "SC1", "title": "Senior Security Engineer"}]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert [j.id for j in jobs] == ["workable:testco:SC1"]

    def test_smartrecruiters_bad_items_skipped(self):
        scraper = SmartRecruitersScraper()
        data = {"totalFound": 4, "content": [None, 5, {"id": "ok-1", "name": 8, "location": []},
                                             SMARTRECRUITERS_RESPONSE["content"][0]]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert "smartrecruiters:testco:sr-001" in [j.id for j in jobs]
        assert "smartrecruiters:testco:ok-1" in [j.id for j in jobs]

    def test_malformed_records_are_reported_once(self, caplog):
        scraper = GreenhouseScraper()
        data = {"jobs": [None, 1, 2, GREENHOUSE_RESPONSE["jobs"][0]]}
        with caplog.at_level("WARNING"):
            with _patch_session(scraper, return_value=_mock_response(json_data=data)):
                scraper.fetch_jobs(*COMPANY)
        assert [r.getMessage() for r in caplog.records if "malformed" in r.getMessage()] == [
            "Test Company: skipped 3 malformed Greenhouse record(s)"]


class TestSmartRecruitersIdValidation:
    @pytest.mark.parametrize("bad_id", ["../../admin", "a/b", "a?b=1", "a b", "id\nSecond", "a#b", "..", "%2e%2e"])
    def test_unsafe_api_ids_are_skipped_not_interpolated(self, bad_id):
        scraper = SmartRecruitersScraper()
        data = {"totalFound": 2, "content": [
            {"id": bad_id, "name": "Evil"},
            SMARTRECRUITERS_RESPONSE["content"][0]]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert [j.id for j in jobs] == ["smartrecruiters:testco:sr-001"]

    def test_numeric_ids_are_accepted(self):
        scraper = SmartRecruitersScraper()
        data = {"totalFound": 1, "content": [{"id": 7439990000123, "name": "Eng"}]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        assert jobs[0].url == "https://jobs.smartrecruiters.com/testco/7439990000123"

    def test_enrich_refuses_unsafe_id(self):
        scraper = SmartRecruitersScraper()
        j = Job(id="smartrecruiters:testco:../../x", company="C", company_slug="testco",
                company_tier="t", title="t", location="", remote=None, url="", posted_at=None,
                description_text="", raw={"description_pending": True})
        with _patch_session(scraper, return_value=_mock_response(json_data={})) as get:
            assert scraper.enrich_job(j) is False
        assert get.call_count == 0


class TestSmartRecruitersRetryFlag:
    @staticmethod
    def _pending_job(scraper):
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_RESPONSE)):
            return scraper.fetch_jobs(*COMPANY)[0]

    @pytest.mark.parametrize("kwargs", [
        {"side_effect": requests.ReadTimeout("t")},
        {"return_value": _mock_response(503)},
        {"return_value": _mock_response(429)},
    ])
    def test_transient_failures_set_retry_flag(self, kwargs):
        scraper = SmartRecruitersScraper()
        j = self._pending_job(scraper)
        with _patch_session(scraper, **kwargs):
            assert scraper.enrich_job(j) is False
        assert j.raw["description_retry"] is True
        assert j.raw["description_pending"] is True

    def test_non_json_sets_retry_flag(self):
        scraper = SmartRecruitersScraper()
        j = self._pending_job(scraper)
        bad = _mock_response(200)
        bad.json.side_effect = ValueError("no json")
        with _patch_session(scraper, return_value=bad):
            assert scraper.enrich_job(j) is False
        assert j.raw["description_retry"] is True

    def test_permanent_miss_does_not_set_retry_flag(self):
        scraper = SmartRecruitersScraper()
        j = self._pending_job(scraper)
        with _patch_session(scraper, return_value=_mock_response(404)):
            assert scraper.enrich_job(j) is False
        assert j.raw["description_retry"] is False

    def test_success_clears_retry_flag(self):
        scraper = SmartRecruitersScraper()
        j = self._pending_job(scraper)
        with _patch_session(scraper, side_effect=requests.ReadTimeout("t")):
            scraper.enrich_job(j)
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_DETAIL)):
            assert scraper.enrich_job(j) is True
        assert j.raw["description_retry"] is False


# ---------------------------------------------------------------------------
# Round 2: shared id helper, Lever createdAt bool, SmartRecruiters hardening
# ---------------------------------------------------------------------------

class TestIdField:
    @pytest.mark.parametrize("value,expected", [
        ("abc", "abc"), (" abc ", "abc"), (7, "7"), (True, ""), (False, ""), (1.5, ""),
        (None, ""), ({"a": 1}, ""), (["x"], ""), ("", ""),
    ])
    def test_id_field(self, value, expected):
        from scrapers.base import id_field
        assert id_field(value) == expected

    @pytest.mark.parametrize("cls,data,title_key", [
        (GreenhouseScraper, {"jobs": [{"id": {"nested": 1}, "title": "Senior Security Engineer"}]}, None),
        (LeverScraper, [{"id": {"nested": 1}, "text": "Senior Security Engineer"}], None),
        (AshbyScraper, {"jobs": [{"id": {"nested": 1}, "title": "Senior Security Engineer"}]}, None),
        (AshbyScraper, {"jobs": [{"id": ["x"], "title": "Senior Security Engineer"}]}, None),
        (SmartRecruitersScraper, {"totalFound": 1, "content": [{"id": {"nested": 1}, "name": "Eng"}]}, None),
    ])
    def test_non_scalar_ids_are_skipped_in_every_scraper(self, cls, data, title_key):
        scraper = cls()
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            assert scraper.fetch_jobs(*COMPANY) == []


class TestLeverCreatedAt:
    def test_bool_created_at_is_not_a_1970_timestamp(self):
        scraper = LeverScraper()
        data = [{"id": "a", "text": "Senior Security Engineer", "createdAt": True},
                {"id": "b", "text": "Senior Security Engineer", "createdAt": 1775000000000}]
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            jobs = scraper.fetch_jobs(*COMPANY)
        by_id = {j.id: j for j in jobs}
        assert by_id["lever:testco:a"].posted_at is None
        assert by_id["lever:testco:b"].posted_at.year >= 2026


class TestSmartRecruitersDescriptionGaps:
    @staticmethod
    def _job_from(content_item):
        scraper = SmartRecruitersScraper()
        data = {"totalFound": 1, "content": [content_item]}
        with _patch_session(scraper, return_value=_mock_response(json_data=data)):
            return scraper, scraper.fetch_jobs(*COMPANY)[0]

    def test_empty_inline_job_ad_is_still_pending(self):
        _, job = self._job_from({"id": "sr-9", "name": "Eng", "jobAd": {}})
        assert job.description_text == ""
        assert job.raw["description_pending"] is True

    def test_job_ad_without_text_sections_is_still_pending(self):
        _, job = self._job_from({"id": "sr-9", "name": "Eng", "jobAd": {"sections": {"jobDescription": {"text": ""}}}})
        assert job.raw["description_pending"] is True

    def test_inline_job_ad_with_text_is_not_pending(self):
        _, job = self._job_from({"id": "sr-9", "name": "Eng",
                                 "jobAd": {"sections": {"jobDescription": {"text": "<p>Hello</p>"}}}})
        assert job.description_text == "Hello"
        assert "description_pending" not in job.raw

    def test_additional_information_and_company_description_are_read(self):
        scraper, job = self._job_from({"id": "sr-9", "name": "Eng"})
        detail = {"jobAd": {"sections": {
            "companyDescription": {"text": "<p>We build things.</p>"},
            "jobDescription": {"text": "<p>Do work.</p>"},
            "additionalInformation": {"text": "<p>Active TS/SCI clearance is required</p>"},
        }}}
        with _patch_session(scraper, return_value=_mock_response(json_data=detail)):
            assert scraper.enrich_job(job) is True
        assert "TS/SCI clearance is required" in job.description_text
        assert "We build things." in job.description_text

    @pytest.mark.parametrize("response,retry", [
        (_mock_response(403), True),
        (_mock_response(404), False),
        (_mock_response(410), False),
        (_mock_response(200, json_data=[]), True),
        (_mock_response(200, json_data={}), False),
        (_mock_response(200, json_data={"jobAd": {}}), False),
    ])
    def test_failure_classes(self, response, retry):
        scraper, job = self._job_from({"id": "sr-9", "name": "Eng"})
        with _patch_session(scraper, return_value=response):
            assert scraper.enrich_job(job) is False
        assert job.raw["description_retry"] is retry
        assert job.raw["description_pending"] is True

    def test_enrich_uses_the_company_timeout(self):
        scraper, job = self._job_from({"id": "sr-9", "name": "Eng"})
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_DETAIL)) as get:
            scraper.enrich_job(job, timeout=45)
        assert get.call_args.kwargs["timeout"] == 45
        with _patch_session(scraper, return_value=_mock_response(json_data=SMARTRECRUITERS_DETAIL)) as get:
            scraper.enrich_job(job)
        assert get.call_args.kwargs["timeout"] == scraper.timeout
