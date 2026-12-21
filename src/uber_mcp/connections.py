"""Owner-authenticated connection management; provider credentials and booking records stay application-owned."""

from __future__ import annotations

import html
import json
import os
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio.to_thread
from signin_window.connections import badge, disconnect_confirmation
from signin_window.connections import page as connection_page
from signin_window.oidc import BrowserAuth, OIDCConfig
from signin_window.state import PrivateStateBusyError, exclusive_lock
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

from .accounts import valid_id
from .config import ConfigError
from .connect import TEXT, ConnectFlow
from .errors import UberError
from .web_identity import identity_kwargs, legacy_footer


@dataclass(frozen=True)
class ConnectionsConfig:
    oidc: OIDCConfig
    bindings: dict[str, str]
    account_claim: str | None = None

    def __post_init__(self):
        if bool(self.bindings) == bool(self.account_claim):
            raise ConfigError("Choose subject bindings or an administrator-controlled account claim")
        if self.account_claim and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", self.account_claim):
            raise ConfigError("Invalid connections account claim")
        if any(not isinstance(sub, str) or not sub or not valid_id(account) for sub, account in self.bindings.items()):
            raise ConfigError("Connections bindings must map immutable subjects to configured account ids")
        if len(set(self.bindings.values())) != len(self.bindings):
            raise ConfigError("Each connection has one designated owner")

    @classmethod
    def from_env(cls, settings, env=None):
        env = os.environ if env is None else env
        try:
            claim = env.get("UBER_CONNECTIONS_ACCOUNT_CLAIM") or None
            path = env.get("UBER_CONNECTIONS_BINDINGS_FILE")
            bindings = json.loads(Path(path).read_text()) if path else {}
            if not isinstance(bindings, dict) or not env.get("UBER_CONNECTIONS_GROUP"):
                raise ValueError("bindings or group")
            secret_path = env.get("UBER_CONNECTIONS_CLIENT_SECRET_FILE")
            return cls(
                OIDCConfig(
                    issuer=env["UBER_CONNECTIONS_ISSUER"].rstrip("/"),
                    client_id=env["UBER_CONNECTIONS_CLIENT_ID"],
                    public_url=settings.public_url,
                    state_dir=settings.state_dir / "browser-sessions",
                    cookie_name="__Host-uber-connections",
                    required_group=env["UBER_CONNECTIONS_GROUP"],
                    claim_names=(claim,) if claim else (),
                    client_secret=Path(secret_path).read_text().strip() if secret_path else None,
                ),
                bindings,
                claim,
            )
        except (KeyError, ValueError, OSError, TypeError):
            raise ConfigError("Configure connections OIDC and its private account-owner bindings") from None


class Connections:
    def __init__(self, registry, client, config, *, clock=None, oidc_transport=None, flow_factory=ConnectFlow):
        self.registry, self.config = registry, config
        if config.oidc.state_dir.resolve() != (registry.settings.state_dir / "browser-sessions").resolve():
            raise ConfigError("Browser state must use this application's configured private state directory")
        self.prefix = urlsplit(config.oidc.public_url).path.rstrip("/")
        self.home = self.prefix + "/"
        self.path = self.prefix + "/connections/"
        self.auth = BrowserAuth(
            config.oidc,
            **({"clock": clock} if clock else {}),
            transport=oidc_transport,
            home="/",
            **identity_kwargs(BrowserAuth),
        )
        self.flow = flow_factory(
            registry,
            client,
            config.oidc.public_url,
            authorize=self.authorize,
            **({"clock": clock} if clock else {}),
            # Every link is bound to the signed-in owner who just pressed Connect (authorize refuses any other), so
            # the window opens at once: the intro only matters for a link handed to someone.
            text=replace(TEXT, reconnect=True, auto_start=True, return_url=self.home),
        )
        self._pending_close: dict[str, list] = {}
        self._draining_accounts: set[str] = set()

    def identity(self, request):
        person = self.auth.identity(request)
        if person is None:
            return None
        account = (
            self.config.bindings.get(person["sub"])
            if self.config.bindings
            else person["claims"].get(self.config.account_claim)
        )
        if not valid_id(account):
            return None
        try:
            service = self.registry.get(account, allow_disconnected=True)
            owner = service.session.connection.read().get("owner")
        except UberError:
            return None
        if owner is not None and owner != {"issuer": person["issuer"], "sub": person["sub"]}:
            return None
        return {**person, "account": account}

    def _authorize_sync(self, request, link, operation):
        person = self.auth.identity(request)
        if person is None or not link.context:
            return False
        account = (
            self.config.bindings.get(person["sub"])
            if self.config.bindings
            else person["claims"].get(self.config.account_claim)
        )
        if not valid_id(account) or account != link.context.owner:
            return False
        if link.closed or account in self._draining_accounts:
            return False
        try:
            connection = self.registry.get(account, allow_disconnected=True).session.connection
            control = connection.read()
            owner = control.get("owner")
            if owner is not None and owner != {"issuer": person["issuer"], "sub": person["sub"]}:
                return False
            if operation == "start":
                connection.bind_owner(person["issuer"], person["sub"])
                control = connection.read()
            return control["epoch"] == link.context.target and control["state"] != "disconnecting"
        except UberError:
            return False

    async def authorize(self, request, link, operation):
        return await anyio.to_thread.run_sync(self._authorize_sync, request, link, operation)

    def status(self, person):
        service = self.registry.get(person["account"], allow_disconnected=True)
        control = service.session.connection.read()
        session = service.session.status()
        if control["state"] == "disconnecting":
            return {
                "state": control["state"],
                "revision": control["epoch"],
                "label": "Access stopped — finish disconnecting"
                if control["state"] == "disconnecting"
                else "Disconnected",
                "account": session.get("account"),
                "saved_at": session.get("saved_at"),
            }
        pending = (
            []
            if person["account"] in self._draining_accounts
            else [
                link
                for link in self.flow.relay.links(person["account"])
                if not link.closed
                and link.state in ("ready", "starting", "waiting", "saving")
                and link.context
                and link.context.target == control["epoch"]
            ]
        )
        if pending:
            link = pending[-1]
            saving = link.state == "saving"
            layout = getattr(link, "layout", "")
            view_note = " (mobile view)" if layout == "phone" else " (desktop view)" if layout == "desktop" else ""
            return {
                "state": "saving" if saving else "connecting",
                "revision": control["epoch"],
                "label": "Saving connection" if saving else f"Sign-in in progress{view_note}",
                "url": link.url,
                "layout": layout,
                "account": session.get("account"),
            }
        if control["state"] == "disconnected":
            return {
                "state": "disconnected",
                "revision": control["epoch"],
                "label": "Disconnected",
                "account": session.get("account"),
                "saved_at": session.get("saved_at"),
            }
        if session.get("state") == "session_invalid":
            return {
                "state": "session_invalid",
                "revision": control["epoch"],
                "label": "Saved session unreadable",
                "account": session.get("account"),
                "saved_at": session.get("saved_at"),
            }
        present = bool(session.get("generation"))
        usable = present and session.get("state") != "dead"
        return {
            "state": "connected" if usable else "sign_in_needed",
            "revision": control["epoch"],
            "label": "Connection saved" if usable else "Sign-in needed",
            "account": session.get("account"),
            "saved_at": session.get("saved_at"),
            "verified_at": session.get("verified_at"),
        }

    def form(self, action, label, *, revision=None):
        field = ""
        if action != "logout":
            if revision is None:
                raise ValueError("Account forms require an observed revision")
            field = f'<input type=hidden name=revision value="{html.escape(revision, quote=True)}">'
        kind = (
            "danger"
            if action == "disconnect"
            else "quiet"
            if action == "logout"
            else "secondary"
            if label in ("Reconnect", "Start new sign-in")
            else ""
        )
        cls = f' class="{kind}"' if kind else ""
        form = (
            f'<form method=post action="{self.path}{action}">{field}<button{cls}>{html.escape(label)}</button></form>'
        )
        if action == "disconnect" and label.startswith("Disconnect"):
            return disconnect_confirmation(
                form,
                "Uber",
                "This stops this application from using your Uber connection. "
                "It does not cancel rides, delete booking history or change your booking limits.",
            )
        return form

    @staticmethod
    def _time_html(value: str | float | None) -> str:
        try:
            date = (
                datetime.fromtimestamp(value, UTC) if isinstance(value, int | float) else datetime.fromisoformat(value)  # type: ignore[arg-type]
            )
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            date = date.astimezone(UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            return "Not recorded"
        shown = f"{date.day} {date:%b %Y} at {date:%H:%M} UTC"
        return f'<time datetime="{date.isoformat()}">{shown}</time>'

    def _facts(self, rows: list[tuple[str, str]]) -> str:
        items = "".join(f"<dt>{html.escape(label)}</dt><dd>{value}</dd>" for label, value in rows)
        return f'<dl class="facts">{items}</dl>'

    @staticmethod
    async def expected_revision(request):
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            raise ValueError("Reload the connection before changing it")
        body = bytearray()
        async for part in request.stream():
            body.extend(part)
            if len(body) > 4096:
                raise ValueError("Bounded connection form")
        values = parse_qs(body.decode("ascii"), max_num_fields=8).get("revision", [])
        if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", values[0]):
            raise ValueError("A connection revision is required")
        return values[0]

    async def index(self, request):
        if self.auth.identity(request) is None:
            return self.auth.entry(request)
        suite = self.auth.suite(request)
        person = self.identity(request)
        if person is None:  # signed in, but no Uber connection here is theirs: sending them to sign-in would loop
            body = (
                '<section class="panel hero"><div class="card-head"><h2>Access not configured</h2>'
                + badge("No access", "bad")
                + "</div><p>This sign-in cannot manage an Uber connection.</p>"
                '<p class="muted">Sign in with another account, or ask your administrator to check access.</p>'
                '<div class="actions">' + self.form("logout", "Sign out") + "</div></section>"
            )
            return HTMLResponse(self.page("Uber", body, suite=suite), status_code=403)
        state = self.status(person)
        control = self.registry.get(person["account"], allow_disconnected=True).session.connection.read()
        rider_linked = bool(control.get("rider"))
        account_name = state.get("account")
        escaped_account = html.escape(account_name) if account_name else ""
        disconnect_block = (
            self.form("disconnect", "Disconnect Uber", revision=state["revision"])
            if state["state"] not in ("disconnected", "disconnecting")
            else ""
        )
        callout = (
            '<div class="callout info"><p>Connecting Uber does not give an assistant permission to use it '
            "or change booking limits and confirmations.</p></div>"
        )
        logout_row = '<div class="actions">' + self.form("logout", "Sign out") + "</div>"
        kind = state["state"]
        if kind == "connected":
            hero = (
                '<section class="panel hero"><div class="card-head"><h2>Uber account</h2>'
                + badge("Connected", "ok")
                + "</div>"
                + (f"<p><b>Rider {escaped_account}</b></p>" if escaped_account else "<p><b>Connected</b></p>")
                + '<p class="muted">Ready for rides, trip status and reservations. '
                "Uber access is checked when used.</p>"
                '<div class="actions">'
                + self.form("start", "Reconnect", revision=state["revision"])
                + "</div></section>"
            )
            rows = [("Uber account", f"Rider {escaped_account}" if escaped_account else "Connected")]
            if state.get("saved_at"):
                rows.append(("Saved", self._time_html(state["saved_at"])))
            rows.append(
                ("Last checked", self._time_html(state["verified_at"]) if state.get("verified_at") else "When used")
            )
            rows.append(("Signed in as", html.escape(person["name"])))
            details = f"<article><h2>Connection details</h2>{self._facts(rows)}{disconnect_block}</article>"
            body = hero + details + callout + logout_row
        elif kind == "connecting":
            if escaped_account:
                lead = f"<p>Reconnecting <b>Rider {escaped_account}</b>.</p>"
                sub = "Sign in with the same Uber account. This page updates automatically."
            elif rider_linked:
                lead = "<p>Sign in with the same Uber account already linked to this connection.</p>"
                sub = "A different Uber account will be refused. This page updates automatically."
            else:
                lead = "<p>Sign in to the Uber account you want to link to this connection.</p>"
                sub = "This page updates automatically while you sign in."
            hero = (
                '<section class="panel hero"><div class="card-head"><h2>Finish signing in to Uber</h2>'
                + badge(state["label"], "info")
                + f'</div>{lead}<p class="muted">{sub}</p><div class="actions">'
                f'<a class="button" href="{html.escape(state["url"], quote=True)}">Continue sign-in</a>'
                + self.form("start", "Start new sign-in", revision=state["revision"])
                + "</div></section>"
            )
            rows = [
                ("Uber account", f"Rider {escaped_account}" if escaped_account else "Pending sign-in"),
                ("Signed in as", html.escape(person["name"])),
            ]
            details = f"<article><h2>Connection details</h2>{self._facts(rows)}{disconnect_block}</article>"
            body = hero + details + callout + logout_row
        elif kind == "saving":
            hero = (
                '<section class="panel hero"><div class="card-head"><h2>Saving your Uber connection</h2>'
                + badge("Saving connection", "info")
                + "</div><p>Verifying your Uber sign-in and saving the connection.</p>"
                '<p class="muted">You can close this page while the connection is saved.</p></section>'
            )
            rows = [
                ("Uber account", f"Rider {escaped_account}" if escaped_account else "Checking…"),
                ("Signed in as", html.escape(person["name"])),
            ]
            details = f"<article><h2>Connection details</h2>{self._facts(rows)}{disconnect_block}</article>"
            body = hero + details + callout + logout_row
        elif kind == "disconnecting":
            hero = (
                '<section class="panel hero"><div class="card-head"><h2>Finish disconnecting Uber</h2>'
                + badge("Access stopped", "warn")
                + "</div><p>Access to Uber has been stopped, but cleanup did not finish.</p>"
                '<p class="muted">Select Finish disconnecting to clear the saved session. '
                "Rides, booking history and limits are not affected.</p>"
                '<div class="actions">'
                + self.form("disconnect", "Finish disconnecting", revision=state["revision"])
                + "</div></section>"
            )
            body = hero + logout_row
        elif kind == "session_invalid":
            hero = (
                '<section class="panel hero"><div class="card-head"><h2>Saved session unreadable</h2>'
                + badge("Action needed", "bad")
                + "</div><p>The saved Uber session could not be read.</p>"
                '<p class="muted">Disconnect Uber first or ask your administrator to check the session key, '
                "then reconnect.</p></section>"
            )
            details = (
                "<article><h2>Disconnect and start over</h2>"
                "<p>Disconnecting clears the unreadable session file without cancelling rides or changing "
                f"booking history and limits.</p>{disconnect_block}</article>"
            )
            body = hero + details + logout_row
        elif kind == "disconnected":
            if rider_linked:
                lead = "<p>This application can no longer use your Uber account.</p>"
                sub = (
                    "Your booking history and limits were kept. Reconnecting requires the same Uber account "
                    "previously linked to this connection."
                )
                acct_fact = "Linked account (disconnected)"
            else:
                lead = "<p>This application is not connected to Uber.</p>"
                sub = "Your booking history and limits are unchanged."
                acct_fact = "Not connected"
            hero = (
                '<section class="panel hero"><div class="card-head"><h2>Uber is disconnected</h2>'
                + badge("Disconnected", "neutral")
                + f'</div>{lead}<p class="muted">{sub}</p><div class="actions">'
                + self.form("start", "Connect", revision=state["revision"])
                + "</div></section>"
            )
            rows = [("Uber account", acct_fact), ("Signed in as", html.escape(person["name"]))]
            details = f"<article><h2>Connection details</h2>{self._facts(rows)}</article>"
            body = hero + details + callout + logout_row
        else:  # sign_in_needed
            first_adoption = not escaped_account and not rider_linked
            if first_adoption:
                heading = "Connect your Uber account"
                lead = "<p>No Uber account is connected yet.</p>"
                sub = (
                    "Sign in to the Uber account you want this connection to use. The first Uber account you "
                    "sign in with becomes linked to this connection."
                )
            else:
                heading = "Sign in to Uber again"
                lead = (
                    f"<p><b>Rider {escaped_account}</b> needs a fresh sign-in.</p>"
                    if escaped_account
                    else "<p>Your linked Uber account needs a fresh sign-in.</p>"
                )
                sub = (
                    "Sign in with the same Uber account already linked to this connection. "
                    "A different Uber account will be refused."
                )
            hero = (
                f'<section class="panel hero"><div class="card-head"><h2>{heading}</h2>'
                + badge("Sign-in needed", "warn")
                + f'</div>{lead}<p class="muted">{sub}</p><div class="actions">'
                + self.form("start", "Connect", revision=state["revision"])
                + "</div></section>"
            )
            if first_adoption:
                guide = (
                    '<article><h2>How to connect</h2><ol class="steps">'
                    "<li>Select <b>Connect</b> to open Uber’s sign-in window.</li>"
                    "<li>Sign in to your own Uber account with your password or a code from Uber. "
                    "Device passkeys are not available in the remote window.</li>"
                    "<li>Return here when finished; the status updates on its own.</li>"
                    f"</ol>{callout}{disconnect_block}</article>"
                )
                body = hero + guide + logout_row
            else:
                rows = [("Uber account", f"Rider {escaped_account}" if escaped_account else "Linked account")]
                if state.get("saved_at"):
                    rows.append(("Saved", self._time_html(state["saved_at"])))
                if state.get("verified_at"):
                    rows.append(("Last checked", self._time_html(state["verified_at"])))
                rows.append(("Signed in as", html.escape(person["name"])))
                details = f"<article><h2>Connection details</h2>{self._facts(rows)}{disconnect_block}</article>"
                body = hero + details + callout + logout_row
        return HTMLResponse(
            self.page(
                "Uber",
                body,
                intro="Manage the Uber account your assistant uses for rides and reservations.",
                refresh=kind in ("connecting", "saving"),
                suite=suite,
            ),
        )

    async def state(self, request):
        person = self.identity(request)
        return JSONResponse(self.status(person)) if person else Response("Sign-in required", status_code=401)

    def recovery(self, message, *, status_code, request=None):
        heading, label, tone = {
            401: ("Sign-in expired", "Sign-in needed", "warn"),
            409: ("Try again", "Action needed", "warn"),
            429: ("Too many attempts", "Temporarily limited", "warn"),
        }.get(status_code, ("Could not save change", "Unavailable", "bad"))
        body = (
            f'<article><div class="card-head"><h2>{heading}</h2>{badge(label, tone)}</div>'
            f"<p>{html.escape(message)}</p>"
            f'<div class="actions"><a class="button" href="{html.escape(self.home, quote=True)}">'
            "Back to Uber connection</a></div></article>"
        )
        suite = self.auth.suite(request) if request is not None else None
        return HTMLResponse(self.page("Uber", body, suite=suite), status_code=status_code)

    @staticmethod
    def _link_still_open(link) -> bool:
        with link.lock:
            return link.window_id is not None or link.closing or link.state in ("starting", "waiting", "saving")

    async def start(self, request):
        return await self.mutate(request, "start")

    async def disconnect(self, request):
        return await self.mutate(request, "disconnect")

    async def mutate(self, request, operation):
        person = self.identity(request)
        if person is None:
            return self.recovery(
                "Your Connections sign-in expired. Return to Uber connection to sign in again.",
                status_code=401,
                request=request,
            )
        if not self.auth.origin_ok(request):
            return Response("Request refused", status_code=403)
        service = self.registry.get(person["account"], allow_disconnected=True)
        connection = service.session.connection
        try:
            expected = await self.expected_revision(request)
            with exclusive_lock(connection.path.with_suffix(".lifecycle.lock"), timeout_seconds=0):
                if connection.read()["epoch"] != expected:
                    raise ValueError("Connection changed; reload")
                connection.bind_owner(person["issuer"], person["sub"])
                if operation == "start":
                    account = person["account"]
                    still_open = []
                    for held in self._pending_close.get(account, ()):
                        await anyio.to_thread.run_sync(lambda target=held: self.flow.relay.cancel(target))
                        if self._link_still_open(held):
                            still_open.append(held)
                    if still_open:
                        self._pending_close[account] = still_open
                        return self.recovery(
                            "The previous sign-in window is still closing. "
                            "Return to your Uber connection and wait a moment before starting a new sign-in.",
                            status_code=409,
                            request=request,
                        )
                    self._pending_close.pop(account, None)
                    previous = self.flow.relay.links(account)
                    if any(old.state == "saving" for old in previous):
                        return self.recovery(
                            "A previous sign-in is still finishing. "
                            "Return to your Uber connection and wait a moment before trying again.",
                            status_code=409,
                            request=request,
                        )
                    self._draining_accounts.add(account)
                    try:
                        link = self.flow.create(service, expected_revision=expected)
                        # Cancel every replaced link unconditionally so cancel() acquires link.lock and waits for
                        # any in-flight start() or backend teardown to complete before exposing the replacement.
                        for old in previous:
                            await anyio.to_thread.run_sync(lambda held=old: self.flow.relay.cancel(held))
                            if self._link_still_open(old):
                                still_open.append(old)
                        if still_open:
                            self._pending_close[account] = still_open
                            for created in self.flow.relay.links(account):
                                if created.url == link["url"]:
                                    created.closed = True
                            return self.recovery(
                                "The previous sign-in window is still closing. "
                                "Return to your Uber connection and wait a moment before starting a new sign-in.",
                                status_code=409,
                                request=request,
                            )
                    finally:
                        self._draining_accounts.discard(account)
                    return RedirectResponse(link["url"], status_code=303)
                await anyio.to_thread.run_sync(lambda: connection.disconnect(service.session))
                for link in self.flow.relay.links(person["account"]):
                    await anyio.to_thread.run_sync(lambda held=link: self.flow.relay.cancel(held))
        except (ValueError, PrivateStateBusyError):
            return self.recovery(
                "This connection changed, or another action is still running. "
                "Return to your Uber connection and check its status before trying again.",
                status_code=409,
                request=request,
            )
        except UberError as exc:
            if exc.code == "connect_limited":
                return self.recovery(
                    "Too many sign-in attempts were started recently. Wait a few minutes before trying again.",
                    status_code=429,
                    request=request,
                )
            return self.recovery(
                "We could not finish this change. "
                "Return to your Uber connection and check its status before trying again.",
                status_code=409 if operation == "start" else 503,
                request=request,
            )
        except OSError:
            return self.recovery(
                "We could not finish this change. "
                "Return to your Uber connection and check its status before trying again.",
                status_code=503,
                request=request,
            )
        return RedirectResponse(self.home, status_code=303)

    async def redirect_home(self, _request):
        return RedirectResponse(self.home, status_code=308, headers={"cache-control": "no-store"})

    def app(self):
        app = Starlette(
            routes=[
                Route("/", self.redirect_home, methods=["GET"]),
                Route("/status", self.state),
                Route("/start", self.start, methods=["POST"]),
                Route("/disconnect", self.disconnect, methods=["POST"]),
                *self.auth.routes(prefix=""),
            ]
        )
        return self.auth.middleware(app)

    def routes(self):
        return [
            Route("/", self.index, methods=["GET"], middleware=[Middleware(self.auth.middleware)]),
            Route("/connections", self.redirect_home, methods=["GET"]),
            Mount("/connections", app=self.app()),
        ]

    def viewer_app(self):
        app, portal = self.flow.app(), self

        async def protected(scope, receive, send):
            request = HTTPConnection(scope)
            if scope["type"] == "http" and scope.get("method") == "GET" and portal.auth.identity(request) is None:
                path = scope.get("path", "")
                link_id = path.rsplit("/", 1)[-1]
                if re.fullmatch(r"[A-Za-z0-9_-]{32,64}", link_id):
                    target = portal.prefix + "/connect/" + link_id
                    return await portal.auth.entry(Request(scope), next=target)(scope, receive, send)
            await app(scope, receive, send)

        return protected

    def page(self, title, body, *, intro="", refresh=False, suite=None):
        metadata = identity_kwargs(connection_page)
        extra = {}
        if intro:
            extra["intro"] = intro
        if suite is not None:
            extra["suite"] = suite
        markup = connection_page(title, body, refresh=refresh, login_url=self.path + "login", **extra, **metadata)
        if metadata:
            return markup
        before, closing, after = markup.rpartition("</main>")
        return before + legacy_footer() + closing + after
