"""Orchestrator for the Africa Macro & Telco Monitor.

Runs the full pipeline: FX pull -> news gathering -> earnings check ->
synthesis -> email. Comprehensive logging, per-stage error isolation, and a
--dry-run mode that renders the note without emailing.

Usage:
    python main.py                      # full run, sends email
    python main.py --dry-run            # render + save HTML, no email
    python main.py --date 2026-06-15    # override the run/"week ending" date
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import sys

from dotenv import load_dotenv

import earnings_calendar
import emailer
import fx_data
import news_gatherer
import synthesiser

LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")


def _setup_logging(run_date: dt.date) -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"run_{run_date.isoformat()}.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Africa Macro & Telco Monitor")
    parser.add_argument("--date", help="Run date / week ending (YYYY-MM-DD). Defaults to today.")
    parser.add_argument("--dry-run", action="store_true", help="Render and save the note without emailing.")
    return parser.parse_args()


def run(run_date: dt.date, dry_run: bool = False) -> int:
    log = logging.getLogger("main")
    log.info("=== Africa Monitor run starting (date=%s, dry_run=%s) ===", run_date, dry_run)

    # 1. FX (self-contained; degrades to unavailable on total failure).
    try:
        fx = fx_data.build_fx_dashboard(run_date)
    except Exception as exc:  # noqa: BLE001
        log.exception("FX stage crashed; continuing without FX.")
        fx = fx_data.FXDashboard(date=run_date, available=False, error=str(exc))

    # 2. News (per-country/category errors are already isolated inside).
    try:
        news = news_gatherer.gather_news(run_date)
    except Exception as exc:  # noqa: BLE001
        log.exception("News stage crashed; continuing with empty news.")
        news = news_gatherer.NewsResults(errors=[str(exc)])

    # 3. Earnings / forward look.
    try:
        forward_events = earnings_calendar.upcoming_events(run_date)
    except Exception as exc:  # noqa: BLE001
        log.exception("Earnings stage crashed; continuing without forward events.")
        forward_events = []

    # 4. Synthesis.
    try:
        note = synthesiser.synthesise(fx, news)
    except Exception as exc:  # noqa: BLE001
        log.exception("Synthesis stage crashed; using empty narrative.")
        note = synthesiser.SynthesisedNote(
            fx_commentary=[synthesiser.Bullet(text="Synthesis unavailable this week.")]
        )

    # 5. Render + deliver.
    flag_count = emailer.compute_flag_count(fx, news.high_relevance_count)
    html = emailer.render_html(
        run_date=run_date,
        fx=fx,
        note=note,
        forward_events=forward_events,
        flag_count=flag_count,
        news_error_count=len(news.errors),
    )

    if dry_run:
        path = emailer.save_backup(run_date, html)
        log.info("Dry run complete. Note saved to %s (%d flags)", path, flag_count)
        return 0

    sent = emailer.send_email(run_date, html, flag_count)
    log.info("=== Run complete. Sent=%s, flags=%d ===", sent, flag_count)
    return 0 if sent else 1


def main() -> int:
    load_dotenv()
    args = _parse_args()
    run_date = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
    _setup_logging(run_date)
    try:
        return run(run_date, dry_run=args.dry_run)
    except Exception:  # noqa: BLE001
        logging.getLogger("main").exception("Fatal error in pipeline.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
