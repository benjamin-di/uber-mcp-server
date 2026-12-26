"""Tests for extracted booking_ledger.py and rollback-safe Reserve hardening."""

from __future__ import annotations

import copy
import errno
import json
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest
from fixtures import uber as fx

from uber_mcp import booking, fsio
from uber_mcp.booking import Ledger
from uber_mcp.errors import UberError

RESERVATION = "00000000-0000-4000-8000-0000000000e1"
JOB = "00000000-0000-4000-8000-0000000000e2"
TERMS = {"title": "Reservation terms", "content": "Example policy: cancellation is free until one hour before pickup."}


def raises(code: str, fn, *args, **kwargs) -> UberError:
    with pytest.raises(UberError) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == code
    return exc.value


@pytest.fixture
def reserve(booking_service, fake):
    when = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
    raw = {
        "reservationUUID": RESERVATION,
        "jobUUID": JOB,
        "reservationStatus": "CONFIRMED",
        "targetPickupTimeMS": when.timestamp() * 1000,
        "isUberReserve": True,
        "pickupTimeWithTimezone": {"isoString": when.isoformat(), "timezoneID": "Etc/UTC"},
        "pickupLocation": {"title": "Example Mall", "address": "1 Example Road", "latitude": 10, "longitude": 20},
        "destinationLocation": {"title": "Example Airport", "latitude": 10.2, "longitude": 20.2},
        "upfrontFare": {"fare": "XX$50.00"},
        "driver": None,
    }

    def products(_):
        result = fx.products(fake.prices, ttl=fake.quote_ttl)
        for tier in result["products"]["tiers"]:
            for product in tier["products"]:
                product["reserveEnabled"] = True
        return {"data": result}

    fake.override.update(
        {
            "DateTimeReservationData": {
                "data": {
                    "dateTimeReservationData": {
                        "type": "RESERVE",
                        "bookingRange": {"minimum": 900, "maximum": 90 * 86400},
                        "terms": copy.deepcopy(TERMS),
                    }
                }
            },
            "Products": products,
            "Activities": {"data": {"activities": {"upcoming": {"activities": []}, "past": {"activities": []}}}},
            "GetReservation": {"data": {"getReservation": {"reservation": raw}}},
            "TripRequest": {"data": {"tripRequest": {"uuid": RESERVATION, "errorCode": None}}},
        }
    )
    args = {
        "pickup": "Example Mall",
        "dropoff": "Example Airport",
        "option": "UberX",
        "pickup_at": when.isoformat(),
        "timezone": "Etc/UTC",
    }
    return booking_service, args, raw


def _valid_reservation_entry() -> dict:
    return {
        "at": 1700000000.0,
        "status": "accepted",
        "cents": 5000,
        "currency": "XXD",
        "pickup_at": "2026-05-01T10:00:00+00:00",
        "timezone": "Etc/UTC",
        "reservation_id": RESERVATION,
    }


@pytest.mark.parametrize(
    "bad_attempts",
    [
        None,
        "not-a-dict",
        {"a": "not-a-dict"},
        {"a": {**_valid_reservation_entry(), "status": "bogus_status"}},
        {"a": {**_valid_reservation_entry(), "status": 123}},
        {"a": {**_valid_reservation_entry(), "at": True}},
        {"a": {**_valid_reservation_entry(), "at": "not-a-number"}},
        {"a": {**_valid_reservation_entry(), "cents": 0}},
        {"a": {**_valid_reservation_entry(), "cents": -100}},
        {"a": {**_valid_reservation_entry(), "cents": True}},
        {"a": {**_valid_reservation_entry(), "currency": "XX"}},
        {"a": {**_valid_reservation_entry(), "pickup_at": 123}},
        {"a": {**_valid_reservation_entry(), "timezone": 123}},
        {"a": {**_valid_reservation_entry(), "timezone": "Not/A_Zone"}},
        {"a": {**_valid_reservation_entry(), "reservation_id": "not-a-uuid"}},
        {"a": {**_valid_reservation_entry(), "reservation_id": None}},
        {"a": {**_valid_reservation_entry(), "status": "unknown", "reservation_id": RESERVATION}},
        {
            "a": {
                "status": "accepted",
                "cents": 5000,
                "currency": "XXD",
                "pickup_at": "2027-01-01T10:00:00+00:00",
                "reservation_id": RESERVATION,
            }
        },
        {
            "a": {
                "status": "accepted",
                "cents": 5000,
                "currency": "XXD",
                "reservation_id": RESERVATION,
            }
        },
    ],
)
def test_malformed_reservation_attempts_rejected_on_load(tmp_path, bad_attempts):
    ledger = Ledger(tmp_path)
    fsio.atomic_write_json(ledger.path, {"reservation_attempts": bad_attempts})
    raises("booking_state_invalid", ledger.attempts)


def test_reserve_commit_oserror_returns_outcome_unknown_with_attempt_id(reserve, fake, monkeypatch):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    original = booking.atomic_write_json

    def fail_on_accept(path, data, **kwargs):
        if path == svc.ledger.path and any(
            a.get("status") == "accepted" for a in (data.get("reservation_attempts") or {}).values()
        ):
            raise OSError(errno.EIO, "synthetic commit fault")
        return original(path, data, **kwargs)

    monkeypatch.setattr(booking, "atomic_write_json", fail_on_accept)
    err = raises("outcome_unknown", svc.reserve_ride, confirm=token)
    assert "attempt_id" in err.extra
    assert err.extra["attempt_id"] in svc.ledger.attempts()


def test_reserve_begin_oserror_before_recording_returns_booking_state_invalid(reserve, fake, monkeypatch):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    original = booking.atomic_write_json

    def fail_on_begin(path, data, **kwargs):
        if path == svc.ledger.path and any(
            a.get("status") == "submitting" for a in (data.get("reservation_attempts") or {}).values()
        ):
            raise OSError(errno.EIO, "synthetic begin fault")
        return original(path, data, **kwargs)

    monkeypatch.setattr(booking, "atomic_write_json", fail_on_begin)
    raises("booking_state_invalid", svc.reserve_ride, confirm=token)
    assert "TripRequest" not in fake.ops()


def test_reserve_dir_sync_oserror_plus_recovery_read_failure_preserves_attempt_id(reserve, fake, monkeypatch):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    begin_called = False
    original_attempts = svc.ledger.attempts

    def fail_dir_sync(*_args, **_kwargs):
        nonlocal begin_called
        begin_called = True
        raise OSError("synthetic dir sync failure")

    def fail_recovery_read():
        if begin_called:
            raise OSError("synthetic recovery read failure")
        return original_attempts()

    monkeypatch.setattr(svc.ledger, "begin_reservation", fail_dir_sync)
    monkeypatch.setattr(svc.ledger, "attempts", fail_recovery_read)
    err = raises("outcome_unknown", svc.reserve_ride, confirm=token)
    assert err.extra and isinstance(err.extra.get("attempt_id"), str) and len(err.extra["attempt_id"]) == 24


def test_reserve_post_submission_ledger_read_failure_preserves_attempt_id(reserve, fake, monkeypatch):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    original_accept = svc.ledger.accept_reservation

    def fail_load(attempt, rid):
        raise UberError("booking_state_invalid")

    monkeypatch.setattr(svc.ledger, "accept_reservation", fail_load)
    err = raises("outcome_unknown", svc.reserve_ride, confirm=token)
    assert err.extra and isinstance(err.extra.get("attempt_id"), str) and len(err.extra["attempt_id"]) == 24
    monkeypatch.setattr(svc.ledger, "accept_reservation", original_accept)


def test_reserve_and_resolve_use_ledger_clock(reserve, fake):
    svc, args, _ = reserve
    fake_now = 1750000123.5
    svc.ledger._clock = lambda: fake_now
    token = svc.reserve_ride(**args)["confirm_token"]

    def lost(_):
        raise urllib.error.URLError("synthetic lost response")

    fake.override["TripRequest"] = lost
    err = raises("outcome_unknown", svc.reserve_ride, confirm=token)
    attempt_id = err.extra["attempt_id"]
    assert svc.ledger.attempts()[attempt_id]["at"] == fake_now

    resolve_now = fake_now + 600.0
    svc.ledger._clock = lambda: resolve_now
    svc.booking.resolve_reservation(attempt_id, RESERVATION)
    resolved = svc.ledger.attempts()[attempt_id]
    assert resolved["resolved_at"] == resolve_now
    data = json.loads(svc.ledger.path.read_text(encoding="utf-8"))
    assert data["booked"][0]["at"] == fake_now


def test_reserve_booking_json_is_v0121_rollback_compatible(reserve, fake):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    res = svc.reserve_ride(confirm=token)
    assert res["reserved"] is True
    data = json.loads(svc.ledger.path.read_text(encoding="utf-8"))
    # action_schema must stay 1 or omitted, and action_attempts must never contain kind == "rs".
    assert data.get("action_schema", 1) == 1
    assert all(a.get("kind") in {"rq", "cx", "rc"} for a in data.get("action_attempts", {}).values())
    Ledger._validate_actions(data)
    Ledger._validate_reservations(data)


def test_reserve_respects_disconnect_barrier(reserve, fake):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    svc.session.connection.disconnect(svc.session)
    raises("connection_disconnected", svc.reserve_ride, confirm=token)


def test_on_demand_schema_changed_in_variables_consumes_approval(tmp_path, fake):
    from conftest import make_service

    svc = make_service(tmp_path, fake, UBER_MAX_FARE="XXD 100", UBER_MAX_FARE_24H="XXD 150")
    preview = svc.request_ride("Example Mall", "Example Airport", "UberX", None, None)
    token = preview["confirm_token"]

    # Corrupt vehicleViewId on the fresh Products response so _trip_request_variables raises schema_changed.
    original_products = fx.products(fake.prices, ttl=fake.quote_ttl)

    def broken_products(_):
        bad = json.loads(json.dumps(original_products))
        for tier in bad["products"]["tiers"]:
            for prod in tier["products"]:
                prod["id"] = None
        return {"data": bad}

    fake.override["Products"] = broken_products
    raises("schema_changed", svc.request_ride, "Example Mall", "Example Airport", "UberX", None, token)
    # Restoring Products must NOT allow the spent token to book a ride.
    fake.override.pop("Products")
    before = len(fake.sent)
    raises("schema_changed", svc.request_ride, "Example Mall", "Example Airport", "UberX", None, token)
    assert len(fake.sent) == before
    assert "TripRequest" not in fake.ops()


def test_historical_pickup_offset_mismatch_survives_tzdata_drift(tmp_path):
    """A stored reservation whose UTC offset no longer matches current tzdata rules must still load."""
    ledger = Ledger(tmp_path)
    fsio.atomic_write_json(
        ledger.path,
        {
            "reservation_attempts": {
                "hist1": {
                    "at": 1700000000.0,
                    "status": "refused",
                    "cents": 5000,
                    "currency": "XXD",
                    "pickup_at": "2027-07-01T10:00:00-05:00",  # -05:00 instead of -04:00 EDT (simulates tzdata drift)
                    "timezone": "America/New_York",
                    "reservation_id": None,
                }
            }
        },
    )
    assert ledger.frozen() is None
    assert "hist1" in ledger.attempts()


def test_on_demand_replay_respects_disconnect_queued_behind_action_lock(tmp_path, fake):
    import threading

    from conftest import make_service

    svc = make_service(tmp_path, fake, UBER_MAX_FARE="XXD 100", UBER_MAX_FARE_24H="XXD 150")
    token = svc.request_ride("Example Mall", "Example Airport", "UberX", None, None)["confirm_token"]
    confirmed = svc.request_ride("Example Mall", "Example Airport", "UberX", None, token)
    assert confirmed["requested"] is True

    # Hold the action lock while starting a replay request, disconnect before releasing the lock,
    # and verify the queued replay observes connection_disconnected rather than returning the cached ride.
    entered = threading.Event()
    outcome: list[str] = []

    def queued_replay():
        entered.set()
        try:
            svc.request_ride("Example Mall", "Example Airport", "UberX", None, token)
            outcome.append("replayed")
        except UberError as exc:
            outcome.append(exc.code)

    with svc.ledger.action():
        worker = threading.Thread(target=queued_replay)
        worker.start()
        assert entered.wait(timeout=5)
        svc.session.connection.disconnect(svc.session)
    worker.join(timeout=5)
    assert outcome == ["connection_disconnected"]
