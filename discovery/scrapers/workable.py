"""Workable public widget API scraper.

Endpoint: https://apply.workable.com/api/v1/widget/accounts/<slug>?details=true

Note: Workable's widget endpoint returns HTTP 200 with `jobs: []` for unknown
company slugs, so 404 detection relies on checking the jobs array. Verify via
dry-run that any company added here actually has listings. Description data
from the widget endpoint is limited - title matching is the primary signal.
"""
import logging
from typing import Optional

import requests

from .base import Scraper, Job, id_field, strip_html, parse_iso, parse_records, text_field
from url_utils import is_safe_ats_id

logger = logging.getLogger(__name__)


class WorkableScraper(Scraper):
    ats_name = "workable"
    BASE_URL = "https://apply.workable.com/api/v1/widget/accounts/{slug}"

    def fetch_jobs(self, company_slug: str, company_name: str, company_tier: str, timeout: int | None = None) -> list[Job]:
        effective_timeout = timeout if timeout is not None else self.timeout
        url = self.BASE_URL.format(slug=company_slug)
        try:
            resp = self._throttled_get(url, params={"details": "true"}, timeout=effective_timeout)
        except requests.RequestException as e:
            logger.warning("%s: request failed: %s", company_name, e)
            return []

        if resp.status_code == 404:
            logger.warning("%s: Workable account not found at slug '%s' - verify the slug", company_name, company_slug)
            return []
        if not resp.ok:
            logger.warning("%s: Workable API returned %s", company_name, resp.status_code)
            return []

        try:
            data = resp.json()
        except ValueError:
            logger.warning("%s: Workable returned non-JSON", company_name)
            return []

        if not isinstance(data, dict):
            logger.warning("%s: unexpected Workable response shape", company_name)
            return []

        jobs_raw = data.get("jobs") or []
        if not jobs_raw:
            logger.warning("%s: Workable returned 0 jobs - verify slug '%s'", company_name, company_slug)
            return []

        def parse(j: dict) -> Optional[Job]:
            job_id = id_field(j.get("id")) or id_field(j.get("shortcode"))
            if not job_id:
                return None
            title = text_field(j.get("title"))

            location_parts = [text_field(j.get(k)) for k in ("city", "region", "country")]
            location = ", ".join(p for p in location_parts if p)

            apply_url = text_field(j.get("url")) or text_field(j.get("application_url"))
            shortcode = j.get("shortcode")
            if not apply_url and isinstance(shortcode, str) and is_safe_ats_id(shortcode):
                apply_url = f"https://apply.workable.com/{company_slug}/j/{shortcode}/"

            posted_at = parse_iso(j.get("created_at") or j.get("published_on"))
            description = strip_html(j.get("description") or "")

            remote: Optional[bool] = None
            if isinstance(j.get("telecommuting"), bool):
                remote = j["telecommuting"]
            elif j.get("remote") is True:
                remote = True
            elif "remote" in location.lower():
                remote = True

            return Job(
                id=f"workable:{company_slug}:{job_id}",
                company=company_name,
                company_slug=company_slug,
                company_tier=company_tier,
                title=title,
                location=location,
                remote=remote,
                url=apply_url,
                posted_at=posted_at,
                description_text=description,
                raw=j,
            )

        return parse_records(jobs_raw, parse, company_name, "Workable")
