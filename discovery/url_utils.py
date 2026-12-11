"""URL canonicalization and normalization.

Two jobs:

1. **Canonicalize**: pick the best URL for a job posting. LinkedIn/Indeed often
   expose an "external apply" URL (`job_url_direct`) that resolves to the
   company's real ATS (Greenhouse, Lever, etc.). The ATS URL is more stable
   than the aggregator URL, carries the real slug, and matches what the
   company sends in ack/interview emails. Prefer ATS URLs whenever present.

2. **Normalize**: strip tracking query parameters (utm_*, trk, refId, etc.),
   drop fragments, lowercase scheme + host, strip trailing slash. The same
   posting shared across sessions often arrives with different tracking
   params appended; normalizing lets the tracker skip-list, candidate state,
   and dedup logic compare apples to apples.

The two belong together because write-time canonicalization (jobspy, /apply)
and comparison-time normalization (load_declined_urls, candidate tracking)
need to use the same function, keyed by the same ATS pattern list.
"""
import re
from typing import Iterable, Optional
from urllib.parse import urlparse, urlunparse, parse_qs, parse_qsl, urlencode


# ---------------------------------------------------------------------------
# ATS URL patterns - extract (ats_name, slug) from URLs on these platforms.
# Order matters: more-specific patterns (api.*) come before general (jobs.*).
# ---------------------------------------------------------------------------

#
# Each entry is (exact https host, ats name, path regex). The regex is matched
# against the URL *path* only (never the host or query string) and its single
# group captures the slug. Hosts are compared exactly, so
# `https://evil.example/jobs.lever.co/acme` and `https://jobs.lever.co.evil.example/acme`
# do not match.
_SLUG_PATH = re.compile(r"/([^/]+)")
_GH_API_PATH = re.compile(r"/v\d+/boards/([^/]+)")
_LEVER_API_PATH = re.compile(r"/v\d+/postings/([^/]+)")

_ATS_HOSTS: list[tuple[str, str, re.Pattern]] = [
    # Greenhouse: boards.greenhouse.io/foo, job-boards.greenhouse.io/foo (plus
    # the .eu. regional hosts), boards-api.greenhouse.io/v1/boards/foo
    ("boards.greenhouse.io", "greenhouse", _SLUG_PATH),
    ("job-boards.greenhouse.io", "greenhouse", _SLUG_PATH),
    ("boards.eu.greenhouse.io", "greenhouse", _SLUG_PATH),
    ("job-boards.eu.greenhouse.io", "greenhouse", _SLUG_PATH),
    ("boards-api.greenhouse.io", "greenhouse", _GH_API_PATH),
    ("boards-api.eu.greenhouse.io", "greenhouse", _GH_API_PATH),
    # Lever (global and EU)
    ("api.lever.co", "lever", _LEVER_API_PATH),
    ("api.eu.lever.co", "lever", _LEVER_API_PATH),
    ("jobs.lever.co", "lever", _SLUG_PATH),
    ("jobs.eu.lever.co", "lever", _SLUG_PATH),
    # Ashby
    ("api.ashbyhq.com", "ashby", re.compile(r"/posting-api/job-board/([^/]+)")),
    ("jobs.ashbyhq.com", "ashby", _SLUG_PATH),
    # SmartRecruiters
    ("api.smartrecruiters.com", "smartrecruiters", re.compile(r"/v\d+/companies/([^/]+)")),
    # The apply redirect carries the company after /oneclick-ui/company/.
    ("jobs.smartrecruiters.com", "smartrecruiters", re.compile(r"/oneclick-ui/company/([^/]+)")),
    ("jobs.smartrecruiters.com", "smartrecruiters", _SLUG_PATH),
    ("careers.smartrecruiters.com", "smartrecruiters", _SLUG_PATH),
    # Workable: the widget API path first, then apply.workable.com/<slug>/...
    # (the slugless short link apply.workable.com/j/<code> has no slug).
    ("apply.workable.com", "workable", re.compile(r"/api/v\d+/(?:widget/)?accounts/([^/]+)")),
    ("apply.workable.com", "workable", _SLUG_PATH),
]

# Slugs that look like path segments of the ATS itself, not company slugs.
# Filter these out to avoid false positives. Compared case-insensitively.
_SLUG_FALSE_POSITIVES = {
    "embed", "api", "boards", "jobs", "postings", "j",
    # ATS UI / auth / static paths that sit where a slug would
    "oneclick-ui", "signin", "sign-in", "login", "logout", "signup", "oauth",
    "static", "assets",
}

# API version segments (v0, v1, v3, ...) are never company slugs.
_VERSION_SEGMENT = re.compile(r"v\d+", re.IGNORECASE)

# Dotted slugs are real ("cal.com"), but a trailing file extension means a
# static asset at the host root (embed.js, robots.txt, sitemap.xml).
_ASSET_EXTENSIONS = frozenset({
    "js", "mjs", "css", "map", "ico", "txt", "xml", "html", "htm", "json",
    "png", "jpg", "jpeg", "gif", "svg", "webp", "webmanifest", "woff", "woff2", "ttf", "pdf",
})

# Greenhouse embed URLs carry the board in the query: /embed/job_app?for=<slug>
_GREENHOUSE_EMBED_HOSTS = frozenset({
    "boards.greenhouse.io", "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io",
})

# A slug or posting id is spliced into API URLs and written into digests and
# YAML snippets, so only this character set is ever accepted. Real orgs use
# domain-style slugs ("cal.com", "box.com"), so single dots between
# alphanumeric runs are fine; ".", "..", leading/trailing dots, separators,
# whitespace and control characters are not.
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")


def is_safe_ats_id(value: object) -> bool:
    """True when `value` is a str of letters, digits, '_' and '-', optionally
    joined by single interior dots ("cal.com")."""
    return isinstance(value, str) and _SAFE_ID_RE.fullmatch(value) is not None


def _is_slug_candidate(slug: str) -> bool:
    low = slug.lower()
    return (
        low not in _SLUG_FALSE_POSITIVES
        and _VERSION_SEGMENT.fullmatch(low) is None
        and not ("." in low and low.rsplit(".", 1)[-1] in _ASSET_EXTENSIONS)
        and is_safe_ats_id(slug)
    )


def detect_ats_from_url(url: Optional[str]) -> Optional[tuple[str, str]]:
    """Return (ats_name, slug) if URL is an https URL on a known ATS host, else None.

    The URL is parsed (not regex-searched), so query strings such as
    `?utm_source=x` and trailing slashes are fine, while look-alike hosts,
    userinfo/port tricks, plain http, `..` slugs and odd characters are rejected.
    """
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    # netloc must be exactly the host: no userinfo, no port.
    host = parsed.netloc.lower()
    for ats_host, ats, path_re in _ATS_HOSTS:
        if host != ats_host:
            continue
        m = path_re.match(parsed.path)
        if not m:
            continue
        slug = m.group(1)
        if not _is_slug_candidate(slug):
            continue
        return ats, slug
    if host in _GREENHOUSE_EMBED_HOSTS and parsed.path.lower().startswith("/embed/"):
        try:
            board = (parse_qs(parsed.query).get("for") or [""])[0]
        except ValueError:
            board = ""
        if _is_slug_candidate(board):
            return "greenhouse", board
    return None


# ---------------------------------------------------------------------------
# Tracking query parameters to strip during normalization
# ---------------------------------------------------------------------------

_TRACKING_PARAMS: frozenset[str] = frozenset({
    # UTM family
    "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term",
    "utm_id", "utm_name", "utm_reader", "utm_viz_id", "utm_pubreferrer", "utm_swu",
    # LinkedIn tracking
    "trk", "trkinfo", "trkCampaign", "refId", "originalReferer",
    "originalSubdomain", "lipi", "eBP", "lici", "_l",
    # Indeed tracking
    "vjs", "advn", "tk",
    # Google / Facebook / Microsoft ad tracking
    "gclid", "dclid", "fbclid", "yclid", "msclkid",
    # Mailchimp
    "mc_cid", "mc_eid",
    # Generic referral tracking
    "ref_src", "ref_url",
})

# Parameter name prefixes that indicate tracking (case-sensitive; most
# tracking uses lowercase). Used in addition to the explicit list above.
_TRACKING_PREFIXES: tuple[str, ...] = ("utm_",)


def _is_tracking_param(key: str) -> bool:
    if key in _TRACKING_PARAMS:
        return True
    return any(key.startswith(prefix) for prefix in _TRACKING_PREFIXES)


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------

# Trailing punctuation that commonly sneaks in from sloppy copy-paste of URLs
# embedded in prose.
_TRAILING_JUNK = ".,);]>'\""


def normalize_url(url: Optional[str]) -> str:
    """Return a canonical form of a URL suitable for equality comparison.

    - Lowercases scheme and host (preserves path case - some ATS slugs are case-sensitive)
    - Strips fragment identifiers
    - Removes tracking query params (UTM family + LinkedIn/Indeed/ad-network keys)
    - Strips trailing slash on non-root paths
    - Trims trailing punctuation from sloppy copy-paste

    Empty or malformed URLs return empty string (for None) or the original
    string (for unparseable non-empty input).
    """
    if not url:
        return ""
    url = url.strip().rstrip(_TRAILING_JUNK)
    if not url:
        return ""

    try:
        parsed = urlparse(url)
    except ValueError:
        return url

    # Without scheme+netloc we can't normalize safely; return as-is
    if not parsed.scheme or not parsed.netloc:
        return url

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()

    # Preserve only non-tracking query params, maintaining original order
    if parsed.query:
        pairs = parse_qsl(parsed.query, keep_blank_values=False)
        filtered = [(k, v) for k, v in pairs if not _is_tracking_param(k)]
        query = urlencode(filtered)
    else:
        query = ""

    path = parsed.path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    # Drop fragment always
    return urlunparse((scheme, netloc, path, parsed.params, query, ""))


def canonical_url(primary: Optional[str], candidates: Optional[Iterable[str]] = None) -> str:
    """Pick the best URL from primary + candidates, normalized.

    Priority: the first URL matching a supported ATS pattern wins (ATS URLs
    are more stable and carry the real slug). If none match, returns the
    normalized primary URL.

    Use when building a Job from a JobSpy row where `job_url` is the
    aggregator URL and `job_url_direct` is the company's external-apply URL.
    """
    all_urls: list[str] = []
    if primary:
        all_urls.append(primary)
    if candidates:
        all_urls.extend(c for c in candidates if c)

    for url in all_urls:
        if detect_ats_from_url(url):
            return normalize_url(url)

    return normalize_url(primary or "")


__all__ = [
    "detect_ats_from_url",
    "is_safe_ats_id",
    "normalize_url",
    "canonical_url",
]
