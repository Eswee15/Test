"""Forward-look tracker: upcoming results dates and central-bank meetings.

Reads a manually maintained JSON calendar and surfaces anything falling within
a look-ahead window (default 14 days).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from dataclasses import dataclass

log = logging.getLogger(__name__)

CALENDAR_PATH = os.path.join(os.path.dirname(__file__), "data", "earnings_calendar.json")
DEFAULT_LOOKAHEAD_DAYS = 14


@dataclass
class ForwardEvent:
    label: str          # company or institution
    date: dt.date
    event: str
    kind: str           # "earnings" | "central_bank"

    @property
    def days_away(self) -> int:
        return (self.date - dt.date.today()).days


def _load_calendar() -> dict:
    try:
        with open(CALENDAR_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read earnings calendar: %s", exc)
        return {}


def upcoming_events(run_date: dt.date, lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS) -> list[ForwardEvent]:
    """Return calendar events within ``lookahead_days`` of ``run_date``, sorted."""
    cal = _load_calendar()
    horizon = run_date + dt.timedelta(days=lookahead_days)
    events: list[ForwardEvent] = []

    for entry in cal.get("results_dates", []):
        ev = _parse(entry, key_label="company", kind="earnings")
        if ev and run_date <= ev.date <= horizon:
            events.append(ev)

    for entry in cal.get("central_bank_meetings", []):
        ev = _parse(entry, key_label="institution", kind="central_bank")
        if ev and run_date <= ev.date <= horizon:
            events.append(ev)

    events.sort(key=lambda e: e.date)
    log.info("Forward look: %d event(s) within %d days", len(events), lookahead_days)
    return events


def _parse(entry: dict, key_label: str, kind: str) -> ForwardEvent | None:
    try:
        return ForwardEvent(
            label=str(entry[key_label]),
            date=dt.date.fromisoformat(str(entry["date"])),
            event=str(entry.get("event", "")),
            kind=kind,
        )
    except (KeyError, ValueError) as exc:
        log.warning("Skipping malformed calendar entry %s: %s", entry, exc)
        return None
