"""News gathering via free RSS feeds (Google News), no paid API.

One Google News RSS query per Tier 1 country/category, and one combined query
per Tier 2 country. Recency is constrained with Google's ``when:7d`` operator
and re-checked client-side. Relevance is scored heuristically from keyword
matches (coverage names weigh heaviest). Failures are logged and isolated so one
bad feed never kills the run.

This module costs nothing to run — it makes plain HTTP GETs to the public
Google News RSS endpoint. The only paid step in the pipeline is the single
Sonnet synthesis call in ``synthesiser.py``.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from urllib.parse import quote_plus

import feedparser
import requests

import config

log = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_RSS_BASE = "https://news.google.com/rss/search"
_HTTP_TIMEOUT = 20
_RECENCY_DAYS = 7
_MAX_ITEMS_PER_QUERY = 10

# Concise Google News query fragments per Tier 1 category. The verbose prose in
# config.TIER1_CATEGORIES is meant for an LLM; these are tuned for RSS search.
_CATEGORY_QUERIES = {
    "macro": (
        'inflation OR CPI OR "interest rate" OR "central bank" OR GDP OR currency '
        'OR IMF OR budget OR debt OR reserves OR "current account" OR "T-bill" OR exports'
    ),
    "telco": 'telecom OR "mobile money" OR spectrum OR network OR data OR regulator OR SIM',
    "political": "election OR government OR cabinet OR protest OR sanctions OR security OR conflict",
}

# Telecom signal words used to bump relevance of telco-category items.
_TELCO_KEYWORDS = (
    "telecom", "mobile money", "spectrum", "operator", "network", "regulator",
    "data price", "sim", "ussd", "interconnect", "licen", "tower",
    "subsea", "undersea", "cable", "fibre", "fiber", "roaming", "data centre",
)

# Source handling has two distinct tiers:
#  - SOCIAL sources are dropped (unless the item names a coverage stock) — they
#    are almost never citeable primary sources.
#  - WEAK sources (real but low-grade publishers) are kept but penalised, so a
#    genuinely material story (e.g. a coverage-name risk) never vanishes merely
#    because only a weak outlet picked it up.
#  - QUALITY sources (wire / business / telco-trade / regulator) get a bump.
_SOCIAL_SOURCES = (
    "instagram", "facebook", "reddit", "youtube", "tiktok", "pinterest",
    "twitter", "x.com",
)
_WEAK_SOURCES = ("tom's hardware", "tomshardware", "medium.com", "linkedin")
_QUALITY_SOURCES = (
    "reuters", "bloomberg", "financial times", "cnbc", "the africa report",
    "african business", "business day", "businessday", "nairametrics",
    "business daily", "moneyweb", "mybroadband", "techcentral", "techcabal",
    "techpoint", "ahram", "daily news egypt", "enterprise", "premium times",
    "the east african", "developing telecoms", "telecompaper", "punch",
    "guardian", "bank of", "central bank", "reserve bank", "the citizen",
    "the monitor", "new times", "club of mozambique",
)


def _is_social(source: str) -> bool:
    return any(s in source.lower() for s in _SOCIAL_SOURCES)


def _source_tier(source: str) -> int:
    """+1 for a quality source, -1 for a weak source, 0 otherwise."""
    s = source.lower()
    if any(q in s for q in _QUALITY_SOURCES):
        return 1
    if any(w in s for w in _WEAK_SOURCES):
        return -1
    return 0


@dataclass
class NewsItem:
    headline: str
    summary: str
    source: str
    url: str
    relevance_score: int
    category: str
    country: str
    published: str = ""  # ISO date (YYYY-MM-DD), best-effort from the feed

    @property
    def is_high_relevance(self) -> bool:
        return self.relevance_score >= 4


@dataclass
class NewsResults:
    tier1: dict[str, list[NewsItem]] = field(default_factory=dict)  # country -> items
    tier2: dict[str, list[NewsItem]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def all_items(self) -> list[NewsItem]:
        items: list[NewsItem] = []
        for bucket in (self.tier1, self.tier2):
            for country_items in bucket.values():
                items.extend(country_items)
        return items

    @property
    def high_relevance_count(self) -> int:
        return sum(1 for i in self.all_items() if i.is_high_relevance)


def _strip_html(text: str) -> str:
    """Reduce an RSS summary blob to plain text."""
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _commodity_query(country: str) -> str:
    """Build an OR query from the country's COMMODITY_FOCUS phrase."""
    focus = config.COMMODITY_FOCUS.get(country, "")
    # Keep alphanumeric words of length >= 4, drop parenthetical noise.
    words = re.findall(r"[A-Za-z]{4,}", focus)
    seen: list[str] = []
    for w in words:
        if w.lower() not in {"and", "prices"} and w not in seen:
            seen.append(w)
    return " OR ".join(seen) if seen else "commodity OR exports"


def _score(headline: str, summary: str, category: str, source: str) -> int:
    """Heuristic 1-5 relevance score. Coverage names weigh heaviest; source
    quality nudges items up or down so wire/business sources outrank noise."""
    blob = f"{headline} {summary}".lower()

    # Direct mention of a covered stock is the strongest possible signal.
    if any(name.lower() in blob for name in config.COVERAGE_NAMES):
        return 5

    if category == "telco" and any(kw in blob for kw in _TELCO_KEYWORDS):
        base = 4
    else:
        # Otherwise score by how on-topic the item looks for its category query.
        terms = re.findall(r'"[^"]+"|\w+', _CATEGORY_QUERIES.get(category, ""))
        terms = [t.strip('"').lower() for t in terms if t.upper() != "OR"]
        hits = sum(1 for t in terms if t and t in blob)
        base = 3 if hits >= 2 else 2

    return max(1, min(5, base + _source_tier(source)))


def _fetch_feed(query: str) -> list[dict]:
    """Run one Google News RSS query, returning raw feedparser entries."""
    url = (
        f"{_RSS_BASE}?q={quote_plus(query + ' when:' + str(_RECENCY_DAYS) + 'd')}"
        f"&hl=en-US&gl=US&ceid=US:en"
    )
    resp = requests.get(url, headers={"User-Agent": _USER_AGENT}, timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    return feedparser.parse(resp.content).entries


def _entry_to_item(entry: dict, country: str, category: str, cutoff: dt.date) -> NewsItem | None:
    """Convert a feedparser entry to a NewsItem, dropping stale/empty ones."""
    headline = _strip_html(entry.get("title", ""))
    if not headline:
        return None

    # Recency: Google's when:7d is a soft filter, so re-check client-side.
    published_iso = ""
    published = entry.get("published_parsed")
    if published is not None:
        published_date = dt.date(published.tm_year, published.tm_mon, published.tm_mday)
        if published_date < cutoff:
            return None
        published_iso = published_date.isoformat()

    # Google News titles are "Headline - Source"; prefer the structured source.
    source = ""
    src = entry.get("source")
    if isinstance(src, dict):
        source = _strip_html(src.get("title", ""))
    if not source and " - " in headline:
        headline, source = headline.rsplit(" - ", 1)

    summary = _strip_html(entry.get("summary", ""))[:400]

    # Drop social sources — unless the item names a coverage stock, in which
    # case keep it (a genuine coverage risk shouldn't vanish on source alone).
    names_coverage = any(
        n.lower() in f"{headline} {summary}".lower() for n in config.COVERAGE_NAMES
    )
    if _is_social(source) and not names_coverage:
        return None

    return NewsItem(
        headline=headline.strip(),
        summary=summary,
        source=source.strip(),
        url=entry.get("link", "").strip(),
        relevance_score=_score(headline, summary, category, source),
        category=category,
        country=country,
        published=published_iso,
    )


def _collect(query: str, country: str, category: str, cutoff: dt.date, seen: set[str]) -> list[NewsItem]:
    """Fetch + parse one query, dropping duplicates already in `seen`."""
    items: list[NewsItem] = []
    for entry in _fetch_feed(query):
        item = _entry_to_item(entry, country, category, cutoff)
        if item is None:
            continue
        key = item.url or item.headline.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= _MAX_ITEMS_PER_QUERY:
            break
    return items


def _gather_tier1_country(country: str, results: NewsResults, cutoff: dt.date) -> None:
    seen: set[str] = set()
    collected: list[NewsItem] = []
    for category in ("macro", "telco", "political", "commodity"):
        if category == "commodity":
            terms = _commodity_query(country)
        else:
            terms = _CATEGORY_QUERIES[category]
        query = f"{country.title()} ({terms})"
        try:
            items = _collect(query, country, category, cutoff, seen)
            collected.extend(items)
            log.info("%s/%s: %d item(s)", country, category, len(items))
        except Exception as exc:  # noqa: BLE001 - isolate per category
            msg = f"{country}/{category} feed failed: {exc}"
            log.error(msg)
            results.errors.append(msg)
        time.sleep(0.3)  # be polite to the public endpoint
    results.tier1[country] = collected


def _gather_tier2_country(country: str, results: NewsResults, cutoff: dt.date) -> None:
    query = (
        f"{country} (inflation OR \"central bank\" OR telecom OR "
        f"\"mobile money\" OR spectrum OR regulator)"
    )
    try:
        items = _collect(query, country, "macro", cutoff, set())
        results.tier2[country] = items
        log.info("%s (tier 2): %d item(s)", country, len(items))
    except Exception as exc:  # noqa: BLE001 - isolate per country
        msg = f"{country} (tier 2) feed failed: {exc}"
        log.error(msg)
        results.errors.append(msg)
        results.tier2[country] = []


def _save_news(run_date: dt.date, results: NewsResults) -> None:
    """Persist gathered news so a later stage failure never loses it."""
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"news_{run_date.isoformat()}.json")
    payload = {
        "date": run_date.isoformat(),
        "tier1": {c: [asdict(i) for i in items] for c, items in results.tier1.items()},
        "tier2": {c: [asdict(i) for i in items] for c, items in results.tier2.items()},
        "errors": results.errors,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    log.info("Saved news snapshot to %s", path)


def gather_news(run_date: dt.date | None = None) -> NewsResults:
    """Run the full RSS news sweep across Tier 1 and Tier 2 countries."""
    run_date = run_date or dt.date.today()
    cutoff = run_date - dt.timedelta(days=_RECENCY_DAYS)
    results = NewsResults()

    for country in config.TIER1_COUNTRIES:
        _gather_tier1_country(country, results, cutoff)
    for country in config.TIER2_COUNTRIES:
        _gather_tier2_country(country, results, cutoff)

    log.info(
        "News gathering complete: %d items, %d high-relevance, %d error(s)",
        len(results.all_items()),
        results.high_relevance_count,
        len(results.errors),
    )
    try:
        _save_news(run_date, results)
    except Exception:  # noqa: BLE001 - persistence is best-effort
        log.exception("Failed to save news snapshot.")
    return results
