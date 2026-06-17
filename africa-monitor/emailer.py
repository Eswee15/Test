"""Render the note to HTML (Jinja2) and deliver it via Resend.

On any send failure — or in --dry-run mode — the rendered HTML is saved to
``data/note_<date>.html`` as a local backup so a run is never lost.
"""

from __future__ import annotations

import datetime as dt
import logging
import os

import resend
from jinja2 import Environment, FileSystemLoader, select_autoescape

import config
from earnings_calendar import ForwardEvent
from fx_data import FXDashboard
from synthesiser import SynthesisedNote

log = logging.getLogger(__name__)

TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "templates")
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.1f}%"


def _pct_style(value: float | None) -> str:
    if value is None:
        return "color:#999;"
    if value > 0:
        return "color:#1a7f37;"   # appreciation, green
    if value < 0:
        return "color:#c0392b;"   # depreciation, red
    return ""


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATE_DIR),
        autoescape=select_autoescape(["html"]),
    )
    env.globals["pct"] = _pct
    env.globals["pct_style"] = _pct_style
    return env


def compute_flag_count(fx: FXDashboard, high_relevance_count: int) -> int:
    return (fx.flag_count if fx.available else 0) + high_relevance_count


def render_html(
    run_date: dt.date,
    fx: FXDashboard,
    note: SynthesisedNote,
    forward_events: list[ForwardEvent],
    flag_count: int,
    news_error_count: int = 0,
) -> str:
    template = _env().get_template("email.html")
    return template.render(
        week_ending=run_date.strftime("%d %b %Y"),
        generated_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M %Z").strip(),
        flag_count=flag_count,
        fx=fx,
        note=note,
        tier1_countries=config.TIER1_COUNTRIES,
        forward_events=forward_events,
        news_errors=news_error_count or None,
    )


def save_backup(run_date: dt.date, html: str) -> str:
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"note_{run_date.isoformat()}.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)
    log.info("Saved note HTML backup to %s", path)
    return path


def build_subject(run_date: dt.date, flag_count: int) -> str:
    return f"Africa Monitor | Week ending {run_date.strftime('%d %b %Y')} | {flag_count} flags"


def send_email(run_date: dt.date, html: str, flag_count: int) -> bool:
    """Send via Resend. Returns True on success. Saves a backup on failure."""
    api_key = os.getenv("RESEND_API_KEY")
    sender = os.getenv("SENDER_EMAIL")
    recipient = os.getenv("RECIPIENT_EMAIL")

    if not all([api_key, sender, recipient]):
        log.error("Missing RESEND_API_KEY / SENDER_EMAIL / RECIPIENT_EMAIL; cannot send.")
        save_backup(run_date, html)
        return False

    resend.api_key = api_key
    params: resend.Emails.SendParams = {
        "from": sender,
        "to": [recipient],
        "subject": build_subject(run_date, flag_count),
        "html": html,
    }
    try:
        result = resend.Emails.send(params)
        log.info("Email sent via Resend (id=%s)", result.get("id") if isinstance(result, dict) else result)
        return True
    except Exception as exc:  # noqa: BLE001 - any send failure should back up locally
        log.error("Email send failed: %s", exc)
        save_backup(run_date, html)
        return False
