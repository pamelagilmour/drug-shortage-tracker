# Drug shortage monitor

A dependency-light Python 3.12 monitor that checks openFDA once daily for a
configured list of generic drug names and checks configured RSS feeds for
drug-shortage news daily.

## Setup

1. Install Python 3.12 or newer.
2. Edit `config.toml` to set the generic-name `watchlist`, notification
   `provider` (`ntfy` or `email`), and optionally enable `digest = true` for a
   routine daily FDA status notification.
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
editable under `[news]` in `config.toml`. The default feeds include Google News,
Pharmacy Times, and Drug Topics. A title must match an include keyword and at
least one required keyword, and must not match an exclude keyword. Stories are
deduplicated across feeds; article pages are never fetched.

## News notifications

With `news.notify_no_new_stories = true`, a complete daily check with no new
matches sends a short ntfy status. Failed or skipped feeds suppress that status
so an incomplete scan is not reported as clear. Set the key to `false` for a
quiet scan. The first successful feed check still seeds silently when configured.

For new stories, one match produces an ntfy notification with the headline as
the title, source as the message, and story link opened when tapped:

```text
Title: Adderall shortage continues to affect patients
Message: Example News
Tap: opens the story link
```

With multiple new stories, the newest is sent individually and one additional
summary lists the rest:

```text
Title: 3 more shortage stories
Message:
ADHD medication supply remains constrained — Metro Health
Pharmacies report stimulant backorders — City News
New shortage update — Example News
Tap: opens the first listed story
```

The summary is capped by `news.summary_max_lines`; if stories are omitted, it
includes their count. When `news.seed_first_run_silently` is enabled, the first
successful feed check records existing matches without notifying.

For email, set `SMTP_HOST`, `EMAIL_FROM`, and `EMAIL_TO`; optionally set
`SMTP_PORT` (defaults to 587), `SMTP_USER`, and `SMTP_PASSWORD`. Credentials are
read only from environment variables, not from the repository.

When enabled, the daily FDA digest lists the watched drugs, whether changes
were detected, the openFDA source, and the HTTP response status for each
request. It is disabled by default to avoid routine no-change notifications.
HTTP 404 is reported as no matching records.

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

The FDA workflow runs daily; a separate workflow checks news daily at 02:00 UTC
(6 p.m. Pacific Standard Time, 7 p.m. Pacific Daylight Time). Both can also be
started manually and share the GitHub Actions cache for `state.json`.
Configure repository secrets such as `NTFY_TOPIC` and optional `NTFY_TOKEN` or
`OPENFDA_API_KEY` under **Settings → Secrets and variables → Actions**.

GitHub scheduled runs can start late, so the daily check is best-effort. Loop
mode on an always-on machine is more reliable when prompt news alerts matter.

This tool is informational only and is not a substitute for medical advice.
Do not rely on openFDA data to make decisions regarding medical care.
