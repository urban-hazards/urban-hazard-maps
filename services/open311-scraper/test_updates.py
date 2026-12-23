"""Tests for --updates and --updates-backfill (fakes only, no network)."""

import hashlib
import json
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fetch
import pytest
from test_sweep import FakeS3 as _SweepFakeS3

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
ORIGINAL_KEY = "open311/needles/2026-11-22.json"
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class Precondition(Exception):
    response = {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}


class FakeS3(_SweepFakeS3):
    """Adds ETags and the If-Match / If-None-Match conditions of PutObject."""

    def _put_object(self, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **kwargs):
        if IfNoneMatch == "*" and Key in self.objects:
            raise Precondition()
        if IfMatch is not None and (Key not in self.objects or self._etag(Key) != IfMatch):
            raise Precondition()
        super()._put_object(Bucket, Key, Body, **kwargs)
        return {"ETag": self._etag(Key)}

    def _etag(self, key):
        obj = self.objects[key]
        return hashlib.md5(obj["Body"] + str(obj["LastModified"]).encode()).hexdigest()

    def _get_object(self, Bucket, Key):
        response = super()._get_object(Bucket, Key)
        response["ETag"] = self._etag(Key)
        return response


class FakeCity:
    """Fake API: updated_datetime in [after, before), newest first, 100 per page.

    `hooks[n]` runs just before request number n (1-based) is answered.
    """

    def __init__(self, tickets=()):
        self.tickets = {t["service_request_id"]: t for t in tickets}
        self.calls: list[dict[str, str]] = []
        self.hooks = {}
        self.fail_on: set[int] = set()

    def __call__(self, url):
        query = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        self.calls.append(query)
        number = len(self.calls)
        if number in self.hooks:
            self.hooks[number](self)
        if number in self.fail_on:
            raise OSError("boom")
        after, before = (_when(query[k]) for k in ("updated_after", "updated_before"))
        matching = sorted(
            (t for t in self.tickets.values() if after <= _when(t["updated_datetime"]) < before),
            key=lambda t: (t["updated_datetime"], t["service_request_id"]),
            reverse=True,
        )
        first = (int(query["page"]) - 1) * 100
        return [dict(t) for t in matching[first:first + 100]], None


def _when(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _ticket(i, updated=None, status="open"):
    updated = updated or (NOW - timedelta(hours=3)).strftime(STAMP)
    return {"service_request_id": str(i), "updated_datetime": updated, "status": status}


def _spread(count, newest_hours_ago=1, every_seconds=60):
    """`count` tickets, one every `every_seconds` going back from NOW."""
    newest = NOW - timedelta(hours=newest_hours_ago)
    return [
        _ticket(n, (newest - timedelta(seconds=n * every_seconds)).strftime(STAMP))
        for n in range(count)
    ]


def _is_data_key(key):
    return key.startswith(fetch.UPDATES_PREFIX) and not key.rsplit("/", 1)[1].startswith("_")


def _data(s3):
    return {k: s3.objects[k]["Body"] for k in s3.objects if _is_data_key(k)}


def _saved(s3):
    """Every ticket held in a readable update file, newest version wins."""
    found = []
    for body in _data(s3).values():
        try:
            found.extend(json.loads(body))
        except ValueError:
            continue
    return {r["service_request_id"]: r for r in fetch.newest_by_id(found)}


def _put_json(s3, key, value):
    s3.put_object(Bucket="b", Key=key, Body=json.dumps(value).encode())


def _marker(s3, through):
    _put_json(s3, fetch.UPDATES_MARKER_KEY, {"updated_before": through})


def _marker_value(s3):
    if fetch.UPDATES_MARKER_KEY not in s3.objects:
        return None
    return json.loads(s3.objects[fetch.UPDATES_MARKER_KEY]["Body"])["updated_before"]


def _run(s3, city, now=NOW):
    with patch("fetch._do_request", new=city), patch("time.sleep"):
        return fetch.run_updates(s3, delay=0.0, now=now)


def _backfill(s3, city, days=3, now=NOW):
    with patch("fetch._do_request", new=city), patch("time.sleep"):
        return fetch.run_updates_backfill(s3, days, delay=0.0, now=now)


# --- completeness ---


def test_busy_window_is_split_into_single_requests_with_no_gap():
    s3, city = FakeS3(), FakeCity(_spread(950))
    assert _run(s3, city)
    assert len(_saved(s3)) == 950
    assert {c["page"] for c in city.calls} == {"1"}
    assert all("service_code" not in c and "start_date" not in c for c in city.calls)


def test_tickets_on_slice_edges_are_kept():
    on_edges = [_ticket(h, (NOW - timedelta(hours=h)).strftime(STAMP)) for h in range(1, 49)]
    s3 = FakeS3()
    assert _run(s3, FakeCity(on_edges))
    assert len(_saved(s3)) == 48


@pytest.mark.parametrize("mover", [0, 150, 500, 850])
def test_tickets_moving_during_the_read_lose_no_other_ticket(mover):
    """Each request moves one more ticket to "now", past the fixed end."""
    city = FakeCity(_spread(950, every_seconds=90))
    moved = []

    def move(api):
        ticket_id = str(mover + len(moved))
        if ticket_id in api.tickets:
            moved.append(ticket_id)
            api.tickets[ticket_id] = _ticket(ticket_id, NOW.strftime(STAMP), "closed")

    city.hooks = {n: move for n in range(2, 100)}
    s3 = FakeS3()
    assert _run(s3, city)
    assert set(city.tickets) - set(_saved(s3)) <= set(moved)
    city.hooks = {}
    assert _run(s3, city, now=NOW + timedelta(days=1))
    assert set(_saved(s3)) == set(city.tickets)


def test_two_reads_could_both_skip_the_same_ticket():
    """Audit counterexample: one ticket leaves during a first read, 100 during a second."""
    city = FakeCity(_spread(301))
    moved = []

    def move(*ids):
        def hook(api):
            for i in ids:
                moved.append(str(i))
                api.tickets[str(i)] = _ticket(i, NOW.strftime(STAMP), "closed")

        return hook

    city.hooks = {3: move(0), 6: move(*range(1, 101))}
    s3 = FakeS3()
    assert _run(s3, city)
    assert set(city.tickets) - set(_saved(s3)) <= set(moved)


def test_more_than_100_in_one_second_fails_and_saves_nothing():
    second = (NOW - timedelta(hours=2)).strftime(STAMP)
    s3 = FakeS3()
    _marker(s3, "2026-12-22T00:00:00Z")
    assert not _run(s3, FakeCity([_ticket(i, second) for i in range(130)]))
    assert _data(s3) == {}
    assert _marker_value(s3) == "2026-12-22T00:00:00Z"


def test_failure_mid_read_saves_nothing_and_leaves_marker():
    s3, city = FakeS3(), FakeCity(_spread(950))
    city.fail_on = {5}
    _marker(s3, "2026-12-22T00:00:00Z")
    assert not _run(s3, city)
    assert _data(s3) == {}
    assert _marker_value(s3) == "2026-12-22T00:00:00Z"


@pytest.mark.parametrize("page", [
    {},
    {"code": 400, "description": "bad"},
    ["text"],
    [{"updated_datetime": "2026-12-22T01:00:00Z"}],
    [{"service_request_id": "1"}],
    [{"service_request_id": "1", "updated_datetime": "yesterday"}],
    [{"service_request_id": "1", "updated_datetime": "2026-12-22T01:00:00"}],
])
def test_malformed_page_fails_without_saving(page):
    s3 = FakeS3()
    assert not _run(s3, lambda url: (page, None))
    assert _data(s3) == {}
    assert _marker_value(s3) is None


def test_offsets_are_compared_as_times_not_text():
    older = _ticket(1, "2026-12-22T01:00:00+00:00", "open")
    newer = _ticket(1, "2026-12-21T23:00:00-05:00", "closed")  # 04:00Z
    assert fetch.newest_by_id([newer, older])[0]["status"] == "closed"


# --- windows ---


def test_window_runs_from_last_good_run_with_overlap():
    s3, city = FakeS3(), FakeCity()
    _marker(s3, "2026-12-15T06:00:00Z")
    assert _run(s3, city)
    assert city.calls[0]["updated_after"] == "2026-12-14T06:00:00Z"
    assert city.calls[-1]["updated_before"] == "2026-12-22T12:00:00Z"
    assert _marker_value(s3) == "2026-12-22T12:00:00Z"


def test_first_run_looks_back_48_hours():
    s3, city = FakeS3(), FakeCity()
    assert _run(s3, city)
    assert city.calls[0]["updated_after"] == "2026-12-20T12:00:00Z"


def test_long_outage_never_asks_for_more_than_a_day():
    s3, city = FakeS3(), FakeCity()
    _marker(s3, "2026-06-01T00:00:00Z")
    assert _run(s3, city)
    assert max(_when(c["updated_before"]) - _when(c["updated_after"]) for c in city.calls) <= timedelta(days=1)


def test_ticket_closed_later_shows_the_new_status():
    s3, city = FakeS3(), FakeCity([_ticket(1)])
    assert _run(s3, city)
    city.tickets["1"] = _ticket(1, "2026-12-23T09:00:00Z", "closed")
    assert _run(s3, city, now=NOW + timedelta(days=1))
    assert _saved(s3)["1"]["status"] == "closed"


# --- publishing ---


def test_every_run_writes_a_new_file_and_leaves_earlier_ones_alone():
    s3 = FakeS3()
    assert _run(s3, FakeCity([_ticket(1)]))
    first = _data(s3)
    assert _run(s3, FakeCity([_ticket(2)]))
    assert len(_data(s3)) == 2
    assert first.items() <= _data(s3).items()


def test_bad_read_back_keeps_marker_and_earlier_files_and_the_next_run_recovers():
    s3 = FakeS3()
    assert _run(s3, FakeCity([_ticket(1)]))
    first = _data(s3)
    real = s3.put_object.side_effect

    def truncating(**kwargs):
        if _is_data_key(kwargs["Key"]):
            kwargs["Body"] = kwargs["Body"][:-5]
        return real(**kwargs)

    s3.put_object.side_effect = truncating
    later = NOW + timedelta(hours=1)
    assert not _run(s3, FakeCity([_ticket(2)]), now=later)
    assert _marker_value(s3) == "2026-12-22T12:00:00Z"
    assert first.items() <= _data(s3).items()
    s3.put_object.side_effect = real
    assert _run(s3, FakeCity([_ticket(2)]), now=later)
    assert set(_saved(s3)) == {"1", "2"}


def test_crash_between_save_and_marker_loses_nothing():
    s3 = FakeS3()
    _marker(s3, "2026-12-22T00:00:00Z")
    real = s3.put_object.side_effect

    def crash_on_marker(**kwargs):
        if kwargs["Key"] == fetch.UPDATES_MARKER_KEY:
            raise KeyboardInterrupt
        return real(**kwargs)

    s3.put_object.side_effect = crash_on_marker
    with pytest.raises(KeyboardInterrupt):
        _run(s3, FakeCity([_ticket(1)]))
    s3.put_object.side_effect = real
    assert _marker_value(s3) == "2026-12-22T00:00:00Z"
    assert _run(s3, FakeCity([_ticket(1), _ticket(2)]))
    assert set(_saved(s3)) == {"1", "2"}


def test_unreadable_marker_stops_the_run():
    s3, city = FakeS3(), FakeCity()
    s3.put_object(Bucket="b", Key=fetch.UPDATES_MARKER_KEY, Body=b"{not json")
    assert not _run(s3, city)
    assert city.calls == []


# --- lock ---


def test_second_run_is_refused_while_the_first_holds_the_lock(caplog):
    s3, city, other = FakeS3(), FakeCity([_ticket(1)]), FakeCity([_ticket(2)])
    inner = []

    def overlap(_api):
        with patch("fetch._do_request", new=other):
            inner.append(fetch.run_updates(s3, delay=0.0, now=NOW))
            inner.append(fetch.run_updates_backfill(s3, 3, delay=0.0, now=NOW))

    city.hooks = {1: overlap}
    assert _run(s3, city)
    assert inner == [False, False]
    assert other.calls == []
    assert "lock" in caplog.text
    assert _run(s3, FakeCity()), "the lock is released afterwards"


def test_lock_is_released_after_a_failed_run():
    s3, city = FakeS3(), FakeCity([_ticket(1)])
    city.fail_on = {1}
    assert not _run(s3, city)
    assert _run(s3, FakeCity([_ticket(1)]))


def _lock(s3, expires):
    _put_json(s3, fetch.UPDATES_LOCK_KEY, {"owner": "someone-else", "expires": expires.isoformat()})


def test_expired_lock_is_taken_over():
    s3 = FakeS3()
    _lock(s3, datetime.now(timezone.utc) - timedelta(minutes=1))
    assert _run(s3, FakeCity([_ticket(1)]))


def test_live_lock_of_another_run_is_left_alone():
    s3, city = FakeS3(), FakeCity([_ticket(1)])
    _lock(s3, datetime.now(timezone.utc) + timedelta(minutes=10))
    body = s3.objects[fetch.UPDATES_LOCK_KEY]["Body"]
    assert not _run(s3, city)
    assert city.calls == []
    assert s3.objects[fetch.UPDATES_LOCK_KEY]["Body"] == body


def test_run_that_loses_its_lock_saves_nothing_and_leaves_the_new_owner():
    s3, city = FakeS3(), FakeCity([_ticket(1)])
    city.hooks = {1: lambda _api: _lock(s3, datetime.now(timezone.utc) + timedelta(minutes=10))}
    assert not _run(s3, city)
    assert _data(s3) == {}
    assert _marker_value(s3) is None
    assert b"someone-else" in s3.objects[fetch.UPDATES_LOCK_KEY]["Body"]


# --- backfill by update time ---


def test_backfill_picks_up_old_tickets_updated_recently():
    old = {**_ticket("old", "2026-12-19T09:00:00Z"), "requested_datetime": "2023-02-01T00:00:00Z"}
    s3 = FakeS3()
    assert _backfill(s3, FakeCity([old]), days=5)
    assert set(_saved(s3)) == {"old"}


def test_backfill_resumes_from_its_checkpoint():
    s3 = FakeS3()
    city = FakeCity(_spread(3, every_seconds=86400))
    city.fail_on = {6}  # during the second day of the walk
    assert not _backfill(s3, city, days=10)
    city.fail_on = set()
    city.calls.clear()
    assert _backfill(s3, city, days=10, now=NOW + timedelta(hours=5))
    assert len(_saved(s3)) == 3
    assert city.calls[0]["updated_after"] == "2026-12-13T12:00:00Z", "first day not asked again"
    assert city.calls[-1]["updated_before"] == NOW.strftime(STAMP), "same window as before"


def test_backfill_ignores_an_existing_corrupt_file():
    s3 = FakeS3()
    s3.put_object(Bucket="b", Key=f"{fetch.UPDATES_BACKFILL_PREFIX}2026-12-21.json", Body=b"[{trunc")
    assert _backfill(s3, FakeCity([_ticket(1, "2026-12-21T09:00:00Z")]))
    assert set(_saved(s3)) == {"1"}


def test_backfill_starts_over_on_an_unreadable_checkpoint():
    s3 = FakeS3()
    s3.put_object(Bucket="b", Key=fetch.UPDATES_CHECKPOINT_KEY, Body=b"{trunc")
    assert _backfill(s3, FakeCity([_ticket(1, "2026-12-21T09:00:00Z")]))
    assert set(_saved(s3)) == {"1"}


def test_finished_backfill_sets_a_missing_marker_so_later_changes_are_not_lost():
    s3 = FakeS3()
    assert _backfill(s3, FakeCity())
    assert _marker_value(s3) == NOW.strftime(STAMP)


def test_backfill_leaves_a_marker_that_is_older_than_its_window():
    s3 = FakeS3()
    _marker(s3, "2026-01-01T00:00:00Z")
    assert _backfill(s3, FakeCity())
    assert _marker_value(s3) == "2026-01-01T00:00:00Z"


def test_backfill_checks_the_pause_key_before_every_request():
    s3, city = FakeS3(), FakeCity(_spread(400))
    with patch("fetch.wait_if_paused") as waited:
        assert _backfill(s3, city)
    assert waited.call_count == len(city.calls) > 3


def test_original_day_files_are_never_touched():
    s3 = FakeS3()
    original = json.dumps([_ticket(1)]).encode()
    s3.put_object(Bucket="b", Key=ORIGINAL_KEY, Body=original)
    s3.put_object.reset_mock()
    closed = _ticket(1, "2026-12-22T02:00:00Z", "closed")
    assert _run(s3, FakeCity([closed]))
    assert _backfill(s3, FakeCity([closed]))
    assert s3.objects[ORIGINAL_KEY]["Body"] == original
    assert all(c.kwargs["Key"].startswith(fetch.UPDATES_PREFIX) for c in s3.put_object.call_args_list)
    assert s3.delete_object.call_count == 0
    assert s3.delete_objects.call_count == 0


# --- command line ---


def _main(monkeypatch, s3, *argv):
    monkeypatch.setattr(fetch, "get_s3_client", lambda: s3)
    monkeypatch.setattr(fetch, "BUCKET", "test-bucket")
    monkeypatch.setattr(sys, "argv", ["fetch.py", *argv])
    fetch.main()


def test_cli_updates_exits_non_zero_on_failure(monkeypatch):
    with patch("fetch._do_request", side_effect=OSError("boom")), pytest.raises(SystemExit) as exc:
        _main(monkeypatch, FakeS3(), "--updates")
    assert exc.value.code == 1


def test_cli_updates_coordinate_flag_sets_and_clears_pause(monkeypatch):
    s3 = FakeS3()
    with patch("fetch._do_request", return_value=([], None)):
        _main(monkeypatch, s3, "--updates", "--coordinate-sweep")
    keys = [c.kwargs["Key"] for c in s3.put_object.call_args_list]
    assert keys[0] == fetch.SWEEP_PAUSE_KEY
    assert fetch.SWEEP_PAUSE_KEY not in s3.objects


def test_cli_backfill_defaults_to_90_days_and_yields_to_pause(monkeypatch):
    seen = []
    monkeypatch.setattr(fetch, "run_updates_backfill", lambda s3, days, delay, dry_run: seen.append(days) or True)
    _main(monkeypatch, FakeS3(), "--updates-backfill")
    assert seen == [90]


@pytest.mark.parametrize("mode", [["--sweep"], ["--verify"], ["--type", "other"]])
def test_cli_rejects_mixed_modes(monkeypatch, mode):
    s3 = FakeS3()
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, s3, "--updates", *mode)
    assert exc.value.code == 2
    assert s3.objects == {}


def test_cli_dry_run_requests_and_writes_nothing(monkeypatch):
    s3 = FakeS3()
    with patch("fetch._do_request") as req:
        _main(monkeypatch, s3, "--updates", "--dry-run")
        _main(monkeypatch, s3, "--updates-backfill", "--dry-run")
    req.assert_not_called()
    assert s3.objects == {}


# --- state checks ---


def _checkpoint(start, through, end, done):
    stamps = {k: v.strftime(STAMP) for k, v in (("start", start), ("through", through), ("end", end))}
    return {"days": 3, "done": done, **stamps}


@pytest.mark.parametrize("start_ago,through_ago,end_ago,done", [
    (72, 0, 0, False),   # at the end but not done
    (72, 24, 0, True),   # done short of the end
    (72, 96, 0, False),  # before the start
    (72, -24, 0, False),  # past the end
    (0, 0, 72, False),   # start after end
    (72, 24, 0, "no"),   # done is not a yes/no
])
def test_backfill_restarts_on_an_inconsistent_checkpoint(start_ago, through_ago, end_ago, done):
    s3, city = FakeS3(), FakeCity([_ticket(1, (NOW - timedelta(hours=60)).strftime(STAMP))])
    start, through, end = (NOW - timedelta(hours=h) for h in (start_ago, through_ago, end_ago))
    _put_json(s3, fetch.UPDATES_CHECKPOINT_KEY, _checkpoint(start, through, end, done))
    assert _backfill(s3, city)
    assert city.calls[0]["updated_after"] == (NOW - timedelta(days=3)).strftime(STAMP)
    assert set(_saved(s3)) == {"1"}


class _AltersState(FakeS3):
    """Stores something else than what was written under one key."""

    def __init__(self, key):
        super().__init__()
        self.altered = key

    def _put_object(self, Bucket, Key, Body, **kwargs):
        if Key == self.altered:
            Body = b'{"updated_before": "2000-01-01T00:00:00Z"}'
        return super()._put_object(Bucket, Key, Body, **kwargs)


def test_a_marker_that_does_not_read_back_fails_the_run():
    s3 = _AltersState(fetch.UPDATES_MARKER_KEY)
    assert not _run(s3, FakeCity())


def test_a_checkpoint_that_does_not_read_back_stops_the_backfill():
    s3, city = _AltersState(fetch.UPDATES_CHECKPOINT_KEY), FakeCity()
    assert not _backfill(s3, city)
    assert _marker_value(s3) is None
    assert all(_when(c["updated_before"]) <= NOW - timedelta(days=2) for c in city.calls)


def test_updates_checks_the_pause_key_before_every_request():
    s3, city = FakeS3(), FakeCity()
    with patch("fetch.wait_if_paused") as waited:
        assert _run(s3, city)
    assert city.calls
    assert waited.call_count == len(city.calls)


def test_parse_time_returns_utc():
    parsed = fetch._parse_time("2026-12-22T07:00:00-05:00")
    assert parsed.utcoffset() == timedelta(0)
    assert parsed.strftime(STAMP) == "2026-12-22T12:00:00Z"


def test_cli_updates_does_not_wait_on_its_own_pause(monkeypatch):
    def no_waiting(seconds):
        raise AssertionError(f"slept {seconds}s")

    monkeypatch.setattr("time.sleep", no_waiting)
    s3 = FakeS3()
    with patch("fetch._do_request", return_value=([], None)) as req:
        # A single request has no rate delay, so any sleep here is the pause wait.
        monkeypatch.setattr(fetch, "UPDATES_FIRST_LOOKBACK", timedelta(minutes=30))
        _main(monkeypatch, s3, "--updates", "--coordinate-sweep")
    assert req.call_count == 1
