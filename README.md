# Drug shortage monitor

A dependency-light Python 3.12 monitor that checks openFDA once daily for a
configured list of generic drug names and checks configured RSS feeds for
drug-shortage news every hour.

## Setup

1. Install Python 3.12 or newer.
2. Edit `config.toml` to set the generic-name `watchlist`, notification
   `provider` (`ntfy` or `email`), and optional `digest = true`.
3. For the default ntfy provider, set `NTFY_TOPIC` in the environment. Optionally
   set `NTFY_TOKEN`, `NTFY_SERVER`, and `OPENFDA_API_KEY`.
4. Run `python shortage_monitor.py`. The script reads and updates `state.json`.
   Schedule it daily with cron or another scheduler. To run the tests, install
   pytest and run `pytest`.
5. Run `python shortage_monitor.py --news` for a single news check, or
   `python shortage_monitor.py --news --loop` on an always-on machine to poll
   continuously using `news.poll_interval_minutes`.

The FDA monitor silently establishes an initial baseline, including when a
drug is first added to its watchlist. The news monitor silently seeds matching
stories on its first successful feed check when `seed_first_run_silently` is
enabled. Later news runs notify only for unseen matching stories.

News feeds, age limits, keywords, alert limits, and polling interval are
editable under `[news]` in `config.toml`. A title must match an include keyword
and at least one required keyword, and must not match an exclude keyword.
Stories are deduplicated across feeds; article pages are never fetched.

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

The FDA workflow runs daily; a separate workflow checks news hourly. Both can
also be started manually and share the GitHub Actions cache for `state.json`.
Configure repository secrets such as `NTFY_TOPIC` and optional `NTFY_TOKEN` or
`OPENFDA_API_KEY` under **Settings → Secrets and variables → Actions**.

GitHub scheduled runs can start late, so hourly checks are best-effort. Loop
mode on an always-on machine is more reliable when prompt news alerts matter.

This tool is informational only and is not a substitute for medical advice.
Do not rely on openFDA data to make decisions regarding medical care.
