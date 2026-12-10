"""SmartRecruiters public postings API scraper.

Endpoint: https://api.smartrecruiters.com/v1/companies/<company>/postings

Note: SmartRecruiters returns HTTP 200 with an empty `content` array for unknown
company slugs, so 404 detection relies on `totalFound == 0`. Verify via dry-run
that any company added here actually has listings.
"""
import logging
from typing import Optional

import requests

from .base import (
    GONE_FLAG, RETRYABLE_STATUS, RETRY_FLAG, Scraper, Job, id_field, strip_html, parse_iso, parse_records, text_field,
)
from url_utils import is_safe_ats_id

logger = logging.getLogger(__name__)


# Every jobAd section that can carry requirements. Clearance and citizenship
# lines usually sit in `additionalInformation`, so reading only the first two
# let them bypass the anti-target filters.
_DESCRIPTION_SECTIONS = ("companyDescription", "jobDescription", "qualifications", "additionalInformation")

# Detail-fetch statuses worth another try on a later run: request timeout,
# a WAF/rate-limit 403, and the transient 429/5xx set. 404 (posting gone) and
# other 4xx are permanent.
_RETRYABLE_DETAIL_STATUS = frozenset({403, 408, *RETRYABLE_STATUS})


# The sections that describe the ROLE. `companyDescription` is boilerplate
# ("About Acme"), so a jobAd carrying only that has not given us the part the
# clearance / certification filters read.
_ROLE_SECTIONS = ("jobDescription", "qualifications", "additionalInformation")


def _has_role_section(job_ad: object) -> bool:
    sections = job_ad.get("sections") if isinstance(job_ad, dict) else None
    if not isinstance(sections, dict):
        return False
    return any(
        isinstance(sections.get(key), dict) and bool(_section_text(sections[key]))
        for key in _ROLE_SECTIONS
    )


def _section_text(section: object) -> str:
    """Visible text of one jobAd section ("" for markup-only, blank or non-string text)."""
    text = section.get("text") if isinstance(section, dict) else None
    return strip_html(text).strip() if isinstance(text, str) else ""


def _description_from_job_ad(job_ad: dict) -> str:
    """Plain text of every description-bearing jobAd section."""
    sections = job_ad.get("sections") if isinstance(job_ad, dict) else None
    if not isinstance(sections, dict):
        return ""
    parts = [text for key in _DESCRIPTION_SECTIONS if (text := _section_text(sections.get(key)))]
    return " ".join(parts)


class SmartRecruitersScraper(Scraper):
    ats_name = "smartrecruiters"
    BASE_URL = "https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    PAGE_SIZE = 100
    MAX_PAGES = 50

    def fetch_jobs(self, company_slug: str, company_name: str, company_tier: str, timeout: int | None = None) -> list[Job]:
        effective_timeout = timeout if timeout is not None else self.timeout
        url = self.BASE_URL.format(slug=company_slug)
        all_raw: list[dict] = []
        offset = 0

        while True:
            try:
                resp = self._throttled_get(
                    url,
                    params={"limit": self.PAGE_SIZE, "offset": offset},
                    timeout=effective_timeout,
                )
            except requests.RequestException as e:
                logger.warning("%s: request failed (offset %d): %s", company_name, offset, e)
                break  # preserve partial results

            if not resp.ok:
                logger.warning("%s: SmartRecruiters API returned %s (offset %d)", company_name, resp.status_code, offset)
                break  # preserve partial results

            try:
                data = resp.json()
            except ValueError:
                logger.warning("%s: SmartRecruiters returned non-JSON (offset %d)", company_name, offset)
                break  # preserve partial results

            if not isinstance(data, dict):
                logger.warning("%s: unexpected SmartRecruiters response shape (offset %d)", company_name, offset)
                break  # preserve partial results

            content = data.get("content")
            if not isinstance(content, list):
                content = []
            total_found = data.get("totalFound", 0)
            if not isinstance(total_found, int) or isinstance(total_found, bool):
                total_found = 0

            if offset == 0 and total_found == 0:
                logger.warning(
                    "%s: SmartRecruiters returned totalFound=0 for slug '%s' - verify the slug",
                    company_name, company_slug,
                )
                return []

            all_raw.extend(content)
            offset += self.PAGE_SIZE
            if offset >= total_found or not content or offset >= self.MAX_PAGES * self.PAGE_SIZE:
                break

        def parse(j: dict) -> Optional[Job]:
            job_id = id_field(j.get("id")) or id_field(j.get("uuid"))
            if not job_id:
                return None
            if not is_safe_ats_id(job_id):
                # The id is spliced into the apply URL and the detail request
                # path, so anything outside [A-Za-z0-9_-] is dropped, not escaped.
                logger.warning("%s: skipping SmartRecruiters posting with unsafe id %r", company_name, job_id[:40])
                return None
            title = text_field(j.get("name"))
            location_obj = j.get("location")
            if not isinstance(location_obj, dict):
                location_obj = {}
            location_parts = [
                text_field(location_obj.get("city")),
                text_field(location_obj.get("region")),
                text_field(location_obj.get("country")),
            ]
            location = ", ".join(p for p in location_parts if p)
            if location_obj.get("remote") is True:
                location = (location + " (Remote)").strip() if location else "Remote"

            apply_url = f"https://jobs.smartrecruiters.com/{company_slug}/{job_id}"
            posted_at = parse_iso(j.get("releasedDate") or j.get("createdOn"))
            # The documented list endpoint returns summaries WITHOUT `jobAd`, so
            # the description is normally empty here. Flag the job so main can
            # fetch the detail page, but only if it passes the title/location
            # filters (one extra request per such job, not per posting).
            # A missing, empty (`"jobAd": {}`) or section-less jobAd gives no text
            # either, so the flag follows the description, not the key.
            # A jobAd with only `companyDescription` ("About Acme") has not given
            # us the role text the filters read: treat it as no description so
            # main fetches the detail page.
            if _has_role_section(j.get("jobAd")):
                description = _description_from_job_ad(j.get("jobAd"))
                raw = j
            else:
                description = ""
                raw = {**j, "description_pending": True}

            remote: Optional[bool] = location_obj.get("remote") if isinstance(location_obj.get("remote"), bool) else None
            if remote is None and "remote" in location.lower():
                remote = True

            return Job(
                id=f"smartrecruiters:{company_slug}:{job_id}",
                company=company_name,
                company_slug=company_slug,
                company_tier=company_tier,
                title=title,
                location=location,
                remote=remote,
                url=apply_url,
                posted_at=posted_at,
                description_text=description,
                raw=raw,
            )

        return parse_records(all_raw, parse, company_name, "SmartRecruiters")

    @staticmethod
    def _mark_retry(job: Job, retry: bool) -> None:
        """Record whether the last detail fetch failed in a way worth retrying."""
        job.raw = {**(job.raw or {}), RETRY_FLAG: retry}

    def enrich_job(self, job: Job, timeout: int | None = None) -> bool:
        """Fetch the posting detail (`/postings/{id}`) and fill in the description.

        `timeout` is the company's configured timeout (companies.yaml); it
        falls back to the scraper default.

        Returns True when a non-empty description was found. Failures are logged
        and return False (the job just keeps no description). A failure that may
        succeed next time (timeout/connection error, 403/408/429/5xx, a body that
        is not a JSON object) also sets `job.raw["description_retry"]`, so the
        scanner can defer the job instead of judging it, and remembering it,
        without its description. A permanent miss (404, a posting with no
        description) leaves the flag clear and the scanner fails closed.
        """
        parts = job.id.split(":", 2)
        if len(parts) != 3 or not is_safe_ats_id(parts[2]):
            self._mark_retry(job, False)
            return False
        url = f"{self.BASE_URL.format(slug=job.company_slug)}/{parts[2]}"
        try:
            resp = self._throttled_get(url, timeout=timeout if timeout is not None else self.timeout)
        except requests.RequestException as e:
            logger.warning("%s: SmartRecruiters detail request failed: %s", job.company, e)
            self._mark_retry(job, True)
            return False
        if not resp.ok:
            logger.warning("%s: SmartRecruiters detail returned %s for %s", job.company, resp.status_code, parts[2])
            self._mark_retry(job, resp.status_code in _RETRYABLE_DETAIL_STATUS)
            if resp.status_code in (404, 410):
                job.raw = {**(job.raw or {}), GONE_FLAG: True}
            return False
        try:
            detail = resp.json()
        except ValueError:
            logger.warning("%s: SmartRecruiters detail returned non-JSON", job.company)
            self._mark_retry(job, True)
            return False
        if not isinstance(detail, dict):
            logger.warning("%s: SmartRecruiters detail returned an unexpected shape", job.company)
            self._mark_retry(job, True)
            return False
        job_ad = detail.get("jobAd")
        # Boilerplate alone ("About Acme") is not the role text the filters
        # read; treat it as a posting with no description, as the list parser does.
        description = _description_from_job_ad(job_ad) if _has_role_section(job_ad) else ""
        if not description:
            self._mark_retry(job, False)
            return False
        job.description_text = description
        job.raw = {**(job.raw or {}), "description_pending": False, RETRY_FLAG: False}
        return True
