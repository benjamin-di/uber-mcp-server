"""Server lifecycle: elicitation telemetry isolation and clean keep-alive thread shutdown."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest
from conftest import make_service
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from test_booking import ARGS

from uber_mcp import server
from uber_mcp.config import Settings
from uber_mcp.server import Accounts, _start_keepalive, create_server

CAPS = {"UBER_MAX_FARE": "XXD 100", "UBER_MAX_FARE_24H": "XXD 150"}
RIDE = dict(zip(("pickup", "dropoff", "option"), ARGS[:3], strict=True))


def _call_tool(client: Client, tool: str, args: dict) -> dict:
    async def go() -> dict:
        async with client:
            result = await client.call_tool(tool, args, raise_on_error=False)
            return json.loads(result.content[0].text)

    return asyncio.run(go())


@pytest.mark.parametrize("case", ["person_declined", "person_unreachable"])
def test_elicitation_decline_or_unreachable_preserves_last_error(tmp_path, fake, case):
    svc = make_service(tmp_path, fake, UBER_PERSON_CONFIRMS="1", **CAPS)
    token = svc.request_ride(*ARGS, None)["confirm_token"]
    svc.state.fail("uber_request_ride", "upstream_error")
    assert svc.status(check=False)["last_error"]["code"] == "upstream_error"

    async def decline(message, response_type, params, context):
        return ElicitResult(action="decline")

    handler = decline if case == "person_declined" else None
    out = _call_tool(
        Client(create_server(svc), elicitation_handler=handler), "uber_request_ride", {**RIDE, "confirm": token}
    )
    assert out["error"]["code"] == case
    assert svc.status(check=False)["last_error"]["code"] == "upstream_error"
    persisted = json.loads((tmp_path / "state.json").read_text())
    assert persisted["errors"]["uber_request_ride"]["code"] == "upstream_error"


def test_start_keepalive_returns_stopper_that_joins_thread(monkeypatch, service):
    entered = threading.Event()
    monkeypatch.setattr(server, "_keepalive_round", lambda registry, failed, stop=None: entered.set())

    before = {t.ident for t in threading.enumerate() if t.name == "keepalive"}
    stop = _start_keepalive(Accounts(service))
    try:
        assert entered.wait(timeout=5)
        created = [t for t in threading.enumerate() if t.name == "keepalive" and t.ident not in before]
        assert len(created) == 1
        thread = created[0]
        assert thread.is_alive()
        assert callable(stop)
        stop()
        assert not thread.is_alive()
    finally:
        if callable(stop):
            stop()


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("should_raise", [False, True])
def test_serve_stops_keepalive_in_finally(monkeypatch, tmp_path, transport, should_raise):
    stopped: list[bool] = []

    class FakeServer:
        def run(self, **kwargs):  # type: ignore[no-untyped-def]
            if should_raise:
                raise RuntimeError("synthetic run failure")

    monkeypatch.setattr(server, "create_server", lambda registry, auth=None: FakeServer())
    monkeypatch.setattr(server, "_start_keepalive", lambda registry: lambda: stopped.append(True))
    monkeypatch.setenv("MCP_BEARER_TOKEN", "x" * 32)
    settings = Settings.from_env({"UBER_STATE_DIR": str(tmp_path)})

    def invoke() -> None:
        if transport == "stdio":
            server.serve_stdio(settings)
        else:
            server.serve_http(settings, host="127.0.0.1", port=8000)

    if should_raise:
        with pytest.raises(RuntimeError, match="synthetic run failure"):
            invoke()
    else:
        invoke()

    assert stopped == [True]


def test_elicitation_helper_failure_still_records_telemetry(tmp_path, fake):
    svc = make_service(tmp_path, fake, UBER_PERSON_CONFIRMS="1", **CAPS)
    token = svc.request_ride(*ARGS, None)["confirm_token"]
    # Corrupt booking.json so approval_text() fails with booking_state_invalid during elicitation lookup.
    svc.ledger.path.write_text("{corrupt", encoding="utf-8")

    async def go() -> dict:
        async with Client(create_server(svc)) as client:
            res = await client.call_tool("uber_request_ride", {**RIDE, "confirm": token}, raise_on_error=False)
            return json.loads(res.content[0].text)

    out = asyncio.run(go())
    assert out["error"]["code"] == "booking_state_invalid"
    last_error = svc.state.snapshot()["last_error"]
    assert last_error is not None and last_error["code"] == "booking_state_invalid"


def test_keepalive_round_stops_between_accounts_when_signalled(tmp_path, fake):
    started_first = threading.Event()
    release_first = threading.Event()
    second_renewed = threading.Event()

    class StubService:
        def __init__(self, account_id: str, on_renew):
            self.account_id = account_id
            self._on_renew = on_renew

        def renew_sign_in(self):
            self._on_renew()
            return "ok"

        def keepalive_due(self, _failed):
            return False

        def monitor_reservations(self):
            pass

    class StubRegistry:
        def __init__(self):
            self.settings = type("S", (), {"keepalive_seconds": 60})()

        def prune(self):
            pass

        def all(self):
            return [
                StubService("first", lambda: (started_first.set(), release_first.wait(timeout=5))),
                StubService("second", lambda: second_renewed.set()),
            ]

    stop = threading.Event()
    worker = threading.Thread(target=server._keepalive_round, args=(StubRegistry(), {}, stop), daemon=True)
    worker.start()
    assert started_first.wait(timeout=5)
    stop.set()
    release_first.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not second_renewed.is_set()


def test_keepalive_round_stops_before_keepalive_and_after_prune():
    stop = threading.Event()
    keepalive_called = threading.Event()
    all_called = threading.Event()

    class StubService:
        account_id = "first"

        def renew_sign_in(self):
            return "ok"

        def keepalive_due(self, _failed):
            stop.set()
            return True

        def keepalive(self):
            keepalive_called.set()

        def monitor_reservations(self):
            pass

    class StubRegistry:
        def prune(self):
            pass

        def all(self):
            return [StubService()]

    server._keepalive_round(StubRegistry(), {}, stop)
    assert not keepalive_called.is_set()

    stop_prune = threading.Event()

    class PruneStopsRegistry:
        def prune(self):
            stop_prune.set()

        def all(self):
            all_called.set()
            return []

    server._keepalive_round(PruneStopsRegistry(), {}, stop_prune)
    assert not all_called.is_set()
