"""Final synthesis: turn raw FX + news + calendar data into the note's prose.

Makes a single Anthropic call (no tools) that returns structured JSON for the
narrative sections. The FX table and forward-look list are rendered from the
structured data directly by the email template; the model writes the
commentary and country briefs.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field

import anthropic

import config
from fx_data import FXDashboard
from news_gatherer import NewsResults

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are a sell-side equity research analyst writing a weekly "Africa Macro & \
Telco Monitor" note for an analyst who covers African telecoms and select \
JSE-listed industrials.

Tone: punchy, direct, no fluff — a sell-side morning note, not an academic \
paper. Use specific numbers. Be concise.

Hard rules:
- Do NOT pad. If nothing material happened in a section, write exactly \
"No material developments." Never invent filler or fabricate facts.
- Only use the data provided to you below. Do not add news that is not in the \
input.
- For stock flags, only include items that directly name or directly impact \
MTN, Vodacom, Safaricom, Telkom SA, or Telecom Egypt.

Return ONLY a JSON object (no prose, no markdown fences) with this shape:
{
  "fx_commentary": "2-3 sentences on notable FX moves, or 'No notable moves.'",
  "countries": {
    "NIGERIA":      {"macro": "...", "telco": "...", "political": "..."},
    "SOUTH AFRICA": {"macro": "...", "telco": "...", "political": "..."},
    "KENYA":        {"macro": "...", "telco": "...", "political": "..."},
    "GHANA":        {"macro": "...", "telco": "...", "political": "..."},
    "EGYPT":        {"macro": "...", "telco": "...", "political": "..."}
  },
  "tier2_flags": ["one-liner per Tier 2 country that had something material"],
  "stock_flags": ["one-liner per stock-specific development"],
  "forward_look": ["qualitative forward-looking items not already in the calendar"]
}
Use "No material developments." for any country sub-section with nothing to say."""


@dataclass
class SynthesisedNote:
    fx_commentary: str = ""
    countries: dict[str, dict[str, str]] = field(default_factory=dict)
    tier2_flags: list[str] = field(default_factory=list)
    stock_flags: list[str] = field(default_factory=list)
    forward_look: list[str] = field(default_factory=list)


def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic()


def _fx_context(fx: FXDashboard) -> str:
    if not fx.available:
        return "FX DATA: unavailable this week."
    lines = ["FX DATA (currency | spot/USD | vs ZAR | WoW% | MoM% | YTD% | flagged):"]
    for r in fx.rows:
        def fmt(v, suffix=""):
            return f"{v:.2f}{suffix}" if v is not None else "n/a"
        lines.append(
            f"- {r.code} ({r.label}): {fmt(r.spot_usd)} | {fmt(r.vs_zar)} | "
            f"{fmt(r.wow_pct, '%')} | {fmt(r.mom_pct, '%')} | {fmt(r.ytd_pct, '%')} | "
            f"{'FLAGGED >2% WoW' if r.flagged else '-'}"
        )
    return "\n".join(lines)


def _news_context(news: NewsResults) -> str:
    blocks = ["NEWS ITEMS:"]
    for country, items in news.tier1.items():
        blocks.append(f"\n## {country} (Tier 1)")
        if not items:
            blocks.append("(no items)")
        for it in items:
            blocks.append(
                f"- [{it.category}, relevance {it.relevance_score}] {it.headline} — "
                f"{it.summary} (Source: {it.source})"
            )
    for country, items in news.tier2.items():
        if not items:
            continue
        blocks.append(f"\n## {country} (Tier 2)")
        for it in items:
            blocks.append(
                f"- [{it.category}, relevance {it.relevance_score}] {it.headline} — "
                f"{it.summary} (Source: {it.source})"
            )
    return "\n".join(blocks)


def _extract_json_object(text: str) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return {}
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            log.warning("Failed to parse synthesis JSON: %s", exc)
            return {}
    return data if isinstance(data, dict) else {}


def synthesise(fx: FXDashboard, news: NewsResults, max_retries: int = 4) -> SynthesisedNote:
    """Produce the structured narrative for the note."""
    client = _client()
    user_content = (
        f"{_fx_context(fx)}\n\n{_news_context(news)}\n\n"
        f"Coverage names to watch for stock flags: {', '.join(config.COVERAGE_NAMES)}.\n"
        f"Write the note now as the JSON object specified."
    )

    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            response = client.messages.create(
                model=config.MODEL,
                max_tokens=config.SYNTHESIS_MAX_TOKENS,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_content}],
            )
            text = "".join(b.text for b in response.content if b.type == "text")
            data = _extract_json_object(text)
            return SynthesisedNote(
                fx_commentary=str(data.get("fx_commentary", "")).strip(),
                countries=data.get("countries", {}) if isinstance(data.get("countries"), dict) else {},
                tier2_flags=[str(x) for x in data.get("tier2_flags", []) if x],
                stock_flags=[str(x) for x in data.get("stock_flags", []) if x],
                forward_look=[str(x) for x in data.get("forward_look", []) if x],
            )
        except anthropic.RateLimitError as exc:
            last_exc = exc
        except anthropic.APIStatusError as exc:
            if exc.status_code < 500:
                raise
            last_exc = exc
        delay = min(2 ** attempt + random.uniform(0, 1), 30)
        log.warning("Synthesis call failed (attempt %d/%d); retrying in %.1fs", attempt + 1, max_retries, delay)
        time.sleep(delay)

    log.error("Synthesis failed after retries: %s", last_exc)
    # Degrade gracefully: empty narrative; the FX table and calendar still render.
    return SynthesisedNote(fx_commentary="Synthesis unavailable this week.")
