# Africa Macro & Telco Monitor

An automated weekly briefing note covering macroeconomic developments, currency
moves, regulatory changes, and political risk across African countries relevant
to an equity research coverage universe (African telecoms + select JSE-listed
industrials). It runs every Sunday evening so a clean, professional HTML note
lands in your inbox Monday morning.

The pipeline:

1. **FX data** — pull weekly USD spot rates for Tier 1 + Tier 2 currencies,
   snapshot them, and diff against last week / last month / start-of-year.
2. **News** — use the Anthropic API with the web search tool to gather and
   synthesise qualitative news per country/category.
3. **Earnings calendar** — flag coverage results dates and central-bank
   meetings in the next 14 days.
4. **Synthesis** — a final Anthropic call turns everything into a punchy,
   sell-side-style note.
5. **Email** — render to HTML and deliver via Resend.

## Project layout

```
africa-monitor/
├── main.py               # Orchestrator
├── config.py             # Coverage universe, currencies, categories, sources
├── fx_data.py            # FX pulling, snapshotting & diffing (pluggable sources)
├── news_gatherer.py      # Anthropic API + web search news collection
├── earnings_calendar.py  # Upcoming results / central-bank tracker
├── synthesiser.py        # Final note synthesis via Anthropic API
├── emailer.py            # Jinja2 render + Resend delivery
├── templates/email.html  # HTML email template
├── data/
│   ├── fx_*.json             # Historical FX snapshots (generated)
│   ├── earnings_calendar.json# Manually maintained results calendar
│   └── note_*.html           # Local backups of generated notes (on dry-run / send failure)
├── logs/                 # run_*.log per run
├── .env / .env.example
├── requirements.txt
└── README.md
```

## Setup

Requires **Python 3.11+**.

```bash
cd africa-monitor
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in your keys
```

### Environment variables (`.env`)

| Variable            | Required | Purpose                                                        |
| ------------------- | -------- | -------------------------------------------------------------- |
| `ANTHROPIC_API_KEY` | yes      | News gathering (web search) + synthesis                        |
| `RESEND_API_KEY`    | yes      | Email delivery via Resend                                      |
| `SENDER_EMAIL`      | yes      | Sender, e.g. `Africa Monitor <onboarding@resend.dev>`          |
| `RECIPIENT_EMAIL`   | yes      | Where the note is delivered                                    |
| `FX_API_KEY`        | no       | Only if using the keyed exchangerate-api.com source            |

## Running

```bash
python main.py                  # full run, sends the email
python main.py --dry-run        # render + save data/note_<date>.html, no email
python main.py --date 2026-06-15  # override the run / "week ending" date
```

Start with `--dry-run` to inspect the HTML before wiring up email.

## Scheduling (cron)

Run every Sunday at 18:00 SAST (UTC+2 → 16:00 UTC):

```cron
0 16 * * 0 cd /path/to/africa-monitor && /path/to/.venv/bin/python main.py >> logs/cron.log 2>&1
```

## Email delivery (Resend)

1. Create an account at [resend.com](https://resend.com) and an API key →
   `RESEND_API_KEY`.
2. **Testing:** use `SENDER_EMAIL="Africa Monitor <onboarding@resend.dev>"`. The
   `onboarding@resend.dev` sender works out of the box but can only send to the
   email address you signed up with.
3. **Production:** verify your own domain in Resend (Domains → Add Domain, then
   add the DNS records it gives you). Once verified, set
   `SENDER_EMAIL="Africa Monitor <monitor@yourdomain.com>"`.

## How the FX numbers work

- Rates are pulled as **units per USD**. Percentage changes are reported in each
  currency's own terms, so a **depreciation is negative**.
- `vs ZAR` is the cross rate (units of the currency per 1 ZAR), since the desk
  thinks in ZAR terms.
- Any currency moving **>2% week-on-week** (either direction) is flagged with
  ⚠️ and highlighted in the table.
- Diffs use the closest stored snapshot to 7 days / 30 days / 1 Jan. The first
  run has no history, so WoW/MoM/YTD show `n/a` until snapshots accumulate.

### FX data sources (pluggable)

`fx_data.py` defines an `FXDataSource` interface with three implementations,
tried in order:

1. `exchangerate-api.com` (only if `FX_API_KEY` is set)
2. `open.er-api.com` (default — free, no key, broad African-currency coverage)
3. `frankfurter.app` (ECB majors only — last-resort fallback)

If all sources fail, the note is still sent with "FX data unavailable" and the
qualitative sections only.

**Future Bloomberg ingestion:** add a new `FXDataSource` subclass (e.g.
`BloombergCsvSource`) that reads an Excel/CSV export from `data/bloomberg/` and
returns `{currency: units_per_USD}`. Slot it at the front of `_default_sources()`.
The diff/flagging logic needs no changes.

## Maintaining the earnings calendar

Edit `data/earnings_calendar.json` by hand as guidance dates are confirmed.
Anything within the next 14 days is surfaced in the Forward Look section. Two
lists: `results_dates` (coverage names) and `central_bank_meetings`.

## Notes on the Anthropic integration

- Model: **`claude-sonnet-4-6`** for all calls (set in `config.py`).
- Web search uses the **`web_search_20260209`** tool. (The original brief named
  `web_search_20250305`; the newer version is used here because it adds
  server-side dynamic filtering of results and is supported on Sonnet 4.6.
  Change `WEB_SEARCH_TOOL` in `config.py` if you need the older one.)
- One focused search per Tier 1 country/category; one combined search per Tier 2
  country. The server-side `pause_turn` stop reason (web-search tool loop) is
  handled by re-sending to resume.
- Rate limits / 5xx errors are retried with exponential backoff. A failed
  country search is logged and skipped — it never kills the run.

## Error handling & robustness

- Each pipeline stage is wrapped so a crash in one degrades gracefully rather
  than aborting the run.
- If email sending fails, the rendered HTML is saved to `data/note_<date>.html`.
- `--dry-run` always saves the HTML locally and never emails.

## Future enhancements (designed for, not built)

- Bloomberg CSV ingestion via a new `FXDataSource` (see above).
- Sovereign spread tracking (EMBI+-style).
- SMS/WhatsApp delivery option.
- Web dashboard for browsing historical notes.
