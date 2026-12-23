"""Load scraped Open311 data from S3 for bulk description enrichment."""

import logging
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

from pipeline import storage
from pipeline.config import OPEN311_SCRAPER_PREFIX

logger = logging.getLogger(__name__)

# Pattern to extract date from S3 key like "open311/street-cleaning/2024-01-15.json"
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.json$")


def _updated_at(record: dict[str, Any]) -> datetime:
    """updated_datetime as an aware datetime; missing or unparsable sorts oldest."""
    try:
        parsed = datetime.fromisoformat(str(record.get("updated_datetime")))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _load_updates(start_date: date, end_date: date) -> dict[str, dict[str, Any]]:
    """Latest version of each ticket in open311/_updates/, keyed by ticket id.

    Only tickets requested within the range (plus a day for time zones) are kept,
    to bound memory. Unreadable or malformed files and entries are skipped, which
    leaves the original version in use.
    """
    prefix = f"{OPEN311_SCRAPER_PREFIX}/_updates/"
    first = (start_date - timedelta(days=1)).isoformat()
    last = (end_date + timedelta(days=1)).isoformat()
    latest: dict[str, dict[str, Any]] = {}

    for key in sorted(storage.list_keys(prefix)):
        if not key.startswith(prefix) or not _DATE_RE.search(key):
            continue
        records = storage.read_json(key)
        if not isinstance(records, list):
            logger.warning("Skipping unreadable Open311 update file %s", key)
            continue
        for record in records:
            if not isinstance(record, dict) or not record.get("service_request_id"):
                continue
            requested = str(record.get("requested_datetime") or "")[:10]
            if requested and not first <= requested <= last:
                continue
            ticket_id = str(record["service_request_id"])
            if ticket_id not in latest or _updated_at(record) >= _updated_at(latest[ticket_id]):
                latest[ticket_id] = record

    return latest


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
    updates = _load_updates(start_date, end_date)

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
                newer = updates.get(str(record["service_request_id"]))
                if newer is not None and _updated_at(newer) >= _updated_at(record):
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
