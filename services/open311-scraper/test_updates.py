"""Tests for --updates and --updates-backfill (fakes only, no network)."""

import json
import sys
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import fetch
import pytest
from test_sweep import FakeS3 as _SweepFakeS3

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
DAY_KEY = f"{fetch.UPDATES_PREFIX}2026-12-22.json"
ORIGINAL_KEY = "open311/needles/2026-11-22.json"


class FakeS3(_SweepFakeS3):
    def get_paginator(self, _operation):
        objects = self.objects

        class _Paginator:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in objects if k.startswith(Prefix)]}

        return _Paginator()


def _ticket(i, updated="2026-12-22T01:00:00Z", status="open"):
    return {"service_request_id": str(i), "updated_datetime": updated, "status": status}


def _stored(s3, key):
    return {r["service_request_id"]: r for r in json.loads(s3.objects[key]["Body"])}


def _marker(s3, through):
    s3.put_object(Bucket="b", Key=fetch.UPDATES_MARKER_KEY, Body=json.dumps({"updated_before": through}).encode())


def _marker_value(s3):
    return json.loads(s3.objects[fetch.UPDATES_MARKER_KEY]["Body"])["updated_before"]


def _api(*passes):
    """Fake _do_request. Each argument is one full read: a list of pages."""
    responses = [(page, None) for read in passes for page in read]
    return patch("fetch._do_request", side_effect=responses)


def _run(s3, now=NOW):
    return fetch.run_updates(s3, delay=0.0, now=now)


def _window_of(call):
    query = urllib.parse.parse_qs(urllib.parse.urlparse(call.args[0]).query)
    return query["updated_after"][0], query["updated_before"][0], query


def test_window_runs_from_last_good_run_with_overlap_and_no_service_code():
    s3 = FakeS3()
    _marker(s3, "2026-12-21T06:00:00Z")
    with _api([[_ticket(1)]], [[_ticket(1)]]) as req:
        assert _run(s3)
    after, before, query = _window_of(req.call_args_list[0])
    assert (after, before) == ("2026-12-20T06:00:00Z", "2026-12-22T12:00:00Z")
    assert "service_code" not in query and "start_date" not in query
    assert _marker_value(s3) == "2026-12-22T12:00:00Z"


def test_missed_days_are_recovered():
    s3 = FakeS3()
    _marker(s3, "2026-12-15T06:00:00Z")
    with _api([[_ticket(1)]], [[_ticket(1)]]) as req:
        assert _run(s3)
    assert _window_of(req.call_args_list[0])[0] == "2026-12-14T06:00:00Z"


def test_first_run_looks_back_48_hours():
    s3 = FakeS3()
    with _api([[_ticket(1)]], [[_ticket(1)]]) as req:
        assert _run(s3)
    assert _window_of(req.call_args_list[0])[0] == "2026-12-20T12:00:00Z"


def test_failure_mid_read_saves_nothing_and_leaves_marker():
    s3 = FakeS3()
    _marker(s3, "2026-12-21T06:00:00Z")
    page1 = [_ticket(i) for i in range(100)]
    with patch("fetch._do_request", side_effect=[(page1, None), OSError("boom")]):
        assert not _run(s3)
    assert DAY_KEY not in s3.objects
    assert _marker_value(s3) == "2026-12-21T06:00:00Z"


def test_failure_on_second_read_saves_nothing():
    s3 = FakeS3()
    with patch("fetch._do_request", side_effect=[([_ticket(1)], None), OSError("boom")]):
        assert not _run(s3)
    assert s3.objects == {}


def test_error_object_instead_of_tickets_saves_nothing():
    s3 = FakeS3()
    with patch("fetch._do_request", side_effect=[({"code": 400, "description": "bad"}, None)]):
        assert not _run(s3)
    assert s3.objects == {}


def test_duplicate_across_pages_keeps_newest():
    s3 = FakeS3()
    page1 = [_ticket(i) for i in range(99)] + [_ticket("x", "2026-12-22T02:00:00Z", "closed")]
    page2 = [_ticket("x", "2026-12-21T02:00:00Z", "open")]
    with _api([page1, page2], [page1, page2]), patch("fetch.time.sleep"):
        assert _run(s3)
    stored = json.loads(s3.objects[DAY_KEY]["Body"])
    assert len(stored) == 100
    assert _stored(s3, DAY_KEY)["x"]["status"] == "closed"


def test_ticket_skipped_by_a_page_shift_is_found_by_the_second_read():
    s3 = FakeS3()
    with _api([[_ticket(1)]], [[_ticket(1), _ticket(2)]]):
        assert _run(s3)
    assert set(_stored(s3, DAY_KEY)) == {"1", "2"}


def test_same_day_rerun_keeps_earlier_tickets_and_takes_newer_status():
    s3 = FakeS3()
    first = [_ticket(1, "2026-12-22T01:00:00Z"), _ticket(2, "2026-12-22T01:00:00Z")]
    second = [_ticket(2, "2026-12-22T13:00:00Z", "closed")]
    with _api([first], [first], [second], [second]):
        assert _run(s3)
        assert _run(s3, NOW + timedelta(hours=2))
    stored = _stored(s3, DAY_KEY)
    assert set(stored) == {"1", "2"}
    assert stored["2"]["status"] == "closed"


def test_offsets_are_compared_as_times_not_text():
    older = _ticket(1, "2026-12-22T01:00:00+00:00", "open")
    newer = _ticket(1, "2026-12-21T23:00:00-05:00", "closed")  # 04:00Z
    assert fetch.newest_by_id([newer, older])[0]["status"] == "closed"


def test_unreadable_existing_day_file_is_not_overwritten():
    s3 = FakeS3()
    s3.put_object(Bucket="b", Key=DAY_KEY, Body=b"{not json")
    with _api([[_ticket(1)]], [[_ticket(1)]]):
        assert not _run(s3)
    assert s3.objects[DAY_KEY]["Body"] == b"{not json"
    assert fetch.UPDATES_MARKER_KEY not in s3.objects


def test_unreadable_marker_stops_the_run():
    s3 = FakeS3()
    s3.put_object(Bucket="b", Key=fetch.UPDATES_MARKER_KEY, Body=b"{not json")
    with patch("fetch._do_request") as req:
        assert not _run(s3)
    req.assert_not_called()


def test_marker_not_advanced_when_saved_file_does_not_read_back():
    s3 = FakeS3()
    _marker(s3, "2026-12-21T06:00:00Z")
    real_put = s3.put_object.side_effect

    def _truncate(Bucket, Key, Body, **kwargs):
        real_put(Bucket, Key, Body[:-1], **kwargs)

    s3.put_object.side_effect = _truncate
    with _api([[_ticket(1)]], [[_ticket(1)]]), patch("fetch.time.sleep"):
        assert not _run(s3)
    assert _marker_value(s3) == "2026-12-21T06:00:00Z"


def test_original_day_files_are_byte_identical_and_never_touched():
    s3 = FakeS3()
    original = json.dumps([_ticket(1, "2026-11-22T00:00:00Z")]).encode()
    s3.put_object(Bucket="b", Key=ORIGINAL_KEY, Body=original)
    s3.put_object.reset_mock()
    closed = [_ticket(1, "2026-12-22T01:00:00Z", "closed")]
    with _api([closed], [closed], [closed]):
        assert _run(s3)
        assert fetch.run_updates_backfill(s3, days=1, delay=0.0, today=date(2026, 12, 22))
    assert s3.objects[ORIGINAL_KEY]["Body"] == original
    touched = [c.kwargs["Key"] for c in s3.put_object.call_args_list]
    assert touched and all(k.startswith(fetch.UPDATES_PREFIX) for k in touched)
    s3.delete_object.assert_not_called()
    s3.delete_objects.assert_not_called()
    assert _stored(s3, DAY_KEY)["1"]["status"] == "closed"


# --- backfill ---


def _backfill(s3, days):
    with patch("fetch.time.sleep"):
        return fetch.run_updates_backfill(s3, days=days, delay=0.0, today=date(2026, 12, 22))


def _bkey(day):
    return f"{fetch.UPDATES_BACKFILL_PREFIX}{day}.json"


def test_backfill_stores_each_creation_day_newest_first_and_resumes():
    s3 = FakeS3()
    with patch("fetch._do_request", side_effect=[([_ticket(1)], None), OSError("boom"), ([_ticket(3)], None)]) as req:
        assert not _backfill(s3, 3)
    assert "2026-12-21T00" in urllib.parse.unquote(req.call_args_list[0].args[0])
    assert _bkey("2026-12-21") in s3.objects
    assert _bkey("2026-12-20") not in s3.objects
    assert _bkey("2026-12-19") in s3.objects

    with patch("fetch._do_request", side_effect=[([_ticket(2)], None)]) as req:
        assert _backfill(s3, 3)
    assert req.call_count == 1
    assert _bkey("2026-12-20") in s3.objects
    assert fetch.UPDATES_MARKER_KEY not in s3.objects


def test_backfill_saves_empty_days_so_they_are_not_asked_again():
    s3 = FakeS3()
    with patch("fetch._do_request", side_effect=[([], None)]):
        assert _backfill(s3, 1)
    assert json.loads(s3.objects[_bkey("2026-12-21")]["Body"]) == []


def test_backfill_refetches_a_day_whose_save_did_not_verify():
    s3 = FakeS3()
    real_put = s3.put_object.side_effect

    def _truncate(Bucket, Key, Body, **kwargs):
        real_put(Bucket, Key, Body[:-1], **kwargs)

    s3.put_object.side_effect = _truncate
    with patch("fetch._do_request", side_effect=[([_ticket(1)], None)]):
        assert not _backfill(s3, 1)
    assert _bkey("2026-12-21") not in s3.objects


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


def test_backfill_checks_pause_before_each_day():
    s3 = FakeS3()
    with patch("fetch._do_request", return_value=([], None)), patch("fetch.wait_if_paused") as wait:
        assert _backfill(s3, 2)
    assert wait.call_count == 2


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
