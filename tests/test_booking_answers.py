"""What Uber's answers to a booking mean, which price is booked, and when a second car could be sent."""

from __future__ import annotations

import json

import pytest
from conftest import make_service
from fixtures import uber as fx

from uber_mcp import booking, places, rides
from uber_mcp.errors import UberError

pytest_plugins = ["test_reservations"]
ARGS = ("Example Mall", "Example Airport", "UberX", None)
CAPS = {"UBER_MAX_FARE": "XXD 100", "UBER_MAX_FARE_24H": "XXD 150"}
OTHER = "00000000-0000-4000-8000-0000000000c2"


def token_for(svc, args=ARGS):
    return svc.request_ride(*args, None)["confirm_token"]


def failure(fn, *args, **kwargs):
    with pytest.raises(UberError) as exc:
        fn(*args, **kwargs)
    return exc.value.payload()


def refusal(kind):
    return {"message": "Trip request failed", "extensions": {"result": {"type": kind, "title": "Uber's words"}}}


def sent(fake, op="TripRequest"):
    return [v for name, _, v in fake.sent if name == op]


def lost(_):
    raise OSError("synthetic lost reply")


# -- refusals ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("data", [None, {"tripRequest": None}])
@pytest.mark.parametrize("kind", ["ARREARS", "CARD_EXPIRED", "FARE_EXPIRED", "VERIFY_NATIONAL_ID", "CHECKOUT_ACTION"])
def test_ubers_own_refusal_is_a_refusal_and_frees_the_cap(booking_service, fake, kind, data):
    svc = booking_service
    token = token_for(svc)
    fake.override["TripRequest"] = {"data": data, "errors": [refusal(kind)]}
    error = failure(svc.request_ride, *ARGS, token)
    assert error["code"] == "uber_refused" and error["uber_error"] == kind
    assert "Uber's words" not in json.dumps(error) and "nothing was booked" in error["next_step"]
    assert svc.ledger.spent_24h("XXD") == 0 and svc.ledger.held_actions() == []
    assert failure(svc.request_ride, *ARGS, token)["uber_error"] == kind  # the recorded answer replays
    fake.override.pop("TripRequest")
    assert svc.request_ride(*ARGS, token_for(svc))["requested"] is True  # an ordinary refusal locks nobody out


@pytest.mark.parametrize(
    "answer",
    [
        {"data": None, "errors": [refusal("RAW")]},
        {"data": None, "errors": [refusal("UNKNOWN")]},
        {"data": None, "errors": [refusal("ORDER_CONFLICT")]},
        {"data": None, "errors": [refusal("SOMETHING_NEW")]},
        {"data": None, "errors": [refusal(["ARREARS"])]},
        {"data": None, "errors": [refusal("ARREARS"), {"message": "timeout"}]},
        {"data": {"tripRequest": {"uuid": fx.TRIP}}, "errors": [refusal("ARREARS")]},
        {"data": None, "errors": [{"message": "x", "extensions": {"result": "ARREARS"}}]},
        {"data": None, "errors": [{"message": "x", "extensions": "ARREARS"}]},
        {"data": None, "errors": ["ARREARS"]},
        {"data": None, "errors": {"extensions": {"result": {"type": "ARREARS"}}}},
        (418, json.dumps({"data": None, "errors": [refusal("ARREARS")]})),
    ],
)
def test_anything_less_than_a_known_refusal_stays_unknown(booking_service, fake, answer):
    svc = booking_service
    token = token_for(svc)
    fake.override["TripRequest"] = answer
    assert failure(svc.request_ride, *ARGS, token)["code"] == "outcome_unknown"
    assert svc.ledger.spent_24h("XXD") == 5000


def test_a_cancellation_error_is_never_read_as_a_refused_booking(booking_service, fake):
    fake.trip = fx.live_trip()
    token = booking_service.cancel_ride(None)["confirm_token"]
    fake.override["TripCancel"] = {"data": None, "errors": [refusal("ARREARS")]}
    assert failure(booking_service.cancel_ride, token)["code"] == "outcome_unknown"


# -- accepted, with a payment check to do ------------------------------------------------------------------------


@pytest.mark.parametrize("params", ["opaque", {"x": 1}])
def test_a_ride_with_a_payment_check_is_booked_and_says_so(booking_service, fake, params):
    svc = booking_service
    token = token_for(svc)
    fake.override["TripRequest"] = {"data": {"tripRequest": {"uuid": fx.TRIP, "checkoutActionParameters": params}}}
    done = svc.request_ride(*ARGS, token)
    assert done["requested"] is True and done["trip_id"] == fx.TRIP and done["payment_check"] is True
    assert "Uber app" in done["next_step"] and "opaque" not in json.dumps(done)
    assert svc.request_ride(*ARGS, token) == done and svc.ledger.spent_24h("XXD") == 5000


@pytest.mark.parametrize("params", ["", None, {}])
def test_no_payment_check_is_claimed_without_one(booking_service, fake, params):
    answer = {"uuid": fx.TRIP, "checkoutActionParameters": params, "plusOne": {"title": "synthetic"}}
    fake.override["TripRequest"] = {"data": {"tripRequest": answer}}
    assert "payment_check" not in booking_service.request_ride(*ARGS, token_for(booking_service))


# -- one car at a time -------------------------------------------------------------------------------------------


def test_an_unanswered_request_blocks_another_until_ubers_status_can_be_trusted(booking_service, fake):
    svc = booking_service
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now
    first, second = token_for(svc), token_for(svc)
    fake.override["TripRequest"] = lost
    assert failure(svc.request_ride, *ARGS, first)["code"] == "outcome_unknown"
    fake.override.pop("TripRequest")
    before = len(fake.sent)
    for confirm in (second, None):
        error = failure(svc.request_ride, *ARGS, confirm)
        assert error["code"] == "request_unsettled" and 0 < error["retry_after_s"] <= booking.UNSETTLED
    assert failure(svc.request_ride, *ARGS, "rq_made_up")["code"] == "confirm_invalid"
    assert "request_unsettled" not in svc.ledger.path.read_text()  # 0.11 could not read a ledger with this code
    assert len(fake.sent) == before
    svc.ledger._clock = lambda: now + booking.UNSETTLED
    fake.trip = fx.live_trip()  # it had been accepted after all
    assert failure(svc.request_ride, *ARGS, second)["code"] == "trip_active"
    assert len(sent(fake)) == 1


def test_after_the_wait_an_idle_account_can_book_without_an_operator(booking_service, fake):
    svc = booking_service
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now
    first, second = token_for(svc), token_for(svc)
    fake.override["TripRequest"] = lost
    assert failure(svc.request_ride, *ARGS, first)["code"] == "outcome_unknown"
    fake.override.pop("TripRequest")
    svc.ledger._clock = lambda: now + booking.UNSETTLED
    assert svc.request_ride(*ARGS, second)["requested"] is True
    assert svc.ledger.spent_24h("XXD") == 10000  # the unanswered one still counts


def test_a_restart_does_not_forget_an_unanswered_request(tmp_path, fake):
    svc = make_service(tmp_path, fake, **CAPS)
    token = token_for(svc)
    fake.override["TripRequest"] = lost
    assert failure(svc.request_ride, *ARGS, token)["code"] == "outcome_unknown"
    assert failure(make_service(tmp_path, fake, **CAPS).request_ride, *ARGS, None)["code"] == "request_unsettled"


def test_an_accepted_ride_uber_does_not_show_yet_blocks_a_second_one(booking_service, fake):
    svc = booking_service
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now
    first, second = token_for(svc), token_for(svc)
    assert svc.request_ride(*ARGS, first)["trip_id"] == fx.TRIP  # and the status still says idle
    assert failure(svc.request_ride, *ARGS, second)["code"] == "request_unsettled" and len(sent(fake)) == 1
    svc.ledger._clock = lambda: now + booking.UNSETTLED
    assert svc.request_ride(*ARGS, second)["requested"] is True


def test_a_ride_cancelled_here_makes_room_at_once(booking_service, fake):
    svc = booking_service
    svc.request_ride(*ARGS, token_for(svc))
    fake.trip = fx.live_trip()
    svc.cancel_ride(svc.cancel_ride(None)["confirm_token"])
    fake.trip = None
    fake.override["TripRequest"] = {"data": {"tripRequest": {"uuid": OTHER}}}
    assert svc.request_ride(*ARGS, token_for(svc))["requested"] is True
    assert "active" not in svc.ride_status()  # now the new one is on its way


@pytest.mark.parametrize("accepted", [True, False])
def test_nobody_is_told_there_is_no_ride_while_one_may_be_on_its_way(booking_service, fake, accepted):
    svc = booking_service
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now
    if not accepted:
        fake.override["TripRequest"] = lost
    token = token_for(svc)
    if accepted:
        svc.request_ride(*ARGS, token)
    else:
        failure(svc.request_ride, *ARGS, token)
    status = svc.ride_status()
    assert "active" not in status and status["unsettled_request"] == {"retry_after_s": booking.UNSETTLED}
    assert failure(svc.cancel_ride, None)["code"] == "request_unsettled"
    fake.trip = fx.live_trip()
    status = svc.ride_status()
    assert status["active"] is True and "unsettled_request" not in status
    assert svc.cancel_ride(None)["preview"] is True
    fake.trip = None
    svc.ledger._clock = lambda: now + booking.UNSETTLED
    assert svc.ride_status()["active"] is False and failure(svc.cancel_ride, None)["code"] == "no_active_trip"


def test_a_later_ride_can_be_reserved_right_after_booking_one_now(reserve, fake):
    svc, args, _ = reserve
    svc.request_ride(*ARGS, token_for(svc))
    fake.trip = fx.live_trip()
    assert svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])["reserved"] is True


def only_listed(*trips):
    return {"data": {"status": {**fx.status()["status"], "trips": list(trips)}}}


def test_a_ride_only_in_ubers_list_is_active(booking_service, fake):
    svc = booking_service
    token = token_for(svc)
    fake.override["GetStatus"] = only_listed(fx.live_trip())
    status = svc.ride_status()
    assert status["active"] is True and status["trip"]["id"] == fx.TRIP
    assert failure(svc.request_ride, *ARGS, token)["code"] == "trip_active"
    assert svc.cancel_ride(svc.cancel_ride(None)["confirm_token"])["trip_id"] == fx.TRIP


def test_a_second_ride_is_shown_beside_the_first(service, fake):
    first, second = fx.live_trip(), {**fx.live_trip(), "uuid": OTHER}
    status = fx.status(first)
    status["status"]["trips"] = [first, second]
    fake.override["GetStatus"] = {"data": status}
    out = service.ride_status()
    assert out["trip"]["id"] == fx.TRIP and [t["id"] for t in out["other_trips"]] == [OTHER]


def test_a_listed_ride_without_its_id_is_no_proof_of_an_idle_account(booking_service, fake):
    token = token_for(booking_service)
    fake.override["GetStatus"] = only_listed({**fx.live_trip(), "uuid": None})
    assert "active" not in booking_service.ride_status()
    assert failure(booking_service.request_ride, *ARGS, token)["code"] == "schema_changed" and not sent(fake)


@pytest.mark.parametrize("current", [None, {**fx.live_trip(), "clientStatus": "Upcoming"}])
def test_a_ride_without_its_id_is_not_cancelled_as_another_one_or_denied(booking_service, fake, current):
    status = fx.status(current)
    status["status"]["trips"].append({**fx.live_trip(), "uuid": None})
    fake.override["GetStatus"] = {"data": status}
    assert failure(booking_service.cancel_ride, None)["code"] == "schema_changed"
    assert not {"CancellationInformation", "TripCancel"} & set(fake.ops())


@pytest.mark.parametrize("change", [{"shareToken": "synthetic"}, {"clientStatus": "Upcoming"}])
def test_the_riders_own_ride_is_the_one_shown_and_cancelled(booking_service, fake, change):
    mine = {**fx.live_trip(), "uuid": OTHER}
    status = fx.status({**fx.live_trip(), **change})
    status["status"]["trips"].append(mine)
    fake.override["GetStatus"] = {"data": status}
    assert booking_service.ride_status()["trip"]["id"] == OTHER
    token = booking_service.cancel_ride(None)["confirm_token"]
    assert booking_service.cancel_ride(token)["trip_id"] == OTHER == sent(fake, "TripCancel")[0]["uuid"]


@pytest.mark.parametrize("change", [{"shareToken": "synthetic"}, {"clientStatus": "Upcoming"}])
def test_someone_elses_or_a_later_ride_does_not_block(booking_service, fake, change):
    fake.override["GetStatus"] = only_listed({**fx.live_trip(), **change}, None)
    assert booking_service.ride_status()["active"] is False
    assert booking_service.request_ride(*ARGS, None)["preview"] is True


# -- the approved price ------------------------------------------------------------------------------------------


def test_a_small_rise_books_the_approved_quote_uber_still_honours(booking_service, fake):
    svc = booking_service
    token = token_for(svc)
    approved = json.loads(svc.ledger.path.read_text())["pending"][token]["quote"]["meta"]
    fake.prices["UberX"] = 5021
    done = svc.request_ride(*ARGS, token)
    assert done["ride"]["price"]["cents"] == 5000 and svc.ledger.spent_24h("XXD") == 5000
    assert sent(fake)[0]["meta"] == approved and "5000000" in approved
    entry = next(e for e in svc.ledger.recent_audit(10) if e["outcome"] == "approved_quote")
    assert (entry["approved"], entry["fresh"]) == (5000, 5021)
    assert "quote" not in next(iter(svc.ledger.actions().values()))["approval"]


def test_the_last_seconds_of_an_approved_quote_are_not_used_to_send(booking_service, fake, monkeypatch):
    svc = booking_service
    token = token_for(svc)
    held = json.loads(svc.ledger.path.read_text())["pending"][token]["quote"]["held_until"]
    fake.prices["UberX"] = 5021
    deadlines = []
    post = svc.uber.transport.post
    monkeypatch.setattr(
        svc.uber.transport, "post", lambda *a, deadline=None, **k: deadlines.append(deadline) or post(*a, **k)
    )
    svc.request_ride(*ARGS, token)
    assert deadlines[-1] == held - booking.QUOTE_MARGIN


def test_an_approved_quote_near_its_end_is_not_used(booking_service, fake):
    svc = booking_service
    fake.quote_ttl = booking.QUOTE_MARGIN
    token = token_for(svc)
    fake.quote_ttl, fake.prices["UberX"] = 240, 5021
    assert failure(svc.request_ride, *ARGS, token)["code"] == "price_rose" and not sent(fake)


def test_a_quote_uber_put_no_end_to_is_not_assumed_to_hold(booking_service, fake):
    fake.quote_ttl = None
    token = token_for(booking_service)
    fake.prices["UberX"] = 5021
    assert failure(booking_service.request_ride, *ARGS, token)["code"] == "price_rose" and not sent(fake)


def test_a_reservation_books_the_approved_quote_too(reserve, fake):
    svc, args, _ = reserve
    token = svc.reserve_ride(**args)["confirm_token"]
    approved = json.loads(svc.ledger.path.read_text())["pending"][token]["quote"]["meta"]
    fake.prices["UberX"] = 5021
    done = svc.reserve_ride(confirm=token)
    assert done["reserved"] is True and done["price"]["cents"] == 5000
    assert sent(fake)[0]["meta"] == approved and "5000000" in approved and svc.ledger.spent_24h("XXD") == 5000


def test_a_reservation_refusal_and_payment_check_are_read_the_same_way(reserve, fake):
    svc, args, _ = reserve
    fake.override["TripRequest"] = {"data": None, "errors": [refusal("ARREARS")]}
    error = failure(svc.reserve_ride, confirm=svc.reserve_ride(**args)["confirm_token"])
    assert error["code"] == "uber_refused" and error["uber_error"] == "ARREARS"
    assert svc.ledger.spent_24h("XXD") == 0
    fake.override["TripRequest"] = {
        "data": {"tripRequest": {"uuid": "00000000-0000-4000-8000-0000000000e1", "checkoutActionParameters": "x"}}
    }
    done = svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])
    assert done["reserved"] is True and done["payment_check"] is True and "Uber app" in done["next_step"]


# -- airports ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["Example International Airport", fx.HUB, "XIA"])
def test_an_airport_with_several_terminals_needs_one_named(booking_service, fake, text):
    svc = booking_service
    for way, side in ((("Example Mall", text), "dropoff"), ((text, "Example Mall"), "pickup")):
        error = failure(svc.request_ride, *way, "UberX", None, None)
        assert error["code"] == "terminal_needed" and error["place"] == side
        assert [t["name"] for t in error["terminals"]] == ["Terminal 1", "Terminal 2"]
        assert svc.ride_options(*way, None)["terminal_needed"] == [side]
    t = error["terminals"][1]
    assert svc.request_ride("Example Mall", f"{t['latitude']},{t['longitude']}", "UberX", None, None)["preview"]


def test_a_named_terminal_and_a_saved_place_are_taken_as_given(booking_service, fake):
    assert booking_service.request_ride("Example Mall", "XIA Terminal 1", "UberX", None, None)["preview"] is True
    fake.override["SavedPlaces"] = {
        "data": {"savedPlaces": [{**fx.place(fx.HUB, "x", 0, 0), "savedPlacesMeta": {"label": "Airport"}}]}
    }
    booking_service.places._saved = None
    assert booking_service.request_ride("Example Mall", "airport", "UberX", None, None)["preview"] is True


@pytest.mark.parametrize("text", ["XIA Terminal 2", "XIA T2", "XIA terminal", "XIA Terminal"])
def test_another_terminal_than_the_named_one_is_not_accepted(booking_service, text):
    """The search answers these with Terminal 1."""
    error = failure(booking_service.request_ride, "Example Mall", text, "UberX", None, None)
    assert error["code"] == "terminal_needed"


def test_a_literal_name_comes_before_one_without_its_code():
    hits = [{"addressLine1": n} for n in ("Desk", "Airport (Terminal 1)", "Airport (ABC)", "Airport (Terminal 2)")]
    first = {q: places._named(hits, q)[0]["addressLine1"] for q in ("airport (terminal 2)", "Airport", "Else")}
    assert first == {"airport (terminal 2)": "Airport (Terminal 2)", "Airport": "Airport (ABC)", "Else": "Desk"}


def test_a_stop_and_a_reservation_need_the_terminal_too(reserve, fake):
    svc, args, _ = reserve
    assert failure(svc.request_ride, *ARGS, None, ["Example International Airport"])["place"] == "stop_1"
    args = {**args, "dropoff": "Example International Airport"}
    assert failure(svc.reserve_ride, **args)["code"] == "terminal_needed"


def test_the_place_that_carries_the_searched_name_wins_over_ubers_first_hit(service, fake):
    """Uber can put an airline's desk before the airport that was asked for."""
    found = service.places.resolve("example international airport", "DROPOFF")
    assert found["raw"]["id"] == fx.HUB and "Example Airline Desk" in [a["name"] for a in found["alternatives"]]


# -- names in any script -----------------------------------------------------------------------------------------


def test_names_in_other_scripts_pick_their_own_option():
    found = [{"id": "1", "name": "タクシー"}, {"id": "2", "name": "プレミアム"}, {"id": "3", "name": "UberX Share"}]
    assert rides.pick(found, "プレミアム")["id"] == "2" and rides.pick(found, "uberx-share")["id"] == "3"
    for nothing in ("???", "的士"):
        with pytest.raises(UberError, match="option_not_found"):
            rides.pick(found, nothing)
