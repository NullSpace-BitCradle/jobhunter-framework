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

# (pattern, canonical token) pairs applied to the lowercased location text.
_GEO_SYNONYMS = (
    (re.compile(r"\bunited states(?: of america)?\b|\bu\.s\.a?\.?(?=\W|$)|\busa\b|\bus\b"), " us "),
    (re.compile(r"\bunited kingdom\b|\bu\.k\.?(?=\W|$)|\bgreat britain\b|\bengland\b|\bgb\b"), " uk "),
)

# Two-word places whose first word ("north", "new", "south") is meaningless on
# its own. They are fused into one token before splitting, so "South America"
# is not "North America" and "York, UK" is not "New York".
_GEO_PHRASES = re.compile(
    r"\b(?:north america|south america|central america|latin america|"
    r"north carolina|south carolina|north dakota|south dakota|west virginia|"
    r"new york|new jersey|new mexico|new hampshire|new zealand|new haven|"
    r"south africa|south korea|north korea|"
    r"east coast|west coast|bay area|us east(?!\s+coast)|us west(?!\s+coast))\b"
)

# A compass word is NOT filler: "West Coast" is not "East Coast", "East Bay" is
# not "Bay Area", "West Haven" is not "New Haven". Applied after the fixed
# phrases above, it fuses a compass word with the word after it, so the pair
# stays one distinguishing token ("eastbay", "westhaven"). A compass word with
# nothing after it ("Remote - Australia East") stays a token of its own, and it
# does not fuse with another compass word ("North East, England" is not
# "Northeast") or a stopword ("East Only").
_GEO_COMPASS = re.compile(r"\b(north|south|east|west)\s+(?!(?:north|south|east|west)\b)([a-z0-9]+)\b")

# Words that carry no geography: work arrangement, filler and qualifiers
# ("UK only"), and prefixes that many different places share ("San Francisco"
# vs "San Diego").
_GEO_STOPWORDS = frozenset({
    "remote", "hybrid", "onsite", "on", "site", "in", "and", "the", "of", "or",
    "area", "metropolitan", "greater", "metro", "work", "from", "home",
    "anywhere", "distributed", "city", "region", "office", "based",
    "only", "flexible", "preferred", "multiple", "locations", "location", "hq",
    "virtual", "telecommute", "full", "time", "various", "eligible", "wfh",
    "new", "san", "los", "las", "united",
})

# Tokens that name a country outright (everything else of length 2 is a state
# or country code that cannot be trusted alone).
_COUNTRY_TOKENS = frozenset({"us", "uk"})


def _geo_tokens(location: str | None) -> frozenset[str]:
    """Geography words of a location string ("Remote - US" -> {"us"}).

    Returns an empty set when the text names no place at all ("Remote").
    Two-letter codes are NOT expanded to countries: "DE", "IN", "IL" and "CA"
    are both US state codes and country codes, so guessing would let a
    "Berlin, DE" ATS row swallow a "Remote, US" board row. When in doubt the
    postings stay distinct (`main` later collapses matched variants).
    """
    low = (location or "").lower()
    for pattern, token in _GEO_SYNONYMS:
        low = pattern.sub(token, low)
    low = _EXTRA_WS.sub(" ", low)
    low = _GEO_PHRASES.sub(lambda m: " " + m.group(0).replace(" ", "") + " ", low)
    low = _GEO_COMPASS.sub(
        lambda m: m.group(0) if m.group(2) in _GEO_STOPWORDS else " " + m.group(1) + m.group(2) + " ", low)
    return frozenset(
        w for w in _NON_ALNUM.sub(" ", low).split() if w not in _GEO_STOPWORDS and len(w) > 1
    )


# Work-arrangement tags the filters read from the location text: `onsite_required`
# in filters.example.yaml fires on "on-site" / "onsite" / "in-office", and a
# hybrid anti-target reads "hybrid". They carry no geography (`_GEO_STOPWORDS`
# drops them), so dedup compares them separately.
_ARRANGEMENT_TAGS = (
    ("hybrid", re.compile(r"\bhybrid\b")),
    ("onsite", re.compile(r"\bon[\s-]?site\b|\bin[\s-]?office\b")),
)


def _arrangement_tags(job: Job) -> frozenset[str]:
    low = (job.location or "").lower()
    return frozenset(tag for tag, pattern in _ARRANGEMENT_TAGS if pattern.search(low))


def is_remote_posting(job: Job) -> bool:
    """The ONE remote predicate. The location filter (`main.match_location`,
    `explain_match_rejection`) and cross-source dedup both call it, so dedup
    can never treat two copies as interchangeable on a work mode the filter
    reads differently. "Hybrid" is not special-cased: the filter does not."""
    return job.remote is True or "remote" in (job.location or "").lower()


def _board_copy_is_covered(ats: Job, board: Job) -> bool:
    """True only when `board` is clearly the same posting as `ats`.

    Dropping the board copy is safe only if the ATS copy passes every filter
    the board copy would, so the test errs toward keeping both (`main` later
    collapses matched variants of one company + title, so over-keeping costs
    nothing):

    * the remote predicate must agree;
    * the work-arrangement tags ("Hybrid", "On-site", "In-office") must be
      equal: an ATS copy tagged "(On-site)" must not take a plain board copy
      with it, because `onsite_required` would then reject the only survivor;
    * the normalized location sets must be EQUAL, or the board's set must be a
      proper subset of the ATS copy's ("Remote - US" board under a
      "Remote - US / UK" ATS copy). A board copy naming ANY place the ATS copy
      does not ("Remote - US / UK" vs "Remote - UK", "Austin" vs "San
      Francisco", "Toronto, CA" vs "San Francisco, CA") is kept;
    * a place-less board copy ("Remote") is covered only by a place-less ATS
      copy, and a board set made only of ambiguous two-letter codes ("CA")
      is covered only by an equal set.
    """
    if is_remote_posting(ats) != is_remote_posting(board):
        return False
    if _arrangement_tags(ats) != _arrangement_tags(board):
        return False
    ga, gb = _geo_tokens(ats.location), _geo_tokens(board.location)
    if ga == gb:
        return True
    if not gb or not gb < ga:
        return False
    return any(len(t) > 2 or t in _COUNTRY_TOKENS for t in gb)


def _pending_ats_copy_cannot_cover(ats: Job, board: Job) -> bool:
    """An ATS copy whose description is not fetched yet (SmartRecruiters list
    rows) may still fail closed in `main`; it must not take a board copy that
    already carries a full description down with it."""
    return bool(
        (ats.raw or {}).get("description_pending")
        and not ats.description_text
        and board.description_text
    )


def deduplicate_cross_source(jobs: list[Job]) -> list[Job]:
    """Remove duplicates, preferring direct ATS postings over board listings.

    * A board job is dropped when a non-board (ATS) job has the same normalized
      company AND title AND clearly the same place (equal normalized location
      sets, or the board's a subset of the ATS copy's, with the same remote
      predicate `match_location` uses): the ATS copy has the richer
      description and the direct apply link. Anything less clear-cut keeps both
      copies: a London on-site ATS posting does not swallow a US-remote board
      posting, and "Remote - UK" does not swallow "Remote - US / UK". An ATS
      copy still waiting for its description does not drop a board copy that
      has one.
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
            _board_copy_is_covered(ats, job) and not _pending_ats_copy_cannot_cover(ats, job)
            for ats in ats_by_key.get(_key(job), ())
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
