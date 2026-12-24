from __future__ import annotations

import argparse
import copy
import email.utils
import http.client
import json
import logging
import random
import signal
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from typing import Callable

from shortage_monitor import NtfyNotifier, notify as retry_notify, write_state

logger = logging.getLogger("news_monitor")
TIMEOUT = 15
USER_AGENT = "DrugShortageMonitor/1.0 (+daily RSS reader)"


@dataclass(frozen=True)
class Story:
    key: str
    title: str
    link: str
    source: str
    published: datetime | None


@dataclass(frozen=True)
class FeedResponse:
    body: bytes | None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


Fetcher = Callable[[str, dict[str, object]], FeedResponse]
Sender = Callable[[str, str, str | None], None]
State = dict[str, object]


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_key(title: str, source: str = "") -> str:
    suffix = f" - {source}"
    if source:
        if title.casefold().endswith(suffix.casefold()):
            title = title[:-len(suffix)]
    elif " - " in title:
        title = title.rsplit(" - ", 1)[0]
    normalized = "".join(
        char.casefold() for char in title
        if not unicodedata.category(char).startswith("P")
    )
    return " ".join(normalized.split())


def parse_feed(body: bytes) -> list[Story]:
    root = ET.fromstring(body)
    items = [element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "item"]
    stories = []
    for item in items:
        fields = {"title", "link", "source", "pubDate"}
        values = {
            child.tag.rsplit("}", 1)[-1]: (child.text or "").strip()
            for child in item
            if child.tag.rsplit("}", 1)[-1] in fields
        }
        title, link = values.get("title", ""), values.get("link", "")
        if title.startswith("<![CDATA[") and title.endswith("]]>"):
            title = title[9:-3]
        if not title or not link:
            continue
        source = values.get("source") or "Unknown source"
        suffix = f" - {source}"
        if title.casefold().endswith(suffix.casefold()):
            title = title[:-len(suffix)].strip()
        if urllib.parse.urlsplit(link).scheme not in {"http", "https"}:
            continue
        key = normalize_key(title, source)
        if key:
            stories.append(Story(key, title, link, source, parse_date(values.get("pubDate"))))
    if not stories:
        logger.warning("RSS feed is empty or contains no usable items")
    return stories


def filter_stories(
    stories: list[Story], config: dict[str, object], now: datetime
) -> list[Story]:
    include = [str(word).casefold() for word in config["include_keywords"]]
    require = [str(word).casefold() for word in config["require_keywords"]]
    exclude = [str(word).casefold() for word in config["exclude_keywords"]]
    cutoff = now - timedelta(days=int(config["max_age_days"]))
    unique: dict[str, Story] = {}
    for story in stories:
        title = story.title.casefold()
        if not any(word in title for word in include):
            continue
        if require and not any(word in title for word in require):
            continue
        if any(word in title for word in exclude):
            continue
        if story.published is not None and story.published < cutoff:
            continue
        old = unique.get(story.key)
        if old is None or (
            story.published is not None
            and (old.published is None or story.published > old.published)
        ):
            unique[story.key] = story
    return sorted(
        unique.values(),
        key=lambda story: story.published or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )


def fetch_feed(url: str, metadata: dict[str, object]) -> FeedResponse:
    headers = {"User-Agent": USER_AGENT}
    if metadata.get("etag"):
        headers["If-None-Match"] = str(metadata["etag"])
    if metadata.get("last_modified"):
        headers["If-Modified-Since"] = str(metadata["last_modified"])
    request = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return FeedResponse(
                    response.read(),
                    response.headers.get("ETag"),
                    response.headers.get("Last-Modified"),
                )
        except urllib.error.HTTPError as error:
            if error.code == 304:
                return FeedResponse(None, not_modified=True)
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            logger.warning("Feed %s returned HTTP %s; retrying", url, error.code)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
            if attempt == 2:
                raise
            logger.warning("Feed request failed for %s: %s; retrying", url, error)
        time.sleep(2**attempt)
    raise RuntimeError(f"Unable to fetch feed {url}")


def _feed_metadata(state: State, url: str) -> dict[str, object]:
    all_feeds = state.get("news_feeds", {})
    if not isinstance(all_feeds, dict):
        raise ValueError("news_feeds state must be an object")
    metadata = all_feeds.get(url, {})
    return metadata if isinstance(metadata, dict) else {}


def _set_feed_metadata(state: State, url: str, metadata: dict[str, object]) -> None:
    all_feeds = state.setdefault("news_feeds", {})
    if not isinstance(all_feeds, dict):
        raise ValueError("news_feeds state must be an object")
    all_feeds[url] = metadata


def _skip_feed(state: State, url: str, maximum: int) -> bool:
    metadata = _feed_metadata(state, url)
    failures = int(metadata.get("consecutive_failures", 0))
    if 2 <= failures < maximum and metadata.get("skip_next", False):
        metadata["skip_next"] = False
        _set_feed_metadata(state, url, metadata)
        logger.info("Skipping feed %s on alternating failure-backoff run", url)
        return True
    return False


def _record_failure(state: State, url: str, maximum: int) -> None:
    metadata = _feed_metadata(state, url)
    failures = int(metadata.get("consecutive_failures", 0)) + 1
    metadata["consecutive_failures"] = failures
    metadata["skip_next"] = 2 <= failures < maximum
    _set_feed_metadata(state, url, metadata)


def _record_success(state: State, url: str) -> None:
    metadata = _feed_metadata(state, url)
    if metadata.get("consecutive_failures", 0) or metadata.get("skip_next"):
        metadata["consecutive_failures"] = 0
        metadata["skip_next"] = False
        _set_feed_metadata(state, url, metadata)


def _prune_seen(state: State, now: datetime) -> None:
    seen = state.get("seen_news")
    if seen is None:
        return
    if not isinstance(seen, dict):
        raise ValueError("seen_news state must be an object")
    cutoff = now.date() - timedelta(days=30)
    for key, first_seen in list(seen.items()):
        try:
            old = datetime.fromisoformat(str(first_seen)).date() < cutoff
        except ValueError:
            old = True
        if old:
            del seen[key]


def _summary(stories: list[Story], max_lines: int) -> str:
    if len(stories) <= max_lines:
        shown = stories
        omitted = 0
    elif max_lines == 1:
        shown = stories[:1]
        omitted = len(stories) - 1
    else:
        shown = stories[:max_lines - 1]
        omitted = len(stories) - len(shown)
    lines = [f"{story.title} — {story.source}" for story in shown]
    if omitted:
        if max_lines == 1:
            lines[0] += f" ({omitted} more omitted)"
        else:
            lines.append(f"{omitted} additional stories omitted")
    return "\n".join(lines)


def run_once(
    config: dict[str, object],
    state: State,
    fetcher: Fetcher = fetch_feed,
    sender: Sender | None = None,
    now: datetime | None = None,
) -> bool:
    before = copy.deepcopy(state)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    _prune_seen(state, now)
    failures_max = int(config.get("max_alternating_failures", 5))
    collected: list[Story] = []
    pending_validators: dict[str, FeedResponse] = {}
    successful_feeds = 0
    checked_feeds = 0
    complete_check = True

    for url in config["feeds"]:
        url = str(url)
        if _skip_feed(state, url, failures_max):
            complete_check = False
            continue
        try:
            response = fetcher(url, _feed_metadata(state, url))
            if response.not_modified:
                checked_feeds += 1
                _record_success(state, url)
                continue
            if not response.body:
                raise ValueError("feed response has an empty body")
            stories = parse_feed(response.body)
        except (
            urllib.error.URLError, http.client.HTTPException, TimeoutError,
            OSError, ET.ParseError, ValueError,
        ) as error:
            logger.warning("Skipping feed %s this run: %s", url, error)
            _record_failure(state, url, failures_max)
            complete_check = False
            continue
        _record_success(state, url)
        successful_feeds += 1
        checked_feeds += 1
        collected.extend(stories)
        pending_validators[url] = response

    stories = filter_stories(collected, config, now)
    first_run = "seen_news" not in state
    silent_seed = first_run and config.get("seed_first_run_silently", True)
    fresh: list[Story] = []
    if silent_seed:
        if successful_feeds:
            state["seen_news"] = {story.key: now.date().isoformat() for story in stories}
            logger.info("Seeded %d matching news stories without notifications", len(stories))
    else:
        seen = state.setdefault("seen_news", {})
        if not isinstance(seen, dict):
            raise ValueError("seen_news state must be an object")
        fresh = [story for story in stories if story.key not in seen]
        individual_count = max(1, int(config.get("max_individual_alerts", 1)))
        for story in fresh[:individual_count]:
            if sender is None:
                raise RuntimeError("A notifier is required for new news stories")
            sender(story.source, story.title, story.link)
            seen[story.key] = now.date().isoformat()
        additional = fresh[individual_count:]
        if additional:
            if sender is None:
                raise RuntimeError("A notifier is required for new news stories")
            sender(
                _summary(additional, max(1, int(config.get("summary_max_lines", 10)))),
                f"{len(additional)} more shortage stories",
                additional[0].link,
            )
            for story in additional:
                seen[story.key] = now.date().isoformat()

    if (
        not silent_seed
        and not fresh
        and complete_check
        and checked_feeds == len(config["feeds"])
        and config.get("notify_no_new_stories", False)
        and sender is not None
    ):
        hosts = sorted({
            urllib.parse.urlsplit(str(url)).hostname or str(url)
            for url in config["feeds"]
        })
        source_text = ", ".join(hosts)
        feed_label = "feed" if checked_feeds == 1 else "feeds"
        sender(
            "Daily scan complete. No new stories matched your filters.\n"
            f"Feeds checked: {source_text} ({checked_feeds} {feed_label}).",
            "No new shortage stories",
            None,
        )

    for url, response in pending_validators.items():
        metadata = _feed_metadata(state, url)
        metadata["consecutive_failures"] = 0
        metadata["skip_next"] = False
        if response.etag:
            metadata["etag"] = response.etag
        else:
            metadata.pop("etag", None)
        if response.last_modified:
            metadata["last_modified"] = response.last_modified
        else:
            metadata.pop("last_modified", None)
        _set_feed_metadata(state, url, metadata)
    return state != before


def _load_config() -> dict[str, object]:
    config = tomllib.loads(Path("config.toml").read_text())["news"]
    if not config.get("feeds"):
        raise ValueError("news.feeds must contain at least one URL")
    if int(config.get("poll_interval_minutes", 60)) <= 0:
        raise ValueError("news.poll_interval_minutes must be positive")
    if int(config.get("max_age_days", 7)) < 0:
        raise ValueError("news.max_age_days cannot be negative")
    if int(config.get("max_individual_alerts", 1)) < 1:
        raise ValueError("news.max_individual_alerts must be positive")
    if int(config.get("summary_max_lines", 10)) < 1:
        raise ValueError("news.summary_max_lines must be positive")
    if int(config.get("max_alternating_failures", 5)) < 2:
        raise ValueError("news.max_alternating_failures must be at least 2")
    return config


def _run_and_save(config: dict[str, object]) -> None:
    path = Path("state.json")
    state: State = json.loads(path.read_text()) if path.exists() else {}
    before = copy.deepcopy(state)
    notifier: NtfyNotifier | None = None

    def send(message: str, title: str, link: str | None) -> None:
        nonlocal notifier
        if notifier is None:
            notifier = NtfyNotifier()
        retry_notify(notifier, message, title=title, click=link)

    try:
        run_once(config, state, sender=send)
    except Exception:
        if state != before:
            write_state(state)
        raise
    if state != before:
        write_state(state)


def main(loop: bool = False) -> None:
    config = _load_config()
    if not loop:
        _run_and_save(config)
        return
    stop = Event()
    previous_handlers = {}

    def request_stop(signum: int, frame: object) -> None:
        logger.info("Received signal %s; stopping after this poll", signum)
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[signum] = signal.signal(signum, request_stop)
    try:
        while not stop.is_set():
            try:
                _run_and_save(config)
            except Exception:
                logger.exception("News poll failed; continuing loop")
            delay = max(1, int(config.get("poll_interval_minutes", 60)) * 60
                        + random.randint(-30, 30))
            if stop.wait(delay):
                break
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true", help="poll continuously")
    args = parser.parse_args()
    try:
        main(loop=args.loop)
    except Exception:
        logger.exception("News monitor failed")
        raise SystemExit(1)
