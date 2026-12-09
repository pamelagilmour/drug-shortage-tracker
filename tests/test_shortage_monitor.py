from shortage_monitor import diff, digest_message, normalize


def record(status: str, update_date: str = "10/21/2026") -> dict[str, str]:
    return normalize({
        "generic_name": "Carboplatin Injection",
        "presentation": "Carboplatin, Injection, 600 mg/65 mL",
        "status": status,
        "update_date": update_date,
    })


def test_diff_detects_status_resolution_and_updated_date() -> None:
    old = {"carboplatin": [record("Current")]}
    new = {"carboplatin": [record("Resolved", "12/01/2026")]}

    changes = diff(old, new)

    assert len(changes) == 1
    assert changes[0]["kind"] == "updated"
    assert changes[0]["old_status"] == "Current"
    assert changes[0]["new_status"] == "Resolved"
    assert changes[0]["update_date"] == "12/01/2026"


def test_diff_detects_new_and_removed_records() -> None:
    existing = record("Current")
    new_record = normalize({
        "generic_name": "Carboplatin Injection",
        "presentation": "Carboplatin, Injection, 450 mg/45 mL",
        "status": "To Be Discontinued",
        "update_date": "12/01/2026",
    })

    changes = diff(
        {"carboplatin": [existing]},
        {"carboplatin": [new_record]},
    )

    assert {change["kind"] for change in changes} == {"new", "removed"}


def test_diff_is_empty_for_unchanged_records() -> None:
    snapshot = {"carboplatin": [record("Current")]}
    assert diff(snapshot, snapshot) == []


def test_initial_baseline_does_not_report_existing_records_as_new() -> None:
    current = {"carboplatin": [record("Current")]}
    assert diff({}, current, initializing=True) == []


def test_new_watchlist_drug_establishes_a_baseline_without_alerts() -> None:
    previous = {"carboplatin": [record("Current")]}
    current = {
        "carboplatin": [record("Current")],
        "lisdexamfetamine": [record("Current")],
    }

    assert diff(previous, current) == []


def test_digest_lists_watched_drugs_source_and_response_statuses() -> None:
    message = digest_message(["amphetamine", "lisdexamfetamine"], [], [200, 200, 404])

    assert "No changes detected." in message
    assert "- amphetamine\n- lisdexamfetamine" in message
    assert "FDA openFDA Drug Shortages API" in message
    assert "HTTP 200 x2; HTTP 404 (no matching records)" in message
