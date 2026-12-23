"""The loader and enricher use a ticket's newest version from open311/_updates/."""

import json
from datetime import date
from typing import Any

import pytest

from pipeline import open311_loader, storage
from pipeline.cleaner import clean
from pipeline.enricher import enrich_records
from pipeline.open311_loader import (
    load_descriptions_from_s3,
    load_records_from_s3,
    normalize_open311_record,
)

START, END = date(2026, 11, 1), date(2026, 11, 30)


def _ticket(ticket_id: str, updated: str, status: str = "open", description: str = "first") -> dict[str, Any]:
    return {
        "service_request_id": ticket_id,
        "requested_datetime": "2026-11-22T10:00:00Z",
        "updated_datetime": updated,
        "status": status,
        "description": description,
        "service_name": "Needle Cleanup",
        "service_code": "needle",
        "address": "1 Main St, Roxbury, Ma, 02119",
        "lat": 42.33,
        "long": -71.08,
    }


ORIGINAL = _ticket("1", "2026-11-22T11:00:00Z")
CLOSED = _ticket("1", "2026-12-01T09:00:00Z", "closed", "second")


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    cache = getattr(open311_loader, "_UPDATES_CACHE", None)
    if cache is not None:
        cache.clear()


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


@pytest.mark.parametrize(
    "change",
    [
        {"status": ["closed"]},
        {"status": None},
        {"status": ""},
        {"address": {"street": "x"}},
        {"address": None},
        {"service_name": 7},
        {"service_code": None},
        {"requested_datetime": None},
        {"requested_datetime": "soon"},
        {"lat": "north"},
        {"lat": None},
        {"long": True},
        {"description": {"text": "x"}},
        {"media_url": 1},
        {"status_notes": []},
    ],
)
def test_a_version_with_a_wrong_or_missing_field_keeps_the_original(s3_bucket: Any, change: dict[str, Any]) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [{**CLOSED, **change}])
    assert _load() == [{**ORIGINAL, "_open311_slug": "needles"}]
    normalize_open311_record(_load()[0])


def test_a_partial_version_keeps_the_original_and_an_older_good_one_is_used(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    partial = {"service_request_id": "1", "updated_datetime": "2026-12-09T00:00:00Z"}
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    _put(s3_bucket, "open311/_updates/2026-12-09.json", [partial])
    assert _load()[0]["status"] == "closed"


def test_update_files_are_read_once_across_both_loads(s3_bucket: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/20261202T000000Z-a.json", [CLOSED])
    reads: list[str] = []
    real = storage.read_json

    def counting(key: str, bucket: str | None = None) -> Any:
        reads.append(key)
        return real(key, bucket)

    monkeypatch.setattr(storage, "read_json", counting)
    _load()
    load_descriptions_from_s3(["needles"], date(2026, 11, 20), date(2026, 11, 25))
    assert [k for k in reads if "_updates" in k] == ["open311/_updates/20261202T000000Z-a.json"]


def test_a_new_update_file_is_seen_by_the_next_load(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    assert _load()[0]["status"] == "open"
    _put(s3_bucket, "open311/_updates/_backfill/20261202T000000Z-a-from-x.json", [CLOSED])
    assert _load()[0]["status"] == "closed"


def test_state_files_are_not_read_as_tickets(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    for name in ("_lock.json", "_last_good.json", "_backfill_checkpoint.json"):
        _put(s3_bucket, f"open311/_updates/{name}", [CLOSED])
    assert _load()[0]["status"] == "open"


def _through_the_pipeline() -> Any:
    """Load, normalize, enrich and clean, as a pipeline run does."""
    rows = [normalize_open311_record(r) for r in _load()]
    enriched, _ = enrich_records(rows, {}, delay=0, slugs=["needles"])
    return [clean(r) for r in enriched]


@pytest.mark.parametrize(
    "change",
    [
        {"requested_datetime": 20261122},
        {"updated_datetime": 20261201},
        {"lat": 10**400},
        {"long": -(10**400)},
        {"lat": float("nan")},
        {"long": float("inf")},
        {"lat": "1e999"},
        {"service_request_id": True},
    ],
)
def test_an_unreadable_value_keeps_the_original_all_the_way_through(s3_bucket: Any, change: dict[str, Any]) -> None:
    _originals(
        s3_bucket, ORIGINAL if "service_request_id" not in change else {**ORIGINAL, "service_request_id": "True"}
    )
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [{**CLOSED, **change}])
    assert _load()[0]["status"] == "open"
    assert _through_the_pipeline()[0] is not None


def test_an_accepted_update_survives_enrichment_and_the_cleaner(s3_bucket: Any) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [{**CLOSED, "lat": "42.33", "long": "-71.08"}])
    assert _load()[0]["status"] == "closed"
    assert _through_the_pipeline()[0] is not None


@pytest.mark.parametrize("missing", ["lat", "long", "address"])
def test_a_newer_version_without_a_location_does_not_hide_an_earlier_good_one(s3_bucket: Any, missing: str) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    later = {**CLOSED, "updated_datetime": "2026-12-03T00:00:00Z", "description": "third", missing: None}
    _put(s3_bucket, "open311/_updates/2026-12-03.json", [later])
    assert _load()[0]["description"] == "second"


def test_a_load_with_a_failed_read_is_not_cached(s3_bucket: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    real = storage.read_json
    failures = [True]

    def flaky(key: str, bucket: str | None = None) -> Any:
        if "_updates" in key and failures:
            failures.pop()
            return None
        return real(key, bucket)

    monkeypatch.setattr(storage, "read_json", flaky)
    assert _load()[0]["status"] == "open"
    assert _load()[0]["status"] == "closed"


BAD_DATES = ["2026-11-22X10:00:00Z", "2026-W47-7T10:00:00Z", "2026-11-22", "2026-02-30T10:00:00Z"]


@pytest.mark.parametrize("field", ["requested_datetime", "updated_datetime"])
@pytest.mark.parametrize("value", BAD_DATES)
def test_a_date_in_another_shape_keeps_the_original_all_the_way_through(s3_bucket: Any, field: str, value: str) -> None:
    _originals(s3_bucket)
    # Later than the original, so that only the shape check can turn it down.
    value = value.replace("-11-22", "-12-01").replace("W47-7", "W49-2")
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [{**CLOSED, field: value}])
    assert _load()[0]["status"] == "open"
    assert _through_the_pipeline()[0] is not None


@pytest.mark.parametrize("value", BAD_DATES)
def test_an_earlier_good_version_is_used_when_the_newest_has_a_bad_date(s3_bucket: Any, value: str) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [CLOSED])
    later = {**CLOSED, "updated_datetime": "2026-12-09T00:00:00Z", "description": "third"}
    _put(s3_bucket, "open311/_updates/2026-12-09.json", [{**later, "requested_datetime": value}])
    assert _load()[0]["description"] == "second"
    assert _through_the_pipeline()[0] is not None


@pytest.mark.parametrize("value", ["2026-11-22T10:00:00.123Z", "2026-11-22T05:00:00-05:00"])
def test_the_citys_shape_with_a_fraction_or_offset_is_accepted(s3_bucket: Any, value: str) -> None:
    _originals(s3_bucket)
    _put(s3_bucket, "open311/_updates/2026-12-02.json", [{**CLOSED, "requested_datetime": value}])
    assert _load()[0]["status"] == "closed"
    assert _through_the_pipeline()[0] is not None
