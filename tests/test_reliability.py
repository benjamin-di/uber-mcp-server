"""Recovery after a transient failure, finished reservations, what is kept on disk, pacing, and waiting for a ride."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import COOKIES, make_service
from fixtures import uber as fx
from test_booking import ARGS, code, preview, wait
from test_reservations import JOB, RESERVATION

from uber_mcp import booking, rides, server
from uber_mcp.errors import UberError
from uber_mcp.session import Session
from uber_mcp.uber import BURST, Transport

pytest_plugins = ["test_reservations"]

CAPS = {"UBER_MAX_FARE": "XXD 100", "UBER_MAX_FARE_24H": "XXD 150"}


def down(_):
    return (503, "down")


def failure(fn, *args, **kwargs) -> dict:
    with pytest.raises(UberError) as exc:
        fn(*args, **kwargs)
    return exc.value.payload()


# -- an approval survives a failure that sent nothing -----------------------------------------------------------


@pytest.mark.parametrize("operation", ["GetStatus", "CurrentUserRidersWeb", "Products"])
def test_a_transient_read_failure_keeps_the_approval_usable(booking_service, fake, operation):
    svc = booking_service
    token = preview(svc)["confirm_token"]
    fake.override[operation] = down
    first = failure(svc.request_ride, *ARGS, token)
    assert first["code"] == "upstream_error" and first["retryable"] is True
    assert "TripRequest" not in fake.ops() and svc.ledger.actions() == {}
    del fake.override[operation]
    assert svc.request_ride(*ARGS, token)["requested"] is True
    assert fake.ops().count("TripRequest") == 1
    svc.request_ride(*ARGS, token)  # the used approval only replays
    assert fake.ops().count("TripRequest") == 1


def test_a_kept_approval_still_expires_and_still_has_its_price_ceiling(booking_service, fake):
    fake.quote_ttl = None  # Uber does not hold the approved price
    svc = booking_service
    token = preview(svc)["confirm_token"]
    fake.override["GetStatus"] = down
    assert code(svc.request_ride, *ARGS, token) == "upstream_error"
    del fake.override["GetStatus"]
    fake.prices["UberX"] = 5600
    assert code(svc.request_ride, *ARGS, token) == "price_rose"
    fake.prices["UberX"] = 5000
    assert code(svc.request_ride, *ARGS, token) == "price_rose"  # a decided approval is spent
    late = preview(svc)["confirm_token"]
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now + booking.TOKEN_TTL + 1
    assert code(svc.request_ride, *ARGS, late) == "confirm_invalid"
    assert "TripRequest" not in fake.ops()


def test_a_freeze_between_the_failure_and_the_retry_wins(booking_service, fake):
    svc = booking_service
    token = preview(svc)["confirm_token"]
    fake.override["Products"] = down
    assert code(svc.request_ride, *ARGS, token) == "upstream_error"
    del fake.override["Products"]
    svc.ledger.freeze("stop")
    svc.ledger.freeze(None)
    assert code(svc.request_ride, *ARGS, token) == "confirm_invalid"
    assert "TripRequest" not in fake.ops()


def test_a_spent_approval_never_says_retry(booking_service, fake):
    """Stopped after the approval was used but before anything was sent: only a new preview can book."""
    svc = booking_service
    token = preview(svc)["confirm_token"]
    transport, original = svc.uber.transport, svc.ledger.begin_action

    def begin(*args, **kwargs):
        attempt = original(*args, **kwargs)
        assert transport._lock.acquire(blocking=False)
        transport._queue_wait = 0
        return attempt

    svc.ledger.begin_action = begin
    try:
        first = failure(svc.request_ride, *ARGS, token)
    finally:
        transport._lock.release()
    again = failure(svc.request_ride, *ARGS, token)
    for error in (first, again):
        assert error["code"] == "busy" and error["retryable"] is False
        assert "without confirm" in error["next_step"] and "Nothing was" in error["next_step"]
    assert "TripRequest" not in fake.ops()


def test_a_replayed_refusal_does_not_describe_the_present(booking_service, fake):
    svc = booking_service
    token = preview(svc)["confirm_token"]
    fake.trip = fx.live_trip()
    assert code(svc.request_ride, *ARGS, token) == "trip_active"
    fake.trip = None
    error = failure(svc.request_ride, *ARGS, token)
    assert error["code"] == "trip_active" and "without confirm" in error["next_step"]


def test_reserve_keeps_its_approval_through_a_transient_failure(reserve, fake):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    products = fake.override["Products"]
    fake.override["Products"] = down
    assert code(lambda: svc.reserve_ride(confirm=token)) == "upstream_error"
    fake.override["Products"] = products
    assert svc.reserve_ride(confirm=token)["reserved"] is True
    assert code(lambda: svc.reserve_ride(confirm=token)) == "confirm_invalid"
    assert fake.ops().count("TripRequest") == 1


def test_a_decided_reserve_approval_is_spent(reserve, fake):
    fake.quote_ttl = None  # Uber does not hold the approved price
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    fake.prices["UberX"] = 5600
    assert code(lambda: svc.reserve_ride(confirm=token)) == "price_rose"
    fake.prices["UberX"] = 5000
    assert code(lambda: svc.reserve_ride(confirm=token)) == "confirm_invalid"
    assert "TripRequest" not in fake.ops()


# -- finished reservations --------------------------------------------------------------------------------------


def booked(reserve, fake, *, hours_ago=1.0, status="ACTIVE", trip="COMPLETED"):
    """A reservation made here whose pickup is in the past, with Uber's reservation and trip answers."""
    svc, args, raw = reserve
    key = svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])["attempt_id"]
    when = (datetime.now(UTC) - timedelta(hours=hours_ago)).replace(microsecond=0)
    svc.ledger.update_attempt(key, pickup_at=when.isoformat(), timezone="UTC", last_checked_at=0)
    raw.update(reservationStatus=status, targetPickupTimeMS=when.timestamp() * 1000)
    asked = []

    def get_trip(variables):
        asked.append(variables["tripUUID"])
        if trip is None:
            return {"data": {"getTrip": None}}
        answer = fx.trip()
        answer["getTrip"]["trip"].update(uuid=JOB, status=trip)
        return {"data": answer}

    fake.override["GetTrip"] = get_trip
    return svc, key, asked


@pytest.mark.parametrize("status", ["ACTIVE", "TERMINAL"])
def test_a_completed_reservation_is_settled_from_its_trip(reserve, fake, status):
    svc, key, asked = booked(reserve, fake, status=status)
    svc.monitor_reservations()
    record = svc.ledger.attempts()[key]
    assert asked == [JOB]
    assert record["status"] == "COMPLETED" and record["attention"] is None
    assert svc.status(False)["booking"]["reservations"] == []
    sent = len(fake.sent)
    svc.monitor_reservations()
    assert len(fake.sent) == sent


def test_an_unrequested_cancellation_found_in_the_trip_needs_attention(reserve, fake):
    svc, key, _ = booked(reserve, fake, status="TERMINAL", trip="CANCELED")
    svc.monitor_reservations()
    record = svc.ledger.attempts()[key]
    assert record["status"] == "CANCELED" and record["attention"] == "reservation_failed"


def test_an_ended_reservation_without_an_outcome_is_not_called_completed(reserve, fake):
    svc, key, _ = booked(reserve, fake, status="TERMINAL", trip=None)
    svc.monitor_reservations()
    record = svc.ledger.attempts()[key]
    assert record["status"] == "accepted" and record["attention"] == "verification_required"


def test_before_pickup_no_trip_is_read(reserve, fake):
    svc, key, asked = booked(reserve, fake, hours_ago=-1)
    svc.monitor_reservations()
    assert asked == [] and svc.ledger.attempts()[key]["status"] == "accepted"


def test_a_reservation_given_up_by_an_earlier_version_is_checked_once_more(reserve, fake):
    svc, key, asked = booked(reserve, fake, hours_ago=24 * 30, status="TERMINAL")
    svc.ledger.update_attempt(key, monitor_disabled=True, attention="verification_required")
    svc.monitor_reservations()
    record = svc.ledger.attempts()[key]
    assert record["status"] == "COMPLETED" and record["attention"] is None and asked == [JOB]


def test_the_last_check_happens_once(reserve, fake):
    svc, key, asked = booked(reserve, fake, hours_ago=24 * 30, status="ACTIVE", trip=None)
    svc.monitor_reservations()
    assert svc.ledger.attempts()[key]["attention"] == "verification_required"
    svc.ledger.update_attempt(key, last_checked_at=0)
    sent = len(fake.sent)
    svc.monitor_reservations()
    assert len(fake.sent) == sent and len(asked) == 1


def test_the_last_check_waits_for_uber_to_answer(reserve, fake):
    svc, key, _ = booked(reserve, fake, hours_ago=24 * 30, status="TERMINAL")
    answer = fake.override["GetReservation"]
    fake.override["GetReservation"] = down
    svc.monitor_reservations()
    fake.override["GetReservation"] = answer
    svc.ledger.update_attempt(key, last_checked_at=0)
    svc.monitor_reservations()
    assert svc.ledger.attempts()[key]["status"] == "COMPLETED"


def test_reservation_details_report_the_outcome(reserve, fake):
    svc, _, _ = booked(reserve, fake, status="TERMINAL")
    out = svc.reservation_details(RESERVATION)
    assert out["status"] == "COMPLETED" and "before pickup" not in out["next_step"]


# -- what stays on disk -----------------------------------------------------------------------------------------


def test_places_leave_the_disk(reserve, fake):
    svc, args, _ = reserve
    fake.override["TripRequest"] = {"data": {"tripRequest": {"uuid": fx.TRIP, "errorCode": None}}}
    token = preview(svc)["confirm_token"]
    svc.request_ride(*ARGS, token)
    wait(svc)
    preview(svc)
    assert "Example Mall" in svc.ledger.path.read_text()
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now + booking.SETTLED_TTL + 1
    server._keepalive_round(server.Accounts(svc), {})  # nothing was booked or previewed since
    text = svc.ledger.path.read_text()
    assert "Example" not in text and "latitude" not in text
    assert code(svc.request_ride, *ARGS, token) == "confirm_invalid"
    assert fake.ops().count("TripRequest") == 1


def test_unresolved_attempts_and_cancellation_fences_are_kept(reserve, fake):
    svc, args, _ = reserve
    svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])
    cancel = svc.cancel_reservation(RESERVATION, None)["confirm_token"]
    second = svc.cancel_reservation(RESERVATION, None)["confirm_token"]
    svc.cancel_reservation(RESERVATION, cancel)

    def lost(_):
        raise OSError("lost")

    fake.override["TripRequest"] = lost
    token = preview(svc)["confirm_token"]
    assert code(svc.request_ride, *ARGS, token) == "outcome_unknown"
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now + booking.SETTLED_TTL + 1
    svc.ledger.prune()
    assert set(svc.ledger.actions()) == {cancel, token}
    assert "latitude" not in json.dumps(svc.ledger.actions()[cancel])
    assert svc.cancel_reservation(RESERVATION, cancel)["cancellation_accepted"] is True
    assert second not in json.loads(svc.ledger.path.read_text())["pending"]


def test_pruning_writes_only_when_something_goes(booking_service, monkeypatch):
    svc = booking_service
    preview(svc)
    writes = []
    monkeypatch.setattr(booking, "atomic_write_json", lambda *a, **k: writes.append(a))
    svc.ledger.prune()
    assert writes == []


# -- pacing and repeated lookups --------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def paced(svc, fake) -> Clock:
    clock = Clock()
    svc.uber.transport = Transport(svc.state, sleep=clock.sleep, monotonic=lambda: clock.now, opener=fake.opener)
    return clock


def test_a_price_check_and_its_preview_do_not_crawl(booking_service, fake):
    clock = paced(booking_service, fake)
    booking_service.ride_options(*ARGS[:2], None)
    assert sum(clock.slept) < 2.5
    before = len(fake.sent)
    preview(booking_service)
    assert fake.ops()[before:] == ["GetStatus", "Products"]  # the places just shown are the places previewed


def test_sustained_use_stays_at_about_one_request_a_second(service, fake):
    clock = paced(service, fake)
    start = clock.now
    for _ in range(BURST + 60):
        service.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0})
    assert 58 <= clock.now - start <= 75


def test_looked_up_places_are_forgotten_and_never_cross_sign_ins(service, fake):
    service.ride_options(*ARGS[:2], None)
    now = time.time()
    count = fake.ops().count("PudoLocationSearch")
    service.places._clock = lambda: now + 601
    service.ride_options(*ARGS[:2], None)
    assert fake.ops().count("PudoLocationSearch") == 2 * count
    Session(service.settings.session_path).write({"uuid": fx.RIDER, "name": "Alex"}, "UA", COOKIES)
    service.ride_options(*ARGS[:2], None)
    assert fake.ops().count("PudoLocationSearch") == 3 * count


def test_a_cached_place_cannot_be_changed_by_its_reader(service, fake):
    first = service.places.resolve("Example Mall", "PICKUP")
    first["raw"]["coordinate"]["latitude"] = 0
    assert service.places.resolve("Example Mall", "PICKUP")["raw"]["coordinate"]["latitude"] == 10.01


# -- answers an assistant cannot misread ------------------------------------------------------------------------


def test_no_ride_is_said_plainly(service, fake):
    assert service.ride_status() == {"active": False, "state": "Looking"}
    fake.trip = fx.live_trip()
    assert service.ride_status()["active"] is True
    fake.override["GetStatus"] = {"data": {"status": {"clientStatus": "Dispatching", "trip": None}}}
    assert "active" not in service.ride_status()  # neither a ride nor a recognised idle state


def test_the_map_link_is_opt_in(service, fake):
    assert "map_image" not in service.trip_details(fx.TRIP)
    assert "map_image" not in service.trip_list(5, None, True)["past"][0]["details"]
    assert service.trip_details(fx.TRIP, None, True)["map_image"].startswith("https://")


def test_price_checks_carry_the_caps_but_not_the_reservation_log(reserve, fake):
    svc, args, _ = reserve
    svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])
    out = svc.ride_options(*ARGS[:2], None)["booking"]
    assert set(out) == {"enabled", "per_ride", "per_24h", "spent_24h"}
    full = svc.status(False)["booking"]["reservations"][0]
    assert full["last_checked_at"] is None
    svc.monitor_reservations()
    checked = svc.status(False)["booking"]["reservations"][0]["last_checked_at"]
    assert datetime.fromisoformat(checked).tzinfo is not None


def test_a_dash_of_any_kind_is_a_range():
    for dash in "-–—":
        fare = {"fare": f"XX$40{dash}60", "fareAmountE5": 6000000, "meta": "{}"}
        out = rides.price({"currencyCode": "XXD"}, fare)
        assert out["kind"] == "range" and out["low_cents"] == 4000


def test_where_a_free_text_pickup_was_searched_is_shown(service):
    out = service.ride_options(*ARGS[:2], None)
    assert out["pickup_searched_around"] == "example city"
    assert "pickup_searched_around" not in service.ride_options("home", "Example Airport", None)


# -- a sign-in about to end -------------------------------------------------------------------------------------


def signed_in_until(tmp_path, fake, **expires):
    svc = make_service(tmp_path, fake, **CAPS)
    cookies = [{**c, "expires": expires.get(c["name"].replace("-", "_"), c["expires"])} for c in COOKIES]
    svc.session.write({"uuid": fx.RIDER, "name": "Alex"}, "UA", cookies)
    return svc


def test_a_sign_in_cookie_about_to_expire_is_announced(tmp_path, fake):
    soon = int(time.time()) + 2 * 86400
    svc = signed_in_until(tmp_path, fake, csid=soon)
    notice = svc.status(False)["sign_in_expiry"]
    assert notice["soon"] is True and datetime.fromisoformat(notice["at"]).timestamp() == soon
    assert "uber_connect" in notice["next_step"]
    assert svc.ride_options(*ARGS[:2], None)["sign_in_expiry"] == notice


def test_the_daily_cookie_and_a_fresh_sign_in_are_not_news(tmp_path, fake):
    svc = signed_in_until(tmp_path, fake, jwt_session=int(time.time()) + 3600)
    assert svc.status(False)["sign_in_expiry"]["soon"] is False
    assert "sign_in_expiry" not in svc.ride_options(*ARGS[:2], None)


# -- waiting for the ride to move on ----------------------------------------------------------------------------


def waiting(svc, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(server, "_sleep", clock.sleep)
    monkeypatch.setattr(server, "_monotonic", lambda: clock.now)
    return clock


def test_waiting_returns_when_the_driver_arrives(service, fake, monkeypatch):
    clock = waiting(service, monkeypatch)
    fake.trip = fx.live_trip()
    answers = [fx.live_trip(), fx.live_trip(), {**fx.live_trip(), "driver": {"status": "Arrived"}}]
    fake.override["GetStatus"] = lambda _: {"data": fx.status(answers.pop(0))}
    out = service.ride_status(40)
    assert out["changed"] is True and out["trip"]["pickup_arrival"]["state"] == "arrived"
    assert answers == [] and 0 < sum(clock.slept) <= 40


def test_waiting_ends_on_time_and_without_a_ride_at_once(service, fake, monkeypatch):
    clock = waiting(service, monkeypatch)
    assert service.ride_status(40)["active"] is False and clock.slept == []
    fake.trip = fx.live_trip()
    out = service.ride_status(20)
    assert out["changed"] is False and sum(clock.slept) <= 20
    assert fake.ops().count("GetStatus") <= 6


def test_a_change_between_two_waits_is_not_missed(service, fake, monkeypatch):
    clock = waiting(service, monkeypatch)
    fake.trip = fx.live_trip()
    phase = service.ride_status()["phase"]
    fake.trip = {**fx.live_trip(), "clientStatus": "OnTrip"}
    out = service.ride_status(40, phase)
    assert out["changed"] is True and clock.slept == []
    fake.trip = None
    assert service.ride_status(40, out["phase"])["changed"] is True


def test_waiting_gives_what_it_knows_when_uber_fails(service, fake, monkeypatch):
    waiting(service, monkeypatch)
    answers = [{"data": fx.status(fx.live_trip())}, (503, "down")]
    fake.override["GetStatus"] = lambda _: answers.pop(0)
    out = service.ride_status(30)
    assert out["active"] is True and out["changed"] is False and answers == []


# -- evidence must belong to the reservation, and fit its time ----------------------------------------------------

OTHER = "00000000-0000-4000-8000-0000000000ff"


def test_another_trips_outcome_settles_nothing(reserve, fake):
    svc, key, _ = booked(reserve, fake, status="TERMINAL")
    answer = fx.trip()
    answer["getTrip"]["trip"].update(uuid=OTHER, status="COMPLETED")
    fake.override["GetTrip"] = {"data": answer}
    svc.monitor_reservations()
    assert svc.ledger.attempts()[key]["status"] == "accepted"
    assert svc.reservation_details(RESERVATION)["status"] == "TERMINAL"


def upcoming_terminal(reserve, fake, trip_status):
    svc, args, raw = reserve
    svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])
    raw["reservationStatus"] = "TERMINAL"
    answer = fx.trip()
    answer["getTrip"]["trip"].update(uuid=JOB, status=trip_status)
    fake.override["GetTrip"] = {"data": answer}
    return svc, args


@pytest.mark.parametrize("trip_status", ["ACTIVE", "COMPLETED"])
def test_an_unclear_upcoming_reservation_still_blocks_a_second_one(reserve, fake, trip_status):
    svc, args = upcoming_terminal(reserve, fake, trip_status)
    assert code(lambda: svc.reserve_ride(**args)) == "reservation_conflict"
    assert svc.reservation_details(RESERVATION)["status"] == "TERMINAL"  # nothing completes before its pickup
    assert fake.ops().count("TripRequest") == 1


def test_a_reservation_its_trip_shows_cancelled_no_longer_blocks(reserve, fake):
    svc, args = upcoming_terminal(reserve, fake, "CANCELED")
    assert svc.reserve_ride(**args)["preview"] is True


def test_a_higher_reserve_price_ends_the_approval_even_if_the_new_preview_fails(reserve, fake):
    fake.quote_ttl = None  # Uber does not hold the approved price
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    activities = fake.override["Activities"]
    fake.prices["UberX"], fake.override["Activities"] = 5600, down
    error = failure(svc.reserve_ride, confirm=token)
    assert error["code"] == "price_rose" and "preview" not in error
    assert (error["approved_price"]["cents"], error["fresh_price"]["cents"]) == (5000, 5600)
    fake.prices["UberX"], fake.override["Activities"] = 5000, activities
    assert code(lambda: svc.reserve_ride(confirm=token)) == "confirm_invalid"
    assert "TripRequest" not in fake.ops()


def test_a_used_up_approval_says_so_the_first_time(booking_service, fake):
    svc = booking_service
    token = preview(svc)["confirm_token"]
    fake.override["Products"] = {"data": {"products": {"tiers": []}}}
    error = failure(svc.request_ride, *ARGS, token)
    assert error["code"] == "no_rides" and error["retryable"] is False and "without confirm" in error["next_step"]


def test_a_reserve_stopped_before_sending_says_the_approval_is_used_up(reserve, fake):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    transport, original = svc.uber.transport, svc.ledger.begin_reservation

    def begin(*a, **k):
        original(*a, **k)
        assert transport._lock.acquire(blocking=False)
        transport._queue_wait = 0

    svc.ledger.begin_reservation = begin
    try:
        error = failure(svc.reserve_ride, confirm=token)
    finally:
        transport._lock.release()
    assert error["code"] == "busy" and error["retryable"] is False and "without confirm" in error["next_step"]
    assert "TripRequest" not in fake.ops() and svc.ledger.spent_24h("XXD") == 0


def test_a_late_check_outlives_an_outage_but_not_for_ever(reserve, fake):
    svc, key, _ = booked(reserve, fake, hours_ago=30, status="ACTIVE")
    answer = fake.override["GetTrip"]
    fake.override["GetTrip"] = down
    svc.monitor_reservations()
    assert svc.ledger.attempts()[key]["status"] == "accepted"
    fake.override["GetTrip"] = answer
    svc.ledger.update_attempt(key, last_checked_at=0)
    svc.monitor_reservations()
    assert svc.ledger.attempts()[key]["status"] == "COMPLETED"


@pytest.mark.parametrize("broken", [{"jobUUID": 12345}, {"driver": {"uuid": 1}, "pickupTimeWithTimezone": 7}, None])
def test_malformed_or_failing_late_checks_are_bounded(reserve, fake, broken):
    svc, key, _ = booked(reserve, fake, hours_ago=30, status="ACTIVE", trip=None)
    if broken is None:
        fake.override["GetTrip"] = down
    else:
        reserve[2].update(broken)
    for _ in range(10):
        svc.monitor_reservations()
        svc.ledger.update_attempt(key, last_checked_at=0)
    sent = len(fake.sent)
    svc.monitor_reservations()
    assert len(fake.sent) == sent and svc.ledger.attempts()[key]["attention"] == "verification_required"


def test_retention_counts_from_the_settlement(booking_service, fake):
    svc = booking_service
    token = preview(svc)["confirm_token"]

    def lost(_):
        raise OSError("lost")

    fake.override["TripRequest"] = lost
    assert code(svc.request_ride, *ARGS, token) == "outcome_unknown"
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now + 3 * 86400
    svc.booking.resolve_action(next(iter(svc.ledger.actions().values()))["id"], target=fx.TRIP, evidence="receipt")
    svc.ledger.prune()
    assert svc.request_ride(*ARGS, token)["trip_id"] == fx.TRIP
    assert svc.ledger.spent_24h("XXD") == 0
    svc.ledger._clock = lambda: now + 3 * 86400 + booking.SETTLED_TTL + 1
    svc.ledger.prune()
    assert svc.ledger.actions() == {}


# -- bounded waiting, honest idling, linear parsing ---------------------------------------------------------------


def test_slow_answers_cannot_stretch_the_wait(service, fake, monkeypatch):
    clock = waiting(service, monkeypatch)
    start, limits = clock.now, []
    original = service.uber.transport._post

    def slow(*args, limit=None, **kwargs):
        limits.append(limit)
        clock.now += min(20, limit or 20)
        return original(*args, limit=limit, **kwargs)

    monkeypatch.setattr(service.uber.transport, "_post", slow)
    fake.trip = fx.live_trip()
    assert service.ride_status(45)["changed"] is False
    assert clock.now - start <= 46 and all(limits)


def test_a_limit_bounds_the_queue_and_the_connection(service, fake, monkeypatch):
    seen = []
    opener = fake.opener(None)

    class Slow:
        def open(self, req, timeout=0):
            seen.append(timeout)
            return opener.open(req, timeout)

    service.uber.transport._opener = lambda jar: Slow()
    service.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}, limit=5)
    assert 0 < seen[0] <= 5
    with service.uber.transport._lock:
        started = time.monotonic()
        with pytest.raises(UberError, match="busy"):
            service.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}, limit=0.05)
        assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "answer",
    [
        {"data": {"status": {"clientStatus": "Looking"}}},
        {"data": {"status": {"clientStatus": "Looking", "trip": {"clientStatus": "OnTrip"}}}},
        {"data": {"status": {"clientStatus": "Looking", "trip": None}}, "errors": [{"message": "trip failed"}]},
    ],
)
def test_incomplete_evidence_is_not_an_idle_account(service, fake, answer):
    fake.override["GetStatus"] = answer
    assert "active" not in service.ride_status()


def test_a_driver_replaced_by_a_namesake_is_a_change():
    trip = {**fx.live_trip(), "driver": {"name": "Driver Example", "uuid": RESERVATION}, "vehicle": None}
    again = {**trip, "driver": {"name": "Driver Example", "uuid": OTHER}}
    status = {"clientStatus": "WaitingForPickup"}
    assert rides.status_view({**status, "trip": trip})["phase"] != rides.status_view({**status, "trip": again})["phase"]


def test_a_pickup_is_searched_again_when_uber_places_the_rider_elsewhere(service, fake):
    service.places.resolve("Example Mall", "PICKUP")
    moved = fx.status()
    moved["status"]["coordinate"] = {"latitude": 40.0, "longitude": 50.0}
    moved["status"]["city"]["name"] = "other_city"
    fake.override["GetStatus"] = {"data": moved}
    near = service.places._near
    service.places._near = (near[0], near[1] - 3601, *near[2:])
    assert service.places.resolve("Example Mall", "PICKUP")["searched_around"] == "other city"
    assert [v for op, _, v in fake.sent if op == "PudoLocationSearch"][-1]["latitude"] == 40.0


def test_a_long_receipt_is_read_in_linear_time_and_an_absurd_one_refused(service, fake):
    def page(inner):
        return {"data": {"getReceipt": {"receiptData": f'<b data-testid="total_fare_amount">XX$1</b>{inner}'}}}

    fake.override["GetReceipt"] = page('<div data-testid="x">' + "<span>ab </span>" * 40_000 + "</div>")
    started = time.monotonic()
    assert service.trip_details(fx.TRIP, include_receipt=True)["receipt"]["total"] == "XX$1"
    assert time.monotonic() - started < 5
    for absurd in ("<div>" * 5000, '<i data-testid="fare_line_item_amount_x">1</i>' * 5000, "x" * 2_000_000):
        fake.override["GetReceipt"] = page(absurd)
        assert code(lambda: service.trip_details(fx.TRIP, include_receipt=True)) == "schema_changed"


# -- second review -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("pickup_ms", [0, 1_000_000_000_000])
def test_a_wrong_pickup_time_from_uber_cannot_free_the_slot(reserve, fake, pickup_ms):
    svc, args = upcoming_terminal(reserve, fake, "COMPLETED")
    reserve[2]["targetPickupTimeMS"] = pickup_ms
    assert code(lambda: svc.reserve_ride(**args)) == "reservation_conflict"
    assert svc.reservation_details(RESERVATION)["status"] == "TERMINAL"
    assert fake.ops().count("TripRequest") == 1


def test_a_partly_failed_trip_answer_is_not_a_missing_trip(reserve, fake):
    svc, key, _ = booked(reserve, fake, hours_ago=30, status="ACTIVE")
    answer = fake.override["GetTrip"]
    fake.override["GetTrip"] = {"data": {"getTrip": {"trip": None}}, "errors": [{"message": "for the moment"}]}
    svc.monitor_reservations()
    fake.override["GetTrip"] = answer
    svc.ledger.update_attempt(key, last_checked_at=0)
    svc.monitor_reservations()
    assert svc.ledger.attempts()[key]["status"] == "COMPLETED"


def test_a_short_wait_is_short_even_when_uber_is_busy(service, fake):
    with service.uber.transport._lock:
        started = time.monotonic()
        assert code(service.ride_status, 1) == "busy"
        assert time.monotonic() - started < 2


def test_a_limit_too_short_for_its_turn_sends_nothing(service, fake):
    clock = paced(service, fake)
    service.uber.transport._tokens = 0.0
    service.uber.transport._filled = clock.now
    with pytest.raises(UberError, match="busy") as exc:
        service.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}, limit=0.5)
    assert exc.value.not_submitted and fake.sent == [] and clock.slept == []


def test_a_deadline_passed_before_dispatch_sends_nothing(service, fake, monkeypatch):
    clock = paced(service, fake)
    take = service.state.take

    def slow_take():
        clock.now += 2.2  # another process holds the state file
        take()

    monkeypatch.setattr(service.state, "take", slow_take)
    with pytest.raises(UberError, match="busy") as exc:
        service.ride_status(1)
    assert exc.value.not_submitted and fake.sent == []
