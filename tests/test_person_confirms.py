"""UBER_PERSON_CONFIRMS: the client must put the approval to the person; a model cannot give it for them."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import pytest
import uvicorn
from conftest import make_service
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport
from fixtures import uber as fx
from test_booking import ARGS
from test_reservations import RESERVATION

from uber_mcp.server import HTTP_OPTIONS, create_server, question_name

pytest_plugins = ["test_reservations"]

CAPS = {"UBER_MAX_FARE": "XXD 100", "UBER_MAX_FARE_24H": "XXD 150"}
RIDE = dict(zip(("pickup", "dropoff", "option"), ARGS[:3], strict=True))


@pytest.fixture(params=["memory", "http"])
def connect(request):
    """An MCP client of ``svc``, in memory or over the stateless HTTP the server really runs."""
    stops = []

    def make(svc, handler=None, mode="auto"):
        mcp = create_server(svc)
        if request.param == "memory":
            return Client(mcp, elicitation_handler=handler, mode=mode)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        options = {k: v for k, v in HTTP_OPTIONS.items() if k in ("stateless_http", "json_response")}
        app = mcp.http_app(**options)
        runner = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=runner.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not runner.started and time.monotonic() < deadline:
            time.sleep(0.02)
        stops.append((runner, thread))
        return Client(StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp"), elicitation_handler=handler, mode=mode)

    make.kind = request.param
    yield make
    for runner, thread in stops:
        runner.should_exit = True
        thread.join(10)


def person(answer, seen):
    async def handler(message, response_type, params, context):
        seen.append(message)
        if answer in ("decline", "cancel"):
            return ElicitResult(action=answer)
        return ElicitResult(action="accept", content={"approve": answer})

    return handler


def call(client, tool, args):
    async def go():
        async with client:
            result = await client.call_tool(tool, args, raise_on_error=False)
            return json.loads(result.content[0].text)

    return asyncio.run(go())


@pytest.fixture
def strict(tmp_path, fake):
    return make_service(tmp_path, fake, UBER_PERSON_CONFIRMS="1", **CAPS)


def test_the_person_sees_the_ride_and_says_yes(connect, strict, fake):
    seen: list[str] = []
    token = strict.request_ride(*ARGS, None)["confirm_token"]
    done = call(connect(strict, person(True, seen)), "uber_request_ride", {**RIDE, "confirm": token})
    assert done["requested"] is True and fake.ops().count("TripRequest") == 1
    assert len(seen) == 1
    for part in ("UberX", "XXD 50.00", "Example Mall", "Example Airport", "Visa ••••0000"):
        assert part in seen[0]


@pytest.mark.parametrize("answer", [False, "decline", "cancel"])
def test_anything_but_yes_sends_nothing_and_ends_the_approval(connect, strict, fake, answer):
    token = strict.request_ride(*ARGS, None)["confirm_token"]
    args = {**RIDE, "confirm": token}
    assert call(connect(strict, person(answer, [])), "uber_request_ride", args)["error"]["code"] == "person_declined"
    assert call(connect(strict, person(True, [])), "uber_request_ride", args)["error"]["code"] == "confirm_invalid"
    assert "TripRequest" not in fake.ops()


def test_a_client_that_cannot_ask_cannot_book(connect, strict, fake):
    token = strict.request_ride(*ARGS, None)["confirm_token"]
    error = call(connect(strict), "uber_request_ride", {**RIDE, "confirm": token})["error"]
    assert error["code"] == "person_unreachable" and error["retryable"] is False
    assert "TripRequest" not in fake.ops()


def test_clients_of_earlier_protocols_are_asked_where_there_is_a_way_back(connect, strict, fake):
    seen: list[str] = []
    token = strict.request_ride(*ARGS, None)["confirm_token"]
    client = connect(strict, person(True, seen), mode="legacy")
    out = call(client, "uber_request_ride", {**RIDE, "confirm": token})
    if connect.kind == "memory":  # as over stdio
        assert out["requested"] is True and len(seen) == 1
    else:  # stateless HTTP has no open connection to ask over: refused, never assumed
        assert out["error"]["code"] == "person_unreachable" and "TripRequest" not in fake.ops()


def test_the_flag_is_never_guessed(tmp_path, fake):
    from uber_mcp.config import ConfigError

    with pytest.raises(ConfigError):
        make_service(tmp_path, fake, UBER_PERSON_CONFIRMS="yes please", **CAPS)


def test_previews_replays_and_unknown_tokens_ask_nobody(connect, strict, fake):
    seen: list[str] = []
    token = call(connect(strict, person(True, seen)), "uber_request_ride", RIDE)["confirm_token"]
    assert seen == []
    args = {**RIDE, "confirm": token}
    first = call(connect(strict, person(True, seen)), "uber_request_ride", args)
    assert call(connect(strict, person(True, seen)), "uber_request_ride", args) == first and len(seen) == 1
    unknown = call(connect(strict, person(True, seen)), "uber_request_ride", {**RIDE, "confirm": "rq_made_up"})
    assert unknown["error"]["code"] == "confirm_invalid" and len(seen) == 1
    assert fake.ops().count("TripRequest") == 1


def test_changed_arguments_are_refused_before_the_person_is_asked(connect, strict, fake):
    seen: list[str] = []
    token = strict.request_ride(*ARGS, None)["confirm_token"]
    args = {**RIDE, "dropoff": "Example Home", "confirm": token}
    assert call(connect(strict, person(True, seen)), "uber_request_ride", args)["error"]["code"] == "confirm_invalid"
    assert seen == [] and "TripRequest" not in fake.ops()


def test_cancelling_and_reserving_ask_too(connect, reserve, fake, tmp_path):
    svc, args, _ = reserve
    strict = make_service(tmp_path, fake, signed_in=False, UBER_PERSON_CONFIRMS="1", **CAPS)
    seen: list[str] = []
    token = strict.reserve_ride(**args)["confirm_token"]
    assert call(connect(strict, person(True, seen)), "uber_reserve_ride", {"confirm": token})["reserved"] is True
    assert args["pickup_at"] in seen[0] and "Etc/UTC" in seen[0] and "UberX" in seen[0]
    preview = strict.cancel_reservation(RESERVATION, None)
    cancel = {"id": RESERVATION, "confirm": preview["confirm_token"]}
    done = call(connect(strict, person(True, seen)), "uber_cancel_reservation", cancel)
    assert done["cancellation_accepted"] is True and "XX$0" in seen[1]
    fake.trip = fx.live_trip()
    token = strict.cancel_ride(None)["confirm_token"]
    assert call(connect(strict, person(False, seen)), "uber_cancel_ride", {"confirm": token})["error"]["code"] == (
        "person_declined"
    )
    assert fake.ops().count("TripCancel") == 1


def test_off_by_default(connect, booking_service, fake):
    seen: list[str] = []
    token = booking_service.request_ride(*ARGS, None)["confirm_token"]
    done = call(connect(booking_service, person(False, seen)), "uber_request_ride", {**RIDE, "confirm": token})
    assert done["requested"] is True and seen == []


def test_each_question_has_its_own_name(strict):
    """Answers name the question they belong to, so a client juggling two cannot swap them."""
    tokens = [strict.request_ride(*ARGS, None)["confirm_token"] for _ in range(2)]
    names = {question_name("default", t) for t in tokens} | {question_name("other", tokens[0])}
    assert len(names) == 3 and not any(t in n for t in tokens for n in names)


def test_cancelling_names_the_reservation(reserve, fake, tmp_path):
    svc, args, raw = reserve
    svc.reserve_ride(confirm=svc.reserve_ride(**args)["confirm_token"])
    first = svc.cancel_reservation(RESERVATION, None)["confirm_token"]
    raw["pickupTimeWithTimezone"] = {"isoString": "2030-01-02T03:04:05+00:00", "timezoneID": "Etc/UTC"}
    second = svc.cancel_reservation(RESERVATION, None)["confirm_token"]
    texts = [svc.booking.approval_text("rc", t) for t in (first, second)]
    assert texts[0] != texts[1] and args["pickup_at"] in texts[0] and "2030-01-02T03:04:05" in texts[1]
    assert "Example Mall" in texts[0] and "Example Airport" in texts[0]
    svc.cancel_reservation(RESERVATION, first)
    now = svc.ledger._clock()
    svc.ledger._clock = lambda: now + 49 * 3600
    svc.ledger.prune()
    assert "Example" not in svc.ledger.path.read_text() and list(svc.ledger.actions()) == [first]


def test_two_points_at_one_address_are_told_apart(strict):
    texts = []
    for point in ("10.21,20.21", "10.22,20.22"):
        token = strict.request_ride("Example Mall", point, "UberX", None, None)["confirm_token"]
        texts.append(strict.booking.approval_text("rq", token))
    assert "10.21, 20.21" in texts[0] and "10.22, 20.22" in texts[1]


def test_long_names_do_not_push_out_what_matters(strict, fake):
    long = fx.place(fx.MALL, "M" * 5000, 10.01, 20.01)
    fake.override["PudoResolveLocationPudoFragment"] = {"data": {"pudoResolveLocation": long}}
    text = strict.booking.approval_text("rq", strict.request_ride(*ARGS, None)["confirm_token"])
    assert "XXD 50.00" in text and "Visa ••••0000" in text and len(text) < 1200


def test_a_late_no_does_not_deny_a_ride_already_booked(strict, fake):
    """Two prompts for one token: the first yes books, the other is dismissed afterwards."""
    token = strict.request_ride(*ARGS, None)["confirm_token"]
    args = {**RIDE, "confirm": token}
    booked = []

    async def dismissed_late(message, response_type, params, context):
        booked.append(await asyncio.to_thread(strict.request_ride, *ARGS, token))
        return ElicitResult(action="decline")

    out = call(Client(create_server(strict), elicitation_handler=dismissed_late), "uber_request_ride", args)
    assert out == booked[0] and out["requested"] is True and fake.ops().count("TripRequest") == 1
    assert [e["outcome"] for e in strict.ledger.recent_audit(5)] == ["started", "succeeded"]


def test_reservations_without_a_readable_time_are_still_told_apart(reserve, fake):
    svc, args, raw = reserve
    other = "00000000-0000-4000-8000-0000000000e9"
    texts = []
    for rid, ms in ((RESERVATION, 4_000_000_000_000), (other, 4_000_086_400_000)):
        raw.update(reservationUUID=rid, targetPickupTimeMS=ms, pickupTimeWithTimezone=None)
        texts.append(svc.booking.approval_text("rc", svc.cancel_reservation(rid, None)["confirm_token"]))
        assert rid in texts[-1]
    assert "2096-10-02T07:06:40+00:00" in texts[0] and "2096-10-03T07:06:40+00:00" in texts[1]


def test_two_places_with_one_address_are_told_apart(strict, fake):
    texts = []
    for lat in (10.21, 10.22):
        same = fx.place(fx.MALL, "Terminal " + "x" * 200, lat, 20.2)
        fake.override["PudoResolveLocationPudoFragment"] = {"data": {"pudoResolveLocation": same}}
        strict.places._lookups.clear()
        texts.append(strict.booking.approval_text("rq", strict.request_ride(*ARGS, None)["confirm_token"]))
    assert "10.21, 20.2" in texts[0] and "10.22, 20.2" in texts[1]


def test_read_only_rejects_even_direct_calls(connect, booking_service, fake):
    from dataclasses import replace

    from uber_mcp.server import UberService

    svc = UberService(replace(booking_service.settings, read_only=True), transport=booking_service.uber.transport)
    actions = {
        "uber_request_ride": RIDE,
        "uber_reserve_ride": {},
        "uber_cancel_ride": {},
        "uber_cancel_reservation": {"id": RESERVATION},
    }

    async def go():
        async with connect(svc) as client:
            tools = await client.list_tools()
            assert {t.name for t in tools} == {
                "uber_places",
                "uber_ride_options",
                "uber_ride_status",
                "uber_reservation",
                "uber_trips",
                "uber_trip",
                "uber_account",
                "uber_status",
                "uber_connect",
            }
            instructions = client.instructions
            assert "read-only" in instructions.lower()
            for name, args in actions.items():
                assert name not in instructions and all(name not in (t.description or "") for t in tools)
                for extra in ({}, {"confirm": "a" * 32}):
                    result = await client.call_tool(name, {**args, **extra}, raise_on_error=False)
                    assert result.is_error and "unknown tool" in result.content[0].text.lower()
            assert not fake.ops()
            for name, args in [
                ("uber_status", {}),
                ("uber_account", {}),
                ("uber_ride_options", {"pickup": ARGS[0], "dropoff": ARGS[1]}),
            ]:
                result = await client.call_tool(name, args)
                caps = json.loads(result.content[0].text)["booking"]
                assert caps["read_only"] is True and caps["enabled"] is False

    asyncio.run(go())
