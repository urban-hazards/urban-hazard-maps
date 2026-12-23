"""The loader and enricher use a ticket's newest version from open311/_updates/."""

import json
from datetime import date
from typing import Any

from pipeline.enricher import enrich_records
from pipeline.open311_loader import load_descriptions_from_s3, load_records_from_s3

START, END = date(2026, 11, 1), date(2026, 11, 30)


def _ticket(ticket_id: str, updated: str, status: str = "open", description: str = "first") -> dict[str, Any]:
    return {
        "service_request_id": ticket_id,
        "requested_datetime": "2026-11-22T10:00:00Z",
        "updated_datetime": updated,
        "status": status,
        "description": description,
    }


ORIGINAL = _ticket("1", "2026-11-22T11:00:00Z")
CLOSED = _ticket("1", "2026-12-01T09:00:00Z", "closed", "second")


def _put(s3_bucket: Any, key: str, body: Any) -> None:
    client, bucket = s3_bucket
    client.put_object(Bucket=bucket, Key=key, Body=body if isinstance(body, bytes) else json.dumps(body))


def _originals(s3_bucket: Any, *records: dict[str, Any]) -> None:
    _put(s3_bucket, "open311/needles/2026-11-22.json", list(records or [ORIGINAL]))


def _load() -> list[dict[str, Any]]:
    return load_records_from_s3(["needles"], START, END)


def test_no_update_files_leaves_records_and_descriptions_unchanged(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    assert _load() == [{**ORIGINAL, "_open311_slug": "needles"}]
    assert load_descriptions_from_s3(["needles"], START, END) == {
        "1": {"description": "first", "media_url": None, "status_notes": None}
    }


def test_closed_later_shows_the_new_status(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    assert _load() == [{**CLOSED, "_open311_slug": "needles"}]
    assert load_descriptions_from_s3(["needles"], START, END)["1"]["description"] == "second"


def test_backfill_files_are_read_and_newest_wins_across_files(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    reopened = _ticket("1", "2026-12-05T09:00:00Z", "open", "third")
    _put(s3_bucket, "open311/_updates/_backfill/2026-11-22.json", [reopened])
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    assert _load()[0]["description"] == "third"


def test_update_older_than_the_original_is_ignored(s3_bucket: Any) -> None:
    _originals(s3_bucket, CLOSED)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [ORIGINAL])
    assert _load()[0]["status"] == "closed"


def test_updates_add_no_tickets(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [_ticket("999", "2026-12-01T09:00:00Z")])
    assert [r["service_request_id"] for r in _load()] == ["1"]


def test_bad_update_files_do_not_break_loading(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-01.json", b"{not json")
    _put(s3_bucket, "open311/_updates/2026-12-02.json", b"\xff\xfe")
    _put(s3_bucket, "open311/_updates/2026-12-03.json", {"code": 400})
    _put(s3_bucket, "open311/_updates/2026-12-04.json", ["text", None, {"status": "closed"}])
    _put(s3_bucket, "open311/_updates/2026-12-05.json", [{**CLOSED, "updated_datetime": "not a date"}])
    _put(s3_bucket, "open311/_updates/2026-12-06.json", [CLOSED])
    assert _load()[0]["status"] == "closed"


def _enrich(cache: dict[str, str | None]) -> str | None:
    record = {"case_enquiry_id": "1", "open_dt": "2026-11-22T10:00:00"}
    enriched, _ = enrich_records([record], cache, delay=0, slugs=["needles"])
    return enriched[0]["open311_description"]  # type: ignore[no-any-return]


def test_enricher_keeps_the_cached_description_without_updates(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    assert _enrich({"1": "cached"}) == "cached"


def test_enricher_replaces_a_cached_description_with_the_newer_one(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    cache: dict[str, str | None] = {"1": "cached"}
    assert _enrich(cache) == "second"
    assert cache == {"1": "second"}


def test_enricher_does_not_blank_a_cached_description(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [{**CLOSED, "description": None}])
    assert _enrich({"1": "cached"}) == "cached"
