"""Fetch all Boston Open311 tickets and store raw JSON in S3.

Pulls ALL 16 service types exposed by the BOS:311 app. Each type gets its
own S3 prefix (open311/{slug}/YYYY-MM-DD.json) so data is organized and
independently resumable.

Why we pull from the API when CKAN bulk data exists:
  1. "Other" (General Request) tickets are MISSING from CKAN entirely — 142k+ invisible tickets
  2. CKAN strips citizen descriptions from ALL types — the free-text field is gone
  3. CKAN strips ALL photos — the submitted_photo column is universally empty
  4. CKAN strips staff status notes — only a truncated closure_reason survives

The API is the only source of the actual human-written reports and photo evidence.

API constraints (from https://boston2-production.spotmobile.net/open311/docs):
  - 10 requests per minute (unauthenticated)
  - 100 results per page max
  - 429 response includes Retry-After header
  - 90-day max date range (we use single days, so N/A)

Usage:
    python fetch.py                        # fetch all types, all days
    python fetch.py --type other           # fetch only "Other" tickets
    python fetch.py --type needles         # fetch only needle tickets
    python fetch.py --start 2025-01-01     # fetch from a specific date
    python fetch.py --dry-run              # show plan without fetching
    python fetch.py --updates              # tickets changed since the last good run
    python fetch.py --updates-backfill 90  # one-time catch-up: changed in the last 90 days

Updates are stored under open311/_updates/ only; the day files above are never
rewritten, so the first-seen version of every ticket is kept.
"""

import argparse
import json
import logging
import os
import random
import sys
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone

import boto3

# --- Config from env (same env vars as the main pipeline) ---

BUCKET = os.environ.get("BUCKET", "")
S3_ACCESS_KEY = os.environ.get("ACCESS_KEY_ID", "")
S3_SECRET_KEY = os.environ.get("SECRET_ACCESS_KEY", "")
S3_ENDPOINT = os.environ.get("ENDPOINT", "")
S3_REGION = os.environ.get("REGION", "us-east-1")

# --- Open311 API ---

OPEN311_BASE = "https://boston2-production.spotmobile.net/open311/v2"
START_DATE = "2023-01-01"
UA = "BostonHazardResearch/1.0 (public-health-research)"

# Service types to scrape from the Open311 API.
#
# NOTE: The /services.json endpoint lists 16 types, but 4 use "input.*" prefix
# codes (e.g. "input.Litter") that are BOS:311 app form identifiers — they tag
# zero stored records. Real records use colon-delimited Subject:Reason:Type
# codes. The correct codes below were verified against CKAN and live API queries.
# See docs/open311-service-codes.md for the full mapping.
#
# slug -> (service_code, human_name)
SERVICE_TYPES: dict[str, tuple[str, str]] = {
    "other": (
        "Mayor's 24 Hour Hotline:General Request:General Request",
        "Other (General Request)",
    ),
    "needles": (
        "Mayor's 24 Hour Hotline:Needle Program:Needle Pickup",
        "Needle Cleanup",
    ),
    "encampments": (
        "Mayor's 24 Hour Hotline:Quality of Life:Encampments",
        "Encampments",
    ),
    "potholes": (
        "Public Works Department:Highway Maintenance:Request for Pothole Repair",
        "Pothole Repair",
    ),
    "sidewalks": (
        "Public Works Department:Highway Maintenance:Sidewalk Repair (Make Safe)",
        "Broken Sidewalk",
    ),
    "dead-animals": (
        "Public Works Department:Street Cleaning:Pick up Dead Animal",
        "Dead Animal Pickup",
    ),
    "graffiti": (
        "Property Management:Graffiti:Graffiti Removal",
        "Graffiti Removal",
    ),
    "graffiti-pwd": (
        "Public Works Department:Highway Maintenance:PWD Graffiti",
        "PWD Graffiti",
    ),
    "litter-baskets": (
        "Public Works Department:Highway Maintenance:Empty Litter Basket",
        "Empty Litter Basket",
    ),
    "rodents": (
        "Inspectional Services:Environmental Services:Rodent Activity",
        "Rodent Activity",
    ),
    "trash-cans": (
        "Inspectional Services:Environmental Services:Overflowing or Un-kept Dumpster",
        "Overflowing or Un-kept Dumpster",
    ),
    "abandoned-vehicles": (
        "Transportation - Traffic Division:Enforcement & Abandoned Vehicles:Abandoned Vehicles",
        "Abandoned Vehicle",
    ),
    "parking": (
        "Transportation - Traffic Division:Enforcement & Abandoned Vehicles:Parking Enforcement",
        "Illegal Parking",
    ),
    "traffic-signals": (
        "Transportation - Traffic Division:Signs & Signals:Traffic Signal Inspection",
        "Traffic Signal",
    ),
    "signs": (
        "Transportation - Traffic Division:Signs & Signals:Sign Repair",
        "Damaged Sign",
    ),
    "abandoned-bikes": (
        "Mayor's 24 Hour Hotline:Abandoned Bicycle:Abandoned Bicycle",
        "Abandoned Bicycle",
    ),
    "illegal-trash": (
        "Public Works Department:Code Enforcement:Improper Storage of Trash (Barrels)",
        "Residential Trash out Illegally",
    ),
    "street-cleaning": (
        "Public Works Department:Street Cleaning:Requests for Street Cleaning",
        "Requests for Street Cleaning",
    ),
    # --- Creatio (new 311 system). The Open311 endpoint accepts these UUIDs
    # as service_code but does not list them in /services.json. Discovered by
    # sweeping requests.json — see docs/wiki/creatio-open311-codes.json.
    "litter-debris": ("155a5e9b-8c3a-4279-bbab-f6bba6ddb0d0", "Litter & Debris"),
    "park-litter-debris": ("4278d986-8b62-4a2b-a43d-575e031b8f50", "Park Litter & Debris"),
    "improper-trash-storage": ("acb41f11-e581-42bc-a0a5-877cb3a07747", "Improper Trash Storage"),
    "illegal-dumping": ("60b145be-aef5-4a3c-8754-51472cf44088", "Illegal Dumping or Disposal"),
    "trash-out-early": ("8a0698b8-9f00-4977-b907-aae2553aa2d3", "Trash Placed Out Early"),
    "overflowing-trash": ("c8e719d6-06ce-4375-813d-dccb3ca66402", "Overflowing Trash"),
    "missed-waste": ("994a8200-95d6-4720-826c-19bd142847b5", "Missed Waste Pick-up"),
    "ce-collection": ("cb65b3ee-ab13-4c3c-8f3b-ffc743f99c94", "Code Enforcement Collection"),
    "student-move-in": ("715f7134-aac4-43f4-9e8b-b6fff5f47ad3", "Student Move-In (Trash Collection)"),
    # General Request ("Other") moved to the new system in July 2026; the legacy
    # colon-code above ("other") went from ~2,800/month to ~20/month that month.
    "other-creatio": ("fdd312ca-bb42-4ce7-9409-8bf86c9c010b", "Other (General Request, new system)"),
}

# Creatio codes have no cases before June 2026. The scanner walks newest→oldest
# and bails after 90 empty days, so without a clamp every run would burn ~90
# requests per slug re-discovering the pre-migration gap (and --verify would
# walk back to 2023). Clamp the scan window per slug instead.
# Per-slug earliest case date in the new system (from the Creatio CKAN export,
# checked 2026-09-02): Parks moved in March 2026, the PWD waste types on
# June 23–24, Student Move-In on Aug 24. Exact first-case dates: empty days
# before them are never worth a request.
SLUG_START: dict[str, date] = {
    "park-litter-debris": date(2026, 3, 11),
    "litter-debris": date(2026, 6, 23),
    "overflowing-trash": date(2026, 6, 23),
    "missed-waste": date(2026, 6, 23),
    "improper-trash-storage": date(2026, 6, 24),
    "illegal-dumping": date(2026, 6, 24),
    "trash-out-early": date(2026, 6, 24),
    "ce-collection": date(2026, 6, 24),
    "student-move-in": date(2026, 8, 24),
    "other-creatio": date(2026, 6, 1),
}


def slug_start(slug: str) -> date:
    """Earliest date worth scanning for a slug (default: global START_DATE)."""
    return SLUG_START.get(slug, date.fromisoformat(START_DATE))


CODE_TO_SLUGS: dict[str, list[str]] = {}
for _slug, (_code, _name) in SERVICE_TYPES.items():
    CODE_TO_SLUGS.setdefault(_code, []).append(_slug)
del _slug, _code, _name

# --- Sweep mode: one date-range query per day with NO service_code, so every
# service type is returned. Staged under a separate prefix; sweep mode never
# writes canonical open311/{slug}/ paths. Promotion (staged -> canonical) is a
# separate, not-yet-implemented step. See ~/projects/mbta_311_referrals/
# SCRAPER_FIX_PLAN_v3.md for the design.

SWEEP_PREFIX = "open311/_sweep/"          # slug files: open311/_sweep/{slug}/YYYY-MM-DD.json
SWEEP_UNMAPPED_PREFIX = SWEEP_PREFIX + "_unmapped/"
SWEEP_DONE_PREFIX = SWEEP_PREFIX + "_done/"
SWEEP_PAUSE_KEY = SWEEP_PREFIX + "_pause"
SWEEP_MANIFEST_KEY = SWEEP_PREFIX + "manifest.json"

# Pause object body is JSON {"set_at": <ISO UTC>, "ttl_seconds": <int>}. A
# pause older than its TTL is stale and ignored (and deleted) rather than
# honored forever, so a daily-job crash that skips the `finally` cleanup
# cannot deadlock the backfill sweep permanently.
PAUSE_TTL_SECONDS = 2 * 3600  # 2 hours
# Fallback staleness window for a non-JSON/unparsable pause body, measured
# against the object's S3 LastModified instead of a parsed set_at.
PAUSE_FALLBACK_STALE_SECONDS = 2 * 3600  # 2 hours
# Hard cap on total time a single wait_if_paused() call will block, even if
# the pause object keeps getting legitimately refreshed. Past this, proceed
# and log rather than wait indefinitely.
PAUSE_MAX_WAIT_SECONDS = 3 * 3600  # 3 hours


# --- Updates mode: later versions of already-saved tickets. ---

# Data files have unique names and are never rewritten. Names starting "_" are state.
UPDATES_PREFIX = "open311/_updates/"
UPDATES_BACKFILL_PREFIX = UPDATES_PREFIX + "_backfill/"
UPDATES_MARKER_KEY = UPDATES_PREFIX + "_last_good.json"
UPDATES_CHECKPOINT_KEY = UPDATES_PREFIX + "_backfill_checkpoint.json"
UPDATES_LOCK_KEY = UPDATES_PREFIX + "_lock.json"
UPDATES_LOCK_LIFETIME = timedelta(minutes=30)  # renewed before every request
UPDATES_MAX_SLICE = timedelta(days=1)  # the API caps a range at 90 days
UPDATES_OVERLAP = timedelta(hours=24)
# With no marker yet: one day plus the overlap. Older changes are the backfill's job.
UPDATES_FIRST_LOOKBACK = timedelta(hours=48)

# --- Rate limiting (API allows 10 req/min = 1 every 6s) ---

DELAY = 7.0
MAX_DELAY = 120
MAX_RETRIES = 5

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger(__name__)


def get_s3_client():
    kwargs = {
        "service_name": "s3",
        "region_name": S3_REGION,
    }
    if S3_ACCESS_KEY:
        kwargs["aws_access_key_id"] = S3_ACCESS_KEY
    if S3_SECRET_KEY:
        kwargs["aws_secret_access_key"] = S3_SECRET_KEY
    if S3_ENDPOINT:
        kwargs["endpoint_url"] = S3_ENDPOINT
    return boto3.client(**kwargs)


def list_existing_days(s3, prefix: str) -> set[str]:
    """List day files already in S3 under a given prefix."""
    existing = set()
    try:
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                day_str = key.removeprefix(prefix).removesuffix(".json")
                if len(day_str) == 10:
                    existing.add(day_str)
    except Exception as e:
        log.warning("Could not list S3 keys at %s: %s", prefix, e)
    return existing


def save_day(s3, prefix: str, day: date, records: list[dict]) -> None:
    """Write a day's records to S3 with record count in metadata.

    Retries up to 3 times with exponential backoff on transient S3 errors
    (RequestCanceled, connection drops, timeouts).
    """
    key = f"{prefix}{day}.json"
    body = json.dumps(records, separators=(",", ":")).encode("utf-8")
    for attempt in range(3):
        try:
            s3.put_object(
                Bucket=BUCKET,
                Key=key,
                Body=body,
                ContentType="application/json",
                Metadata={"record-count": str(len(records))},
            )
            return
        except Exception as e:
            if attempt < 2:
                wait = 2 ** (attempt + 1)  # 2s, 4s
                log.warning("  S3 write failed for %s (attempt %d/3): %s — retrying in %ds",
                            key, attempt + 1, e, wait)
                time.sleep(wait)
            else:
                raise


def verify_day(s3, prefix: str, day: date, expected_count: int) -> bool:
    """Verify a saved day file has the right record count."""
    key = f"{prefix}{day}.json"
    try:
        resp = s3.head_object(Bucket=BUCKET, Key=key)
        stored_count = resp.get("Metadata", {}).get("record-count")
        if stored_count and int(stored_count) != expected_count:
            log.warning("  MISMATCH %s: expected %d, got %s", day, expected_count, stored_count)
            return False
        return True
    except Exception:
        return False


def _do_request(url: str) -> tuple[list[dict] | None, int | None]:
    """Make a single HTTP request. Returns (data, retry_after_seconds)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read()), None
    except urllib.error.HTTPError as e:
        if e.code == 429:
            retry_after = e.headers.get("Retry-After")
            wait = int(retry_after) if retry_after and retry_after.isdigit() else 60
            return None, wait
        raise


def _paginate(params_base: dict, day: date, delay: float) -> tuple[list[dict] | None, int]:
    """Shared pagination/retry loop for a single day's query.

    `params_base` holds the query params common to every page (start_date,
    end_date, and optionally service_code); page/per_page are added here.

    Returns (records, pages_fetched). records is [] for a successful empty
    day and None when the request failed (discard all partial records; the
    day should be retried next run, not recorded).
    """
    all_records: list[dict] = []
    page = 1

    while True:
        params = urllib.parse.urlencode({
            **params_base,
            "per_page": 100,
            "page": page,
        })
        url = f"{OPEN311_BASE}/requests.json?{params}"

        data = None
        for attempt in range(MAX_RETRIES):
            try:
                data, retry_after = _do_request(url)
            except Exception as e:
                log.error("  ERROR %s page %d: %s (discarding %d partial records)",
                          day, page, e, len(all_records))
                return None, page

            if data is not None:
                break

            wait = min(retry_after or 60, MAX_DELAY)
            log.info("  RATE LIMITED on %s page %d (attempt %d/%d), Retry-After: %ds",
                     day, page, attempt + 1, MAX_RETRIES, wait)
            time.sleep(wait)
        else:
            log.warning("  GIVING UP on %s after %d retries (will retry next run)", day, MAX_RETRIES)
            return None, page

        if not data:
            break

        all_records.extend(data)

        if len(data) >= 100:
            page += 1
            time.sleep(delay)
        else:
            break

    return all_records, page


def fetch_day(day: date, service_code: str, delay: float) -> tuple[list[dict] | None, float]:
    """Fetch all tickets for a single day and service type with pagination.

    Returns (records, delay). records is [] for a successful empty day and None
    when the request failed (the day should be retried next run, not recorded).
    """
    params_base = {
        "start_date": f"{day}T00:00:00Z",
        "end_date": f"{day}T23:59:59Z",
        "service_code": service_code,
    }
    records, _pages = _paginate(params_base, day, delay)
    return records, delay


def fetch_day_all(day: date, delay: float) -> tuple[list[dict] | None, int]:
    """Fetch all tickets for a single day across EVERY service type (sweep mode).

    Same pagination/retry semantics as fetch_day, but omits service_code so
    the API returns every type. Returns (records, pages_fetched); records is
    None on any failure (discard all partial records), exactly as fetch_day.
    """
    params_base = {
        "start_date": f"{day}T00:00:00Z",
        "end_date": f"{day}T23:59:59Z",
    }
    return _paginate(params_base, day, delay)


def fetch_type(
    s3, slug: str, service_code: str, name: str,
    start: date, end: date, delay: float, dry_run: bool,
) -> dict:
    """Fetch all days for a single service type. Returns run stats."""
    start = max(start, slug_start(slug))
    prefix = f"open311/{slug}/"

    existing = list_existing_days(s3, prefix)
    days_needed = []
    current = start
    while current <= end:
        if str(current) not in existing:
            days_needed.append(current)
        current += timedelta(days=1)
    days_needed.reverse()

    total_days = (end - start).days + 1
    est_minutes = len(days_needed) * delay / 60

    log.info("[%s] %s — %d/%d days needed (est. %.0f min)",
             slug, name, len(days_needed), total_days, est_minutes)

    if dry_run or not days_needed:
        return {
            "slug": slug, "name": name, "fetched": 0, "skipped": 0,
            "existing": len(existing), "days_needed": len(days_needed),
        }

    total_records = 0
    skipped = 0
    empty_saved = 0
    consecutive_empty = 0
    EMPTY_BAILOUT = 90  # skip type after 90 consecutive empty days (~3 months)

    for i, day in enumerate(days_needed):
        records, delay = fetch_day(day, service_code, delay)

        if records is None:
            # Request failed: leave the day unsaved so the next run retries it.
            # Not an empty day, so it does not count toward the bailout.
            skipped += 1
        elif records:
            save_day(s3, prefix, day, records)
            if not verify_day(s3, prefix, day, len(records)):
                s3.delete_object(Bucket=BUCKET, Key=f"{prefix}{day}.json")
                skipped += 1
            else:
                total_records += len(records)
                consecutive_empty = 0
                log.info("  [%s] %s: %d tickets (total: %d, %d/%d)",
                         slug, day, len(records), total_records, i + 1, len(days_needed))
        else:
            # Successful empty day: persist [] so it is never re-requested.
            save_day(s3, prefix, day, [])
            empty_saved += 1
            consecutive_empty += 1

        if consecutive_empty >= EMPTY_BAILOUT:
            if total_records == 0 and len(existing) == 0:
                log.error("  [%s] BAILOUT: %d consecutive empty days with 0 total records "
                          "and nothing in S3 — service_code '%s' likely wrong. "
                          "Skipping remaining %d days.",
                          slug, consecutive_empty, service_code, len(days_needed) - i - 1)
                break
            # Type has data (this run or prior runs) but we've gone past its start date
            log.info("  [%s] Reached %d consecutive empty days — type likely doesn't go "
                     "back this far. Skipping remaining %d days (total saved: %d this run, "
                     "%d prior).",
                     slug, consecutive_empty, len(days_needed) - i - 1,
                     total_records, len(existing))
            break

        if i > 0 and i % 100 == 0:
            log.info("  [%s] PROGRESS: %d/%d days, %d records, %d skipped",
                     slug, i, len(days_needed), total_records, skipped)

        time.sleep(delay)

    return {
        "slug": slug,
        "name": name,
        "fetched": total_records,
        "days_attempted": len(days_needed),
        "skipped": skipped,
        "empty_saved": empty_saved,
        "existing": len(existing),
    }


def _fetch_api_count(day: date, service_code: str, delay: float) -> tuple[int, float]:
    """Fetch the actual record count for a day from the API.

    Fetches all records and counts them (no shortcut for count-only).
    Returns (count, updated_delay); count is None when the request failed.
    """
    records, delay = fetch_day(day, service_code, delay)
    if records is None:
        return None, delay
    return len(records), delay


def _verify_type(
    s3,
    slug: str,
    service_code: str,
    name: str,
    start: date,
    end: date,
    delay: float,
    sample_rate: float,
) -> dict:
    """Run verification checks on existing scraped data for one type.

    Checks:
      1. Gap detection — find missing days, re-fetch them
      2. Record count verification — compare stored vs API counts
      3. Cross-day consistency — flag days far below neighbors' average
    """
    start = max(start, slug_start(slug))
    prefix = f"open311/{slug}/"
    existing = list_existing_days(s3, prefix)

    # Build full date range
    all_days: list[date] = []
    current = start
    while current <= end:
        all_days.append(current)
        current += timedelta(days=1)

    stats = {
        "slug": slug,
        "name": name,
        "total_days_in_range": len(all_days),
        "existing_days": len(existing),
        "gaps_found": 0,
        "gaps_filled": 0,
        "suspicious_zeros": 0,
        "partial_detected": 0,
        "count_verified_ok": 0,
        "count_mismatch": 0,
        "consistency_flagged": 0,
    }

    # --- Check 1: Gap detection (missing days) ---
    missing_days = [d for d in all_days if str(d) not in existing]
    stats["gaps_found"] = len(missing_days)
    log.info("[%s] Gap detection: %d missing days out of %d", slug, len(missing_days), len(all_days))

    for day in missing_days:
        records, delay = fetch_day(day, service_code, delay)
        if records is None:
            continue
        if records:
            save_day(s3, prefix, day, records)
            stats["gaps_filled"] += 1
            log.info("  [%s] Gap filled: %s (%d records)", slug, day, len(records))
        else:
            stats["suspicious_zeros"] += 1
            log.warning("  [%s] Suspicious zero: %s (no records from API)", slug, day)
        time.sleep(delay)

    # Refresh existing days after gap filling
    existing = list_existing_days(s3, prefix)

    # --- Check 2: Record count verification ---
    existing_sorted = sorted(existing)
    if sample_rate < 1.0:
        sample_size = max(1, int(len(existing_sorted) * sample_rate))
        days_to_check = random.sample(existing_sorted, sample_size)
        log.info("[%s] Record count check: sampling %d/%d days (%.0f%%)",
                 slug, len(days_to_check), len(existing_sorted), sample_rate * 100)
    else:
        days_to_check = existing_sorted
        log.info("[%s] Record count check: full scan of %d days", slug, len(days_to_check))

    for day_str in days_to_check:
        day = date.fromisoformat(day_str)
        key = f"{prefix}{day}.json"

        # Get stored count from metadata
        try:
            resp = s3.head_object(Bucket=BUCKET, Key=key)
            stored_count_str = resp.get("Metadata", {}).get("record-count")
            if stored_count_str is None:
                continue
            stored_count = int(stored_count_str)
        except Exception:
            continue

        # Fetch actual count from API
        api_count, delay = _fetch_api_count(day, service_code, delay)
        time.sleep(delay)

        if api_count is None or api_count == 0:
            # Request failed or API returned nothing — can't verify, skip
            continue

        if stored_count < api_count:
            # Partial data — delete so next regular run re-fetches
            s3.delete_object(Bucket=BUCKET, Key=key)
            stats["partial_detected"] += 1
            log.warning("  [%s] PARTIAL %s: stored %d < API %d — deleted for re-fetch",
                        slug, day, stored_count, api_count)
        elif stored_count > api_count:
            log.info("  [%s] OVER-COUNT %s: stored %d > API %d (API may have deduped)",
                     slug, day, stored_count, api_count)
            stats["count_verified_ok"] += 1
        else:
            stats["count_verified_ok"] += 1

    # --- Check 3: Cross-day consistency ---
    # Load record counts for all existing days to compute rolling averages
    day_counts: dict[str, int] = {}
    for day_str in existing_sorted:
        key = f"{prefix}{day_str}.json"
        try:
            resp = s3.head_object(Bucket=BUCKET, Key=key)
            count_str = resp.get("Metadata", {}).get("record-count")
            if count_str is not None:
                day_counts[day_str] = int(count_str)
        except Exception:
            continue

    if len(day_counts) >= 7:
        sorted_days = sorted(day_counts.keys())
        counts_list = [day_counts[d] for d in sorted_days]

        for i, day_str in enumerate(sorted_days):
            # Use a 7-day window centered on this day
            window_start = max(0, i - 3)
            window_end = min(len(counts_list), i + 4)
            neighbors = counts_list[window_start:i] + counts_list[i + 1:window_end]

            if not neighbors:
                continue

            avg = sum(neighbors) / len(neighbors)
            if avg > 0 and day_counts[day_str] <= avg * 0.5:
                stats["consistency_flagged"] += 1
                log.warning("  [%s] CONSISTENCY %s: %d records vs %.0f neighbor avg (%.0f%%)",
                            slug, day_str, day_counts[day_str], avg,
                            day_counts[day_str] / avg * 100 if avg > 0 else 0)

    return stats


def run_verify(
    s3,
    types_to_verify: dict[str, tuple[str, str]],
    start: date,
    end: date,
    delay: float,
    sample_rate: float,
) -> None:
    """Run verify mode across all requested types and write report."""
    all_stats = []
    for slug, (service_code, name) in types_to_verify.items():
        log.info("=== Verifying [%s] %s ===", slug, name)
        stats = _verify_type(s3, slug, service_code, name, start, end, delay, sample_rate)
        all_stats.append(stats)

        log.info("[%s] Summary: %d gaps found, %d filled, %d suspicious zeros, "
                 "%d partial deleted, %d verified OK, %d consistency flagged",
                 slug, stats["gaps_found"], stats["gaps_filled"],
                 stats["suspicious_zeros"], stats["partial_detected"],
                 stats["count_verified_ok"], stats["consistency_flagged"])

    # Write report
    report = {
        "run_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "date_range": {"start": str(start), "end": str(end)},
        "sample_rate": sample_rate,
        "types": all_stats,
        "totals": {
            "gaps_found": sum(s["gaps_found"] for s in all_stats),
            "gaps_filled": sum(s["gaps_filled"] for s in all_stats),
            "suspicious_zeros": sum(s["suspicious_zeros"] for s in all_stats),
            "partial_detected": sum(s["partial_detected"] for s in all_stats),
            "count_verified_ok": sum(s["count_verified_ok"] for s in all_stats),
            "consistency_flagged": sum(s["consistency_flagged"] for s in all_stats),
        },
    }

    key = "open311/verify_report.json"
    body = json.dumps(report, indent=2, default=str)
    s3.put_object(Bucket=BUCKET, Key=key, Body=body.encode("utf-8"), ContentType="application/json")
    log.info("Verify report written to s3://%s/%s", BUCKET, key)


# --- Sweep mode ---


def group_by_slug(records: list[dict]) -> tuple[dict[str, list], dict[str, dict]]:
    """Split a day's records (all types) into per-slug buckets plus unmapped.

    Returns (by_slug, unmapped). by_slug maps slug -> records. unmapped maps
    service_code -> {"name": service_name, "records": [...]} for codes absent
    from CODE_TO_SLUGS. Records with no service_code go under key "".

    A service_code can map to more than one slug (SERVICE_TYPES sometimes
    aliases the same code under two slugs); such a record is appended to
    every matching slug's bucket, not just the first.
    """
    by_slug: dict[str, list] = {}
    unmapped: dict[str, dict] = {}

    for record in records:
        code = record.get("service_code", "") or ""
        slugs = CODE_TO_SLUGS.get(code)
        if slugs:
            for slug in slugs:
                by_slug.setdefault(slug, []).append(record)
        else:
            entry = unmapped.setdefault(code, {"name": record.get("service_name", ""), "records": []})
            entry["records"].append(record)

    return by_slug, unmapped


def _all_sweep_slugs() -> list[str]:
    """Every slug that could receive a sweep-mode day file."""
    return sorted({slug for slugs in CODE_TO_SLUGS.values() for slug in slugs})


def _sweep_day_keys(day: date, extra_slugs: Iterable[str] = ()) -> list[str]:
    """All object keys sweep_day could ever write for a given day.

    Built from the static SERVICE_TYPES/CODE_TO_SLUGS slug list rather than
    an S3 listing, so pre-write cleanup is O(1) API calls (one batch delete)
    instead of O(slugs) list/delete calls. `extra_slugs` (the previously
    loaded manifest's slug_counts keys) is unioned in so a slug later removed
    from SERVICE_TYPES still gets its orphan file cleaned up, instead of only
    ever cleaning up slugs SERVICE_TYPES currently knows about.
    """
    slugs = set(_all_sweep_slugs()) | set(extra_slugs)
    keys = [f"{SWEEP_PREFIX}{slug}/{day}.json" for slug in slugs]
    keys.append(f"{SWEEP_UNMAPPED_PREFIX}{day}.json")
    return keys


def _delete_objects_batch(s3, keys: list[str]) -> None:
    """Delete a batch of keys in one call. Deleting a missing key is a no-op
    in S3, so this is safe to call unconditionally (e.g. speculative cleanup
    of a day that may never have been partially written)."""
    if not keys:
        return
    try:
        s3.delete_objects(
            Bucket=BUCKET,
            Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True},
        )
    except Exception as e:
        log.warning("  Batch delete failed (%s), falling back to individual deletes", e)
        for key in keys:
            try:
                s3.delete_object(Bucket=BUCKET, Key=key)
            except Exception as e2:
                log.warning("  Could not delete %s during rollback: %s", key, e2)


def sweep_day(
    s3, day: date, delay: float, dry_run: bool, extra_slugs: Iterable[str] = ()
) -> dict:
    """Fetch, group, and stage one day's worth of ALL service types.

    Before writing, deletes every possible slug/unmapped key for this day
    (see _sweep_day_keys) so a crash-orphaned file from a prior aborted
    attempt at this same day can never survive alongside a fresh write —
    resume treats a day with no _done/ marker as not-done and retries it
    here from scratch. `extra_slugs` (typically the caller's already-loaded
    manifest's slug_counts keys) is passed through to _sweep_day_keys so
    slugs no longer in SERVICE_TYPES still get their orphans cleaned up.

    Writes (unless dry_run) in this order: each non-empty slug file, the
    unmapped file (if any), then verifies each written slug file. If
    `save_day` raises for any file, the verify loop raises (e.g. a
    transient S3 error out of head_object), a verify fails, or the final
    marker write raises, everything written so far for the day is rolled
    back and the call returns status "skipped" (with an "error" key when
    the failure was an exception rather than a verify mismatch) — no
    exception escapes sweep_day. Only after all verifies pass and the
    marker write succeeds is the day considered done. Empty days write ONLY
    the marker.
    """
    records, pages = fetch_day_all(day, delay)

    if records is None:
        return {"day": str(day), "status": "skipped"}

    if dry_run:
        by_slug, unmapped = group_by_slug(records)
        return {
            "day": str(day),
            "status": "done",
            "records": len(records),
            "pages": pages,
            "unmapped": len(unmapped),
        }

    by_slug, unmapped = group_by_slug(records)
    slugs_summary = {slug: len(recs) for slug, recs in by_slug.items() if recs}
    unmapped_summary = {
        code: {"name": entry["name"], "count": len(entry["records"])} for code, entry in unmapped.items()
    }

    # Clear any orphan left over from a crash mid-write on a previous attempt
    # at this day, before writing anything fresh.
    _delete_objects_batch(s3, _sweep_day_keys(day, extra_slugs))

    written_keys: list[str] = []
    try:
        for slug, slug_records in by_slug.items():
            if not slug_records:
                continue
            save_day(s3, f"{SWEEP_PREFIX}{slug}/", day, slug_records)
            written_keys.append(f"{SWEEP_PREFIX}{slug}/{day}.json")

        unmapped_records = [r for entry in unmapped.values() for r in entry["records"]]
        if unmapped_records:
            save_day(s3, SWEEP_UNMAPPED_PREFIX, day, unmapped_records)
            written_keys.append(f"{SWEEP_UNMAPPED_PREFIX}{day}.json")
    except Exception as e:
        _delete_objects_batch(s3, written_keys)
        log.warning("  [sweep] %s: write failed (%s), rolled back %d objects", day, e, len(written_keys))
        return {"day": str(day), "status": "skipped", "error": str(e)}

    verify_ok = True
    try:
        for slug, slug_records in by_slug.items():
            if not slug_records:
                continue
            if not verify_day(s3, f"{SWEEP_PREFIX}{slug}/", day, len(slug_records)):
                verify_ok = False
    except Exception as e:
        _delete_objects_batch(s3, written_keys)
        log.warning("  [sweep] %s: verify raised (%s), rolled back %d objects", day, e, len(written_keys))
        return {"day": str(day), "status": "skipped", "error": str(e)}

    if not verify_ok:
        _delete_objects_batch(s3, written_keys)
        log.warning("  [sweep] %s: verify failed, rolled back %d objects", day, len(written_keys))
        return {"day": str(day), "status": "skipped"}

    marker = {
        "day": str(day),
        "pages": pages,
        "records": len(records),
        "slugs": slugs_summary,
        "unmapped": unmapped_summary,
        "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    marker_body = json.dumps(marker, separators=(",", ":")).encode("utf-8")
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=f"{SWEEP_DONE_PREFIX}{day}.json",
            Body=marker_body,
            ContentType="application/json",
        )
    except Exception as e:
        _delete_objects_batch(s3, written_keys)
        log.warning("  [sweep] %s: marker write failed (%s), rolled back %d objects", day, e, len(written_keys))
        return {"day": str(day), "status": "skipped", "error": str(e)}

    return {
        "day": str(day),
        "status": "done",
        "records": len(records),
        "pages": pages,
        "unmapped": len(unmapped_records),
        "slugs": slugs_summary,
        "unmapped_codes": unmapped_summary,
    }


def list_sweep_done(s3) -> set[str]:
    """Days already swept (have a _done/ marker)."""
    return list_existing_days(s3, SWEEP_DONE_PREFIX)


def _is_not_found(e: Exception) -> bool:
    """Best-effort check that a boto3 exception is a 404 / NoSuchKey."""
    response = getattr(e, "response", None)
    if not response:
        return False
    error = response.get("Error", {})
    code = str(error.get("Code", ""))
    status = str(response.get("ResponseMetadata", {}).get("HTTPStatusCode", ""))
    return code in ("404", "NoSuchKey", "NotFound") or status == "404"


def _pause_is_stale(body: bytes, last_modified) -> tuple[bool, str]:
    """Decide whether a pause object should be ignored (and deleted).

    A well-formed body is stale once set_at + ttl_seconds is in the past.
    A non-JSON or otherwise unparsable body is stale once the object's S3
    LastModified is older than PAUSE_FALLBACK_STALE_SECONDS. Returns
    (is_stale, log_message); log_message is only meaningful when stale.
    """
    try:
        data = json.loads(body)
        set_at_raw = data["set_at"]
        set_at = datetime.fromisoformat(set_at_raw.replace("Z", "+00:00"))
        ttl = float(data.get("ttl_seconds", PAUSE_TTL_SECONDS))
        expires_at = set_at + timedelta(seconds=ttl)
        if datetime.now(timezone.utc) > expires_at:
            return True, f"stale pause object (set_at {set_at_raw}), ignoring"
        return False, ""
    except Exception:
        if last_modified is not None:
            lm = last_modified
            if lm.tzinfo is None:
                lm = lm.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - lm).total_seconds()
            if age > PAUSE_FALLBACK_STALE_SECONDS:
                return True, f"stale pause object (unparsable body, last modified {last_modified}), ignoring"
        return False, ""


def wait_if_paused(s3) -> None:
    """Block while the daily job's pause object exists and is fresh.

    A stale pause (past its TTL, judged either from the JSON body's set_at
    or, for an unparsable body, S3 LastModified) is deleted and ignored
    rather than honored forever — this is what stops a daily-job crash that
    skips its `finally` cleanup from deadlocking the sweep. As a second
    backstop, total waiting per call is capped at PAUSE_MAX_WAIT_SECONDS;
    past that the sweep proceeds anyway (logged).
    """
    started = time.monotonic()
    while True:
        try:
            resp = s3.get_object(Bucket=BUCKET, Key=SWEEP_PAUSE_KEY)
        except Exception as e:
            if _is_not_found(e):
                return
            log.warning("Could not check sweep pause object: %s (assuming not paused)", e)
            return

        body = resp["Body"].read()
        last_modified = resp.get("LastModified")
        stale, message = _pause_is_stale(body, last_modified)
        if stale:
            log.warning(message)
            try:
                s3.delete_object(Bucket=BUCKET, Key=SWEEP_PAUSE_KEY)
            except Exception as e:
                log.warning("Could not delete stale pause object: %s", e)
            return

        elapsed = time.monotonic() - started
        if elapsed >= PAUSE_MAX_WAIT_SECONDS:
            log.warning("Paused for %.0fs (cap %.0fs) — proceeding anyway", elapsed, PAUSE_MAX_WAIT_SECONDS)
            return

        log.info("paused by daily job")
        time.sleep(60)


def _load_sweep_manifest(s3) -> dict:
    """Read the existing manifest at run start; missing -> empty skeleton.

    This is the O(1) alternative to re-deriving slug_counts/unmapped_codes
    by GETting every _done/ marker: each run folds in only the days it
    itself processed (see _fold_sweep_day_into_manifest), on top of
    whatever was already aggregated by prior runs.
    """
    try:
        resp = s3.get_object(Bucket=BUCKET, Key=SWEEP_MANIFEST_KEY)
        manifest = json.loads(resp["Body"].read())
    except Exception as e:
        if not _is_not_found(e):
            log.warning("Could not read existing sweep manifest: %s (starting fresh)", e)
        manifest = {}
    manifest.setdefault("slug_counts", {})
    manifest.setdefault("unmapped_codes", {})
    return manifest


def _fold_sweep_day_into_manifest(
    manifest: dict, day_str: str, slugs: dict[str, int], unmapped_codes: dict[str, dict]
) -> None:
    """Merge one day's slug counts and unmapped-code counts into a manifest
    in place. `slugs` and `unmapped_codes` use the same shapes as a
    sweep_day() result / _done/ marker: {slug: count} and
    {code: {"name": ..., "count": ...}}.
    """
    slug_counts = manifest["slug_counts"]
    for slug, count in slugs.items():
        slug_counts[slug] = slug_counts.get(slug, 0) + count

    unmapped = manifest["unmapped_codes"]
    for code, entry in unmapped_codes.items():
        agg = unmapped.setdefault(code, {
            "name": entry.get("name", ""),
            "count": 0,
            "first_seen": day_str,
            "last_seen": day_str,
        })
        agg["count"] += entry.get("count", 0)
        agg["name"] = entry.get("name", agg["name"])
        if day_str < agg["first_seen"]:
            agg["first_seen"] = day_str
        if day_str > agg["last_seen"]:
            agg["last_seen"] = day_str


def _write_sweep_manifest(s3, manifest: dict, start: date, end: date, days_done_total: int, days_skipped_this_run: int) -> None:
    manifest["last_run"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    manifest["date_range"] = {"start": str(start), "end": str(end)}
    manifest["days_done"] = days_done_total
    manifest["days_skipped_this_run"] = days_skipped_this_run
    body = json.dumps(manifest, indent=2, default=str)
    s3.put_object(Bucket=BUCKET, Key=SWEEP_MANIFEST_KEY, Body=body.encode("utf-8"), ContentType="application/json")
    log.info("Sweep manifest written to s3://%s/%s", BUCKET, SWEEP_MANIFEST_KEY)


def rebuild_sweep_manifest(s3, start: date, end: date) -> dict:
    """Full O(days) manifest rebuild: GET every _done/ marker and re-aggregate
    slug_counts/unmapped_codes from scratch. This is the old run_sweep
    behavior, kept as an explicit on-demand op (`--rebuild-manifest`) rather
    than something every run pays for — see Finding 3 in
    audit_agy_2026-09-21.md.
    """
    marker_days = list_sweep_done(s3)
    manifest: dict = {"slug_counts": {}, "unmapped_codes": {}}

    for day_str in sorted(marker_days):
        key = f"{SWEEP_DONE_PREFIX}{day_str}.json"
        try:
            resp = s3.get_object(Bucket=BUCKET, Key=key)
            marker = json.loads(resp["Body"].read())
        except Exception as e:
            log.warning("  Could not read marker %s: %s", key, e)
            continue
        _fold_sweep_day_into_manifest(manifest, day_str, marker.get("slugs", {}), marker.get("unmapped", {}))

    _write_sweep_manifest(s3, manifest, start, end, len(marker_days), 0)
    log.info("Rebuilt sweep manifest from %d markers", len(marker_days))
    return manifest


def run_sweep(s3, start: date, end: date, delay: float, dry_run: bool) -> dict:
    """Sweep every day in [start, end] not already done, newest -> oldest.

    Does not consult slug_start() and has no empty-day bailout (unlike
    fetch_type) — sweep mode is a flat scan over the whole range.

    Manifest aggregation is an O(1)-GET rolling fold (read once at start,
    fold in each day as it completes, write at the end and every 50 days as
    a checkpoint) rather than re-reading every _done/ marker on every run —
    use --rebuild-manifest / rebuild_sweep_manifest() to force a full rescan.
    """
    done = list_sweep_done(s3)
    # days_done is always derived as this count (from the _done/ listing at
    # the start of the run) plus the days this run itself completes — both
    # the periodic checkpoint write and the final write below use this same
    # `days_done_before_run + days_done` formula, so there is no drift
    # between them. If the true count ever needs re-deriving from scratch
    # (e.g. markers were manually added/removed), --rebuild-manifest /
    # rebuild_sweep_manifest() is the authoritative recount, not this value.
    days_done_before_run = len(done)
    days: list[date] = []
    current = start
    while current <= end:
        if str(current) not in done:
            days.append(current)
        current += timedelta(days=1)
    days.reverse()  # newest -> oldest

    log.info("[sweep] %d/%d days needed (%s to %s)", len(days), (end - start).days + 1, start, end)

    days_done = 0
    days_skipped = 0
    manifest = None if dry_run else _load_sweep_manifest(s3)

    # Slugs the manifest already knows about (from this or prior runs) but
    # that may no longer be in SERVICE_TYPES/CODE_TO_SLUGS — union these into
    # each day's pre-write cleanup so orphans for a removed slug still get
    # deleted (see Finding 5, audit_deepseek_2026-09-21.md).
    extra_slugs = manifest["slug_counts"].keys() if manifest else ()

    for i, day in enumerate(days):
        if not dry_run:
            wait_if_paused(s3)

        result = sweep_day(s3, day, delay, dry_run, extra_slugs)
        if result["status"] == "done":
            days_done += 1
            log.info("  [sweep] %s: %d records, %d pages (%d/%d)",
                      day, result.get("records", 0), result.get("pages", 0), i + 1, len(days))
            if not dry_run:
                _fold_sweep_day_into_manifest(
                    manifest, str(day), result.get("slugs", {}), result.get("unmapped_codes", {})
                )
        else:
            days_skipped += 1
            log.warning("  [sweep] %s: skipped (%d/%d)", day, i + 1, len(days))

        if i > 0 and i % 50 == 0:
            log.info("[sweep] PROGRESS: %d/%d days, %d done, %d skipped", i, len(days), days_done, days_skipped)
            if not dry_run:
                _write_sweep_manifest(s3, manifest, start, end, days_done_before_run + days_done, days_skipped)

        if i < len(days) - 1:
            time.sleep(delay)

    stats = {
        "days_needed": len(days),
        "days_done": days_done,
        "days_skipped_this_run": days_skipped,
    }

    if dry_run:
        return stats

    _write_sweep_manifest(s3, manifest, start, end, days_done_before_run + days_done, days_skipped)

    return stats


# --- Updates mode ---


def _updated_at(record: dict) -> datetime:
    """updated_datetime as an aware datetime; missing or unparsable sorts oldest."""
    try:
        parsed = datetime.fromisoformat(str(record.get("updated_datetime")).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def newest_by_id(records: Iterable[dict]) -> list[dict]:
    """One record per service_request_id, newest updated_datetime wins (ties: later one)."""
    newest: dict[str, dict] = {}
    for record in records:
        ticket_id = str(record.get("service_request_id") or "")
        if not ticket_id:
            continue
        if ticket_id not in newest or _updated_at(record) >= _updated_at(newest[ticket_id]):
            newest[ticket_id] = record
    return list(newest.values())


def _read_json_or_none(s3, key: str):
    """None only when the object does not exist. Any other problem raises, so an
    unreadable object is never mistaken for a missing one and overwritten."""
    try:
        resp = s3.get_object(Bucket=BUCKET, Key=key)
    except Exception as e:
        if _is_not_found(e):
            return None
        raise
    return json.loads(resp["Body"].read())


STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _parse_time(text: str) -> datetime:
    """An ISO time that carries an offset; raises ValueError otherwise."""
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"time without an offset: {text}")
    return parsed.astimezone(timezone.utc)


def _is_condition_failed(e: Exception) -> bool:
    response = getattr(e, "response", None) or {}
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = response.get("Error", {}).get("Code")
    return status in (409, 412) or code in ("PreconditionFailed", "ConditionalRequestConflict")


class LockHeld(Exception):
    pass


class UpdatesLock:
    """One updates or backfill run at a time.

    Every write of the lock object is conditional (create-if-absent, or
    replace-only-this-version), so two runs cannot both get it. It is never
    deleted: the owner releases it by writing an already-expired time.
    """

    def __init__(self, s3):
        self.s3 = s3
        self.owner = uuid.uuid4().hex
        self.etag = ""

    def _write(self, lifetime: timedelta, **condition) -> None:
        body = json.dumps({
            "owner": self.owner,
            "expires": (datetime.now(timezone.utc) + lifetime).isoformat(),
        }).encode("utf-8")
        response = self.s3.put_object(
            Bucket=BUCKET, Key=UPDATES_LOCK_KEY, Body=body, ContentType="application/json", **condition
        )
        self.etag = response["ETag"]

    def __enter__(self):
        try:
            current = self.s3.get_object(Bucket=BUCKET, Key=UPDATES_LOCK_KEY)
        except Exception as e:
            if not _is_not_found(e):
                raise
            condition = {"IfNoneMatch": "*"}
        else:
            try:
                expires = _parse_time(json.loads(current["Body"].read())["expires"])
            except Exception:
                expires = current["LastModified"] + UPDATES_LOCK_LIFETIME
            if expires > datetime.now(timezone.utc):
                raise LockHeld(f"another updates or backfill run holds the lock until {expires.isoformat()}")
            condition = {"IfMatch": current["ETag"]}
        try:
            self._write(UPDATES_LOCK_LIFETIME, **condition)
        except Exception as e:
            if _is_condition_failed(e):
                raise LockHeld("another run took the lock first") from e
            raise
        return self

    def renew(self) -> None:
        """Extend the lock; raises if another run has taken it since."""
        self._write(UPDATES_LOCK_LIFETIME, IfMatch=self.etag)

    def __exit__(self, *_exc):
        try:
            self._write(timedelta(0), IfMatch=self.etag)
        except Exception as e:
            log.warning("Could not release the updates lock: %s (it expires by itself)", e)


class UpdatesReader:
    """Reads tickets by update time, one request per slice of time.

    A slice is accepted only when it returns fewer than 100 tickets, so that one
    response is the whole slice and no page can shift. The API includes
    updated_after and excludes updated_before, so neighbouring slices share their
    edge and leave no gap.
    """

    def __init__(self, delay: float, lock: UpdatesLock, before_request=None):
        self.delay = delay
        self.lock = lock
        self.before_request = before_request
        self.requests = 0

    def read(self, start: datetime, end: datetime) -> list[dict]:
        """Every ticket with start <= updated_datetime < end; raises on any doubt."""
        records: list[dict] = []
        width = timedelta(hours=1)
        cursor = start
        while cursor < end:
            upper = min(cursor + width, end)
            batch = self._request(cursor, upper)
            seconds = int((upper - cursor).total_seconds())
            if len(batch) >= 100:
                if seconds <= 1:
                    raise RuntimeError(f"100 or more tickets updated at {cursor.strftime(STAMP)}; cannot split")
                width = timedelta(seconds=seconds // 2)
                continue
            records.extend(batch)
            cursor = upper
            # Aim the next slice at about 70 tickets, growing at most four times.
            wanted = seconds * min(4.0, 70 / max(len(batch), 1))
            width = min(timedelta(seconds=max(1, int(wanted))), UPDATES_MAX_SLICE)
        return records

    def _request(self, after: datetime, before: datetime) -> list[dict]:
        params = urllib.parse.urlencode({
            "updated_after": after.strftime(STAMP),
            "updated_before": before.strftime(STAMP),
            "per_page": 100,
            "page": 1,
        })
        url = f"{OPEN311_BASE}/requests.json?{params}"
        for _attempt in range(MAX_RETRIES):
            if self.requests:
                time.sleep(self.delay)
            if self.before_request:
                self.before_request()
            self.lock.renew()
            self.requests += 1
            data, retry_after = _do_request(url)
            if data is not None:
                return _checked_page(data)
            wait = min(retry_after or 60, MAX_DELAY)
            log.info("  RATE LIMITED, waiting %ds", wait)
            time.sleep(wait)
        raise RuntimeError(f"gave up after {MAX_RETRIES} rate-limit retries")


def _checked_page(data) -> list[dict]:
    if not isinstance(data, list):
        raise ValueError(f"API did not return a list: {str(data)[:200]}")
    for record in data:
        if not isinstance(record, dict) or not record.get("service_request_id"):
            raise ValueError(f"API returned a ticket without an id: {str(record)[:200]}")
        _parse_time(str(record.get("updated_datetime")))
    return data


def _publish(s3, key: str, records: list[dict]) -> None:
    """Write a new file, never replacing one, and confirm it reads back."""
    body = json.dumps(records, separators=(",", ":")).encode("utf-8")
    s3.put_object(
        Bucket=BUCKET, Key=key, Body=body, ContentType="application/json",
        Metadata={"record-count": str(len(records))}, IfNoneMatch="*",
    )
    if _read_json_or_none(s3, key) != records:
        raise RuntimeError(f"{key} did not read back as written")


def _put_state(s3, key: str, value: dict) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(value).encode("utf-8"),
                  ContentType="application/json")
    if _read_json_or_none(s3, key) != value:
        raise RuntimeError(f"{key} did not read back as written")


def run_updates(s3, delay: float, dry_run: bool = False, now: datetime | None = None,
                yield_to_pause: bool = True) -> bool:
    """Save every ticket updated since the last good run. True on success.

    All or nothing: the new file is written only after the whole window has been
    read, and the marker moves only after that file has been read back. Waits while the daily job's pause key is set, unless this run set it
    itself (yield_to_pause=False).
    """
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    try:
        if dry_run:
            log.info("[updates] dry run: nothing requested or written")
            return True
        with UpdatesLock(s3) as lock:
            marker = _read_json_or_none(s3, UPDATES_MARKER_KEY)
            if marker is None:
                after = now - UPDATES_FIRST_LOOKBACK
            else:
                after = _parse_time(marker["updated_before"]) - UPDATES_OVERLAP
            log.info("[updates] %s to %s", after.strftime(STAMP), now.strftime(STAMP))
            reader = UpdatesReader(delay, lock, before_request=(lambda: wait_if_paused(s3)) if yield_to_pause else None)
            records = newest_by_id(reader.read(after, now))
            lock.renew()
            if records:
                key = f"{UPDATES_PREFIX}{now:%Y%m%dT%H%M%SZ}-{lock.owner[:8]}.json"
                _publish(s3, key, records)
                log.info("[updates] saved %s (%d tickets, %d requests)", key, len(records), reader.requests)
            lock.renew()
            _put_state(s3, UPDATES_MARKER_KEY, {"updated_before": now.strftime(STAMP)})
    except Exception as e:
        log.error("[updates] failed: %s (last-good marker not advanced)", e)
        return False
    return True


def _backfill_window(s3, days: int, now: datetime) -> tuple[datetime, datetime, datetime]:
    """(start, cursor, end): the unfinished run's window, else a new one."""
    try:
        state = _read_json_or_none(s3, UPDATES_CHECKPOINT_KEY)
        if state and state["days"] == days:
            start, through, end = (_parse_time(state[k]) for k in ("start", "through", "end"))
            done = state["done"]
            if not (start <= through <= end and done is (through == end)):
                raise ValueError(f"inconsistent: {state}")
            if not done:
                return start, through, end
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
        log.warning("[backfill] unreadable checkpoint (%s); starting over", e)
    return now - timedelta(days=days), now - timedelta(days=days), now


def run_updates_backfill(s3, days: int, delay: float, dry_run: bool = False,
                         now: datetime | None = None) -> bool:
    """Save every ticket updated in the last `days` days, whenever it was created.

    Walks update time a day at a time, oldest first. Each finished day is saved
    and checkpointed, so an interrupted run resumes. True when all are done.
    """
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    try:
        if dry_run:
            log.info("[backfill] dry run: nothing requested or written")
            return True
        with UpdatesLock(s3) as lock:
            start, cursor, end = _backfill_window(s3, days, now)
            reader = UpdatesReader(delay, lock, before_request=lambda: wait_if_paused(s3))
            while cursor < end:
                upper = min(cursor + timedelta(days=1), end)
                records = newest_by_id(reader.read(cursor, upper))
                lock.renew()
                if records:
                    key = (f"{UPDATES_BACKFILL_PREFIX}{now:%Y%m%dT%H%M%SZ}-{lock.owner[:8]}"
                           f"-from-{cursor:%Y%m%dT%H%M%SZ}.json")
                    _publish(s3, key, records)
                lock.renew()
                _put_state(s3, UPDATES_CHECKPOINT_KEY, {
                    "days": days, "start": start.strftime(STAMP), "through": upper.strftime(STAMP),
                    "end": end.strftime(STAMP), "done": upper >= end,
                })
                log.info("[backfill] through %s: %d tickets", upper.strftime(STAMP), len(records))
                cursor = upper
            # Changes made after `end` are the daily run's. Without a marker, or with
            # one inside this window, move it here so that run starts from here.
            marker = _read_json_or_none(s3, UPDATES_MARKER_KEY)
            if marker is None or start <= _parse_time(marker["updated_before"]) < end:
                _put_state(s3, UPDATES_MARKER_KEY, {"updated_before": end.strftime(STAMP)})
    except Exception as e:
        log.error("[backfill] stopped: %s (run again to resume)", e)
        return False
    return True


def _write_pause(s3) -> bool:
    """Ask a concurrent --sweep or backfill to yield the shared request budget.
    A failure is logged, not fatal."""
    try:
        pause_body = json.dumps({
            "set_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "ttl_seconds": PAUSE_TTL_SECONDS,
        }).encode("utf-8")
        s3.put_object(Bucket=BUCKET, Key=SWEEP_PAUSE_KEY, Body=pause_body, ContentType="application/json")
        return True
    except Exception as e:
        log.warning("Could not write sweep pause object: %s (continuing anyway)", e)
        return False


def _clear_pause(s3) -> None:
    try:
        s3.delete_object(Bucket=BUCKET, Key=SWEEP_PAUSE_KEY)
    except Exception as e:
        log.warning("Could not delete sweep pause object: %s", e)


def summarize_stats(all_stats: list[dict]) -> dict:
    """Aggregate per-type stats, tolerating slugs that errored out.

    An errored slug's stats dict is only {"slug", "name", "error"} — no
    "fetched"/"skipped" keys — so this uses .get() with defaults rather than
    indexing directly.
    """
    return {
        "total_fetched": sum(s.get("fetched", 0) for s in all_stats),
        "total_skipped": sum(s.get("skipped", 0) for s in all_stats),
        "errored": sum(1 for s in all_stats if "error" in s),
    }


def main():
    parser = argparse.ArgumentParser(description="Fetch Boston Open311 tickets to S3")
    parser.add_argument("--start", default=START_DATE, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", default=None, help="End date (default: yesterday)")
    parser.add_argument("--type", default=None, help="Slug of a single type to fetch (e.g. 'needles', 'other')")
    parser.add_argument("--dry-run", action="store_true", help="Show plan without fetching")
    parser.add_argument("--delay", type=float, default=DELAY,
                        help="Delay between requests in seconds (default: 7.0). "
                             "Backfill sweeps should use --delay 10 to leave headroom "
                             "under the shared 10 req/min budget (the daily job also "
                             "draws from it).")
    parser.add_argument("--verify", action="store_true", help="Verify existing scraped data integrity")
    parser.add_argument("--sample", type=float, default=None,
                        help="Sample rate for verify mode (0.0-1.0, e.g. 0.1 for 10%%)")
    parser.add_argument("--full", action="store_true", help="Full verify (check every day)")
    parser.add_argument("--sweep", action="store_true",
                        help="Sweep mode: one date-range query per day with no service_code, "
                             "so every service type is returned. Stages to open311/_sweep/ "
                             "(never canonical open311/{slug}/ paths). Ignores --type.")
    parser.add_argument("--rebuild-manifest", action="store_true",
                        help="With --sweep: rebuild the sweep manifest from a full scan of "
                             "every _done/ marker instead of running the sweep. On-demand "
                             "only — normal sweep runs fold the manifest incrementally.")
    parser.add_argument("--coordinate-sweep", action="store_true",
                        help="Per-type/daily mode only: write the sweep pause object before "
                             "this run and delete it after, so a concurrent --sweep backfill "
                             "yields the shared rate-limit budget. Off by default so a normal "
                             "per-type run never touches the pause key; Railway's daily cron "
                             "should add this flag once the backfill sweep starts running.")
    parser.add_argument("--updates", action="store_true",
                        help="Save tickets updated since the last good run to open311/_updates/")
    parser.add_argument("--updates-backfill", type=int, nargs="?", const=90, default=None, metavar="DAYS",
                        help="Save tickets updated in the last DAYS days (default 90) to open311/_updates/")
    args = parser.parse_args()

    updates_mode = args.updates or args.updates_backfill is not None
    other_mode = args.sweep or args.verify or args.type
    if updates_mode and (other_mode or (args.updates and args.updates_backfill is not None)):
        parser.error("--updates and --updates-backfill run alone")

    if not BUCKET:
        log.error("BUCKET env var not set. Need S3/Tigris credentials.")
        sys.exit(1)

    s3 = get_s3_client()

    if args.updates:
        paused = args.coordinate_sweep and not args.dry_run and _write_pause(s3)
        try:
            ok = run_updates(s3, args.delay, args.dry_run, yield_to_pause=not paused)
        finally:
            if paused:
                _clear_pause(s3)
        if not ok:
            sys.exit(1)
        return
    if args.updates_backfill is not None:
        if not run_updates_backfill(s3, args.updates_backfill, args.delay, args.dry_run):
            sys.exit(1)
        return

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end) if args.end else date.today() - timedelta(days=1)

    log.info("Date range: %s to %s", start, end)

    # --- Sweep mode ---
    if args.sweep:
        if args.rebuild_manifest:
            log.info("Rebuilding sweep manifest from full _done/ scan (ignoring --type)")
            rebuild_sweep_manifest(s3, start, end)
        else:
            log.info("Sweep mode (ignoring --type)")
            run_sweep(s3, start, end, args.delay, args.dry_run)
        return

    # Determine which types to fetch
    if args.type:
        if args.type not in SERVICE_TYPES:
            log.error("Unknown type: %s (available: %s)", args.type, ", ".join(SERVICE_TYPES.keys()))
            sys.exit(1)
        types_to_fetch = {args.type: SERVICE_TYPES[args.type]}
    else:
        types_to_fetch = SERVICE_TYPES

    log.info("Types: %s", ", ".join(types_to_fetch.keys()))

    # --- Verify mode ---
    if args.verify:
        if args.sample is not None:
            sample_rate = max(0.0, min(1.0, args.sample))
        elif args.full:
            sample_rate = 1.0
        else:
            sample_rate = 1.0  # default to full on first run
        run_verify(s3, types_to_fetch, start, end, args.delay, sample_rate)
        return

    # --- Normal fetch mode ---
    # Signal the concurrent backfill sweep to pause for the duration of this
    # run — both jobs share one unauthenticated 10 req/min budget. Only done
    # when explicitly requested via --coordinate-sweep: a plain per-type run
    # (the common case today, before the backfill sweep is in play) must not
    # add S3 put/delete calls or new failure paths to the daily job. A
    # failure to write/delete the pause object is logged, not fatal.
    pause_written = args.coordinate_sweep and not args.dry_run and _write_pause(s3)

    try:
        all_stats = []
        for slug, (service_code, name) in types_to_fetch.items():
            try:
                stats = fetch_type(s3, slug, service_code, name, start, end, args.delay, args.dry_run)
                all_stats.append(stats)
            except Exception as e:
                log.error("[%s] FATAL: %s — skipping to next type", slug, e)
                all_stats.append({"slug": slug, "name": name, "error": str(e)})

        summary = summarize_stats(all_stats)

        # Write manifest
        manifest = {
            "last_run": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "date_range": {"start": str(start), "end": str(end)},
            "types": all_stats,
            "errored": summary["errored"],
        }
        key = "open311/manifest.json"
        body = json.dumps(manifest, indent=2, default=str)
        s3.put_object(Bucket=BUCKET, Key=key, Body=body.encode("utf-8"), ContentType="application/json")

        log.info("Done. %d records fetched across %d types, %d days skipped, %d types errored.",
                 summary["total_fetched"], len(all_stats), summary["total_skipped"], summary["errored"])
    finally:
        if pause_written:
            _clear_pause(s3)


if __name__ == "__main__":
    main()
