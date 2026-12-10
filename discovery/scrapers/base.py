"""Abstract base class for ATS scrapers. All scrapers produce normalized Job objects."""
import html as html_mod
import logging
import re
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime
from typing import Callable, Optional

import requests

logger = logging.getLogger(__name__)


@dataclass
class Job:
    """Normalized job posting across all ATS platforms."""
    id: str                    # Unique ID, prefixed with ATS name + company slug
    company: str               # Display name
    company_slug: str          # ATS slug
    company_tier: str          # Tier group from companies.yaml
    title: str
    location: str
    remote: Optional[bool]     # True/False/None (unknown)
    url: str
    posted_at: Optional[datetime]
    description_text: str      # Plain-text description for keyword matching
    source: str = "ats"        # "ats" for direct ATS scrapers, "board" for job-board aggregators
    raw: dict = field(default_factory=dict)

    def to_serializable(self) -> dict:
        d = asdict(self)
        if self.posted_at:
            d["posted_at"] = self.posted_at.isoformat()
        d.pop("raw", None)
        return d


# --- Shared utilities (extracted from individual scrapers) ---

_HTML_TAG = re.compile(r"<[^>]+>")
_MULTI_WS = re.compile(r"\s+")

def strip_html(s: str) -> str:
    """Strip HTML tags and collapse whitespace. Safe for None/empty input."""
    if not s or not isinstance(s, str):
        return ""
    s = _HTML_TAG.sub(" ", s)
    s = html_mod.unescape(s)
    s = _MULTI_WS.sub(" ", s).strip()
    return s


def text_field(value: object) -> str:
    """A stripped string for an untrusted API field; anything that is not a str becomes ''."""
    return value.strip() if isinstance(value, str) else ""


def id_field(value: object) -> str:
    """A stripped identifier from an untrusted API field, or "".

    Only a str or a real int qualifies. A dict, list, float or bool (an int
    subclass in Python) would otherwise be stringified into a Job id such as
    "{'nested': 1}"; those yield "" so the record is skipped.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()


def parse_records(
    items: object,
    parse: Callable[[dict], Optional["Job"]],
    company_name: str,
    ats_label: str,
) -> list["Job"]:
    """Turn an API's raw job array into Jobs, one record at a time.

    One malformed record (a `null` item, a non-object, a field of the wrong
    type) must not abort the whole scan: it is skipped and counted, and a
    single warning reports how many were dropped. `parse` returns a Job, or
    None for a record that is merely unusable (no id). A non-list `items`
    yields no jobs.
    """
    if not isinstance(items, list):
        if items is not None:
            logger.warning("%s: %s returned a non-list jobs value; ignoring it", company_name, ats_label)
        return []
    jobs: list[Job] = []
    malformed = 0
    for item in items:
        if not isinstance(item, dict):
            malformed += 1
            continue
        try:
            job = parse(item)
        except (AttributeError, TypeError, ValueError, KeyError, OverflowError) as e:
            malformed += 1
            logger.debug("%s: %s record failed to parse: %r", company_name, ats_label, e)
            continue
        if job is not None:
            jobs.append(job)
    if malformed:
        logger.warning("%s: skipped %d malformed %s record(s)", company_name, malformed, ats_label)
    return jobs


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    """Parse an ISO 8601 string, handling the 'Z' suffix. Returns None on failure."""
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


# Set in `Job.raw` by an `enrich_job` whose detail fetch failed in a way that may
# succeed on a later run (see SmartRecruitersScraper.enrich_job).
RETRY_FLAG = "description_retry"
# Set when the detail endpoint says the posting itself is gone (404/410). Such a
# job is dropped even when no description filter is configured.
GONE_FLAG = "posting_gone"

USER_AGENT ="JobHunter-Framework/1.0 (personal job search tool)"

REQUEST_DELAY_SECONDS = 0.5

# Retry configuration for transient errors. 3 attempts total with exponential
# backoff (1s, 2s waits between retries). 429 honors Retry-After when present.
MAX_RETRIES = 3
RETRYABLE_STATUS = (429, 500, 502, 503, 504)
RETRY_AFTER_CAP_SECONDS = 10.0


class Scraper:
    """Base class for ATS scrapers. Subclasses implement fetch_jobs."""
    ats_name: str = "base"

    def __init__(self, timeout: int = 10, delay: float = REQUEST_DELAY_SECONDS):
        self.timeout = timeout
        self.delay = delay
        self._last_request_time = 0.0
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT

    def _throttled_get(self, url: str, **kwargs) -> requests.Response:
        """GET with rate limiting + exponential-backoff retry on transient errors.

        Retries on 429/5xx status codes and on Timeout/ConnectionError exceptions
        up to MAX_RETRIES total attempts. Honors the Retry-After header on 429
        responses when it parses as a number of seconds (capped at
        RETRY_AFTER_CAP_SECONDS). Rate-limit throttling applies to every attempt.
        """
        last_resp: requests.Response | None = None
        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES):
            # Rate-limit throttle before every attempt
            elapsed = time.monotonic() - self._last_request_time
            if elapsed < self.delay:
                time.sleep(self.delay - elapsed)
            self._last_request_time = time.monotonic()

            try:
                resp = self.session.get(url, **kwargs)
            except (requests.Timeout, requests.ConnectionError) as e:
                last_exc = e
                if attempt == MAX_RETRIES - 1:
                    raise
                time.sleep(2 ** attempt)  # 1s, 2s
                continue

            last_resp = resp
            if resp.status_code not in RETRYABLE_STATUS or attempt == MAX_RETRIES - 1:
                return resp

            # Transient status - back off then retry
            wait = 2 ** attempt  # 1s, 2s
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = min(float(retry_after), RETRY_AFTER_CAP_SECONDS)
                    except ValueError:
                        pass  # ignore non-numeric Retry-After (HTTP-date form)
            time.sleep(wait)

        # Loop exit fallthrough - return the last response we saw
        assert last_resp is not None  # unreachable; exception path returns above
        return last_resp

    def fetch_jobs(
        self,
        company_slug: str,
        company_name: str,
        company_tier: str,
        timeout: int | None = None,
    ) -> list[Job]:
        raise NotImplementedError

    def enrich_job(self, job: Job, timeout: int | None = None) -> bool:
        """Fill in `job.description_text` with one extra request, when this ATS's
        list endpoint omits it. Called only for jobs that passed the title and
        location filters, with the company's configured `timeout` (None: the
        scraper default). Returns True if a description was added. Default: no-op."""
        return False
