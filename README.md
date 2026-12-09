# Drug shortage monitor

A dependency-light Python 3.12 script that checks openFDA once daily for a
configured list of generic drug names. It notifies on changes and can send a
daily digest.

## Setup

1. Install Python 3.12 or newer.
2. Edit `config.toml` to set the generic-name `watchlist`, notification
   `provider` (`ntfy` or `email`), and optional `digest = true`.
3. For the default ntfy provider, set `NTFY_TOPIC` in the environment. Optionally
   set `NTFY_TOKEN`, `NTFY_SERVER`, and `OPENFDA_API_KEY`.
4. Run `python shortage_monitor.py`. The script reads and updates `state.json`.
   Schedule it daily with cron or another scheduler. To run the tests, install
   pytest and run `pytest`.

The first run with empty state, and the first run after adding a drug to the
watchlist, save a baseline without sending alerts for existing records. Later
runs notify only about changes from that baseline.

For email, set `SMTP_HOST`, `EMAIL_FROM`, and `EMAIL_TO`; optionally set
`SMTP_PORT` (defaults to 587), `SMTP_USER`, and `SMTP_PASSWORD`. Credentials are
read only from environment variables, not from the repository.

The monitor requests up to 1000 matching records per drug and normalizes each
response to generic name, status, update date, and presentation. The openFDA
shortages endpoint rejects a `fields` projection parameter, so its response
includes the endpoint's full records. The monitor uses the official
[openFDA Drug Shortages API](https://open.fda.gov/apis/drug/drugshortages/) and
its [searchable fields reference](https://open.fda.gov/apis/drug/drugshortages/searchable-fields/).
The API defines `status` as the presentation shortage status and `update_date`
as the presentation's update date. Status values observed in the live API
include `Current`, `To Be Discontinued`, and `Resolved`.

## GitHub Actions

The included workflow runs daily and manually. It uses the GitHub Actions cache
to restore and save `state.json`; configure repository secrets such as
`NTFY_TOPIC` and optional `NTFY_TOKEN` or `OPENFDA_API_KEY` under
**Settings → Secrets and variables → Actions**.

This tool is informational only and is not a substitute for medical advice.
Do not rely on openFDA data to make decisions regarding medical care.
