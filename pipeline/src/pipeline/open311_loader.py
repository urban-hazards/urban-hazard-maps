"""Load scraped Open311 data from S3 for bulk description enrichment."""

import logging
import math
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

from pipeline import storage
from pipeline.config import OPEN311_SCRAPER_PREFIX

logger = logging.getLogger(__name__)

# Pattern to extract date from S3 key like "open311/street-cleaning/2024-01-15.json"
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.json$")

_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})")

# Versions from open311/_updates/, keyed by the file list they came from.
_UPDATES_CACHE: dict[tuple[str, ...], dict[str, list[dict[str, Any]]]] = {}


def _updated_at(record: dict[str, Any]) -> datetime:
    """updated_datetime as an aware datetime; missing or unparsable sorts oldest."""
    try:
        parsed = datetime.fromisoformat(str(record.get("updated_datetime")))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_time(value: Any) -> bool:
    """A real date and time in the city's shape; the cleaner cannot parse every ISO form."""
    if not isinstance(value, str) or not _TIME_RE.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_coordinate(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return False
    try:
        return math.isfinite(float(value))
    except (ValueError, OverflowError):
        return False


def _is_usable_update(record: Any) -> bool:
    """True when every field the pipeline reads is present and of the right type."""
    if not isinstance(record, dict):
        return False
    ticket_id = record.get("service_request_id")
    if isinstance(ticket_id, bool) or not isinstance(ticket_id, str | int) or not ticket_id:
        return False
    if not all(_has_text(record.get(k)) for k in ("status", "service_name", "service_code")):
        return False
    if not all(_is_time(record.get(k)) for k in ("requested_datetime", "updated_datetime")):
        return False
    optional = ("address", "zipcode", "description", "media_url", "status_notes")
    if not all(isinstance(record.get(k), str | None) for k in optional):
        return False
    return _is_coordinate(record.get("lat")) and _is_coordinate(record.get("long"))


_LOCATION_FIELDS = ("address", "lat", "long")


def _located(record: dict[str, Any]) -> frozenset[str]:
    return frozenset(k for k in _LOCATION_FIELDS if record.get(k) not in (None, ""))


def _may_replace(newer: dict[str, Any], original: dict[str, Any]) -> bool:
    """At least as new, and not missing a location the original has."""
    if _updated_at(newer) < _updated_at(original):
        return False
    return _located(original) <= _located(newer)


def _load_updates() -> dict[str, list[dict[str, Any]]]:
    """Usable versions of each ticket in open311/_updates/, newest first, by ticket id.

    For each ticket only the newest version per set of location fields present is
    kept, which is enough to find the newest one that may replace an original.

    The scraper never rewrites a data file, so the result is reused for as long as
    the list of files is the same: one pipeline run reads them once. A load in
    which a file failed to read is not kept, so the next one tries again. Unreadable
    files and unusable entries are skipped, which leaves the original in use.
    Names starting "_" are the scraper's marker, checkpoint and lock.
    """
    prefix = f"{OPEN311_SCRAPER_PREFIX}/_updates/"
    keys = tuple(
        sorted(
            (
                key
                for key in storage.list_keys(prefix)
                if key.startswith(prefix) and key.endswith(".json") and not key.rsplit("/", 1)[1].startswith("_")
            ),
            key=lambda key: key.rsplit("/", 1)[1],
        )
    )
    if keys in _UPDATES_CACHE:
        return _UPDATES_CACHE[keys]

    latest: dict[str, dict[frozenset[str], dict[str, Any]]] = {}
    complete = True
    for key in keys:
        records = storage.read_json(key)
        if not isinstance(records, list):
            logger.warning("Skipping unreadable Open311 update file %s", key)
            complete = False
            continue
        skipped = 0
        for record in records:
            if not _is_usable_update(record):
                skipped += 1
                continue
            versions = latest.setdefault(str(record["service_request_id"]), {})
            located = _located(record)
            if located not in versions or _updated_at(record) >= _updated_at(versions[located]):
                versions[located] = record
        if skipped:
            logger.warning("Skipped %d unusable entries in %s", skipped, key)

    result = {
        ticket_id: sorted(versions.values(), key=_updated_at, reverse=True) for ticket_id, versions in latest.items()
    }
    _UPDATES_CACHE.clear()
    if complete:
        _UPDATES_CACHE[keys] = result
    return result


def _iter_day_records(
    slugs: list[str],
    start_date: date,
    end_date: date,
) -> Iterator[tuple[str, dict[str, Any], bool]]:
    """Yield (slug, record, from_update) from S3 day-files in the date range.

    A record is replaced by its version in open311/_updates/ when that one is at
    least as new. Updates never add tickets that the day-files do not have.

    Shared iteration logic for both description-only and full-record loaders.
    Skips records without a service_request_id.
    """
    updates = _load_updates()

    for slug in slugs:
        prefix = f"{OPEN311_SCRAPER_PREFIX}/{slug}/"
        keys = storage.list_keys(prefix)

        day_keys: list[str] = []
        for key in keys:
            match = _DATE_RE.search(key)
            if not match:
                continue
            key_date = date.fromisoformat(match.group(1))
            if start_date <= key_date <= end_date:
                day_keys.append(key)

        logger.info("Loading %d day-files from s3 for slug=%s", len(day_keys), slug)

        for key in day_keys:
            records = storage.read_json(key)
            if not records or not isinstance(records, list):
                continue

            for record in records:
                if not record.get("service_request_id"):
                    continue
                versions = updates.get(str(record["service_request_id"]), [])
                newer = next((v for v in versions if _may_replace(v, record)), None)
                if newer is not None:
                    yield slug, newer, True
                else:
                    yield slug, record, False


def load_descriptions_from_s3(
    slugs: list[str],
    start_date: date,
    end_date: date,
) -> dict[str, dict[str, str | None]]:
    """Load scraped Open311 records from S3.

    Returns {service_request_id: {description, media_url, status_notes}}, plus
    from_update="1" where the values come from open311/_updates/.
    """
    result: dict[str, dict[str, str | None]] = {}

    for _slug, record, from_update in _iter_day_records(slugs, start_date, end_date):
        entry = {
            "description": record.get("description"),
            "media_url": record.get("media_url"),
            "status_notes": record.get("status_notes"),
        }
        if from_update:
            entry["from_update"] = "1"
        result[str(record["service_request_id"])] = entry

    logger.info("Loaded %d Open311 descriptions from S3 across %d slugs", len(result), len(slugs))
    return result


def load_records_from_s3(
    slugs: list[str],
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    """Return raw Open311 records across given slugs and inclusive date range.

    Iterates `open311/{slug}/YYYY-MM-DD.json`. Missing day files are logged
    and skipped. Malformed JSON raises (fail loud — silent corruption is worse
    than a gap). Each returned dict carries `_open311_slug` for traceability.
    """
    result: list[dict[str, Any]] = []

    for slug, record, _from_update in _iter_day_records(slugs, start_date, end_date):
        result.append({**record, "_open311_slug": slug})

    logger.info("Loaded %d raw Open311 records from S3 across %d slugs", len(result), len(slugs))
    return result


def normalize_open311_record(record: dict[str, Any]) -> dict[str, Any]:
    """Convert Open311 API fields to CKAN-like format for clean().

    Maps Open311 field names to the column names the pipeline expects from CKAN.
    Used for "Other" ticket ingestion where we have no CKAN equivalent.

    `updated_datetime` is only mapped to `closed_dt` when `status == "closed"`.
    Open311's `updated_datetime` reflects any modification (reclassification,
    note edits), not just closure — copying it onto open records would create
    spurious closed_dt values and corrupt response-time stats.
    """
    # Gate closed_dt on actual closure status
    status = (record.get("status") or "").strip().lower()
    closed_dt = record.get("updated_datetime", "") if status == "closed" else ""

    # Parse address: "street, neighborhood, Ma, zip" or "street, neighborhood, Ma"
    address = record.get("address", "") or ""
    parts = [p.strip() for p in address.split(",")]
    street = parts[0] if len(parts) >= 1 else ""
    neighborhood = parts[1] if len(parts) >= 2 else ""
    zipcode = record.get("zipcode", "")
    if not zipcode and len(parts) >= 4:
        zipcode = parts[3]

    return {
        "case_enquiry_id": record.get("service_request_id", ""),
        "open_dt": record.get("requested_datetime", ""),
        "closed_dt": closed_dt,
        "case_title": record.get("service_name", ""),
        "subject": record.get("service_name", ""),
        "type": record.get("service_name", ""),
        "queue": record.get("service_code", ""),
        "latitude": record.get("lat"),
        "longitude": record.get("long"),
        "neighborhood": neighborhood,
        "location_street_name": street,
        "location_zipcode": zipcode,
        "closure_reason": record.get("status_notes", ""),
        "open311_description": record.get("description"),
    }
