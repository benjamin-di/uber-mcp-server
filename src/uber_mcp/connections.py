"""Owner-authenticated connection management; provider credentials and booking records stay application-owned."""

from __future__ import annotations

import html
import json
import os
import re
from dataclasses import dataclass, replace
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
from .connections_views import render_state_body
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

    def _resolve_identity(self, request, *, auth_person=None):
        person = self.auth.identity(request) if auth_person is None else auth_person
        if person is None:
            return None, None, None
        account = (
            self.config.bindings.get(person["sub"])
            if self.config.bindings
            else person["claims"].get(self.config.account_claim)
        )
        if not valid_id(account):
            return None, None, None
        try:
            service = self.registry.get(account, allow_disconnected=True)
            control = service.session.connection.read()
        except UberError:
            return None, None, None
        owner = control.get("owner")
        if owner is not None and owner != {"issuer": person["issuer"], "sub": person["sub"]}:
            return None, None, None
        return {**person, "account": account}, service, control

    def identity(self, request):
        person, _, _ = self._resolve_identity(request)
        return person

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

    def _status_for(self, person, service, control):
        session = service.session.status()
        rider_linked = bool(control.get("rider"))
        if control["state"] == "disconnecting":
            return {
                "state": control["state"],
                "revision": control["epoch"],
                "label": "Access stopped — finish disconnecting",
                "account": session.get("account"),
                "saved_at": session.get("saved_at"),
                "rider_linked": rider_linked,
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
                "rider_linked": rider_linked,
            }
        if control["state"] == "disconnected":
            return {
                "state": "disconnected",
                "revision": control["epoch"],
                "label": "Disconnected",
                "account": session.get("account"),
                "saved_at": session.get("saved_at"),
                "rider_linked": rider_linked,
            }
        if session.get("state") == "session_invalid":
            return {
                "state": "session_invalid",
                "revision": control["epoch"],
                "label": "Saved session unreadable",
                "account": session.get("account"),
                "saved_at": session.get("saved_at"),
                "rider_linked": rider_linked,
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
            "rider_linked": rider_linked,
        }

    def status(self, person):
        service = self.registry.get(person["account"], allow_disconnected=True)
        control = service.session.connection.read()
        return self._status_for(person, service, control)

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

    def _load_index(self, request):
        auth_person = self.auth.identity(request)
        if auth_person is None:
            return None, None, None, None
        suite = self.auth.suite(request)
        person, service, control = self._resolve_identity(request, auth_person=auth_person)
        if person is None:
            return auth_person, suite, None, None
        return auth_person, suite, person, self._status_for(person, service, control)

    async def index(self, request):
        auth_person, suite, person, state = await anyio.to_thread.run_sync(self._load_index, request)
        if auth_person is None:
            return self.auth.entry(request)
        if person is None:  # signed in, but no Uber connection here is theirs: sending them to sign-in would loop
            body = (
                '<section class="panel hero"><div class="card-head"><h2>Access not configured</h2>'
                + badge("No access", "bad")
                + "</div><p>This sign-in cannot manage an Uber connection.</p>"
                '<p class="muted">Sign in with another account, or ask your administrator to check access.</p>'
                '<div class="actions">' + self.form("logout", "Sign out") + "</div></section>"
            )
            return HTMLResponse(self.page("Uber", body, suite=suite), status_code=403)
        body = render_state_body(state, person, form=self.form, badge=badge)
        return HTMLResponse(
            self.page(
                "Uber",
                body,
                intro="Manage the Uber account your assistant uses for rides and reservations.",
                refresh=state["state"] in ("connecting", "saving"),
                suite=suite,
            ),
        )

    def _load_state(self, request):
        person, service, control = self._resolve_identity(request)
        if person is None:
            return None
        return self._status_for(person, service, control)

    async def state(self, request):
        payload = await anyio.to_thread.run_sync(self._load_state, request)
        return JSONResponse(payload) if payload is not None else Response("Sign-in required", status_code=401)

    def recovery(self, message, *, status_code, request=None, suite=None):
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
        if suite is None and request is not None:
            suite = self.auth.suite(request)
        return HTMLResponse(self.page("Uber", body, suite=suite), status_code=status_code)

    async def _recovery(self, message, *, status_code, request=None):
        suite = await anyio.to_thread.run_sync(self.auth.suite, request) if request is not None else None
        return self.recovery(message, status_code=status_code, suite=suite)

    @staticmethod
    def _link_still_open(link) -> bool:
        with link.lock:
            return link.window_id is not None or link.closing or link.state in ("starting", "waiting", "saving")

    def _cancel_and_check_open(self, link) -> bool:
        self.flow.relay.cancel(link)
        return self._link_still_open(link)

    async def start(self, request):
        return await self.mutate(request, "start")

    async def disconnect(self, request):
        return await self.mutate(request, "disconnect")

    def _run_mutation(self, service, person, operation, expected):
        """Run the full locked mutation on a worker thread so asyncio cancellation cannot drop the lock early."""
        connection = service.session.connection
        with exclusive_lock(connection.path.with_suffix(".lifecycle.lock"), timeout_seconds=0):
            control = connection.read()
            if control["epoch"] != expected:
                raise ValueError("Connection changed; reload")
            connection.bind_owner(person["issuer"], person["sub"])
            if operation == "start":
                account = person["account"]
                still_open = []
                for held in self._pending_close.get(account, ()):
                    if self._cancel_and_check_open(held):
                        still_open.append(held)
                if still_open:
                    self._pending_close[account] = still_open
                    return (
                        "recovery",
                        "The previous sign-in window is still closing. "
                        "Return to your Uber connection and wait a moment before starting a new sign-in.",
                    )
                self._pending_close.pop(account, None)
                previous = self.flow.relay.links(account)
                if any(old.state == "saving" for old in previous):
                    return (
                        "recovery",
                        "A previous sign-in is still finishing. "
                        "Return to your Uber connection and wait a moment before trying again.",
                    )
                self._draining_accounts.add(account)
                try:
                    link = self.flow.create(service, expected_revision=expected)
                    # Cancel every replaced link unconditionally so cancel() acquires link.lock and waits for
                    # any in-flight start() or backend teardown to complete before exposing the replacement.
                    for old in previous:
                        if self._cancel_and_check_open(old):
                            still_open.append(old)
                    if still_open:
                        self._pending_close[account] = still_open
                        for created in self.flow.relay.links(account):
                            if created.url == link["url"]:
                                created.closed = True
                        return (
                            "recovery",
                            "The previous sign-in window is still closing. "
                            "Return to your Uber connection and wait a moment before starting a new sign-in.",
                        )
                finally:
                    self._draining_accounts.discard(account)
                return ("redirect", link["url"])
            connection.disconnect(service.session)
            for link in self.flow.relay.links(person["account"]):
                self.flow.relay.cancel(link)
            return ("done", None)

    async def mutate(self, request, operation):
        person = await anyio.to_thread.run_sync(self.identity, request)
        if person is None:
            return await self._recovery(
                "Your Connections sign-in expired. Return to Uber connection to sign in again.",
                status_code=401,
                request=request,
            )
        if not self.auth.origin_ok(request):
            return Response("Request refused", status_code=403)
        service = await anyio.to_thread.run_sync(lambda: self.registry.get(person["account"], allow_disconnected=True))
        try:
            expected = await self.expected_revision(request)
            outcome, payload = await anyio.to_thread.run_sync(self._run_mutation, service, person, operation, expected)
            if outcome == "recovery":
                return await self._recovery(payload, status_code=409, request=request)
            if outcome == "redirect":
                return RedirectResponse(payload, status_code=303)
        except (ValueError, PrivateStateBusyError):
            return await self._recovery(
                "This connection changed, or another action is still running. "
                "Return to your Uber connection and check its status before trying again.",
                status_code=409,
                request=request,
            )
        except UberError as exc:
            if exc.code == "connect_limited":
                return await self._recovery(
                    "Too many sign-in attempts were started recently. Wait a few minutes before trying again.",
                    status_code=429,
                    request=request,
                )
            return await self._recovery(
                "We could not finish this change. "
                "Return to your Uber connection and check its status before trying again.",
                status_code=409 if operation == "start" else 503,
                request=request,
            )
        except OSError:
            return await self._recovery(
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
            if (
                scope["type"] == "http"
                and scope.get("method") == "GET"
                and await anyio.to_thread.run_sync(portal.auth.identity, request) is None
            ):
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
