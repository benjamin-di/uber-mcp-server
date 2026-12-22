"""Rides with stops on the way: one list of destinations, in order, through the same preview, checks and approval."""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import make_service
from fastmcp import Client
from fixtures import uber as fx
from test_booking import ARGS, code, preview

from uber_mcp.errors import UberError
from uber_mcp.server import create_server

STOPS = ["Home", "10.3,20.3"]
CAPS = {"UBER_MAX_FARE": "XXD 100", "UBER_MAX_FARE_24H": "XXD 150"}


def points(variables):
    return [(d.get("coordinate") or d)["latitude"] for d in variables["destinations"]]


def last(fake, operation):
    return next(v for op, _, v in reversed(fake.sent) if op == operation)


def dearer_with_stops(fake):
    fake.override["Products"] = lambda v: {"data": fx.products({"UberX": 5000 + 1000 * (len(v["destinations"]) - 1)})}


def test_prices_are_for_the_whole_way(service, fake):
    dearer_with_stops(fake)
    out = service.ride_options(*ARGS[:2], None, stops=STOPS)
    assert points(last(fake, "Products")) == [10.1, 10.3, 10.2]
    assert out["options"][0]["price"]["cents"] == 7000
    assert [s["name"] for s in out["stops"]] == ["Example Home", "Example Street"]
    assert out["stop_1_matched_by"] == "saved_place" and out["stop_2_matched_by"] == "coordinates"
    assert "stops" not in service.ride_options(*ARGS[:2], None)


def test_the_ride_requested_is_the_one_previewed(booking_service, fake):
    dearer_with_stops(fake)
    svc = booking_service
    p = svc.request_ride(*ARGS, None, STOPS)
    assert p["ride"]["price"]["cents"] == 7000 and len(p["stops"]) == 2
    done = svc.request_ride(*ARGS, p["confirm_token"], STOPS)
    sent = last(fake, "TripRequest")
    assert points(sent) == [10.1, 10.3, 10.2] and sent["type"] == "ON_DEMAND"
    assert all(set(d) == set(sent["origin"]["location"]) for d in sent["destinations"])
    assert done["requested"] is True and len(done["stops"]) == 2 and "uber_ride_status" in done["next_step"]
    assert svc.ledger.spent_24h("XXD") == 7000
    assert svc.request_ride(*ARGS, p["confirm_token"], STOPS) == done and fake.ops().count("TripRequest") == 1


@pytest.mark.parametrize("other", [None, [], STOPS[:1], STOPS[::-1], ["Home", "10.4,20.4"]])
def test_an_approval_is_for_exactly_these_stops(booking_service, fake, other):
    token = booking_service.request_ride(*ARGS, None, STOPS)["confirm_token"]
    assert code(booking_service.request_ride, *ARGS, token, other) == "confirm_invalid"
    assert "TripRequest" not in fake.ops()


def test_an_approval_without_stops_does_not_cover_any(booking_service, fake):
    token = preview(booking_service)["confirm_token"]
    assert code(booking_service.request_ride, *ARGS, token, STOPS) == "confirm_invalid"
    joined = json.dumps([*STOPS, ARGS[1]])
    assert code(booking_service.request_ride, ARGS[0], joined, "UberX", None, token) == "confirm_invalid"
    assert booking_service.request_ride(*ARGS, token, [])["requested"] is True  # no stops, said twice


def test_a_dearer_way_needs_a_new_approval_with_its_stops(booking_service, fake):
    fake.quote_ttl = None  # Uber does not hold the approved price
    token = booking_service.request_ride(*ARGS, None, STOPS)["confirm_token"]
    fake.prices["UberX"] = 5600
    with pytest.raises(UberError) as exc:
        booking_service.request_ride(*ARGS, token, STOPS)
    again = exc.value.payload()["preview"]
    assert exc.value.code == "price_rose" and len(again["stops"]) == 2
    booking_service.request_ride(*ARGS, again["confirm_token"], STOPS)
    assert points(last(fake, "TripRequest")) == [10.1, 10.3, 10.2]


def test_the_person_is_asked_about_every_stop(booking_service):
    token = booking_service.request_ride(*ARGS, None, STOPS)["confirm_token"]
    text = booking_service.booking.approval_text("rq", token)
    assert text.index("Example Home") < text.index("Example Street") < text.index("Example Airport")
    assert "10.3, 20.3" in text


@pytest.mark.parametrize("stops", [["a"] * 5, [""], ["x" * 201], ["nowhere"]])
def test_bad_stops_are_refused(booking_service, fake, stops):
    assert code(booking_service.request_ride, *ARGS, None, stops) in {"invalid_argument", "place_not_found"}
    assert "Products" not in fake.ops()


def test_reserve_does_not_take_stops_silently(service, fake):
    with pytest.raises(UberError, match="invalid_argument"):
        service.ride_options(*ARGS[:2], None, "2030-01-01T10:00:00+00:00", "Etc/UTC", STOPS)
    assert fake.sent == []


def test_the_ledger_keeps_its_shape_for_the_previous_version(booking_service):
    token = booking_service.request_ride(*ARGS, None, STOPS)["confirm_token"]
    booking_service.request_ride(*ARGS, token, STOPS)
    inputs = json.loads(booking_service.ledger.path.read_text())["action_attempts"][token]["approval"]["inputs"]
    assert set(inputs) == {"pickup", "dropoff", "option", "payment"} and all(
        isinstance(v, str) for v in inputs.values()
    )


def test_over_mcp(tmp_path, fake):
    svc = make_service(tmp_path, fake, **CAPS)
    ride = {"pickup": ARGS[0], "dropoff": ARGS[1], "stops": STOPS}

    async def go():
        async with Client(create_server(svc)) as client:
            await client.call_tool("uber_ride_options", ride)
            p = (await client.call_tool("uber_request_ride", {**ride, "option": "UberX"})).data
            confirm = {**ride, "option": "UberX", "confirm": p["confirm_token"]}
            return (await client.call_tool("uber_request_ride", confirm)).data

    assert asyncio.run(go())["requested"] is True and points(last(fake, "TripRequest")) == [10.1, 10.3, 10.2]


def test_no_drop_off_text_can_stand_for_stops(booking_service, fake):
    """Every version strips the drop-off it is given, so a binding that starts with a space is out of its reach: also
    for a version without stops, which would otherwise book this approval's drop-off alone."""
    token = booking_service.request_ride(*ARGS, None, STOPS)["confirm_token"]
    bound = booking_service.ledger.pending(token, "rq")["inputs"]["dropoff"]
    assert bound != bound.strip()
    for text in (bound, bound.strip()):
        assert code(booking_service.request_ride, ARGS[0], text, "UberX", None, token) == "confirm_invalid"
    assert "TripRequest" not in fake.ops()
