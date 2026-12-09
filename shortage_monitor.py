from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import logging
import os
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Protocol

import tomllib

API_URL = "https://api.fda.gov/drug/shortages.json"
TIMEOUT = 15
logger = logging.getLogger("shortage_monitor")


class Notifier(Protocol):
    def notify(
        self, message: str, *, title: str | None = None, click: str | None = None
    ) -> None: ...


def fetch(drug: str) -> tuple[list[dict[str, object]], int]:
    escaped_drug = drug.replace("\\", "\\\\").replace('"', '\\"')
    params = {"search": f'generic_name:"{escaped_drug}"', "limit": 1000}
    api_key = os.getenv("OPENFDA_API_KEY")
    if api_key:
        params["api_key"] = api_key
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "drug-shortage-monitor/1.0"})
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                payload = json.load(response)
            return payload.get("results", []), response.status
        except urllib.error.HTTPError as error:
            if error.code == 404:
                logger.info("No openFDA records found for %s", drug)
                return [], error.code
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            logger.warning("openFDA returned HTTP %s; retrying %s", error.code, drug)
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == 2:
                raise
            logger.warning("openFDA request failed for %s: %s; retrying", drug, error)
        time.sleep(2**attempt)
    raise RuntimeError(f"Unable to fetch openFDA records for {drug}")


def digest_message(
    watchlist: list[str], changes: list[dict[str, str]], response_codes: list[int]
) -> str:
    if changes:
        result = f"{len(changes)} change(s) detected; details sent separately."
    else:
        result = "No changes detected."
    statuses = []
    for code, count in sorted(Counter(response_codes).items()):
        entry = f"HTTP {code}" + (f" x{count}" if count > 1 else "")
        if code == 404:
            entry += " (no matching records)"
        statuses.append(entry)
    status_text = "; ".join(statuses) or "unavailable"
    drugs = "\n".join(f"- {drug}" for drug in watchlist)
    return (
        f"FDA drug shortage check complete\n{result}\n\n"
        f"Watched drugs:\n{drugs}\n\n"
        f"Source: FDA openFDA Drug Shortages API\n"
        f"API status: {status_text}"
    )


def normalize(record: dict[str, object]) -> dict[str, str]:
    generic_name = str(record.get("generic_name") or "").strip()
    presentation = str(record.get("presentation") or "").strip()
    drug_name = f"{generic_name} — {presentation}" if presentation else generic_name
    status = str(record.get("status") or "Unknown").strip()
    update_date = str(record.get("update_date") or "").strip()
    values = {"drug_name": drug_name, "status": status, "update_date": update_date}
    values["hash"] = hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return values


def diff(
    previous: dict[str, list[dict[str, str]]],
    current: dict[str, list[dict[str, str]]],
    *,
    initializing: bool = False,
) -> list[dict[str, str]]:
    if initializing:
        return []
    changes = []
    for drug, records in current.items():
        if drug not in previous:
            continue
        old_by_name = {record["drug_name"]: record for record in previous.get(drug, [])}
        new_by_name = {record["drug_name"]: record for record in records}
        for name, new in new_by_name.items():
            old = old_by_name.get(name)
            if old is None:
                changes.append({"kind": "new", "drug_name": name, "old_status": "None",
                                "new_status": new["status"], "update_date": new["update_date"]})
            elif old["hash"] != new["hash"]:
                changes.append({"kind": "updated", "drug_name": name,
                                "old_status": old["status"], "new_status": new["status"],
                                "update_date": new["update_date"]})
        for name, old in old_by_name.items():
            if name not in new_by_name:
                changes.append({"kind": "removed", "drug_name": name,
                                "old_status": old["status"], "new_status": "Removed",
                                "update_date": old["update_date"]})
    return changes


class NtfyNotifier:
    def __init__(self) -> None:
        self.topic = os.environ["NTFY_TOPIC"]
        self.server = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
        self.token = os.getenv("NTFY_TOKEN")

    def notify(
        self, message: str, *, title: str | None = None, click: str | None = None
    ) -> None:
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if title:
            headers["Title"] = title.replace("\r", " ").replace("\n", " ").encode(
                "utf-8"
            ).decode("latin-1")
        if click:
            headers["Click"] = urllib.parse.quote(
                click, safe=":/?#[]@!$&'()*+,;=%"
            )
        request = urllib.request.Request(
            f"{self.server}/{urllib.parse.quote(self.topic, safe='')}",
            data=message.encode(),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            if response.status >= 300:
                raise RuntimeError(f"ntfy returned HTTP {response.status}")


class EmailNotifier:
    def notify(
        self, message: str, *, title: str | None = None, click: str | None = None
    ) -> None:
        email = EmailMessage()
        email["Subject"] = title or "Drug shortage monitor"
        email["From"] = os.environ["EMAIL_FROM"]
        email["To"] = os.environ["EMAIL_TO"]
        email.set_content(message)
        host = os.environ["SMTP_HOST"]
        port = int(os.getenv("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=TIMEOUT) as smtp:
            smtp.starttls()
            user = os.getenv("SMTP_USER")
            if user:
                smtp.login(user, os.environ["SMTP_PASSWORD"])
            smtp.send_message(email)


def notify(
    notifier: Notifier,
    message: str,
    *,
    title: str | None = None,
    click: str | None = None,
) -> None:
    for attempt in range(3):
        try:
            notifier.notify(message, title=title, click=click)
            return
        except (urllib.error.URLError, TimeoutError, OSError, smtplib.SMTPException) as error:
            if attempt == 2:
                raise
            logger.warning("Notification failed: %s; retrying", error)
            time.sleep(2**attempt)


def main() -> None:
    config = tomllib.loads(Path("config.toml").read_text())
    watchlist = config["watchlist"]
    settings = config["notifications"]
    previous = json.loads(Path("state.json").read_text())
    current: dict[str, list[dict[str, str]]] = {}
    response_codes = []
    for index, drug in enumerate(watchlist):
        if index:
            time.sleep(0.25)
        records, status = fetch(drug)
        current[drug] = [normalize(item) for item in records]
        response_codes.append(status)
    changes = diff(previous, current, initializing=not previous)
    if not previous:
        logger.info("No prior state found; saving an initial baseline without alerts")

    if changes or settings.get("digest", False):
        if settings["provider"] == "email":
            notifier: Notifier = EmailNotifier()
        elif settings["provider"] == "ntfy":
            notifier = NtfyNotifier()
        else:
            raise ValueError(f"Unsupported notification provider: {settings['provider']}")
        for change in changes:
            message = (
                f"{change['drug_name']}: {change['old_status']} -> {change['new_status']}; "
                f"updated {change['update_date'] or 'date unknown'}."
            )
            logger.info("Sending %s notification for %s", change["kind"], change["drug_name"])
            notify(notifier, message)
        if settings.get("digest", False):
            digest = digest_message(watchlist, changes, response_codes)
            notify(notifier, digest)

    persisted = {
        key: value for key, value in previous.items()
        if key in {"seen_news", "news_feeds"}
    }
    persisted.update(current)
    if persisted != previous:
        write_state(persisted)
    logger.info("Saved state for %d watched drugs", len(current))


def write_state(state: dict[str, object]) -> None:
    path = Path("state.json")
    temporary = path.with_suffix(".json.tmp")
    try:
        temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        parser = argparse.ArgumentParser()
        parser.add_argument("--news", action="store_true", help="run the news check")
        parser.add_argument("--loop", action="store_true", help="poll news continuously")
        args = parser.parse_args()
        if args.news:
            from news_monitor import main as news_main

            news_main(loop=args.loop)
        elif args.loop:
            parser.error("--loop requires --news")
        else:
            main()
    except Exception:
        logger.exception("Drug shortage monitor failed")
        raise SystemExit(1)
