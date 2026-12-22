"""Sign-in links (connect.py): made only for the caller's account, open without the bearer but only with the link's
id, single use and short-lived, and they only ever put a session into their own account."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from conftest import COOKIES, make_service
from fixtures import uber as fx
from signin_window import relay as relay_module
from signin_window.client import STATIC, LoginBusy
from signin_window.connections import SCRIPT_SOURCE
from signin_window.oidc import PAGE_HEADERS, OIDCConfig
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from uber_mcp import accounts, connect, server, web_identity
from uber_mcp import connections as connections_module
from uber_mcp.auth import require_bearer
from uber_mcp.config import ConfigError, Settings
from uber_mcp.connections import Connections, ConnectionsConfig
from uber_mcp.identity import BuildIdentity
from uber_mcp.server import Accounts
from uber_mcp.session import Session

HEADER = "X-Test-Account"
TOKEN = "proxy-test-token-0001"
OTHER_RIDER = "00000000-0000-4000-8000-000000000002"
ENV = {
    "UBER_TRUSTED_ACCOUNT_HEADER": HEADER,
    "UBER_DEFAULT_ACCOUNT": "main",
    "UBER_PUBLIC_URL": "https://example.com/uber",
    "UBER_LOGIN_URL": "http://uber-mcp-login:8080",
    "UBER_LOGIN_TOKEN": "l" * 32,
}
VNC_HTML = b"<!doctype html><html><head><script type=module>import UI from './app/ui.js';</script></head></html>"


class FakeLogin:
    """The login service: every window waits for the person until a test signs it in."""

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
        if path == "vnc.html":
            return 200, VNC_HTML, "text/html"
        return 200, b"export default {};", "text/javascript"

    async def bridge(self, login_id: str, view_token: str, ws) -> None:  # type: ignore[no-untyped-def]
        await ws.send_bytes(b"RFB 003.008\n")

    def sign_in(self, login_id: str, uuid: str = fx.RIDER, name: str = "Sam") -> None:
        self.states[login_id] = {"state": "signed_in", "host": "m.uber.com"}
        self.results[login_id] = {"account": {"uuid": uuid, "name": name}, "user_agent": "UA", "cookies": COOKIES}


@pytest.fixture
def login() -> FakeLogin:
    return FakeLogin()


@pytest.fixture
def registry(tmp_path: Path, fake) -> Accounts:
    """The default account "main" (signed in) and "second", added but not signed in."""
    default = make_service(tmp_path, fake, **ENV)
    accounts.add(default.settings, "second")
    return Accounts(default)


FLOWS: list[connect.ConnectFlow] = []
PORTALS: list[Connections] = []


class RecordedFlow(connect.ConnectFlow):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        FLOWS.append(self)


class RecordedConnections(Connections):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        PORTALS.append(self)


def browser_owner(client, account="second", *, subject=None):
    portal = PORTALS[-1]
    sid = secrets.token_urlsafe(32)
    portal.auth.store.save(
        sid,
        {
            "issuer": portal.config.oidc.issuer,
            "sub": subject or "subject-" + account,
            "name": "Example owner",
            "groups": ["mcp-test"],
            "claims": {},
            "expires": time.time() + 900,
        },
    )
    client.cookies.set(portal.auth.cookie, sid)


@pytest.fixture
def http(registry, login, monkeypatch):
    if os.name == "nt":
        pytest.skip("Hosted browser authentication requires POSIX private state")
    monkeypatch.setenv("MCP_BEARER_TOKEN", TOKEN)
    FLOWS.clear()
    PORTALS.clear()
    monkeypatch.setattr(server, "ConnectFlow", RecordedFlow)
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
    with TestClient(app, base_url="https://example.com", headers={"Origin": "https://example.com"}) as client:
        browser_owner(client)
        yield client


def tool(client, name: str, person: str | None = None) -> dict:
    headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {TOKEN}",
               "mcp-protocol-version": "2025-03-26", **({HEADER: person} if person else {})}  # fmt: skip
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": {}}}
    response = client.post("/mcp", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return json.loads(response.json()["result"]["content"][0]["text"])


def connection_action(client, action, **kwargs):
    if "data" not in kwargs:
        response = client.get("/connections/status")
        kwargs["data"] = {"revision": response.json()["revision"]} if response.status_code == 200 else {}
    return client.post("/connections/" + action, **kwargs)


def owner_link(client, account="second") -> str:
    browser_owner(client, account)
    link = tool(client, "uber_connect", account)
    assert link["url"] == "https://example.com/uber/"
    response = connection_action(client, "start", follow_redirects=False)
    assert response.status_code == 303
    return response.headers["location"].removeprefix("https://example.com/uber")


def uber_knows(fake, uuid: str) -> None:
    """Uber's account read answers as this rider (the proof after a sign-in compares it with the session)."""
    user = {**fx.user()["currentUser"], "uuid": uuid}
    fake.override["CurrentUserRidersWeb"] = lambda variables: {"data": {"currentUser": user}}


def second_session(registry) -> Session:
    settings = accounts.settings_for(registry.settings, "second")
    return Session(settings.session_path, settings.session_key)


def settled_state(client, path):
    """The lifespan poll can already own the completion hook when HTTP polls."""
    deadline = time.monotonic() + 5
    while True:
        state = client.get(path + "/state").json()
        if state["state"] not in relay_module.ACTIVE or time.monotonic() >= deadline:
            return state
        time.sleep(0.01)


# -- the tool -------------------------------------------------------------------------------------------------------


def test_the_link_is_for_the_callers_account_only(http, login):
    mine = tool(http, "uber_connect", "second")
    assert mine["account_id"] == "second" and mine["signed_in"] is False
    assert "expires_at" not in mine and "nothing else" in mine["next_step"]
    assert mine["url"] == "https://example.com/uber/"
    assert FLOWS[-1].relay.links("second") == []
    assert tool(http, "uber_connect", "main")["account_id"] == "main"
    assert tool(http, "uber_connect")["error"]["code"] == "account_not_connected"
    refused = tool(http, "uber_connect", "missing")
    assert refused["error"]["code"] == "account_not_connected"
    assert login.started == []  # making a link opens nothing


def test_without_a_public_url_links_are_not_offered(tmp_path, fake, monkeypatch):
    default = make_service(tmp_path, fake, **{**ENV, "UBER_PUBLIC_URL": ""})
    monkeypatch.setenv("MCP_BEARER_TOKEN", TOKEN)
    app = server.create_server(Accounts(default), auth=require_bearer()).http_app(**server.HTTP_OPTIONS)
    with TestClient(app) as client:
        payload = tool(client, "uber_connect", "main")
        assert payload["error"]["code"] == "connect_unavailable"
        assert "uber-mcp login" in payload["error"]["next_step"]
        assert tool(client, "uber_status", "main")["sign_in_links"] is False
        assert client.get("/connect/" + "a" * 32).status_code == 404


def test_status_and_the_sign_in_errors_point_to_uber_connect(http):
    assert tool(http, "uber_status", "second")["sign_in_links"] is True
    error = tool(http, "uber_ride_status", "second")["error"]
    assert error["code"] == "not_signed_in" and "uber_connect" in error["next_step"]


@pytest.mark.parametrize(
    "value",
    ["http://example.com/uber", "https://example.com/uber?x=1", "https://example.com/uber#x", "example.com",
     "https://example.com/a b", "ftp://example.com"],
)  # fmt: skip
def test_the_public_url_must_be_plain_https(value):
    with pytest.raises(ConfigError):
        Settings.from_env({"UBER_PUBLIC_URL": value})


def test_a_replaced_link_closes_its_window_and_opens_no_more(http, login):
    first = owner_link(http)
    assert http.post(first + "/start", json={}).json()["state"] == "starting"
    owner_link(http)
    for _ in range(50):
        if login.closed:
            break
        time.sleep(0.02)
    assert login.closed == ["login-00000000000"]
    assert http.post(first + "/start", json={}).status_code == 404


def test_a_new_link_replaces_the_old_one_and_links_are_rate_limited(http, login):
    first = owner_link(http)
    second = owner_link(http)
    assert http.get(first).status_code == 404 and http.get(second).status_code == 200
    for _ in range(relay_module.Relay.__init__.__kwdefaults__["links_per_hour"] - 2):
        owner_link(http)
    assert connection_action(http, "start", follow_redirects=False).status_code == 429
    assert tool(http, "uber_connect", "main")["account_id"] == "main"  # per account


# -- the page -------------------------------------------------------------------------------------------------------


def test_the_page_needs_the_authenticated_owner_and_is_never_cached_or_referred(http):
    path = owner_link(http)
    page = http.get(path)
    assert page.status_code == 200 and "Connect your Uber account" in page.text
    for response in (page, http.get(path + "/state"), http.get("/connect/" + "x" * 32)):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    # It names the account it connects and opens nothing until the person continues (a link preview cannot start it).
    assert "<b>second</b>" in page.text and "Continue to Uber" in page.text


@pytest.mark.parametrize("suffix", ["", "/state", "/novnc/vnc.html"])
def test_an_unknown_link_is_the_expired_page(http, suffix):
    response = http.get("/connect/" + "Z" * 32 + suffix)
    assert response.status_code == 404
    if not suffix:
        assert "expired" in response.text


def test_the_mcp_endpoint_still_needs_the_bearer(http):
    path = owner_link(http)
    response = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                         headers={"Accept": "application/json, text/event-stream", HEADER: "second",
                                  "Referer": "https://example.com/uber" + path})  # fmt: skip
    assert response.status_code == 401


def test_guessing_ids_is_slowed_down(http):
    headers = {"X-Forwarded-For": "203.0.113.7"}
    for _ in range(relay_module.MISSES_PER_ADDRESS):
        assert http.get("/connect/" + "Q" * 32 + "/state", headers=headers).status_code == 404
    assert http.get("/connect/" + "Q" * 32 + "/state", headers=headers).status_code == 429
    path = owner_link(http)
    assert http.get("/connect/" + "R" * 32, headers={"X-Forwarded-For": "203.0.113.8"}).status_code == 404
    # A real link always works, so nobody guessing can lock a person out of theirs.
    assert http.get(path, headers=headers).status_code == 200


def test_the_link_expires_and_closes_its_window(http, login, monkeypatch):
    path = owner_link(http)
    assert http.post(path + "/start", json={"layout": "phone"}).json()["state"] == "starting"
    for link in [x for flow in FLOWS for x in flow.relay.links("second")]:
        link.expires = 0  # past
    assert http.get(path).status_code == 404
    assert http.get(path + "/state").status_code == 404
    assert http.post(path + "/start", json={}).status_code == 404
    for _ in range(50):
        if login.closed:
            break
        time.sleep(0.02)
    assert login.closed == ["login-00000000000"]


# -- signing in -----------------------------------------------------------------------------------------------------


def test_a_sign_in_lands_in_the_links_account_only_and_is_proven(http, login, registry, fake):
    uber_knows(fake, OTHER_RIDER)
    path = owner_link(http)
    assert http.post(path + "/start", json={"layout": "phone"}).json()["state"] == "starting"
    assert login.started == ["phone"]
    assert http.get(path + "/state").json() == {
        "state": "waiting",
        "host": "auth.uber.com",
        "layout": "phone",
        "can_restart": True,
    }
    main_before = Session(registry.settings.session_path, registry.settings.session_key).status()["generation"]
    login.sign_in("login-00000000000", uuid=OTHER_RIDER, name="Sam")
    done = settled_state(http, path)
    assert done["state"] == "connected" and done["rider"] == "S•••"
    assert second_session(registry).account == {"uuid": OTHER_RIDER, "name": "Sam"}
    status = tool(http, "uber_status", "second")
    assert status["signed_in"] is True and status["account_id"] == "second"
    assert "CurrentUserRidersWeb" in fake.ops()  # proven with Uber as the rider
    assert Session(registry.settings.session_path, registry.settings.session_key).status()["generation"] == main_before
    # Single use: the page is gone and nothing more can start.
    assert http.get(path).status_code == 404
    assert http.post(path + "/start", json={}).json()["state"] == "connected"
    assert login.started == ["phone"]


def test_the_result_of_a_sign_in_is_never_shown(http, login, fake):
    uber_knows(fake, OTHER_RIDER)
    path = owner_link(http)
    http.post(path + "/start", json={})
    login.sign_in("login-00000000000", uuid=OTHER_RIDER)
    assert settled_state(http, path)["state"] == "connected"  # the relay may still be finishing the attempt
    body = http.get(path + "/state").text
    assert json.loads(body)["state"] == "connected"
    assert "s1" not in body and "cookies" not in body and OTHER_RIDER not in body


def test_a_different_rider_than_the_account_has_is_refused(http, login, registry, fake):
    uber_knows(fake, OTHER_RIDER)
    session = second_session(registry)
    session.write({"uuid": OTHER_RIDER, "name": "Kim"}, "UA", COOKIES)
    path = owner_link(http)
    http.post(path + "/start", json={})
    login.sign_in("login-00000000000", uuid=fx.RIDER.replace("1", "3"))
    assert settled_state(http, path)["state"] == "wrong_account"
    assert second_session(registry).account["uuid"] == OTHER_RIDER  # untouched
    # The same rider again is a fresh sign-in of that account: accepted.
    assert http.get(path).status_code == 200
    http.post(path + "/start", json={})
    login.sign_in("login-00000000001", uuid=OTHER_RIDER)
    assert settled_state(http, path)["state"] == "connected"
    assert Session(session.path).status()["generation"] == 2


def test_a_rider_another_account_holds_is_refused(http, login, registry):
    path = owner_link(http)
    http.post(path + "/start", json={})
    login.sign_in("login-00000000000", uuid=fx.RIDER)  # the default account's rider
    assert settled_state(http, path)["state"] == "in_use"
    assert second_session(registry).account is None


def test_busy_cancel_and_the_start_limit(http, login):
    path = owner_link(http)
    login.busy = True
    assert http.post(path + "/start", json={}).json()["state"] == "busy"
    login.busy = False
    assert http.post(path + "/start", json={}).json()["state"] == "starting"
    # Repeating start reports the open window (it may already be waiting) and opens no second one.
    assert http.post(path + "/start", json={}).json()["state"] in {"starting", "waiting"}
    assert len(login.started) == 1
    assert http.post(path + "/cancel").status_code == 204
    assert login.closed == ["login-00000000000"]
    assert http.get(path + "/state").json()["state"] == "cancelled"
    # The busy refusal opened nothing and does not count.
    for _ in range(relay_module.Relay.__init__.__kwdefaults__["max_starts"] - 1):
        http.post(path + "/start", json={})
        http.post(path + "/cancel")
    assert http.post(path + "/start", json={}).json()["state"] == "cancelled"  # used up
    assert http.get(path).status_code == 404


def test_a_failed_login_saves_nothing(http, login, registry):
    path = owner_link(http)
    http.post(path + "/start", json={})
    login.states["login-00000000000"] = {"state": "failed", "host": ""}
    assert http.get(path + "/state").json()["state"] == "failed"
    assert second_session(registry).account is None


def test_a_session_uber_refuses_is_reported_failed(http, login, fake):
    path = owner_link(http)
    http.post(path + "/start", json={})
    entered, release = threading.Event(), threading.Event()

    def refuse(_variables):
        entered.set()
        assert release.wait(5)
        return 401, "{}"

    fake.override["CurrentUserRidersWeb"] = refuse
    login.sign_in("login-00000000000", uuid=OTHER_RIDER)
    try:
        assert entered.wait(3)
        # Hold verification in the lifespan worker to reproduce the actual poll race.
        assert http.get(path + "/state").json()["state"] in relay_module.ACTIVE
    finally:
        release.set()
    assert settled_state(http, path)["state"] == "failed"


# -- the viewer -----------------------------------------------------------------------------------------------------


def test_the_viewer_is_novnc_plus_the_paste_add_on(http, login):
    path = owner_link(http)
    html = http.get(path + "/novnc/vnc.html?autoconnect=1")
    assert html.status_code == 200 and html.headers["x-frame-options"] == "SAMEORIGIN"
    assert html.content == VNC_HTML.replace(b"</head>", relay_module.PASTE_TAG + b"\n</head>")
    paste = http.get(path + "/novnc/paste.js")
    assert paste.status_code == 200 and paste.headers["content-type"].startswith("text/javascript")
    assert http.get(path + "/novnc/app/ui.js").status_code == 200
    for bad in ("/novnc/../vnc.html", "/novnc/.hidden", "/novnc/a/../../x"):
        assert http.get(path + bad).status_code == 404, bad


def test_the_live_view_needs_an_open_window(http, login):
    path = owner_link(http)
    with pytest.raises(WebSocketDisconnect), http.websocket_connect(path + "/vnc") as ws:
        ws.receive_bytes()
    http.post(path + "/start", json={})
    http.get(path + "/state")
    with http.websocket_connect(path + "/vnc", subprotocols=["binary"]) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n"


@pytest.mark.parametrize(
    "suffix,method",
    [("", "get"), ("/state", "get"), ("/start", "post"), ("/cancel", "post"), ("/novnc/vnc.html", "get")],
)
def test_wrong_owner_cannot_use_any_part_of_a_forwarded_link(http, suffix, method):
    path = owner_link(http)
    browser_owner(http, "main")
    response = getattr(http, method)(path + suffix)
    assert response.status_code == 404


def test_anonymous_links_require_browser_identity_and_never_accept_mcp_headers(http):
    path = owner_link(http)
    http.cookies.clear()
    page = http.get(path, follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"].startswith("/uber/connections/login?automatic=1&next=")
    for suffix in ("/state", "/novnc/vnc.html"):
        response = http.get(path + suffix, headers={"Authorization": f"Bearer {TOKEN}", HEADER: "second"})
        assert response.status_code == 404
    assert http.post(path + "/start", json={}).status_code == 404
    with pytest.raises(WebSocketDisconnect), http.websocket_connect(path + "/vnc", subprotocols=["binary"]):
        pass
    assert http.get("/connections/status").status_code == 401


def test_missing_oidc_configuration_refuses_browser_startup(registry, login, monkeypatch):
    for name in ("UBER_CONNECTIONS_ISSUER", "UBER_CONNECTIONS_CLIENT_ID", "UBER_CONNECTIONS_GROUP"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="Configure connections"):
        server.create_server(registry, login=login)


def test_owner_pin_happens_on_deliberate_start_not_status(http, registry):
    control = registry.get("second").session.connection
    assert http.get("/").status_code == 200
    assert http.get("/connections/status").status_code == 200
    assert control.read().get("owner") is None
    response = connection_action(http, "start", follow_redirects=False)
    assert response.status_code == 303
    assert control.read()["owner"] == {"issuer": "https://id.example.com", "sub": "subject-second"}


def test_connection_forms_and_viewer_start_enforce_origin(http):
    path = owner_link(http)
    for action in ("start", "disconnect", "logout"):
        assert http.post("/connections/" + action, headers={"Origin": "https://wrong.example.com"}).status_code == 403
    assert http.post(path + "/start", headers={"Origin": "https://wrong.example.com"}).status_code == 404


def test_failed_reconnect_keeps_the_previously_accepted_session(http, login, registry, fake):
    browser_owner(http, "main")
    path = owner_link(http, "main")
    before = registry.default.session.path.read_bytes()
    http.post(path + "/start", json={})
    fake.override["CurrentUserRidersWeb"] = (401, "{}")
    login.sign_in("login-00000000000", uuid=fx.RIDER)
    assert settled_state(http, path)["state"] == "failed"
    assert registry.default.session.path.read_bytes() == before


def test_disconnecting_during_candidate_verification_prevents_late_publication(http, login, registry, fake):
    browser_owner(http, "main")
    path = owner_link(http, "main")
    http.post(path + "/start", json={})

    def revoke(_variables):
        registry.default.session.connection.disconnect(registry.default.session)
        return {"data": fx.user()}

    fake.override["CurrentUserRidersWeb"] = revoke
    login.sign_in("login-00000000000", uuid=fx.RIDER)
    # The existing request can finish verification, but the persisted revision fences adoption.
    response = http.get(path + "/state")
    assert response.status_code in (200, 404)
    for _ in range(100):
        if FLOWS[-1].relay.links("main")[0].state == "failed":
            break
        time.sleep(0.01)
    assert not registry.default.session.path.exists()
    assert registry.default.session.connection.read()["state"] == "disconnected"


def test_disconnect_retains_history_and_reconnects_only_from_owner_page(http, registry, login, fake):
    browser_owner(http, "main")
    folder = registry.settings.state_dir
    ledger, audit = folder / "booking.json", folder / "audit.jsonl"
    ledger.write_text('{"synthetic":"history"}')
    audit.write_text("synthetic audit\n")
    response = connection_action(http, "disconnect", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/uber/"
    assert tool(http, "uber_connect", "main")["url"] == "https://example.com/uber/"
    assert ledger.read_text() == '{"synthetic":"history"}' and audit.read_text() == "synthetic audit\n"
    response = connection_action(http, "start", follow_redirects=False)
    path = response.headers["location"].removeprefix("https://example.com/uber")
    http.post(path + "/start", json={})
    login.sign_in("login-00000000000", uuid=fx.RIDER)
    assert settled_state(http, path)["state"] == "connected"
    assert registry.default.session.connection.read()["state"] == "active"
    assert tool(http, "uber_status", "main")["signed_in"]


def test_connect_mcp_link_does_not_replace_owner_attempt_or_mutate_controls(http, registry, login):
    path = owner_link(http)
    http.post(path + "/start", json={})
    control = registry.get("second").session.connection
    accepted_controls = control.path.read_bytes()
    attempt = FLOWS[-1].relay.links("second")[0]
    for _ in range(10):
        assert tool(http, "uber_connect", "second")["url"] == "https://example.com/uber/"
    assert FLOWS[-1].relay.links("second") == [attempt]
    assert control.path.read_bytes() == accepted_controls
    assert login.closed == [] and len(login.started) == 1
    assert http.get(path + "/state").json()["state"] == "waiting"


def test_old_forms_cannot_replace_new_attempt_disconnect_it_or_resume_after_disconnect(http, registry):
    first = http.get("/connections/status").json()["revision"]
    response = connection_action(http, "start", data={"revision": first}, follow_redirects=False)
    assert response.status_code == 303
    second = http.get("/connections/status").json()["revision"]
    assert second != first
    for action in ("start", "disconnect"):
        refused = connection_action(http, action, data={"revision": first}, follow_redirects=False)
        assert refused.status_code == 409
        assert '<a class="button" href="/uber/">Back to Uber connection</a>' in refused.text
        assert http.get("/").status_code == 200
    assert connection_action(http, "disconnect", data={"revision": second}, follow_redirects=False).status_code == 303
    current = http.get("/connections/status").json()["revision"]
    assert current != second
    assert connection_action(http, "start", data={"revision": second}, follow_redirects=False).status_code == 409
    assert registry.get("second", allow_disconnected=True).session.connection.read()["state"] == "disconnected"
    assert http.post("/connections/start", headers={"Origin": "https://example.com"}).status_code == 409


def test_reconnect_can_be_resumed_from_home_while_backend_access_stays_disconnected(http, registry):
    connection_action(http, "disconnect", follow_redirects=False)
    connection_action(http, "start", follow_redirects=False)
    state = http.get("/connections/status").json()
    home = http.get("/").text
    assert state["state"] == "connecting" and "Continue sign-in" in home and "Start new sign-in" in home
    assert registry.get("second", allow_disconnected=True).session.connection.read()["state"] == "disconnected"
    # Starting a new sign-in from the connecting screen cleanly replaces the active attempt.
    replaced = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    assert replaced.status_code == 303 and replaced.headers["location"] != state["url"]


def test_connecting_status_surfaces_active_layout_label(http):
    link_path = owner_link(http)
    assert http.post(f"{link_path}/start", json={"layout": "phone"}).status_code == 200
    state = http.get("/connections/status").json()
    assert state["state"] == "connecting"
    assert state["layout"] == "phone"
    assert state["label"] == "Sign-in in progress (mobile view)"
    assert "Sign-in in progress (mobile view)" in http.get("/").text


def test_start_new_signin_releases_single_slot_before_redirecting(http, login):
    from signin_window.client import LoginBusy

    original_start = login.start
    original_close = login.close

    def single_slot_start(layout="desktop", **params):
        if any(s.get("state") in ("starting", "waiting") for s in login.states.values()):
            raise LoginBusy()
        return original_start(layout, **params)

    def delayed_close(login_id, *, cancel_only=False):
        time.sleep(0.05)
        return original_close(login_id, cancel_only=cancel_only)

    login.start = single_slot_start
    login.close = delayed_close
    first = owner_link(http)
    assert http.post(f"{first}/start", json={"layout": "phone"}).json()["state"] == "starting"
    state = http.get("/connections/status").json()
    # Starting a new sign-in waits for the previous active window's slot to close before redirecting.
    replaced = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    assert replaced.status_code == 303
    new_path = replaced.headers["location"].removeprefix("https://example.com/uber")
    assert http.post(f"{new_path}/start", json={"layout": "desktop"}).json()["state"] == "starting"
    assert login.closed == ["login-00000000000"]


def test_start_new_signin_returns_recovery_when_previous_slot_stays_open(http, login):
    from signin_window.client import LoginBusy

    original_start = login.start
    original_close = login.close
    stuck = True

    def single_slot_start(layout="desktop", **params):
        if any(s.get("state") in ("starting", "waiting") for s in login.states.values()):
            raise LoginBusy()
        return original_start(layout, **params)

    def maybe_stuck_close(login_id, *, cancel_only=False):
        if stuck:
            # Simulate a backend that acknowledged cancellation while teardown timed out (still waiting).
            login.states[login_id]["state"] = "waiting"
            return
        return original_close(login_id, cancel_only=cancel_only)

    login.start = single_slot_start
    login.close = maybe_stuck_close
    first = owner_link(http)
    assert http.post(f"{first}/start", json={"layout": "phone"}).json()["state"] == "starting"
    assert http.get(f"{first}/state").json()["state"] == "waiting"
    state = http.get("/connections/status").json()
    # While the previous window is still closing, Start new sign-in returns 409 recovery instead of 303 -> busy.
    pending = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    assert pending.status_code == 409
    assert "still closing" in pending.text
    # A second retry while still stuck returns 409 without creating a replacement link.
    state = http.get("/connections/status").json()
    still_pending = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    assert still_pending.status_code == 409
    # Once the backend finishes closing, retrying Start new sign-in redirects cleanly and starts without LoginBusy.
    stuck = False
    state = http.get("/connections/status").json()
    replaced = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    assert replaced.status_code == 303
    new_path = replaced.headers["location"].removeprefix("https://example.com/uber")
    assert http.post(f"{new_path}/start", json={"layout": "desktop"}).json()["state"] == "starting"


def test_start_new_signin_rate_limit_preserves_active_window(http, login):
    first = owner_link(http)
    assert http.post(f"{first}/start", json={"layout": "phone"}).json()["state"] == "starting"
    state = http.get("/connections/status").json()
    FLOWS[-1].relay.links_per_hour = 1
    limited = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    assert limited.status_code == 429
    # The existing active sign-in window must remain open when replacement creation is refused.
    assert login.closed == []
    assert http.get(f"{first}/state").json()["state"] == "waiting"


def test_start_new_signin_waits_for_inflight_start_before_redirecting(http, login):
    import threading

    from signin_window.client import LoginBusy

    original_start = login.start
    original_close = login.close
    entered = threading.Event()
    release = threading.Event()
    slot_held = False

    def single_slot_inflight_start(layout="desktop", **params):
        nonlocal slot_held
        if slot_held or any(s.get("state") in ("starting", "waiting") for s in login.states.values()):
            raise LoginBusy()
        slot_held = True
        if not entered.is_set():
            entered.set()
            release.wait(timeout=5)
        return original_start(layout, **params)

    def releasing_close(login_id, *, cancel_only=False):
        nonlocal slot_held
        original_close(login_id, cancel_only=cancel_only)
        slot_held = False

    login.start = single_slot_inflight_start
    login.close = releasing_close
    first = owner_link(http)
    state = http.get("/connections/status").json()

    # Hold the first start inside backend.start() after claiming the single slot (relay link is still "ready").
    first_result = {}

    def run_first():
        first_result["response"] = http.post(f"{first}/start", json={"layout": "phone"})

    starter = threading.Thread(target=run_first, daemon=True)
    starter.start()
    assert entered.wait(timeout=5)

    # Release the held start slightly after replacement begins waiting on link.lock.
    threading.Timer(0.05, release.set).start()
    replaced = connection_action(http, "start", data={"revision": state["revision"]}, follow_redirects=False)
    starter.join(timeout=5)
    assert replaced.status_code == 303
    new_path = replaced.headers["location"].removeprefix("https://example.com/uber")
    assert http.post(f"{new_path}/start", json={"layout": "desktop"}).json()["state"] == "starting"
    assert login.closed == ["login-00000000000"]


def test_second_tab_cannot_see_or_start_replacement_while_previous_teardown_runs(http, login):
    import threading

    original_close = login.close
    closing_entered = threading.Event()
    allow_close_finish = threading.Event()

    def gated_close(login_id, *, cancel_only=False):
        closing_entered.set()
        allow_close_finish.wait(timeout=5)
        return original_close(login_id, cancel_only=cancel_only)

    login.close = gated_close
    first = owner_link(http)
    assert http.post(f"{first}/start", json={"layout": "phone"}).json()["state"] == "starting"
    state = http.get("/connections/status").json()

    result = {}

    def replace():
        result["response"] = connection_action(
            http, "start", data={"revision": state["revision"]}, follow_redirects=False
        )

    worker = threading.Thread(target=replace, daemon=True)
    worker.start()
    assert closing_entered.wait(timeout=5)

    # While teardown of the previous window is in progress, /connections/status must not expose the replacement link,
    # and direct access to the newly created link URL must be refused.
    mid_status = http.get("/connections/status").json()
    assert mid_status["state"] != "connecting"
    assert "url" not in mid_status
    new_links = [lnk for lnk in FLOWS[-1].relay.links("second") if lnk.url != "https://example.com/uber" + first]
    assert len(new_links) == 1
    new_path = new_links[0].url.removeprefix("https://example.com/uber")
    assert http.post(f"{new_path}/start", json={"layout": "desktop"}).status_code == 404

    allow_close_finish.set()
    worker.join(timeout=5)
    assert result["response"].status_code == 303
    assert http.post(f"{new_path}/start", json={"layout": "desktop"}).json()["state"] == "starting"


def test_another_owner_action_fails_promptly_while_lifecycle_cleanup_is_running(http, registry):
    from signin_window.state import exclusive_lock

    connection = registry.get("second", allow_disconnected=True).session.connection
    revision = connection.read()["epoch"]
    with exclusive_lock(connection.path.with_suffix(".lifecycle.lock"), timeout_seconds=0):
        for action in ("start", "disconnect"):
            assert (
                connection_action(http, action, data={"revision": revision}, follow_redirects=False).status_code == 409
            )
    assert connection.read()["epoch"] == revision
    assert FLOWS[-1].relay.links("second") == []


def test_signed_out_home_goes_straight_to_sign_in_and_an_unbound_person_is_refused_without_a_loop(http):
    http.cookies.clear()
    home = http.get("/", follow_redirects=False)
    assert home.status_code == 303 and home.headers["location"] == "/uber/connections/login?automatic=1"
    browser_owner(http, subject="subject-unbound")
    refused = http.get("/", follow_redirects=False)
    assert refused.status_code == 403 and "This sign-in cannot manage an Uber connection." in refused.text


def test_owner_links_open_the_window_without_the_intro(http):
    page = http.get(owner_link(http))
    assert page.status_code == 200 and '"autoStart": true' in page.text


def test_owned_http_pages_keep_one_escaped_host_footer_and_form_policy(monkeypatch, request):
    build = BuildIdentity("uber", '1.2.3" <dev>', "a" * 40)
    monkeypatch.setattr(web_identity, "build_identity", lambda: build)
    http = request.getfixturevalue("http")
    response = http.get("/")
    assert response.status_code == 200
    assert response.text.count('<footer id="connection-identity"') == 1
    assert 'data-service="uber"' in response.text
    assert 'data-version="1.2.3&quot; &lt;dev&gt;"' in response.text
    assert 'data-source-revision="' + build.source_revision + '"' in response.text
    assert "user-select:text" in response.text and "<dev>" not in response.text
    assert 'name=revision value="' in response.text and 'action="/uber/connections/start"' in response.text
    assert response.headers["cache-control"] == "no-store"
    assert SCRIPT_SOURCE in response.headers["content-security-policy"]
    browser_owner(http, subject="synthetic-unbound")
    refused = http.get("/")
    assert refused.status_code == 403
    assert refused.text.count('<footer id="connection-identity"') == 1


@pytest.mark.skipif(
    not web_identity.identity_kwargs(connections_module.BrowserAuth), reason="Pinned renderer has no host identity API"
)
def test_shared_browser_auth_http_outcomes_identify_the_host_without_private_details(monkeypatch, request):
    build = BuildIdentity("uber", '1.2.3" <dev>', "a" * 40)
    monkeypatch.setattr(web_identity, "build_identity", lambda: build)
    http = request.getfixturevalue("http")
    portal = PORTALS[-1]
    monkeypatch.setattr(
        portal.auth.client, "load_server_metadata", AsyncMock(side_effect=ValueError("synthetic-private-provider"))
    )
    for target, status in [
        ("/connections/login", 503),
        ("/connections/callback?code=synthetic-private-code&state=invalid", 403),
    ]:
        response = http.get(target, follow_redirects=False)
        assert response.status_code == status
        assert response.text.count('<footer id="connection-identity"') == 1
        assert 'data-service="uber"' in response.text
        assert 'data-version="1.2.3&quot; &lt;dev&gt;"' in response.text
        assert 'data-source-revision="' + build.source_revision + '"' in response.text
        assert "<dev>" not in response.text and "synthetic-private-" not in response.text
        assert response.headers["cache-control"] == "no-store"
        assert SCRIPT_SOURCE in response.headers["content-security-policy"]


@pytest.mark.skipif(
    not web_identity.identity_kwargs(connect.PageText), reason="Pinned renderer has no host identity API"
)
def test_connections_preserves_host_identity_when_it_configures_the_relay(monkeypatch, request):
    build = BuildIdentity("uber", '1.2.3" <dev>', "a" * 40)
    monkeypatch.setattr(web_identity, "build_identity", lambda: build)
    http = request.getfixturevalue("http")
    path = owner_link(http)
    for target, status in [(path, 200), ("/connect/" + "x" * 32, 404)]:
        response = http.get(target)
        assert response.status_code == status
        assert response.text.count('<footer id="page-identity"') == 1
        assert 'data-service="uber"' in response.text
        assert 'data-version="1.2.3&quot; &lt;dev&gt;"' in response.text
        assert 'data-source-revision="' + build.source_revision + '"' in response.text
        assert "<dev>" not in response.text and "user-select:text" in response.text
        assert response.headers["cache-control"] == "no-store"
    viewer = http.get(path + "/novnc/vnc.html")
    assert viewer.content == VNC_HTML.replace(b"</head>", relay_module.PASTE_TAG + b"\n</head>")


# -- connection page structure, suite switcher, escaping -------------------------------------------------------------


def _suite_json() -> str:
    return json.dumps(
        {
            "name": "Example Suite",
            "apps": [
                {
                    "label": "Uber",
                    "url": "https://example.com/uber/",
                    "section": "Accounts",
                    "description": "Rides and reservations",
                    "groups": ["mcp-test"],
                    "endpoint": True,
                },
                {
                    "label": "Shop",
                    "url": "https://shop.example.com/",
                    "section": "Accounts",
                    "description": "Orders and basket",
                    "groups": ["mcp-test"],
                },
            ],
            "endpoint": {
                "title": "Use with your assistant",
                "url": "https://tools.example.com/all/mcp",
            },
        }
    )


def test_connection_pages_render_badges_forms_escaping_and_suite_switcher(http, login, registry, monkeypatch):
    # Without SIGNIN_WINDOW_SUITE, no switcher is rendered.
    home = http.get("/").text
    assert 'class="badge warn">Sign-in needed</span>' in home
    assert 'class="suite-switch"' not in home
    assert 'action="/uber/connections/start"' in home
    assert 'action="/uber/connections/disconnect"' in home
    assert 'action="/uber/connections/logout"' in home
    assert "first Uber account you sign in with becomes linked" in home

    # Configure a suite directory and verify switcher + endpoint appear on signed-in pages.
    from signin_window.connections import SuiteDirectory

    portal = PORTALS[-1]
    portal.auth.suite_directory = SuiteDirectory.from_json(_suite_json())

    # 1. Connected state (main) with XSS-like owner name to verify escaping.
    sid = secrets.token_urlsafe(32)
    portal.auth.store.save(
        sid,
        {
            "issuer": portal.config.oidc.issuer,
            "sub": "subject-main",
            "name": 'Alex <script>alert(1)</script> "Owner"',
            "groups": ["mcp-test"],
            "claims": {},
            "expires": time.time() + 900,
        },
    )
    http.cookies.set(portal.auth.cookie, sid)
    connected = http.get("/").text
    assert 'class="badge ok">Connected</span>' in connected
    assert 'class="suite-switch"' in connected
    assert 'href="https://shop.example.com/"' in connected
    assert "https://tools.example.com/all/mcp" in connected
    assert "<script>alert(1)</script>" not in connected
    assert "Alex &lt;script&gt;alert(1)&lt;/script&gt; &quot;Owner&quot;" in connected
    assert 'action="/uber/connections/start"' in connected
    assert 'action="/uber/connections/disconnect"' in connected

    # 2. Disconnected state (after disconnect on main).
    rev = http.get("/connections/status").json()["revision"]
    disconnected_post = connection_action(http, "disconnect", data={"revision": rev}, follow_redirects=False)
    assert disconnected_post.status_code == 303 and disconnected_post.headers["location"] == "/uber/"
    disconnected = http.get("/").text
    assert 'class="badge">Disconnected</span>' in disconnected
    assert 'action="/uber/connections/start"' in disconnected
    assert 'action="/uber/connections/disconnect"' not in disconnected
    assert "same Uber account previously linked" in disconnected

    # 3. Connecting and saving states (second).
    browser_owner(http, "second")
    link_path = owner_link(http, "second")
    assert http.post(f"{link_path}/start", json={"layout": "phone"}).status_code == 200
    connecting = http.get("/").text
    assert 'class="badge info">Sign-in in progress (mobile view)</span>' in connecting
    assert "data-refresh" in connecting
    assert f'href="https://example.com/uber{link_path}"' in connecting
    assert 'action="/uber/connections/start"' in connecting

    for lnk in FLOWS[-1].relay.links("second"):
        lnk.state = "saving"
    saving = http.get("/").text
    assert 'class="badge info">Saving connection</span>' in saving
    assert "data-refresh" in saving
    for lnk in FLOWS[-1].relay.links("second"):
        lnk.closed = True

    # 4. Disconnecting state.
    conn = registry.get("second", allow_disconnected=True).session.connection
    current = conn.read()
    conn.save({**current, "state": "disconnecting"})
    disconnecting = http.get("/").text
    assert 'class="badge warn">Access stopped</span>' in disconnecting
    assert 'action="/uber/connections/disconnect"' in disconnecting
    assert "Finish disconnecting" in disconnecting
    conn.save({**current, "state": "active"})

    # 5. Session invalid state.
    second_settings = accounts.settings_for(registry.settings, "second")
    second_settings.session_path.write_text("corrupt")
    os.chmod(second_settings.session_path, 0o600)
    invalid = http.get("/").text
    assert 'class="badge bad">Action needed</span>' in invalid
    assert "Saved session unreadable" in invalid
    assert 'action="/uber/connections/disconnect"' in invalid
    second_settings.session_path.unlink(missing_ok=True)

    # 6. Recovery page (409 stale revision) keeps suite switcher.
    recovery = connection_action(http, "start", data={"revision": "stale-rev"}, follow_redirects=False)
    assert recovery.status_code == 409
    assert 'class="badge warn">Action needed</span>' in recovery.text
    assert 'class="suite-switch"' in recovery.text

    # 7. Refused page (403 unbound owner) keeps suite switcher and bad badge.
    browser_owner(http, subject="subject-unbound")
    refused = http.get("/")
    assert refused.status_code == 403
    assert 'class="badge bad">No access</span>' in refused.text
    assert 'class="suite-switch"' in refused.text
    assert 'action="/uber/connections/logout"' in refused.text


def test_canonical_root_home_redirects_legacy_paths_and_keeps_oidc_and_mcp(http, monkeypatch):
    # GET / serves the canonical home page with full PAGE_HEADERS.
    home = http.get("/", follow_redirects=False)
    assert home.status_code == 200
    for header, value in PAGE_HEADERS.items():
        assert home.headers[header] == value, header

    # Legacy GET /connections and GET /connections/ permanently redirect (308) to home with no-store.
    for legacy in ("/connections", "/connections/"):
        redirect = http.get(legacy, follow_redirects=False)
        assert redirect.status_code == 308, legacy
        assert redirect.headers["location"] == "/uber/", legacy
        assert redirect.headers["cache-control"] == "no-store", legacy

    # OIDC callback redirects (303) to canonical home (/uber/), not /uber/connections/.
    portal = PORTALS[-1]
    assert portal.auth.home == "/uber/"
    now = time.time()
    sid = secrets.token_urlsafe(32)
    portal.auth.store.save_pending(sid, "synthetic", {"pending_expires": now + 600}, expires=now + 600)
    http.cookies.set(portal.auth.cookie, sid)
    monkeypatch.setattr(
        portal.auth.client,
        "authorize_access_token",
        AsyncMock(
            return_value={
                "id_token": "synthetic-id-token",
                "userinfo": {
                    "iss": portal.config.oidc.issuer,
                    "sub": "subject-second",
                    "name": "Example owner",
                    "groups": ["mcp-test"],
                    "exp": now + 900,
                    "auth_time": now,
                },
            }
        ),
    )
    cb = http.get("/connections/callback?code=synthetic&state=synthetic", follow_redirects=False)
    assert cb.status_code == 303 and cb.headers["location"] == "/uber/"

    # POST /connections/disconnect PRG redirects (303) to canonical home.
    rev = http.get("/connections/status").json()["revision"]
    post = connection_action(http, "disconnect", data={"revision": rev}, follow_redirects=False)
    assert post.status_code == 303 and post.headers["location"] == "/uber/"

    # /mcp remains unaffected (works with bearer, 401 without bearer, no browser PAGE_HEADERS).
    status = tool(http, "uber_status", "main")
    assert status["account_id"] == "main" and status["sign_in_links"] is True
    unauth = http.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Accept": "application/json, text/event-stream", HEADER: "main"},
    )
    assert unauth.status_code == 401
    assert "x-frame-options" not in unauth.headers


def test_canonical_root_home_without_public_url_path_prefix(tmp_path, fake, login, monkeypatch):
    if os.name == "nt":
        pytest.skip("Hosted browser authentication requires POSIX private state")
    monkeypatch.setenv("MCP_BEARER_TOKEN", TOKEN)
    root_env = {**ENV, "UBER_PUBLIC_URL": "https://example.com"}
    default = make_service(tmp_path, fake, **root_env)
    accounts.add(default.settings, "second")
    reg = Accounts(default)
    config = ConnectionsConfig(
        OIDCConfig(
            issuer="https://id.example.com",
            client_id="test-connections",
            public_url="https://example.com",
            state_dir=reg.settings.state_dir / "browser-sessions",
            cookie_name="__Host-uber-connections",
            required_group="mcp-test",
            claim_names=(),
        ),
        {"subject-main": "main", "subject-second": "second"},
    )
    PORTALS.clear()
    monkeypatch.setattr(server, "Connections", RecordedConnections)
    app = server.create_server(reg, auth=require_bearer(), login=login, connections_config=config).http_app(
        **server.HTTP_OPTIONS
    )
    with TestClient(app, base_url="https://example.com", headers={"Origin": "https://example.com"}) as client:
        browser_owner(client, "second")
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200
        for header, value in PAGE_HEADERS.items():
            assert home.headers[header] == value, header
        for legacy in ("/connections", "/connections/"):
            redirect = client.get(legacy, follow_redirects=False)
            assert redirect.status_code == 308 and redirect.headers["location"] == "/"
            assert redirect.headers["cache-control"] == "no-store"
        rev = client.get("/connections/status").json()["revision"]
        post = connection_action(client, "disconnect", data={"revision": rev}, follow_redirects=False)
        assert post.status_code == 303 and post.headers["location"] == "/"
        assert tool(client, "uber_connect", "second")["url"] == "https://example.com/"


def test_signin_viewer_outcomes_name_account_and_explain_refusals():
    for key, expected in [
        ("connected", "<b>{rider}</b>"),
        ("wrong_account", "<b>{label}</b>"),
        ("in_use", "<b>{label}</b>"),
    ]:
        assert expected in connect.TEXT.outcomes[key]
    assert "<b>{label}</b>" in connect.TEXT.intro_html
    assert "stays linked to that Uber account" in connect.TEXT.intro_html
