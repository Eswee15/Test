"""News gathering via the Anthropic API with the server-side web search tool.

One focused call per Tier 1 country/category, and one combined call per Tier 2
country. Each call asks the model to return a structured JSON array of news
items. Failures are logged and isolated so one bad search never kills the run.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field

import anthropic

import config

log = logging.getLogger(__name__)

_ITEM_KEYS = ("headline", "summary", "source", "url", "relevance_score", "category")


@dataclass
class NewsItem:
    headline: str
    summary: str
    source: str
    url: str
    relevance_score: int
    category: str
    country: str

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


SYSTEM_PROMPT = """\
You are a research analyst supporting an equity research desk covering African \
telecoms and select JSE-listed industrials. You gather recent, market-relevant \
news using web search and return it as strict JSON.

Rules:
- Only include developments from the PAST 7 DAYS. Discard older items.
- Be specific about numbers: inflation %, rate moves in bps, currency levels, \
monetary amounts (state the currency).
- Clearly distinguish CONFIRMED policy changes from proposals/consultations \
(say which).
- Flag anything that directly names or directly impacts MTN, Vodacom, \
Safaricom, Telkom SA, or Telecom Egypt.
- Weight reputable local and wire sources; never fabricate a source or URL.
- If nothing material happened, return an empty JSON array: []

Return ONLY a JSON array (no prose, no markdown fences). Each element:
{
  "headline": "string",
  "summary": "2-3 sentence summary with specific figures",
  "source": "publication name",
  "url": "https://...",
  "relevance_score": 1-5,        // 5 = directly moves a listed telco stock
  "category": "macro|telco|political|commodity"
}"""


def _client() -> anthropic.Anthropic:
    # Resolves ANTHROPIC_API_KEY from the environment.
    return anthropic.Anthropic()


def _extract_json_array(text: str) -> list[dict]:
    """Best-effort extraction of a JSON array from model output."""
    text = text.strip()
    if not text:
        return []
    # Strip accidental markdown fences.
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end == -1 or end <= start:
            log.warning("No JSON array found in model output.")
            return []
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            log.warning("Failed to parse JSON array: %s", exc)
            return []
    return data if isinstance(data, list) else []


def _to_items(raw: list[dict], country: str, default_category: str) -> list[NewsItem]:
    items: list[NewsItem] = []
    for entry in raw:
        if not isinstance(entry, dict) or not entry.get("headline"):
            continue
        try:
            score = int(entry.get("relevance_score", 1))
        except (TypeError, ValueError):
            score = 1
        items.append(
            NewsItem(
                headline=str(entry.get("headline", "")).strip(),
                summary=str(entry.get("summary", "")).strip(),
                source=str(entry.get("source", "")).strip(),
                url=str(entry.get("url", "")).strip(),
                relevance_score=max(1, min(5, score)),
                category=str(entry.get("category", default_category)).strip() or default_category,
                country=country,
            )
        )
    return items


def _call_with_search(client: anthropic.Anthropic, prompt: str, max_retries: int = 4) -> str:
    """Run a web-search-enabled message, handling pause_turn and rate limits.

    Returns the concatenated final text output.
    """
    messages = [{"role": "user", "content": prompt}]
    last_exc: Exception | None = None

    for attempt in range(max_retries):
        try:
            for _ in range(5):  # bound server-side pause_turn continuations
                response = client.messages.create(
                    model=config.MODEL,
                    max_tokens=config.NEWS_MAX_TOKENS,
                    system=SYSTEM_PROMPT,
                    tools=[config.WEB_SEARCH_TOOL],
                    messages=messages,
                )
                if response.stop_reason == "pause_turn":
                    # Server-side tool loop paused; re-send to resume.
                    messages.append({"role": "assistant", "content": response.content})
                    continue
                return "".join(b.text for b in response.content if b.type == "text")
            log.warning("Hit pause_turn continuation limit.")
            return ""
        except anthropic.RateLimitError as exc:
            last_exc = exc
        except anthropic.APIStatusError as exc:
            if exc.status_code < 500:
                raise
            last_exc = exc

        delay = min(2 ** attempt + random.uniform(0, 1), 30)
        log.warning("API call failed (attempt %d/%d); retrying in %.1fs", attempt + 1, max_retries, delay)
        time.sleep(delay)

    if last_exc:
        raise last_exc
    return ""


def _gather_tier1_country(client: anthropic.Anthropic, country: str, results: NewsResults) -> None:
    sources = ", ".join(
        config.PREFERRED_SOURCES.get("panafrican", [])
        + config.PREFERRED_SOURCES.get(country, [])
    )
    collected: list[NewsItem] = []
    for category, topics in config.TIER1_CATEGORIES.items():
        if category == "commodity":
            topics = config.COMMODITY_FOCUS.get(country)
            if not topics:
                continue
        prompt = (
            f"Search for {category} news in {country.title()} from the past 7 days.\n"
            f"Focus topics: {topics}.\n"
            f"Prefer these sources where possible: {sources}.\n"
            f"Return the JSON array as instructed."
        )
        try:
            text = _call_with_search(client, prompt)
            items = _to_items(_extract_json_array(text), country, category)
            collected.extend(items)
            log.info("%s/%s: %d item(s)", country, category, len(items))
        except Exception as exc:  # noqa: BLE001 - isolate per category
            msg = f"{country}/{category} search failed: {exc}"
            log.error(msg)
            results.errors.append(msg)
    results.tier1[country] = collected


def _gather_tier2_country(client: anthropic.Anthropic, country: str, results: NewsResults) -> None:
    sources = ", ".join(
        config.PREFERRED_SOURCES.get("panafrican", [])
        + config.PREFERRED_SOURCES.get(country, [])
    )
    prompt = (
        f"Search for macro-economic and telecom-regulatory news in {country} "
        f"from the past 7 days only. Focus on central bank/inflation moves and "
        f"any telecom regulatory changes (licensing, spectrum, mobile money, "
        f"taxes). Prefer these sources: {sources}. "
        f"Only return genuinely material items; otherwise return []."
    )
    try:
        text = _call_with_search(client, prompt)
        items = _to_items(_extract_json_array(text), country, "macro")
        results.tier2[country] = items
        log.info("%s (tier 2): %d item(s)", country, len(items))
    except Exception as exc:  # noqa: BLE001 - isolate per country
        msg = f"{country} (tier 2) search failed: {exc}"
        log.error(msg)
        results.errors.append(msg)
        results.tier2[country] = []


def gather_news(run_date: dt.date | None = None) -> NewsResults:
    """Run the full news-gathering sweep across Tier 1 and Tier 2 countries."""
    client = _client()
    results = NewsResults()

    for country in config.TIER1_COUNTRIES:
        _gather_tier1_country(client, country, results)
    for country in config.TIER2_COUNTRIES:
        _gather_tier2_country(client, country, results)

    log.info(
        "News gathering complete: %d items, %d high-relevance, %d error(s)",
        len(results.all_items()),
        results.high_relevance_count,
        len(results.errors),
    )
    return results
