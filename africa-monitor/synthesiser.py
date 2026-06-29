"""Final synthesis: turn raw FX + news + calendar data into the note's prose.

Makes a single Anthropic call (no tools) that returns structured JSON. The
country briefs come back as bullet lists (one bullet per material item, with a
source name in parentheses); the FX table and forward-look list are rendered
from structured data directly by the email template.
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
from fx_data import FXDashboard
from news_gatherer import NewsResults, _source_tier

log = logging.getLogger(__name__)

# Cap items per country/category fed to the model — keeps the call focused and
# cheap (top items by relevance score).
_MAX_ITEMS_PER_CATEGORY = 8

# Short tokens for the coverage stocks, used to keep them out of Tier 2 flags.
_COVERAGE_TOKENS = ("mtn", "vodacom", "safaricom", "telkom", "telecom egypt")

SYSTEM_PROMPT = """\
You are a sell-side equity research analyst writing a weekly "Africa Macro & \
Telco Monitor" note for an analyst who covers African telecoms and select \
JSE-listed industrials.

Tone: punchy, direct, no fluff — a sell-side morning note. Use specific \
numbers (inflation %, rate moves in bps, currency levels, monetary amounts with \
the currency).

Output format — bullets, not paragraphs. Every country sub-section is a JSON \
array of short bullet strings.

HARD RULES:
- Bullets only. One material development per bullet. No paragraphs.
- End each bullet with the source name in parentheses, e.g. "(Nairametrics)". \
Use the source given for that item in the input. Never invent a source. If an \
item's source is "industry press", that means only a low-grade outlet covered \
it — cite it as "(industry press)", but if the SAME story also appears from a \
named, higher-quality source, use that better name instead.
- SOURCE LINK TAG: immediately AFTER the closing parenthesis of the source, \
append the [[ref]] tag of the PRIMARY input item the bullet is built from, \
exactly as given in the input — e.g. "...timeline. (Bloomberg) [[N12]]". This \
tag is stripped before display and used to attach the story's publication date \
and a clickable link, so it must be present on every bullet that is based on a \
news item, and must match a real ref from the input (never invent one). If a \
bullet merges several items, use the tag of the single best source. If a bullet \
is NOT based on any news item (e.g. a pure FX-data observation), omit the tag.
- CUT ZERO-VALUE ITEMS. If something does not move a stock or change a macro \
view, omit it entirely — do NOT write a bullet explaining why it is irrelevant. \
If a sub-section has nothing material, return an empty array [].
- Only use the data provided below. Do not add news that is not in the input. \
Never fabricate facts or figures.
- NO SPECULATIVE ATTRIBUTION. Never name a company, deal, or regulator that the \
item's own headline/summary does not state. If an item is vague (e.g. "Nigeria's \
regulator halts promotions for Africa's biggest IPO" with no company named), \
first cross-check it against the OTHER items in the SAME country batch: if \
another item names the subject (e.g. a "Dangote $40bn IPO" item in the same \
Nigeria batch), use that. Only if the batch gives no answer, report the item \
strictly as worded and add no guess — do NOT write "likely X" or "X-related". \
The telco focus of this note must NOT override what the source actually says: \
an ambiguous "biggest IPO" or "regulator" item is not assumed to be a coverage \
telco just because this is a Telco Monitor. NCC vs SEC, MTN vs Dangote — say \
only what the data supports.
- FLAGGED CURRENCIES: any currency marked FLAGGED in the FX data (moved >2% \
WoW) is by definition a material macro development. The corresponding country's \
"macro" bullets MUST include the move (direction + size) and the best available \
explanation from the news for why it moved.
- COVERAGE NAMES: MTN, Vodacom, Safaricom, Telkom SA, Telecom Egypt. A \
development involving one of these in a Tier 1 country MUST appear in BOTH \
places: (1) that country's brief, in the relevant macro/telco/political \
category — this is the primary reading path, so never omit it from the brief; \
AND (2) "stock_flags", the quick-scan section. Duplicate it deliberately. \
Example: a Vodacom SA capex announcement goes under SOUTH AFRICA > telco AND in \
stock_flags. stock_flags must be complete on its own.
- TIER 2 FLAGS are ONLY for items tied to a specific Tier 2 country (Uganda, \
Rwanda, Cameroon, Côte d'Ivoire, Congo, Mozambique). Do NOT put continent-wide \
or global macro themes here — those go in "forward_look". NEVER name a coverage \
stock (MTN, Vodacom, Safaricom, Telkom SA, Telecom Egypt) in tier2_flags — \
coverage developments belong only in stock_flags, even if the group operates in \
a Tier 2 country.

Return ONLY a JSON object (no prose, no markdown fences) with this shape:
{
  "fx_commentary": ["bullet on a notable FX move with figures", ...],
  "countries": {
    "NIGERIA":      {"macro": ["..."], "telco": ["..."], "political": ["..."]},
    "SOUTH AFRICA": {"macro": ["..."], "telco": ["..."], "political": ["..."]},
    "KENYA":        {"macro": ["..."], "telco": ["..."], "political": ["..."]},
    "GHANA":        {"macro": ["..."], "telco": ["..."], "political": ["..."]},
    "EGYPT":        {"macro": ["..."], "telco": ["..."], "political": ["..."]}
  },
  "tier2_flags": ["one bullet per Tier 2 country that had something material (Source) [[ref]]"],
  "stock_flags": ["one bullet per coverage-name development (Source) [[ref]]"],
  "forward_look": ["qualitative forward-looking items not already in the calendar"]
}
Every story bullet ends "(Source) [[ref]]" as described above. Use an empty \
array for any sub-section with nothing material to report."""


@dataclass
class Bullet:
    """One rendered bullet. ``text`` is the prose; ``url``/``date`` are pulled
    from the underlying news item (via its ref tag) so the template can show a
    publication date and a small clickable link. Both are empty for bullets not
    tied to a specific story (e.g. FX-data observations)."""
    text: str
    url: str = ""
    date: str = ""  # display form, e.g. "23 Jun 2026"


@dataclass
class SynthesisedNote:
    fx_commentary: list[Bullet] = field(default_factory=list)
    countries: dict[str, dict[str, list[Bullet]]] = field(default_factory=dict)
    tier2_flags: list[Bullet] = field(default_factory=list)
    stock_flags: list[Bullet] = field(default_factory=list)
    forward_look: list[Bullet] = field(default_factory=list)


def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic()


def _currency_to_country() -> dict[str, str]:
    """Map each currency code to its country name (Tier 1 + Tier 2)."""
    mapping: dict[str, str] = {}
    for country, meta in config.TIER1_COUNTRIES.items():
        mapping[meta["currency"]] = country.title()
    for country, code in config.TIER2_COUNTRIES.items():
        mapping.setdefault(code, country)
    return mapping


def _flagged_line(fx: FXDashboard) -> str:
    """A directive listing flagged currencies and the country that must explain them."""
    if not fx.available:
        return ""
    c2c = _currency_to_country()
    flagged = []
    for r in fx.rows:
        if not (r.flagged and r.wow_pct is not None):
            continue
        # Positive wow_pct = appreciation. State direction in words so the model
        # never inverts the sign.
        direction = "STRENGTHENED" if r.wow_pct >= 0 else "WEAKENED"
        flagged.append(
            f"{r.code} ({c2c.get(r.code, '?')}) {direction} {abs(r.wow_pct):.1f}% vs USD WoW"
        )
    if not flagged:
        return ""
    return (
        "FLAGGED currencies this week — state the move in this exact direction and "
        "explain it in that country's macro bullets: " + "; ".join(flagged) + ".\n\n"
    )


def _fx_context(fx: FXDashboard) -> str:
    if not fx.available:
        return "FX DATA: unavailable this week."
    lines = ["FX DATA (currency | spot/USD | WoW% | MoM% | YTD% | vs-ZAR WoW% | flagged):"]
    for r in fx.rows:
        def fmt(v, suffix=""):
            return f"{v:.2f}{suffix}" if v is not None else "n/a"
        lines.append(
            f"- {r.code} ({r.label}): {fmt(r.spot_usd)} | {fmt(r.wow_pct, '%')} | "
            f"{fmt(r.mom_pct, '%')} | {fmt(r.ytd_pct, '%')} | {fmt(r.vs_zar_wow_pct, '%')} | "
            f"{'FLAGGED >2% WoW' if r.flagged else '-'}"
        )
    return "\n".join(lines)


def _display_date(iso: str) -> str:
    """ISO ``YYYY-MM-DD`` -> ``23 Jun 2026``; pass anything else through as-is."""
    try:
        return dt.date.fromisoformat(iso).strftime("%d %b %Y")
    except (ValueError, TypeError):
        return iso or ""


class _RefIndex:
    """Assigns each item fed to the model a short ref tag (N1, N2, …) and remembers
    its url + display date, so a bullet that echoes the tag can be linked back."""

    def __init__(self) -> None:
        self._n = 0
        self.map: dict[str, tuple[str, str]] = {}  # ref -> (url, display_date)

    def assign(self, item) -> str:
        self._n += 1
        ref = f"N{self._n}"
        self.map[ref] = (item.url or "", _display_date(item.published))
        return ref


def _format_items(items, refs: _RefIndex, cap: int = _MAX_ITEMS_PER_CATEGORY) -> list[str]:
    top = sorted(items, key=lambda i: i.relevance_score, reverse=True)[:cap]
    out = []
    for it in top:
        ref = refs.assign(it)
        date = f", published {it.published}" if it.published else ""
        # Mask weak/low-grade source names so they can never be cited verbatim;
        # the model attributes them generically as "industry press" instead.
        src = it.source or "unknown"
        if it.source and _source_tier(it.source) < 0:
            src = "industry press"
        out.append(
            f"- [[{ref}]] [{it.category}, relevance {it.relevance_score}{date}] "
            f"{it.headline} — {it.summary} (Source: {src})"
        )
    return out


def _format_tier1_country(items, refs: _RefIndex) -> list[str]:
    """Cap items PER CATEGORY so a busy category (e.g. telco) can't crowd out the
    top macro/political/commodity items — those often carry the disambiguating
    context for an otherwise-vague headline."""
    by_category: dict[str, list] = {}
    for it in items:
        by_category.setdefault(it.category, []).append(it)
    out: list[str] = []
    for category in ("macro", "telco", "political", "commodity"):
        cat_items = by_category.pop(category, [])
        out.extend(_format_items(cat_items, refs))
    # Any categories not in the canonical order (defensive — shouldn't happen).
    for cat_items in by_category.values():
        out.extend(_format_items(cat_items, refs))
    return out


def _news_context(news: NewsResults) -> tuple[str, _RefIndex]:
    refs = _RefIndex()
    blocks = [
        "NEWS ITEMS. Each item starts with a [[ref]] tag and its publication date; "
        "echo the ref tag on the bullet you build from it (see SOURCE LINK TAG rule)."
    ]
    for country, items in news.tier1.items():
        blocks.append(f"\n## {country} (Tier 1)")
        blocks.extend(_format_tier1_country(items, refs) or ["(no items)"])
    for country, items in news.tier2.items():
        if not items:
            continue
        blocks.append(f"\n## {country} (Tier 2)")
        blocks.extend(_format_items(items, refs))
    return "\n".join(blocks), refs


def _str_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


_REF_TAG_RE = re.compile(r"\[\[\s*([^\]]+?)\s*\]\]\s*$")


def _to_bullet(raw: str, refs: _RefIndex) -> Bullet:
    """Split a model bullet into prose + (url, date), using the trailing [[ref]]
    tag the model echoed from the input. The tag is removed from display text."""
    text = raw
    url = date = ""
    m = _REF_TAG_RE.search(raw)
    if m:
        text = raw[: m.start()].rstrip()
        for ref in (r.strip() for r in m.group(1).split(",")):
            if ref in refs.map:
                url, date = refs.map[ref]
                break
    return Bullet(text=text, url=url, date=date)


def _to_bullets(value, refs: _RefIndex) -> list[Bullet]:
    return [_to_bullet(s, refs) for s in _str_list(value)]


def _normalise_countries(raw, refs: _RefIndex) -> dict[str, dict[str, list[Bullet]]]:
    out: dict[str, dict[str, list[Bullet]]] = {}
    if not isinstance(raw, dict):
        return out
    for country, sub in raw.items():
        if not isinstance(sub, dict):
            continue
        out[country] = {cat: _to_bullets(sub.get(cat), refs) for cat in ("macro", "telco", "political")}
    return out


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
    news_context, refs = _news_context(news)
    user_content = (
        f"{_fx_context(fx)}\n\n{_flagged_line(fx)}{news_context}\n\n"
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
            # Safety net: coverage stocks live in stock_flags, never Tier 2.
            tier2 = [
                _to_bullet(f, refs) for f in _str_list(data.get("tier2_flags"))
                if not any(tok in f.lower() for tok in _COVERAGE_TOKENS)
            ]
            return SynthesisedNote(
                fx_commentary=_to_bullets(data.get("fx_commentary"), refs),
                countries=_normalise_countries(data.get("countries"), refs),
                tier2_flags=tier2,
                stock_flags=_to_bullets(data.get("stock_flags"), refs),
                forward_look=_to_bullets(data.get("forward_look"), refs),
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
    return SynthesisedNote(fx_commentary=[Bullet(text="Synthesis unavailable this week.")])
