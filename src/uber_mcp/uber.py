"""Uber's rider web API over plain HTTP: the only module that does network I/O (``tests/test_safety.py``).

Observed behaviour (docs/uber-web-api.md):
* Two GraphQL endpoints, each with its own cookies from the same sign-in: ``m.uber.com/go/graphql`` (places, fares,
  the live ride, requests) and ``riders.uber.com/graphql`` (account, trips, receipts). Both want the browser's
  User-Agent, ``x-csrf-token: x`` and their own origin; no other headers were needed.
* A signed-out or expired session answers HTTP 401/403, a GraphQL error coded unauthorized/unauthenticated, or on
  riders.uber.com a 404 or a redirect to auth.uber.com.
* The documents are Uber's own (operations.json, refreshed by scripts/sync-operations.py); a renamed field shows up
  as a GraphQL validation error, which is schema_changed.
* TripRequest and TripCancel spend or cancel a real ride: only ``booking`` may send them (``money=True``).
"""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import logging
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from importlib import resources
from typing import Any, NoReturn

from .errors import UBER_REFUSALS, UberError
from .session import SIGN_ON, SITES, Session, from_jar, site_cookie, sites_to_renew, to_jar
from .state import StateStore

log = logging.getLogger(__name__)

ENDPOINTS = {"rides": "https://m.uber.com/go/graphql", "riders": "https://riders.uber.com/graphql"}
HOSTS = frozenset(urllib.parse.urlsplit(url).hostname for url in ENDPOINTS.values())
# Every operation this server can send, and where; tests/test_safety.py pins both sets.
READ_OPERATIONS = {
    "DateTimeReservationData": "rides",
    "GetReservation": "rides",
    "Activities": "riders",
    "CurrentUserRidersWeb": "riders",
    "GetArrears": "riders",
    "GetReceipt": "riders",
    "GetTrip": "riders",
    "CancellationInformation": "rides",
    "GetStatus": "rides",
    "Products": "rides",
    "PudoLocationSearch": "rides",
    "PudoResolveLocationPudoFragment": "rides",
    "RiderCompletedTripsCount": "rides",
    "SavedPlaces": "rides",
}
MONEY_OPERATIONS = {"TripRequest": "rides", "TripCancel": "rides"}
SIGNED_OUT_CODES = frozenset({"unauthorized", "unauthenticated", "UNAUTHENTICATED", "UNAUTHORIZED"})
SCHEMA_CODES = frozenset({"GRAPHQL_VALIDATION_FAILED", "GRAPHQL_PARSE_FAILED", "BAD_USER_INPUT"})
# One request at a time. A question needs several in a row (find two places, resolve them, price the trip), so up to
# BURST may follow each other closely, as the web app's own do; sustained use stays at one per REFILL seconds.
BURST, REFILL, GAP, JITTER, QUEUE_WAIT = 8, 1.0, 0.1, 0.15, 30.0
MAX_BODY = 4 * 1024 * 1024
TIMEOUT = 25
# Where Uber gives a site its cookies: through its sign-on (auth.uber.com) and back when it knows the sign-in. Pages
# only, never followed anywhere else; tests/test_safety.py pins the hosts.
SIGN_ON_PAGES = {
    "m.uber.com": "https://m.uber.com/go/login-redirect?previousPathname=%2Fgo%2Fhome",
    "riders.uber.com": "https://riders.uber.com/trips",
}
SIGN_ON_HOSTS = frozenset({*SITES, SIGN_ON})
MAX_HOPS = 8
PARTIAL = "_partial"  # set on an answer that came with errors: what is missing in it proves nothing


def operations() -> dict[str, str]:
    raw = (resources.files(__package__) / "operations.json").read_text(encoding="utf-8")
    return json.loads(raw)["operations"]


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """GraphQL answers never redirect; a redirect means the sign-in is gone (to auth.uber.com) or the API moved."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        host = urllib.parse.urlsplit(newurl).hostname or ""
        if host == "auth.uber.com" or host.endswith(".auth.uber.com"):
            raise UberError("session_expired", log_detail=f"{code} to auth")
        raise UberError("schema_changed", log_detail=f"{code} redirect")


class StopAtRedirect(urllib.request.HTTPRedirectHandler):
    """Hands every redirect back, so ``Transport.visit`` can check where it goes before going there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class Transport:
    """One Uber request at a time, paced, budgeted, paused on pushback."""

    def __init__(
        self,
        state: StateStore,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        queue_wait: float = QUEUE_WAIT,
        opener: Callable[[http.cookiejar.CookieJar], Any] | None = None,
    ) -> None:
        self.state = state
        self._lock = threading.Lock()
        self._sleep, self._monotonic, self._queue_wait = sleep, monotonic, queue_wait
        self._last = -1e9
        self._tokens, self._filled = float(BURST), monotonic()
        self._opener = opener or (
            lambda jar: urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirects())
        )

        self._visitor = opener or (
            lambda jar: urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), StopAtRedirect())
        )

    def visit(
        self, jar: http.cookiejar.CookieJar, url: str, headers: dict[str, str], until: float | None = None
    ) -> str | None:
        """Open a sign-on page and follow it among Uber's three sites, one turn per page. The page it ends at, or None
        when it led elsewhere or nowhere. ``until``: give up then (monotonic). Only the cookies matter, not the page."""
        for _ in range(MAX_HOPS):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme != "https" or parts.netloc not in SIGN_ON_HOSTS:
                return None
            status, location = self._hop(jar, url, headers, None if until is None else until - self._monotonic())
            if status in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location)
                continue
            return url if status == 200 else None
        return None

    def _hop(
        self, jar: http.cookiejar.CookieJar, url: str, headers: dict[str, str], left: float | None
    ) -> tuple[int, str | None]:
        started = self._monotonic()
        wait = self._queue_wait if left is None else min(self._queue_wait, max(left, 0))
        if not self._lock.acquire(timeout=wait):
            raise UberError("busy")
        try:
            self.state.check_pause()
            self._pace(None if left is None else left - (self._monotonic() - started))
            self.state.take()
            timeout = TIMEOUT if left is None else min(TIMEOUT, left - (self._monotonic() - started))
            if timeout <= 0:
                raise UberError("busy", log_detail="no time left before open")
            try:
                with self._visitor(jar).open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                    status, location = r.status, r.headers.get("Location")
            except urllib.error.HTTPError as err:
                status, location = err.code, err.headers.get("Location")
                err.close()
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                raise UberError("upstream_error", log_detail="network") from None
            finally:
                self._last = self._monotonic()
            if status in (403, 429):  # these are pages anyone may open: a refusal is pushback, not a sign-out
                self._tokens = 0.0
                self.state.pause("429" if status == 429 else "challenge")
                raise UberError("blocked", log_detail=f"{status} sign-on")
            return status, location
        finally:
            self._lock.release()

    def post(
        self,
        jar: http.cookiejar.CookieJar,
        url: str,
        body: bytes,
        headers: dict[str, str],
        *,
        deadline: float | None = None,
        limit: float | None = None,
    ) -> tuple[int, str]:
        """``deadline``: do not start after it (wall clock). ``limit``: seconds this request may take in all."""
        boundary = [False]
        try:
            return self._post(jar, url, body, headers, boundary, deadline=deadline, limit=limit)
        except UberError as exc:
            exc.not_submitted = not boundary[0]
            raise

    def _post(
        self,
        jar: http.cookiejar.CookieJar,
        url: str,
        body: bytes,
        headers: dict[str, str],
        boundary: list[bool],
        *,
        deadline: float | None = None,
        limit: float | None = None,
    ) -> tuple[int, str]:
        started = self._monotonic()
        host = urllib.parse.urlsplit(url).hostname
        if host not in HOSTS:
            raise UberError("internal_error", log_detail="host not allowlisted")
        if not self._lock.acquire(timeout=self._queue_wait if limit is None else min(self._queue_wait, limit)):
            raise UberError("busy")
        try:
            self.state.check_pause()
            if deadline is not None and time.time() >= deadline:
                raise UberError("upstream_error", log_detail="quote expired before dispatch")
            self._pace(None if limit is None else limit - (self._monotonic() - started))
            if deadline is not None and time.time() >= deadline:
                raise UberError("upstream_error", log_detail="quote expired during pacing")
            self.state.take()
            req = urllib.request.Request(url, data=body, method="POST", headers=headers)
            try:
                opener = self._opener(jar)
                if deadline is not None and time.time() >= deadline:
                    raise UberError("upstream_error", log_detail="quote expired before open")
                left = TIMEOUT if limit is None else min(TIMEOUT, limit - (self._monotonic() - started))
                if left <= 0:
                    raise UberError("busy", log_detail="no time left before open")
                boundary[0] = True
                with opener.open(req, timeout=left) as resp:
                    status, raw = resp.status, resp.read(MAX_BODY + 1)
            except urllib.error.HTTPError as err:
                status, raw = err.code, err.read(MAX_BODY + 1)
            except UberError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                raise UberError("upstream_error", log_detail="network") from None
            finally:
                self._last = self._monotonic()
            if status == 429:
                self._tokens = 0.0  # after the pause, start slowly
                self.state.pause("429")
            signed_out_404 = host == "riders.uber.com" and status == 404
            head = raw[:4096].decode("utf-8", "replace")
            text: str | None = raw.decode("utf-8", "replace") if len(raw) <= MAX_BODY else None
            if (
                status == 403
                and _looks_like_challenge(head)
                or status not in (401, 403, 429)
                and not signed_out_404
                and status < 500
                and _looks_like_challenge(head)
                and (text is None or _is_challenge_not_json(text))
            ):
                self._tokens = 0.0
                self.state.pause("challenge")
        finally:
            self._lock.release()
        if len(raw) > MAX_BODY or text is None:
            raise UberError("schema_changed", log_detail="body too large")
        return status, text

    def _pace(self, left: float | None = None) -> None:
        """Wait for this request's turn, or refuse if that takes all the time ``left``; the caller holds the lock."""
        now = self._monotonic()
        self._tokens = min(float(BURST), self._tokens + (now - self._filled) / REFILL)
        self._filled = now
        wait = max(GAP + random.random() * JITTER - (now - self._last), (1 - self._tokens) * REFILL)
        if left is not None and max(wait, 0) >= left:
            raise UberError("busy", log_detail="no time left for this request")
        if wait > 0:
            self._sleep(wait)
        self._tokens -= 1


class Uber:
    """GraphQL calls as the signed-in rider; every call keeps the cookies Uber renews."""

    def __init__(self, transport: Transport, session: Session) -> None:
        self.transport, self.session = transport, session
        self.documents = operations()
        # Renews an ended sign-in before a question, at most as often as the owner of this object allows.
        self.renewer: Callable[[float | None], str] = lambda until: "failed"

    def renew(self, until: float | None = None) -> str:
        """Get new site cookies from Uber's sign-on for the sign-in the person did, as its web pages do: "ok", also
        when there is nothing to renew; "person" when Uber shows its sign-in page; "failed" otherwise.

        Works on a copy: the saved session changes only once both sites answered with the new cookies, as the same
        rider, and never over newer ones (``Session.save_renewed``)."""
        generation, held, user_agent, rider, dir_ino = self.session.checkout_with_identity()
        before = from_jar(held)
        sites = sites_to_renew(before, time.time())
        if not sites:
            return "ok"
        jar = to_jar([c for c in before if not (c["name"] in ("csid", "jwt-session") and _site(c) in sites)])
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en",
            "User-Agent": user_agent,
            "Upgrade-Insecure-Requests": "1",
        }
        for site in sites:
            end = urllib.parse.urlsplit(self.transport.visit(jar, SIGN_ON_PAGES[site], headers, until) or "")
            if end.hostname != site or "login" in end.path:
                log.warning("sign-in not renewed: %s did not pass it on", site)
                return "person" if end.hostname == SIGN_ON else "failed"
        if sites_to_renew(from_jar(jar), time.time()) or not self._proven(jar, user_agent, rider, until):
            log.warning("sign-in not renewed: the new cookies were not proven")
            return "failed"
        saved = self.session.save_renewed(jar, before, generation, rider=rider, dir_ino=dir_ino)
        if saved != "failed":
            log.info("sign-in renewed for %s (%s)", ", ".join(sites), saved)
        return "failed" if saved == "failed" else "ok"

    def _proven(self, jar: http.cookiejar.CookieJar, user_agent: str, rider: str | None, until: float | None) -> bool:
        """Both sites answer these cookies as ``rider``; says nothing about the saved session either way."""

        def read(operation: str, variables: dict[str, Any]) -> dict[str, Any]:
            url, body, headers = self._request(operation, READ_OPERATIONS[operation], variables, user_agent)
            limit = None if until is None else max(until - self.transport._monotonic(), 0)
            status, text = self.transport.post(jar, url, body, headers, limit=limit)
            try:
                payload = json.loads(text) if status == 200 else None
            except ValueError:
                payload = None
            if not isinstance(payload, dict) or payload.get("errors") or not isinstance(payload.get("data"), dict):
                return {}
            return payload["data"]

        try:
            user = read("CurrentUserRidersWeb", {"includeDelegateProfiles": False, "includeUserMemberships": False})
            status = read("GetStatus", {"latitude": 0, "longitude": 0}).get("status")
        except UberError as exc:
            if exc.code != "session_expired":
                raise
            return False
        same = rider is not None and (user.get("currentUser") or {}).get("uuid") == rider
        return same and isinstance(status, dict) and bool(status.get("clientStatus"))

    def _request(
        self, operation: str, surface: str, variables: dict[str, Any] | None, user_agent: str
    ) -> tuple[str, bytes, dict[str, str]]:
        url = ENDPOINTS[surface]
        origin = "https://" + urllib.parse.urlsplit(url).hostname  # type: ignore[operator]
        body = json.dumps(
            {"operationName": operation, "query": self.documents[operation], "variables": variables or {}},
            separators=(",", ":"),
        ).encode()
        headers = {
            "Accept": "application/json",
            "Accept-Language": "en",
            "Content-Type": "application/json",
            "Origin": origin,
            "Referer": origin + "/",
            "User-Agent": user_agent,
            "x-csrf-token": "x",
        }
        return url, body, headers

    def graphql(
        self,
        operation: str,
        variables: dict[str, Any] | None = None,
        *,
        money: bool = False,
        strict: bool = False,
        deadline: float | None = None,
        limit: float | None = None,
    ) -> dict:
        surface = MONEY_OPERATIONS.get(operation) if money else READ_OPERATIONS.get(operation)
        if surface is None or operation not in self.documents:
            raise UberError("internal_error", log_detail=f"operation {operation} not allowed here")
        until = None if limit is None else self.transport._monotonic() + limit
        try:
            generation, jar, user_agent, rider, dir_ino = self.session.checkout_with_identity()
            site = urllib.parse.urlsplit(ENDPOINTS[surface]).hostname
            if not money and site in sites_to_renew(from_jar(jar), time.time(), before=0):
                # The site's cookie ran out while nothing kept it (a server that was off): asking would only prove
                # that, and end a sign-in Uber still knows.
                outcome = self.renewer(until)
                if outcome == "person":  # about these cookies: a sign-in or renewal made meanwhile stays
                    self._refused(
                        generation,
                        (site, site_cookie(from_jar(jar), site)),
                        "sign-on wants a person",
                        dir_ino=dir_ino,
                        reason="sign_on_person",
                    )
                if outcome != "ok":
                    raise UberError("upstream_error", log_detail="sign-in not renewed yet")
                generation, jar, user_agent, rider, dir_ino = self.session.checkout_with_identity()
                limit = None if until is None else max(until - self.transport._monotonic(), 0)
        except UberError as exc:
            exc.not_submitted = True
            raise
        baseline = from_jar(jar)
        sent = (str(site), site_cookie(baseline, str(site)))
        url, body, headers = self._request(operation, surface, variables, user_agent)
        try:
            try:
                status, text = self.transport.post(jar, url, body, headers, deadline=deadline, limit=limit)
            except UberError as exc:
                if exc.code == "session_expired":
                    self._refused(generation, sent, exc.log_detail, dir_ino=dir_ino, reason="redirect_auth")
                raise
            # Compare the refusal to the credentials sent before accepting any
            # cookie changes from that same response (including deletions).
            return self._data(
                operation,
                surface,
                generation,
                status,
                text,
                money,
                strict=strict,
                rider=rider,
                dir_ino=dir_ino,
                sent=sent,
            )
        finally:
            self.session.store_jar(jar, generation, baseline=baseline, rider=rider, dir_ino=dir_ino)

    def _refused(
        self,
        generation: int,
        sent: tuple[str, str | None] | None,
        detail: str | None,
        *,
        dir_ino: int | None,
        reason: str = "unknown",
    ) -> NoReturn:
        """Uber refused these cookies: the sign-in is over, unless newer ones replaced them on the way."""
        if self.session.mark("dead", generation, sent=sent, reason=reason, dir_ino=dir_ino):
            raise UberError("session_expired", log_detail=detail)
        raise UberError("upstream_error", log_detail="the sign-in was renewed meanwhile")

    def _data(
        self,
        operation: str,
        surface: str,
        generation: int,
        status: int,
        text: str,
        monetary: bool = False,
        *,
        strict: bool = False,
        rider: str | None = None,
        dir_ino: int | None = None,
        sent: tuple[str, str | None] | None = None,
    ) -> dict:
        if status == 429:
            raise UberError("blocked", log_detail=f"429 {operation}")
        if status == 401 or (surface == "riders" and status == 404):
            self._refused(
                generation,
                sent,
                f"{status} {operation}",
                dir_ino=dir_ino,
                reason="http_401" if status == 401 else "riders_404",
            )
        if status == 403:
            if _looks_like_challenge(text):  # Cloudflare or bot defence, not the sign-in
                raise UberError("blocked", log_detail=f"403 challenge {operation}")
            self._refused(generation, sent, f"403 {operation}", dir_ino=dir_ino, reason="http_403")
        if status >= 500:
            raise UberError("upstream_error", log_detail=f"{status} {operation}")
        try:
            payload = json.loads(text)
        except ValueError:
            if _looks_like_challenge(text):
                raise UberError("blocked", log_detail=f"challenge page {operation}") from None
            raise UberError("schema_changed", log_detail=f"{status} not json {operation}") from None
        if not isinstance(payload, dict):
            raise UberError("schema_changed", log_detail=f"not an object {operation}")
        errors = payload.get("errors") or []
        codes = {str((e.get("extensions") or {}).get("code") or "") for e in errors if isinstance(e, dict)}
        matched_signed_out = sorted(codes & SIGNED_OUT_CODES)
        if matched_signed_out:
            self._refused(
                generation,
                sent,
                f"graphql {matched_signed_out} {operation}",
                dir_ino=dir_ino,
                reason="graphql_unauthenticated",
            )
        data = payload.get("data")
        if monetary and operation == "TripRequest" and status == 200 and (refusal := _refusal(payload)):
            raise UberError("uber_refused", refusal)
        if monetary and (status != 200 or errors or payload.get("errors") not in (None, [])):
            raise UberError("outcome_unknown")
        matched_schema = sorted(codes & SCHEMA_CODES)
        if matched_schema or (errors and _validation_error(errors)):
            detail = f"graphql {matched_schema} {operation}" if matched_schema else f"graphql validation {operation}"
            raise UberError("schema_changed", log_detail=detail)
        if (
            not isinstance(data, dict)
            or (strict and (status != 200 or payload.get("errors") not in (None, [])))
            or (errors and not any(v for v in data.values()))
        ):
            raise UberError("upstream_error", log_detail=f"graphql {len(errors)} error(s) {operation}")
        if operation in ("CurrentUserRidersWeb",):
            user = data.get("currentUser") or {}
            expected_rider = rider if rider is not None else (self.session.account or {}).get("uuid")
            if user.get("uuid") and user.get("uuid") == expected_rider:
                self.session.mark("live", generation)
            elif user.get("uuid"):
                self.session.invalidate(generation, rider=expected_rider, dir_ino=dir_ino)
                raise UberError("session_invalid", log_detail="another rider than the one signed in")
        return {**data, PARTIAL: True} if errors or status != 200 else data


def _refusal(payload: dict[str, Any]) -> str | None:
    """Uber's own reason for not taking a ride request: ``extensions.result.type`` of a GraphQL error, where its web app
    reads it. Only when nothing else was answered: no data, and no error without such a reason."""
    data, errors = payload.get("data"), payload.get("errors")
    if data not in (None, {}, {"tripRequest": None}) or not isinstance(errors, list) or not errors:
        return None
    kinds = []
    for error in errors:
        extensions = error.get("extensions") if isinstance(error, dict) else None
        result = extensions.get("result") if isinstance(extensions, dict) else None
        kind = result.get("type") if isinstance(result, dict) else None
        if not isinstance(kind, str) or kind not in UBER_REFUSALS:
            return None
        kinds.append(kind)
    return kinds[0]


def _site(cookie: dict[str, Any]) -> str:
    return cookie["domain"].lstrip(".")


def _looks_like_challenge(text: str) -> bool:
    head = text[:4000].lower()
    return any(m in head for m in ("cf-chl", "challenge-platform", "captcha", "px-captcha", "_pxhd", "<!doctype html"))


def _is_challenge_not_json(text: str) -> bool:
    if not _looks_like_challenge(text):
        return False
    try:
        json.loads(text)
    except ValueError:
        return True
    return False


def _validation_error(errors: list[Any]) -> bool:
    for e in errors:
        message = str((e or {}).get("message") or "") if isinstance(e, dict) else ""
        if message.startswith(("Cannot query field", "Unknown argument", "Unknown type", "Variable ")):
            return True
    return False
