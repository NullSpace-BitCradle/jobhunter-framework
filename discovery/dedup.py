"""Cross-source deduplication for job postings.

When the same job appears on both a direct ATS scraper (Greenhouse, Lever, etc.)
and a board aggregator (LinkedIn via JobSpy), we want to keep only one copy.
ATS versions are preferred because they have richer descriptions and direct apply links.
"""
import re
import logging

from scrapers.base import Job

logger = logging.getLogger(__name__)

# Common suffixes to strip when normalizing company names
_COMPANY_SUFFIXES = re.compile(
    r",?\s*\b(inc\.?|llc\.?|ltd\.?|corp\.?|corporation|company|co\.?|"
    r"group|holdings|technologies|technology|software|solutions|plc|gmbh|"
    r"s\.?a\.?|ag)\b\.?",
    re.IGNORECASE,
)

# Extra whitespace / punctuation cleanup
_EXTRA_WS = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^\w\s]")

# Location / work-arrangement vocabulary. Used in two places: parenthesized
# groups ("(Remote, USA)") are dropped wherever they appear, and a trailing
# " - X" / " | X" segment is dropped only when it is made up ENTIRELY of these
# words. Level markers like "(L4)" and role qualifiers like "- Detection" or
# "- Remote Access Security" are NOT in this vocabulary and are preserved.
_LOC_WORDS = (
    r"remote|hybrid|onsite|on-site|on site|usa|us|u\.s\.a?\.?|united states|"
    r"americas|emea|apac|na|east coast|west coast|north america|"
    r"est|pst|cst|mst|edt|pdt|cdt|mdt"
)

_LOC_ARRANGEMENT_PARENS = re.compile(
    r"\s*\([^)]*\b(?:" + _LOC_WORDS + r")\b[^)]*\)",
    re.IGNORECASE,
)

# A whole segment of location words joined by commas, slashes, ampersands,
# hyphens or "and": "Remote", "US Remote", "Remote, USA", "Hybrid / EMEA".
_LOC_SEGMENT = re.compile(
    r"^(?:" + _LOC_WORDS + r")(?:[\s,/&\-]+(?:and\s+)?(?:" + _LOC_WORDS + r"))*$",
    re.IGNORECASE,
)

# Title separators: spaced hyphen / en dash / em dash, or a pipe.
_TITLE_SEP = re.compile(r"\s+[-–—]\s+|\s*\|\s*")


def normalize_company(name: str) -> str:
    """Normalize a company name for fuzzy matching."""
    name = name.lower().strip()
    name = _COMPANY_SUFFIXES.sub("", name)
    name = _NON_ALNUM.sub("", name)
    name = _EXTRA_WS.sub(" ", name).strip()
    return name


def normalize_title(title: str) -> str:
    """Normalize a job title for fuzzy matching. The ONE title normalizer.

    1. Drop parenthesized groups that mention a location or work arrangement
       ("(Remote)", "(Remote, USA)"). Parens with level markers such as "(L4)"
       are kept so an L4 posting does not collapse into an L5 one.
    2. Drop trailing " - X" / " | X" segments ONLY when the whole segment is
       location / work-arrangement vocabulary ("Director, IT Security - Remote").
       "Senior Security Engineer - Detection" and "... - Cloud" stay distinct.
    3. Lowercase, replace punctuation with spaces, collapse whitespace.
    """
    text = _LOC_ARRANGEMENT_PARENS.sub("", (title or "").strip())
    parts = _TITLE_SEP.split(text)
    while len(parts) > 1 and _LOC_SEGMENT.match(parts[-1].strip()):
        parts.pop()
    text = " ".join(parts).lower()
    text = _NON_ALNUM.sub(" ", text)
    return _EXTRA_WS.sub(" ", text).strip()


def _key(job: Job) -> tuple[str, str]:
    return (normalize_company(job.company or ""), normalize_title(job.title or ""))


# ---------------------------------------------------------------------------
# Location compatibility. The cross-source key is company + title only, so a
# London on-site ATS posting and a US-remote board posting of the same role
# share a key even though they are different jobs. Before dropping a board
# copy in favour of an ATS copy we check the two locations can describe the
# same posting.
# ---------------------------------------------------------------------------

_US_STATE_CODES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)

# (pattern, canonical token) pairs applied to the lowercased location text.
_GEO_SYNONYMS = (
    (re.compile(r"\bunited states(?: of america)?\b|\bu\.s\.a?\.?(?=\W|$)|\busa\b|\bus\b"), " us "),
    (re.compile(r"\bunited kingdom\b|\bu\.k\.?(?=\W|$)|\bgreat britain\b|\bengland\b|\bgb\b"), " uk "),
)

# Words that carry no geography: work arrangement, filler, and prefixes that
# many different places share ("San Francisco" vs "San Diego", "New York" vs
# "New Jersey").
_GEO_STOPWORDS = frozenset({
    "remote", "hybrid", "onsite", "on", "site", "in", "and", "the", "of", "or",
    "area", "metropolitan", "greater", "metro", "work", "from", "home",
    "anywhere", "distributed", "city", "region", "office", "based",
    "new", "san", "los", "las", "north", "south", "east", "west", "united",
})


def _geo_tokens(location: str | None) -> frozenset[str]:
    """Geography words of a location string ("Remote - US" -> {"us"}).

    A US state code ("Austin, TX") also adds the "us" token, so a board row
    that reports a city still matches an ATS row that says "Remote - US".
    Returns an empty set when the text names no place at all ("Remote").
    """
    text = location or ""
    extra: set[str] = set()
    if any(code in _US_STATE_CODES for code in re.findall(r"\b[A-Z]{2}\b", text)):
        extra.add("us")
    low = text.lower()
    for pattern, token in _GEO_SYNONYMS:
        low = pattern.sub(token, low)
    words = {w for w in _NON_ALNUM.sub(" ", low).split() if w not in _GEO_STOPWORDS and len(w) > 1}
    return frozenset(words | extra)


def _locations_compatible(a: Job, b: Job) -> bool:
    """True when two postings' locations could describe the same job.

    Unknown or place-less locations ("", "Remote") are compatible with
    anything, so the "prefer the ATS copy" behaviour is unchanged whenever
    there is nothing to contradict it. Otherwise the two must share at least
    one geography token.
    """
    ga, gb = _geo_tokens(a.location), _geo_tokens(b.location)
    if not ga or not gb:
        return True
    return bool(ga & gb)


def deduplicate_cross_source(jobs: list[Job]) -> list[Job]:
    """Remove duplicates, preferring direct ATS postings over board listings.

    * A board job is dropped when a non-board (ATS) job has the same normalized
      company AND title AND a compatible location: the ATS copy has the richer
      description and the direct apply link. A London on-site ATS posting does
      not swallow a US-remote board posting of the same title.
    * A job whose `id` already appeared is dropped (the same board posting
      comes back from the main search and from each `local_searches` pass).
    * Distinct jobs from the SAME source are all kept even when their titles
      match: "Security Engineer" in London and "Security Engineer" in Remote-US
      are different postings, and dropping the second could drop the only one
      that passes the location filter. `main` later collapses matched variants.

    Input order is preserved.
    """
    ats_by_key: dict[tuple[str, str], list[Job]] = {}
    for j in jobs:
        if j.source != "board":
            ats_by_key.setdefault(_key(j), []).append(j)
    seen_ids: set[str] = set()
    result: list[Job] = []
    dupes_removed = 0

    for job in jobs:
        if job.id in seen_ids:
            dupes_removed += 1
            continue
        if job.source == "board" and any(
            _locations_compatible(ats, job) for ats in ats_by_key.get(_key(job), ())
        ):
            dupes_removed += 1
            logger.debug("Dedup: dropping board duplicate '%s' at '%s' (ATS version kept)",
                         job.title, job.company)
            continue
        seen_ids.add(job.id)
        result.append(job)

    if dupes_removed:
        logger.info("Cross-source dedup removed %d duplicate(s)", dupes_removed)

    return result
