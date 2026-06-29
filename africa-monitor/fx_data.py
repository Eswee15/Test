"""FX data pulling, snapshotting and multi-horizon change calculation.

Spot and historical rates both come from the free, no-key currency-api
(fawazahmed0), which publishes daily and covers African currencies — so real
WoW / MoM / YTD changes are available on the very first run rather than only
after weeks of accumulated local snapshots. open.er-api / exchangerate-api /
frankfurter remain as spot-only fallbacks.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import requests

import config

log = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
SNAPSHOT_PREFIX = "fx_"


# ---------------------------------------------------------------------------
# Pluggable spot data sources
# ---------------------------------------------------------------------------
class FXDataSource(ABC):
    """A source of USD-based spot rates for a set of currency codes."""

    name = "abstract"

    @abstractmethod
    def fetch(self, currencies: list[str]) -> dict[str, float]:
        """Return ``{currency_code: units_per_USD}`` for the requested codes.

        Raises on failure so the caller can fall through to the next source.
        """


class CurrencyApiSource(FXDataSource):
    """currency-api (fawazahmed0) — free, no key, daily history, broad coverage.

    Also exposes :meth:`fetch_date` for historical baselines. This is the
    primary source so spot and history share one origin (consistent % math).
    """

    name = "currency-api"
    _PRIMARY = "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{tag}/v1/currencies/usd.json"
    _FALLBACK = "https://{tag}.currency-api.pages.dev/v1/currencies/usd.json"

    def _fetch_tag(self, tag: str, currencies: list[str]) -> dict[str, float]:
        last_exc: Exception | None = None
        for template in (self._PRIMARY, self._FALLBACK):
            try:
                resp = requests.get(template.format(tag=tag), timeout=20)
                resp.raise_for_status()
                usd = resp.json().get("usd", {})
                return {c: float(usd[c.lower()]) for c in currencies if c.lower() in usd}
            except Exception as exc:  # noqa: BLE001 - try the mirror, then give up
                last_exc = exc
        raise last_exc or RuntimeError("currency-api unavailable")

    def fetch(self, currencies: list[str]) -> dict[str, float]:
        return self._fetch_tag("latest", currencies)

    def fetch_date(self, date: dt.date, currencies: list[str]) -> dict[str, float]:
        """Rates for ``date``, walking back up to 4 days if a day is missing."""
        for back in range(5):
            tag = (date - dt.timedelta(days=back)).isoformat()
            try:
                rates = self._fetch_tag(tag, currencies)
                if rates:
                    return rates
            except Exception:  # noqa: BLE001 - try an earlier day
                continue
        return {}


class OpenErApiSource(FXDataSource):
    """open.er-api.com — free, no API key. Spot-only fallback."""

    name = "open.er-api.com"
    URL = "https://open.er-api.com/v6/latest/USD"

    def fetch(self, currencies: list[str]) -> dict[str, float]:
        resp = requests.get(self.URL, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("result") != "success":
            raise RuntimeError(f"open.er-api returned {payload.get('result')!r}")
        rates = payload.get("rates", {})
        return {c: float(rates[c]) for c in currencies if c in rates}


class ExchangeRateApiSource(FXDataSource):
    """exchangerate-api.com keyed endpoint — used only when FX_API_KEY is set."""

    name = "exchangerate-api.com"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def fetch(self, currencies: list[str]) -> dict[str, float]:
        url = f"https://v6.exchangerate-api.com/v6/{self.api_key}/latest/USD"
        resp = requests.get(url, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("result") != "success":
            raise RuntimeError(f"exchangerate-api returned {payload.get('result')!r}")
        rates = payload.get("conversion_rates", {})
        return {c: float(rates[c]) for c in currencies if c in rates}


class FrankfurterSource(FXDataSource):
    """frankfurter.app — ECB data. Majors only; last-resort fallback."""

    name = "frankfurter.app"
    URL = "https://api.frankfurter.app/latest"

    def fetch(self, currencies: list[str]) -> dict[str, float]:
        resp = requests.get(self.URL, params={"from": "USD"}, timeout=20)
        resp.raise_for_status()
        rates = resp.json().get("rates", {})
        return {c: float(rates[c]) for c in currencies if c in rates}


def _default_sources() -> list[FXDataSource]:
    """Spot source priority. currency-api first so spot + history share one origin."""
    sources: list[FXDataSource] = [CurrencyApiSource()]
    key = os.getenv("FX_API_KEY")
    if key:
        sources.append(ExchangeRateApiSource(key))
    sources.append(OpenErApiSource())
    sources.append(FrankfurterSource())
    return sources


# ---------------------------------------------------------------------------
# Snapshot storage (audit trail; no longer the basis for change calcs)
# ---------------------------------------------------------------------------
def _snapshot_path(date: dt.date) -> str:
    return os.path.join(DATA_DIR, f"{SNAPSHOT_PREFIX}{date.isoformat()}.json")


def save_snapshot(date: dt.date, rates: dict[str, float], source: str) -> str:
    os.makedirs(DATA_DIR, exist_ok=True)
    path = _snapshot_path(date)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(
            {"date": date.isoformat(), "base": "USD", "source": source, "rates": rates},
            fh,
            indent=2,
            sort_keys=True,
        )
    log.info("Saved FX snapshot to %s", path)
    return path


# ---------------------------------------------------------------------------
# Dashboard assembly
# ---------------------------------------------------------------------------
@dataclass
class CurrencyRow:
    code: str
    label: str
    spot_usd: float | None
    spot_1w: float | None
    spot_1m: float | None
    spot_ytd: float | None
    wow_pct: float | None
    mom_pct: float | None
    ytd_pct: float | None
    vs_zar: float | None
    vs_zar_wow_pct: float | None
    flagged: bool = False


@dataclass
class FXDashboard:
    date: dt.date
    available: bool
    source: str | None = None
    rows: list[CurrencyRow] = field(default_factory=list)
    flagged_codes: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def flag_count(self) -> int:
        return len(self.flagged_codes)


def _pct_change(now: float | None, then: float | None) -> float | None:
    """Percentage change in the currency's value vs USD.

    Rates are units-per-USD, so a *weaker* currency has a *higher* rate. We
    report the move in the currency's own terms (depreciation negative):
    ``-(now-then)/then``.
    """
    if not now or not then:
        return None
    return -((now - then) / then) * 100.0


def _vs_zar(rate_usd: float | None, zar_usd: float | None) -> float | None:
    """Cross rate: units of the currency per 1 ZAR."""
    if not rate_usd or not zar_usd:
        return None
    return rate_usd / zar_usd


def _month_ago(date: dt.date) -> dt.date:
    """Same day one calendar month earlier (clamped for short months)."""
    year, month = (date.year, date.month - 1) if date.month > 1 else (date.year - 1, 12)
    day = min(date.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                         31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return dt.date(year, month, day)


def build_fx_dashboard(
    run_date: dt.date,
    sources: list[FXDataSource] | None = None,
) -> FXDashboard:
    """Pull spot rates plus 1W / 1M / YTD baselines and compute real changes."""
    sources = sources or _default_sources()
    codes = list(config.ALL_CURRENCIES.keys())

    rates: dict[str, float] = {}
    used_source: str | None = None
    for src in sources:
        try:
            fetched = src.fetch(codes)
            if fetched:
                rates = fetched
                used_source = src.name
                missing = [c for c in codes if c not in rates]
                if missing:
                    log.warning("%s missing currencies: %s", src.name, missing)
                break
        except Exception as exc:  # noqa: BLE001 - fall through to next source
            log.warning("FX source %s failed: %s", src.name, exc)

    if not rates:
        log.error("All FX sources failed.")
        return FXDashboard(date=run_date, available=False, error="All FX sources unavailable")

    save_snapshot(run_date, rates, used_source or "unknown")

    # Historical baselines from currency-api (independent of which spot source won).
    hist = CurrencyApiSource()
    rates_1w = hist.fetch_date(run_date - dt.timedelta(days=7), codes)
    rates_1m = hist.fetch_date(_month_ago(run_date), codes)
    rates_ytd = hist.fetch_date(dt.date(run_date.year, 1, 1), codes)
    if not any([rates_1w, rates_1m, rates_ytd]):
        log.warning("Historical FX baselines unavailable; changes will show n/a.")

    zar_now = rates.get(config.REFERENCE_CURRENCY)
    zar_1w = rates_1w.get(config.REFERENCE_CURRENCY)
    rows: list[CurrencyRow] = []
    flagged: list[str] = []
    for code, label in config.ALL_CURRENCIES.items():
        spot = rates.get(code)
        s1w, s1m, sytd = rates_1w.get(code), rates_1m.get(code), rates_ytd.get(code)
        wow_pct = _pct_change(spot, s1w)
        mom_pct = _pct_change(spot, s1m)
        ytd_pct = _pct_change(spot, sytd)

        is_ref = code == config.REFERENCE_CURRENCY
        vs_zar = None if is_ref else _vs_zar(spot, zar_now)
        vs_zar_wow_pct = None
        if not is_ref:
            vs_zar_wow_pct = _pct_change(_vs_zar(spot, zar_now), _vs_zar(s1w, zar_1w))

        is_flag = wow_pct is not None and abs(wow_pct) >= config.FX_FLAG_THRESHOLD_PCT
        if is_flag:
            flagged.append(code)
        rows.append(
            CurrencyRow(
                code=code,
                label=label,
                spot_usd=spot,
                spot_1w=s1w,
                spot_1m=s1m,
                spot_ytd=sytd,
                wow_pct=wow_pct,
                mom_pct=mom_pct,
                ytd_pct=ytd_pct,
                vs_zar=vs_zar,
                vs_zar_wow_pct=vs_zar_wow_pct,
                flagged=is_flag,
            )
        )

    return FXDashboard(
        date=run_date,
        available=True,
        source=used_source,
        rows=rows,
        flagged_codes=flagged,
    )
