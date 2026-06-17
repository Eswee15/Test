"""FX data pulling, snapshotting and diff-based flagging.

Designed around a pluggable :class:`FXDataSource` interface so that a future
Bloomberg CSV ingestion path can be slotted in without touching the diff /
flagging logic. The orchestrator just asks :func:`build_fx_dashboard` for a
ready-to-render dashboard.
"""

from __future__ import annotations

import datetime as dt
import glob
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
# Pluggable data sources
# ---------------------------------------------------------------------------
class FXDataSource(ABC):
    """A source of USD-based spot rates for a set of currency codes."""

    name = "abstract"

    @abstractmethod
    def fetch(self, currencies: list[str]) -> dict[str, float]:
        """Return ``{currency_code: units_per_USD}`` for the requested codes.

        Raises on failure so the caller can fall through to the next source.
        """


class OpenErApiSource(FXDataSource):
    """open.er-api.com — free, no API key, broad African-currency coverage."""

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
    """Source priority. Keyed exchangerate-api first if configured."""
    sources: list[FXDataSource] = []
    key = os.getenv("FX_API_KEY")
    if key:
        sources.append(ExchangeRateApiSource(key))
    sources.append(OpenErApiSource())
    sources.append(FrankfurterSource())
    return sources


# ---------------------------------------------------------------------------
# Snapshot storage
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


def _load_all_snapshots() -> list[dict]:
    """All stored snapshots, ascending by date."""
    snaps = []
    for path in glob.glob(os.path.join(DATA_DIR, f"{SNAPSHOT_PREFIX}*.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                snaps.append(json.load(fh))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Skipping unreadable snapshot %s: %s", path, exc)
    snaps.sort(key=lambda s: s["date"])
    return snaps


def _closest_snapshot(snaps: list[dict], target: dt.date, before: dt.date) -> dict | None:
    """Snapshot whose date is closest to ``target`` and strictly before ``before``."""
    candidates = [s for s in snaps if dt.date.fromisoformat(s["date"]) < before]
    if not candidates:
        return None
    return min(candidates, key=lambda s: abs((dt.date.fromisoformat(s["date"]) - target).days))


# ---------------------------------------------------------------------------
# Dashboard assembly
# ---------------------------------------------------------------------------
@dataclass
class CurrencyRow:
    code: str
    label: str
    spot_usd: float | None
    vs_zar: float | None
    wow_pct: float | None
    mom_pct: float | None
    ytd_pct: float | None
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

    Rates are expressed as units-per-USD, so a *weaker* currency has a *higher*
    rate. We report the move in the currency's own terms (a depreciation is
    negative), i.e. ``-(now-then)/then``.
    """
    if not now or not then:
        return None
    return -((now - then) / then) * 100.0


def _vs_zar(rate_usd: float | None, zar_usd: float | None) -> float | None:
    """Cross rate: units of the currency per 1 ZAR."""
    if not rate_usd or not zar_usd:
        return None
    return rate_usd / zar_usd


def build_fx_dashboard(
    run_date: dt.date,
    sources: list[FXDataSource] | None = None,
) -> FXDashboard:
    """Pull this week's rates, snapshot them, and diff against history."""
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

    snaps = _load_all_snapshots()
    wow = _closest_snapshot(snaps, run_date - dt.timedelta(days=7), before=run_date)
    mom = _closest_snapshot(snaps, run_date - dt.timedelta(days=30), before=run_date)
    ytd = _closest_snapshot(snaps, dt.date(run_date.year, 1, 1), before=run_date)

    zar_now = rates.get(config.REFERENCE_CURRENCY)
    rows: list[CurrencyRow] = []
    flagged: list[str] = []
    for code, label in config.ALL_CURRENCIES.items():
        spot = rates.get(code)
        wow_pct = _pct_change(spot, (wow or {}).get("rates", {}).get(code)) if wow else None
        mom_pct = _pct_change(spot, (mom or {}).get("rates", {}).get(code)) if mom else None
        ytd_pct = _pct_change(spot, (ytd or {}).get("rates", {}).get(code)) if ytd else None
        is_flag = wow_pct is not None and abs(wow_pct) >= config.FX_FLAG_THRESHOLD_PCT
        if is_flag:
            flagged.append(code)
        rows.append(
            CurrencyRow(
                code=code,
                label=label,
                spot_usd=spot,
                vs_zar=_vs_zar(spot, zar_now) if code != config.REFERENCE_CURRENCY else None,
                wow_pct=wow_pct,
                mom_pct=mom_pct,
                ytd_pct=ytd_pct,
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
