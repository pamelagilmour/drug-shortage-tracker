from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

import pytest

import news_monitor
from shortage_monitor import NtfyNotifier
from news_monitor import (
    FeedResponse,
    Story,
    fetch_feed,
    filter_stories,
    normalize_key,
    parse_date,
    parse_feed,
    run_once,
)

NOW = datetime(2025, 1, 10, 12, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "news_feed.xml"


def config(**overrides: object) -> dict[str, object]:
    result: dict[str, object] = {
        "feeds": ["feed-a"],
        "max_age_days": 7,
        "max_individual_alerts": 1,
        "summary_max_lines": 10,
        "seed_first_run_silently": True,
        "notify_no_new_stories": True,
        "max_alternating_failures": 5,
        "include_keywords": ["ADHD", "Adderall", "Ritalin"],
        "require_keywords": ["shortage", "supply", "backorder"],
        "exclude_keywords": ["stock price"],
    }
    result.update(overrides)
    return result


def fixture_stories():
    return parse_feed(FIXTURE.read_bytes())


def sender_spy(calls: list[tuple[str, str, str | None]]):
    def send(message: str, title: str, link: str | None) -> None:
        calls.append((message, title, link))
    return send


def response_fetcher(response: FeedResponse):
    def fetch(url: str, metadata: dict[str, object]) -> FeedResponse:
        return response
    return fetch


def test_normalized_key_strips_source_suffix_and_punctuation() -> None:
    assert normalize_key("ADHD medication: supply! - Metro Health") == "adhd medication supply"


def test_parse_feed_unwraps_escaped_cdata_titles() -> None:
    body = b"""<rss><channel><item>
      <title>&lt;![CDATA[Adderall shortage update]]&gt;</title>
      <link>https://news.example/shortage</link>
      <source>Pharmacy Times Articles</source>
    </item></channel></rss>"""

    stories = parse_feed(body)

    assert stories[0].title == "Adderall shortage update"
    assert stories[0].source == "Pharmacy Times Articles"


def test_filters_age_unknown_dates_keywords_and_cross_feed_duplicates() -> None:
    stories = fixture_stories()

    filtered = filter_stories(stories + stories, config(), NOW)

    assert len(filtered) == 2
    assert {story.title for story in filtered} == {
        "ADHD medication supply remains constrained",
        "Ritalin backorder reported",
    }
    assert next(story for story in filtered if story.title.startswith("Ritalin")).published is None
    assert parse_date("not-a-date") is None


def test_require_keyword_must_match_title_case_insensitively() -> None:
    stories = [
        Story("with", "ADHD shortages update", "https://news.example/with",
              "Example", NOW),
        Story("without", "ADHD medication update", "https://news.example/without",
              "Example", NOW),
    ]

    filtered = filter_stories(
        stories,
        config(include_keywords=["adhd"], require_keywords=["SHORTAGE"]),
        NOW,
    )

    assert [story.key for story in filtered] == ["with"]


def test_first_run_seeds_silently() -> None:
    state: dict[str, object] = {"carboplatin": []}
    calls: list[tuple[str, str, str | None]] = []

    changed = run_once(
        config(),
        state,
        response_fetcher(FeedResponse(FIXTURE.read_bytes(), etag='"tag-1"')),
        sender_spy(calls),
        NOW,
    )

    assert changed
    assert len(state["seen_news"]) == 2
    assert calls == []


def test_one_new_story_sends_only_individual_notification() -> None:
    calls: list[tuple[str, str, str | None]] = []
    single = [story for story in fixture_stories() if story.title.startswith("Ritalin")]
    state: dict[str, object] = {"seen_news": {}}

    run_once(
        config(include_keywords=["Ritalin"]),
        state,
        response_fetcher(FeedResponse(FIXTURE.read_bytes())),
        sender_spy(calls),
        NOW,
    )

    assert calls == [("Clinic Wire", "Ritalin backorder reported", single[0].link)]


def test_ntfy_notification_uses_title_and_click_headers(monkeypatch) -> None:
    captured = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(request, timeout):
        captured["headers"] = {
            key.casefold(): value for key, value in request.header_items()
        }
        captured["body"] = request.data.decode()
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setenv("NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(news_monitor.urllib.request, "urlopen", fake_open)

    NtfyNotifier().notify(
        "Reuters",
        title="Adderall shortage update",
        click="https://news.example/story",
    )

    assert captured["headers"]["title"] == "Adderall shortage update"
    assert captured["headers"]["click"] == "https://news.example/story"
    assert captured["body"] == "Reuters"
    assert captured["timeout"] == 15


def test_multiple_new_stories_send_one_individual_and_one_summary() -> None:
    calls: list[tuple[str, str, str | None]] = []
    state: dict[str, object] = {"seen_news": {}}

    run_once(config(), state, response_fetcher(FeedResponse(FIXTURE.read_bytes())),
             sender_spy(calls), NOW)

    assert len(calls) == 2
    assert calls[0] == (
        "Metro Health",
        "ADHD medication supply remains constrained",
        "https://news.example/adhd-supply",
    )
    assert calls[1][1:] == (
        "1 more shortage stories",
        "https://news.example/unknown-date",
    )
    assert "Ritalin backorder reported — Clinic Wire" in calls[1][0]


def test_no_new_stories_sends_daily_status() -> None:
    stories = filter_stories(fixture_stories(), config(), NOW)
    feed_url = "https://news.google.com/rss/search?q=example"
    state: dict[str, object] = {
        "seen_news": {story.key: "2025-01-09" for story in stories},
        "news_feeds": {feed_url: {"consecutive_failures": 0}},
    }
    calls: list[tuple[str, str, str | None]] = []

    run_once(
        config(feeds=[feed_url]),
        state,
        response_fetcher(FeedResponse(FIXTURE.read_bytes())),
        sender_spy(calls),
        NOW,
    )

    assert len(calls) == 1
    assert calls[0][1:] == ("No new shortage stories", None)
    assert "Daily scan complete. No new stories matched your filters." in calls[0][0]
    assert "news.google.com (1 feed)" in calls[0][0]


def test_summary_respects_line_cap_and_counts_omitted_stories() -> None:
    stories = [
        Story(f"key-{i}", f"Adderall shortage story {i}", f"https://news.example/{i}",
              f"Source {i}", datetime(2025, 1, 10, 11, i, tzinfo=timezone.utc))
        for i in range(14)
    ]
    body = b"<rss><channel>" + b"".join(
        f"<item><title>{story.title}</title><link>{story.link}</link>"
        f"<source>{story.source}</source><pubDate>Fri, 10 Jan 2025 11:{i:02} GMT</pubDate></item>".encode()
        for i, story in enumerate(stories)
    ) + b"</channel></rss>"
    calls: list[tuple[str, str, str | None]] = []
    state: dict[str, object] = {"seen_news": {}}

    run_once(
        config(summary_max_lines=3),
        state,
        response_fetcher(FeedResponse(body)),
        sender_spy(calls),
        NOW,
    )

    lines = calls[1][0].splitlines()
    assert len(lines) == 3
    assert lines[-1] == "11 additional stories omitted"
    assert calls[1][2] == "https://news.example/12"


def test_304_is_noop_without_parsing_or_state_write() -> None:
    state: dict[str, object] = {
        "seen_news": {},
        "news_feeds": {
            "feed-a": {"etag": '"tag"', "last_modified": "yesterday",
                       "consecutive_failures": 0, "skip_next": False},
        },
    }
    before = {key: value.copy() if isinstance(value, dict) else value
              for key, value in state.items()}
    calls: list[tuple[str, str, str | None]] = []

    changed = run_once(
        config(),
        state,
        response_fetcher(FeedResponse(None, not_modified=True)),
        sender_spy(calls),
        NOW,
    )

    assert changed is False
    assert state == before
    assert calls[0][1:] == ("No new shortage stories", None)


def test_failed_feed_does_not_send_no_new_stories_status() -> None:
    calls: list[tuple[str, str, str | None]] = []

    run_once(
        config(),
        {"seen_news": {}},
        lambda url, metadata: (_ for _ in ()).throw(URLError("offline")),
        sender_spy(calls),
        NOW,
    )

    assert calls == []


def test_fetch_uses_etag_and_last_modified_and_handles_http_304(monkeypatch) -> None:
    captured = {}

    def fake_open(request, timeout):
        captured["headers"] = request.headers
        captured["timeout"] = timeout
        raise news_monitor.urllib.error.HTTPError(
            request.full_url, 304, "Not Modified", {}, None
        )

    monkeypatch.setattr(news_monitor.urllib.request, "urlopen", fake_open)

    result = fetch_feed("https://feed.example/rss", {
        "etag": '"saved-tag"',
        "last_modified": "Tue, 07 Jan 2025 12:00:00 GMT",
    })

    assert result.not_modified
    assert result.body is None
    assert captured["headers"]["If-none-match"] == '"saved-tag"'
    assert captured["headers"]["If-modified-since"] == "Tue, 07 Jan 2025 12:00:00 GMT"
    assert captured["timeout"] == 15


def test_malformed_feed_is_skipped_without_blocking_another_feed() -> None:
    state: dict[str, object] = {}
    calls: list[tuple[str, str, str | None]] = []
    responses = {
        "bad-feed": FeedResponse(b"<rss><channel>"),
        "good-feed": FeedResponse(FIXTURE.read_bytes()),
    }

    run_once(
        config(feeds=["bad-feed", "good-feed"]),
        state,
        lambda url, metadata: responses[url],
        sender_spy(calls),
        NOW,
    )

    assert len(state["seen_news"]) == 2
    assert state["news_feeds"]["bad-feed"]["consecutive_failures"] == 1
    assert calls == []


def test_failed_notification_does_not_mark_story_or_advance_validators() -> None:
    state: dict[str, object] = {"seen_news": {}}

    def fail(message: str, title: str, link: str) -> None:
        raise OSError("ntfy unavailable")

    with pytest.raises(OSError):
        run_once(
            config(include_keywords=["Ritalin"]),
            state,
            response_fetcher(FeedResponse(FIXTURE.read_bytes(), etag='"new-tag"')),
            fail,
            NOW,
        )

    story = next(item for item in fixture_stories() if item.title.startswith("Ritalin"))
    assert story.key not in state["seen_news"]
    assert state.get("news_feeds", {}).get("feed-a", {}).get("etag") is None


def test_empty_valid_feed_can_send_no_new_stories_status() -> None:
    calls: list[tuple[str, str, str | None]] = []

    run_once(
        config(),
        {"seen_news": {}},
        response_fetcher(FeedResponse(b"<rss><channel /></rss>")),
        sender_spy(calls),
        NOW,
    )

    assert calls[0][1] == "No new shortage stories"


def test_failure_backoff_skips_alternating_run_then_resets_after_success() -> None:
    state: dict[str, object] = {"seen_news": {}}
    calls = 0

    def failing(url: str, metadata: dict[str, object]) -> FeedResponse:
        nonlocal calls
        calls += 1
        raise URLError("offline")

    for expected in (1, 2):
        run_once(config(), state, failing, sender_spy([]), NOW)
        assert state["news_feeds"]["feed-a"]["consecutive_failures"] == expected

    run_once(config(), state, failing, sender_spy([]), NOW)
    assert calls == 2
    assert state["news_feeds"]["feed-a"]["skip_next"] is False

    success_config = config(include_keywords=["will-not-match"])
    run_once(success_config, state, response_fetcher(FeedResponse(FIXTURE.read_bytes())),
             sender_spy([]), NOW)
    assert state["news_feeds"]["feed-a"]["consecutive_failures"] == 0


def test_prunes_seen_entries_older_than_thirty_days() -> None:
    state: dict[str, object] = {
        "seen_news": {"old": "2024-12-01", "recent": "2025-01-01"},
        "news_feeds": {"feed-a": {"etag": '"tag"', "consecutive_failures": 0}},
    }

    run_once(config(), state, response_fetcher(FeedResponse(None, not_modified=True)),
             sender_spy([]), NOW)

    assert state["seen_news"] == {"recent": "2025-01-01"}
