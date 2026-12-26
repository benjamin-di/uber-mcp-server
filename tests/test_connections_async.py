"""Async non-blocking I/O, single-read status, and lifecycle lock exclusion for Connections."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
from conftest import make_service
from signin_window.client import STATIC, LoginBusy
from signin_window.oidc import OIDCConfig

from uber_mcp import accounts, server
from uber_mcp.auth import require_bearer
from uber_mcp.connections import Connections, ConnectionsConfig
from uber_mcp.fsio import locked
from uber_mcp.server import Accounts

HEADER = "X-Test-Account"
TOKEN = "proxy-test-token-0001"
ENV = {
    "UBER_TRUSTED_ACCOUNT_HEADER": HEADER,
    "UBER_DEFAULT_ACCOUNT": "main",
    "UBER_PUBLIC_URL": "https://example.com/uber",
    "UBER_LOGIN_URL": "http://uber-mcp-login:8080",
    "UBER_LOGIN_TOKEN": "l" * 32,
}


class FakeLogin:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.closed: list[str] = []
        self.states: dict[str, dict] = {}
        self.results: dict[str, dict] = {}
        self.busy = False

    def start(self, layout: str) -> dict:
        if self.busy:
            raise LoginBusy("busy")
        login_id = f"login-{len(self.started):011d}"
        self.started.append(layout)
        self.states[login_id] = {"state": "waiting", "host": "auth.uber.com"}
        return {"id": login_id, "state": "starting", "view_token": "v" * 24}

    def state(self, login_id: str) -> dict:
        return self.states.get(login_id, {"state": "unknown"})

    def result(self, login_id: str) -> dict | None:
        return self.results.pop(login_id, None)

    def close(self, login_id: str, *, cancel_only: bool = False) -> None:
        if cancel_only and self.states.get(login_id, {}).get("state") in ("saving", "signed_in"):
            return
        self.closed.append(login_id)
        self.states.pop(login_id, None)

    def static(self, path: str, window_id: str | None = None) -> tuple[int, bytes, str]:
        if not STATIC.match(path):
            return 404, b"", "text/plain"
        return 200, b"export default {};", "text/javascript"

    async def bridge(self, login_id: str, view_token: str, ws) -> None:  # type: ignore[no-untyped-def]
        await ws.send_bytes(b"RFB 003.008\n")


def _build_portal_app(tmp_path: Path, fake, monkeypatch):
    if os.name == "nt":
        pytest.skip("Hosted browser authentication requires POSIX private state")
    monkeypatch.setenv("MCP_BEARER_TOKEN", TOKEN)
    default = make_service(tmp_path, fake, **ENV)
    accounts.add(default.settings, "second")
    registry = Accounts(default)
    login = FakeLogin()
    portals: list[Connections] = []

    class RecordedConnections(Connections):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            portals.append(self)

    monkeypatch.setattr(server, "Connections", RecordedConnections)
    config = ConnectionsConfig(
        OIDCConfig(
            issuer="https://id.example.com",
            client_id="test-connections",
            public_url=ENV["UBER_PUBLIC_URL"],
            state_dir=registry.settings.state_dir / "browser-sessions",
            cookie_name="__Host-uber-connections",
            required_group="mcp-test",
            claim_names=(),
        ),
        {"subject-main": "main", "subject-second": "second"},
    )
    app = server.create_server(registry, auth=require_bearer(), login=login, connections_config=config).http_app(
        **server.HTTP_OPTIONS
    )
    return app, portals[-1], registry, login


def _session_cookie(portal: Connections, account: str = "second") -> dict[str, str]:
    sid = secrets.token_urlsafe(32)
    portal.auth.store.save(
        sid,
        {
            "issuer": portal.config.oidc.issuer,
            "sub": f"subject-{account}",
            "name": "Example owner",
            "groups": ["mcp-test"],
            "claims": {},
            "expires": time.time() + 900,
        },
    )
    return {portal.auth.cookie: sid}


async def _asgi_request(
    app,
    method: str,
    path: str,
    *,
    cookies: dict[str, str],
    form: dict[str, str] | None = None,
    json_body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"host", b"example.com"),
        (b"origin", b"https://example.com"),
        (b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode("ascii")),
    ]
    body = b""
    if form is not None:
        body = urlencode(form).encode("ascii")
        raw_headers.append((b"content-type", b"application/x-www-form-urlencoded"))
    elif json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))
    raw_headers.append((b"content-length", str(len(body)).encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("example.com", 443),
    }

    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            resp_headers.update({k.decode("latin-1").lower(): v.decode("latin-1") for k, v in message["headers"]})
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def test_mutate_does_not_stall_event_loop_while_connection_lock_is_held(tmp_path, fake, monkeypatch):
    app, portal, registry, _login = _build_portal_app(tmp_path, fake, monkeypatch)
    cookies = _session_cookie(portal, "second")
    connection = registry.get("second", allow_disconnected=True).session.connection
    revision = connection.read()["epoch"]

    lock_acquired = threading.Event()
    hold_seconds = 0.25

    def hold_connection_lock():
        with locked(connection.lock_path):
            lock_acquired.set()
            time.sleep(hold_seconds)

    async def scenario():
        holder = threading.Thread(target=hold_connection_lock, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=5)

        ticks = 0
        stop_heartbeat = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not stop_heartbeat.is_set():
                await asyncio.sleep(0.02)
                ticks += 1

        hb_task = asyncio.create_task(heartbeat())
        try:
            status_code, _headers, _body = await _asgi_request(
                app,
                "POST",
                "/connections/start",
                cookies=cookies,
                form={"revision": revision},
            )
        finally:
            stop_heartbeat.set()
            await hb_task
            holder.join(timeout=5)

        assert status_code == 303
        assert ticks >= 5, f"Event loop stalled while waiting on .connection.lock (only {ticks} ticks)"

    asyncio.run(scenario())


def test_index_reads_connection_state_once_and_status_includes_rider_linked(tmp_path, fake, monkeypatch):
    app, portal, registry, _login = _build_portal_app(tmp_path, fake, monkeypatch)

    # Check status() directly for both unlinked ("second") and linked ("main") accounts.
    unlinked_status = portal.status({"account": "second", "name": "Example owner"})
    assert unlinked_status["rider_linked"] is False
    linked_status = portal.status({"account": "main", "name": "Example owner"})
    assert linked_status["rider_linked"] is True

    # Check disconnecting state label and rider_linked.
    second_conn = registry.get("second", allow_disconnected=True).session.connection
    original_state = second_conn.read()
    second_conn.save({**original_state, "state": "disconnecting"})
    disconnecting_status = portal.status({"account": "second", "name": "Example owner"})
    assert disconnecting_status["label"] == "Access stopped — finish disconnecting"
    assert disconnecting_status["rider_linked"] is False
    second_conn.save(original_state)

    # Spy on connection.read() during GET / (Connections.index()).
    read_calls = 0
    real_read = second_conn.read

    def counting_read():
        nonlocal read_calls
        read_calls += 1
        return real_read()

    monkeypatch.setattr(second_conn, "read", counting_read)
    cookies = _session_cookie(portal, "second")

    async def scenario():
        status_code, _headers, _body = await _asgi_request(app, "GET", "/", cookies=cookies)
        assert status_code == 200
        assert read_calls == 1, f"Expected 1 connection.read() call in index(), got {read_calls}"

        st_code, _st_headers, st_body = await _asgi_request(app, "GET", "/connections/status", cookies=cookies)
        assert st_code == 200
        assert json.loads(st_body)["rider_linked"] is False

    asyncio.run(scenario())


def test_concurrent_start_returns_409_while_relay_cancel_is_running(tmp_path, fake, monkeypatch):
    app, portal, registry, login = _build_portal_app(tmp_path, fake, monkeypatch)
    cookies = _session_cookie(portal, "second")

    original_close = login.close
    close_entered = threading.Event()
    allow_close = threading.Event()

    def gated_close(login_id: str, *, cancel_only: bool = False) -> None:
        close_entered.set()
        allow_close.wait(timeout=5)
        original_close(login_id, cancel_only=cancel_only)

    async def scenario():
        # Start an initial sign-in window so the next /connections/start will call relay.cancel().
        st_code, _, st_body = await _asgi_request(app, "GET", "/connections/status", cookies=cookies)
        assert st_code == 200
        rev0 = json.loads(st_body)["revision"]

        first_code, first_headers, _ = await _asgi_request(
            app, "POST", "/connections/start", cookies=cookies, form={"revision": rev0}
        )
        assert first_code == 303
        first_path = first_headers["location"].removeprefix("https://example.com/uber")
        start_code, _, _ = await _asgi_request(
            app, "POST", f"{first_path}/start", cookies=cookies, json_body={"layout": "phone"}
        )
        assert start_code == 200

        _, _, st1_body = await _asgi_request(app, "GET", "/connections/status", cookies=cookies)
        rev1 = json.loads(st1_body)["revision"]
        login.close = gated_close

        first_replace = asyncio.create_task(
            _asgi_request(app, "POST", "/connections/start", cookies=cookies, form={"revision": rev1})
        )
        try:
            deadline = time.monotonic() + 5
            while not close_entered.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert close_entered.is_set(), "First replacement never entered relay.cancel()"

            # Concurrent start must immediately get HTTP 409 from exclusive_lock(.lifecycle.lock, timeout=0).
            current_rev = registry.get("second", allow_disconnected=True).session.connection.read()["epoch"]
            concurrent_code, _, _ = await _asgi_request(
                app, "POST", "/connections/start", cookies=cookies, form={"revision": current_rev}
            )
            assert concurrent_code == 409
        finally:
            allow_close.set()

        first_result_code, _, _ = await first_replace
        assert first_result_code == 303

    asyncio.run(scenario())


def test_mutate_401_recovery_offloads_suite_lookup_off_event_loop(tmp_path, fake, monkeypatch):
    app, portal, _registry, _login = _build_portal_app(tmp_path, fake, monkeypatch)
    main_thread = threading.get_ident()
    suite_threads: list[int] = []
    original_suite = portal.auth.suite

    def tracked_suite(request):
        suite_threads.append(threading.get_ident())
        return original_suite(request)

    monkeypatch.setattr(portal.auth, "suite", tracked_suite)

    async def scenario():
        status_code, _headers, _body = await _asgi_request(
            app,
            "POST",
            "/connections/start",
            cookies={},
            form={"revision": "stale-rev"},
        )
        assert status_code == 401

    asyncio.run(scenario())
    assert suite_threads and all(tid != main_thread for tid in suite_threads)


def test_mutate_cancellation_keeps_lifecycle_lock_and_draining_until_worker_finishes(tmp_path, fake, monkeypatch):
    app, portal, registry, _login = _build_portal_app(tmp_path, fake, monkeypatch)
    svc = registry.get("second", allow_disconnected=True)
    cookies = _session_cookie(portal, "second")

    create_entered = threading.Event()
    allow_create = threading.Event()
    original_create = portal.flow.create

    def slow_create(service, *, expected_revision):
        create_entered.set()
        assert allow_create.wait(timeout=5)
        return original_create(service, expected_revision=expected_revision)

    monkeypatch.setattr(portal.flow, "create", slow_create)

    async def scenario():
        rev = svc.session.connection.read()["epoch"]
        task = asyncio.create_task(
            _asgi_request(app, "POST", "/connections/start", cookies=cookies, form={"revision": rev})
        )
        await asyncio.to_thread(create_entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # While the worker thread is still blocked in flow.create(), the lifecycle lock and draining state
        # must remain held so a concurrent start still gets HTTP 409.
        assert "second" in portal._draining_accounts
        concurrent_code, _, _ = await _asgi_request(
            app, "POST", "/connections/start", cookies=cookies, form={"revision": rev}
        )
        assert concurrent_code == 409
        allow_create.set()
        # Wait for the worker thread to finish and release draining state.
        for _ in range(100):
            if "second" not in portal._draining_accounts:
                break
            await asyncio.sleep(0.02)
        assert "second" not in portal._draining_accounts

    asyncio.run(scenario())
