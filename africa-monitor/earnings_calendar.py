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
DEFAULT_LOOKAHEAD_DAYS = 14        # coverage-name results
CB_LOOKAHEAD_DAYS = 120            # central-bank meetings (meet only every ~2 months)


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


def upcoming_events(
    run_date: dt.date,
    lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
    cb_lookahead_days: int = CB_LOOKAHEAD_DAYS,
) -> list[ForwardEvent]:
    """Return forward events: coverage results within ``lookahead_days`` and
    central-bank meetings within the longer ``cb_lookahead_days`` window.

    Different horizons because results cluster tightly while central banks meet
    only every couple of months — a 14-day window would never surface an MPC.
    """
    cal = _load_calendar()
    earnings_horizon = run_date + dt.timedelta(days=lookahead_days)
    cb_horizon = run_date + dt.timedelta(days=cb_lookahead_days)
    events: list[ForwardEvent] = []

    for entry in cal.get("results_dates", []):
        ev = _parse(entry, key_label="company", kind="earnings")
        if ev and run_date <= ev.date <= earnings_horizon:
            events.append(ev)

    for entry in cal.get("central_bank_meetings", []):
        ev = _parse(entry, key_label="institution", kind="central_bank")
        if ev and run_date <= ev.date <= cb_horizon:
            events.append(ev)

    events.sort(key=lambda e: e.date)
    log.info(
        "Forward look: %d event(s) (%d earnings <=%dd, %d central-bank <=%dd)",
        len(events),
        sum(1 for e in events if e.kind == "earnings"),
        lookahead_days,
        sum(1 for e in events if e.kind == "central_bank"),
        cb_lookahead_days,
    )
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
