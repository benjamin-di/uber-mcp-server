"""The signed-in Uber session: one file this server owns, held in memory, reloaded when another process replaces it.

File (schema 1): ``{schema, generation, saved_at, account: {uuid, name}, user_agent, cookies: [...]}``. A sign-in
(``uber-mcp login`` or ``uber-mcp admin login``) writes generation + 1; the cookies Uber renews during calls are
written back to the same generation and never over a newer sign-in. With ``UBER_SESSION_KEY`` the file is sealed
(AES-GCM, ``session.bin``), otherwise it is ``session.json`` readable only by its owner. Whether a generation is
signed in is proven by reads (the keep-alive or any tool), kept in memory only. No cookie value reaches logs,
status or tool results.
"""

from __future__ import annotations

import http.cookiejar
import json
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .connection_state import ConnectionState
from .errors import UberError
from .fsio import _fsync_dir, atomic_write_bytes, file_key, locked, read_private
from .state import StateStore, sanitize_refusal_reason

log = logging.getLogger(__name__)

SCHEMA = 1
MAX_FILE = 256 * 1024
MAX_COOKIES = 256
MAGIC, NONCE, AAD = b"UBERS1", 12, b"uber-mcp session"
COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,256}\Z")
# Cookies that say how long the sign-in lasts (status shows the soonest expiry of each).
AUTH_COOKIES = ("sid", "csid", "jwt-session")
EXPIRES_SOON = 5 * 86400
# Each site's own cookie (csid) lasts 30 days. Uber's sign-on gives a new one while the sign-in itself (sid) and the
# sign-on site's csid last, some 180 days: ``Uber.renew`` asks for it this long before the end.
SITES = ("m.uber.com", "riders.uber.com")
SIGN_ON = "auth.uber.com"
RENEW_BEFORE = 10 * 86400


def uber_domain(domain: str) -> bool:
    d = (domain or "").lstrip(".").lower()
    return d == "uber.com" or d.endswith(".uber.com")


def clean_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Uber's cookies in the file's shape; anything malformed or for another site is dropped."""
    out = []
    for c in cookies[:MAX_COOKIES]:
        name, value, domain = c.get("name"), c.get("value"), str(c.get("domain") or "").lower()
        if not (isinstance(name, str) and COOKIE_NAME.match(name) and isinstance(value, str) and uber_domain(domain)):
            continue
        if any(ord(ch) < 32 or ord(ch) > 126 for ch in value) or len(value) > 8192:
            continue
        expires = c.get("expires")
        out.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": str(c.get("path") or "/"),
                "secure": bool(c.get("secure", True)),
                "expires": int(expires) if isinstance(expires, int | float) and expires > 0 else None,
            }
        )
    return out


def cookie_end(cookies: list[dict[str, Any]], name: str, site: str) -> float:
    """When ``site``'s cookie ``name`` ends (0: there is none; a cookie without an end does not end)."""
    ends = [c["expires"] or float("inf") for c in cookies if c["name"] == name and c["domain"].lstrip(".") == site]
    return max(ends, default=0)


def site_cookie(cookies: list[dict[str, Any]], site: str) -> str | None:
    return next((c["value"] for c in cookies if c["name"] == "csid" and c["domain"].lstrip(".") == site), None)


def sites_to_renew(cookies: list[dict[str, Any]], now: float, before: float = RENEW_BEFORE) -> list[str]:
    """The sites whose cookie ends within ``before`` and that Uber's sign-on can still renew."""
    if min(cookie_end(cookies, "sid", "uber.com"), cookie_end(cookies, "csid", SIGN_ON)) <= now:
        return []
    return [site for site in SITES if cookie_end(cookies, "csid", site) <= now + before]


def to_jar(cookies: list[dict[str, Any]]) -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    for c in cookies:
        dot = c["domain"].startswith(".")
        jar.set_cookie(
            http.cookiejar.Cookie(
                0, c["name"], c["value"], None, False, c["domain"], dot, dot, c["path"], True, c["secure"],
                c["expires"], c["expires"] is None, None, None, {},
            )
        )  # fmt: skip
    return jar


def from_jar(jar: http.cookiejar.CookieJar) -> list[dict[str, Any]]:
    return clean_cookies(
        [
            {"name": c.name, "value": c.value or "", "domain": c.domain, "path": c.path, "secure": c.secure,
             "expires": c.expires}
            for c in jar
        ]
    )  # fmt: skip


@dataclass
class Held:
    generation: int
    account: dict[str, str]
    user_agent: str
    cookies: list[dict[str, Any]]
    saved_at: float
    state: str = "unverified"  # -> live (a read proved it) | dead (Uber refused it; stays dead)
    verified_at: float | None = None
    dead_at: float | None = None
    dead_reason: str | None = None


class Session:
    def __init__(
        self, path: Path, key: bytes | None = None, clock=time.time, *, state: StateStore | None = None
    ) -> None:
        self.path = Path(path)
        self.connection = ConnectionState(self.path.parent)
        self.refusal_guard: Callable[[], AbstractContextManager[bool]] = lambda: nullcontext(True)
        self._state = state if state is not None else StateStore(self.path.parent, budget=0, clock=clock)
        self._key = key
        self._clock = clock
        self._lock = threading.Lock()
        self._lock_path = self.path.with_name(".session.lock")
        self._file: tuple[int, int, int] | None = None
        self._held: Held | None = None
        self._error: str | None = None

    def _apply_persisted_refusal(self, held: Held) -> None:
        if held.state == "dead":
            return
        try:
            refusal = self._state.session_refusal(held.generation)
        except OSError as exc:
            log.error("could not read session refusal (%s)", type(exc).__name__)
            return
        if refusal is not None:
            held.state = "dead"
            held.dead_at = refusal["at"]
            held.dead_reason = sanitize_refusal_reason(refusal["reason"])

    def _record_refusal(self, generation: int, at: float, reason: str) -> dict[str, Any]:
        sanitized = sanitize_refusal_reason(reason)
        try:
            return self._state.record_session_refusal(generation, at, sanitized)
        except OSError as exc:
            log.error("could not persist session refusal (%s)", type(exc).__name__)
            return {"generation": generation, "at": at, "reason": sanitized}

    # -- the file ---------------------------------------------------------------------------------------------

    def _decode(self, blob: bytes) -> bytes:
        if self._key is None:
            return blob
        if not blob.startswith(MAGIC):
            raise ValueError("not sealed")
        nonce, sealed = blob[len(MAGIC) : len(MAGIC) + NONCE], blob[len(MAGIC) + NONCE :]
        try:
            return AESGCM(self._key).decrypt(nonce, sealed, AAD)
        except InvalidTag:
            raise ValueError("wrong key") from None

    def _encode(self, raw: bytes) -> bytes:
        if self._key is None:
            return raw
        nonce = secrets.token_bytes(NONCE)
        return MAGIC + nonce + AESGCM(self._key).encrypt(nonce, raw, AAD)

    def _parse(self) -> dict[str, Any]:
        blob = read_private(self.path, MAX_FILE)
        if len(blob) > MAX_FILE:
            raise ValueError("too large")
        data = json.loads(self._decode(blob))
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            raise ValueError("schema")
        generation, account = data.get("generation"), data.get("account")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            raise ValueError("generation")
        if not isinstance(account, dict) or not isinstance(account.get("uuid"), str):
            raise ValueError("account")
        cookies = clean_cookies(data.get("cookies") or [])
        if not cookies:
            raise ValueError("no cookies")
        return {**data, "cookies": cookies}

    def _refresh(self) -> None:
        """Adopt the file when it changed (a sign-in or another process's write-back); a newer generation resets
        the verdict."""
        key = file_key(self.path)
        if key is not None and key == self._file:
            if self._held is not None and self._held.state != "dead":
                self._apply_persisted_refusal(self._held)
            return
        self._file = None
        if key is None:
            self._error = "not_signed_in"
            return
        try:
            data = self._parse()
        except FileNotFoundError:
            self._error = "not_signed_in"
            return
        except (OSError, ValueError):
            self._error = "session_invalid"
            return
        self._file, self._error = key, None
        held = self._held
        if held is None or data["generation"] > held.generation or data["account"]["uuid"] != held.account.get("uuid"):
            if held is not None:
                log.info("session generation %d -> %d", held.generation, data["generation"])
            self._held = Held(
                data["generation"],
                {"uuid": data["account"]["uuid"], "name": str(data["account"].get("name") or "")[:40]},
                str(data.get("user_agent") or ""),
                data["cookies"],
                float(data.get("saved_at") or 0),
            )
            self._apply_persisted_refusal(self._held)
        elif data["generation"] == held.generation:
            held.cookies = data["cookies"]  # another process's write-back of the same sign-in
            self._apply_persisted_refusal(held)

    def _write(self, payload: dict[str, Any]) -> None:
        atomic_write_bytes(self.path, self._encode(json.dumps(payload, separators=(",", ":")).encode()))

    def write(
        self,
        account: dict[str, str],
        user_agent: str,
        cookies: list[dict[str, Any]],
        *,
        expected_revision: str | None = None,
        reconnect: bool = False,
    ) -> int:
        """Store a sign-in the person did themselves, one generation above the current file."""
        cookies = clean_cookies(cookies)
        if not cookies or not account.get("uuid"):
            raise UberError("session_invalid", log_detail="sign-in without cookies or account")
        with self.connection.locked() as control:
            if expected_revision is not None and expected_revision != control["epoch"]:
                raise UberError("connection_disconnected")
            if control["state"] != "active" and not (
                reconnect and expected_revision is not None and control["state"] == "disconnected"
            ):
                raise UberError("connection_disconnected")
            if control["rider"] and control["rider"] != account["uuid"]:
                raise UberError("session_invalid", log_detail="bound rider mismatch")
            with locked(self._lock_path):
                try:
                    prior = int(self._parse()["generation"])
                except (OSError, ValueError, KeyError):
                    prior = 0
                generation = max(prior, control["generation"]) + 1
                updated = {**control, "rider": account["uuid"], "generation": generation}
                self.connection.save(updated)  # retain the watermark even if publication is interrupted
                self._write(
                    {
                        "schema": SCHEMA,
                        "generation": generation,
                        "saved_at": self._clock(),
                        "account": {"uuid": account["uuid"], "name": str(account.get("name") or "")[:40]},
                        "user_agent": user_agent,
                        "cookies": cookies,
                    }
                )
                if control["state"] != "active":
                    self.connection.save({**updated, "state": "active"})
        return generation

    def clear(self) -> bool:
        with locked(self._lock_path):
            try:
                self.path.unlink()
            except FileNotFoundError:
                return False
        with self._lock:
            self._held, self._file = None, None
        return True

    # -- use --------------------------------------------------------------------------------------------------

    def checkout_with_identity(self) -> tuple[int, http.cookiejar.CookieJar, str, str | None, int | None]:
        """Atomically check out generation, cookie jar, user-agent, rider UUID, and directory inode."""
        with self.connection.locked() as control, self._lock:
            if control["state"] != "active":
                raise UberError("connection_disconnected")
            self._refresh()
            held = self._held
            if self._error or held is None:
                raise UberError(self._error or "not_signed_in")
            if control["rider"] and held.account.get("uuid") != control["rider"]:
                raise UberError("session_invalid", log_detail="session rider does not match connection binding")
            if held.state == "dead":
                raise UberError("session_expired")
            return held.generation, to_jar(held.cookies), held.user_agent, held.account.get("uuid"), self._dir_ino()

    def checkout(self) -> tuple[int, http.cookiejar.CookieJar, str]:
        """The held generation, a cookie jar for one call and the signed-in browser's User-Agent."""
        generation, jar, user_agent, _rider, _dir_ino = self.checkout_with_identity()
        return generation, jar, user_agent

    def _dir_ino(self) -> int | None:
        try:
            return os.stat(self.path.parent).st_ino
        except OSError:
            return None

    def invalidate(self, generation: int, *, rider: str | None = None, dir_ino: int | None = None) -> None:
        """Durably invalidate a generation bound to its checkout identity without touching a newer sign-in."""
        if dir_ino is not None and self._dir_ino() != dir_ino:
            return
        try:
            with self.connection.locked(), locked(self._lock_path):
                if dir_ino is not None and self._dir_ino() != dir_ino:
                    return
                try:
                    current = self._parse()
                except FileNotFoundError:
                    current = None
                except ValueError:
                    self.path.unlink(missing_ok=True)
                    _fsync_dir(self.path.parent, strict=True)
                    current = None
                if (
                    current is not None
                    and current["generation"] == generation
                    and (rider is None or current["account"].get("uuid") == rider)
                ):
                    self.path.unlink(missing_ok=True)
                    _fsync_dir(self.path.parent, strict=True)
        except (UberError, OSError) as exc:
            log.error("could not durably invalidate session (%s)", type(exc).__name__)
        with self._lock:
            held = self._held
            if (
                held is not None
                and held.generation == generation
                and (rider is None or held.account.get("uuid") == rider)
            ):
                held.state = "dead"
                held.dead_at = self._clock()
                log.warning("session generation %d refused by Uber", generation)

    def store_jar(
        self,
        jar: http.cookiejar.CookieJar,
        generation: int,
        baseline: list[dict[str, Any]] | None = None,
        *,
        rider: str | None = None,
        dir_ino: int | None = None,
    ) -> None:
        """Keep and persist the cookies Uber set during a call, unless a newer sign-in replaced the file."""
        cookies = from_jar(jar)
        if baseline is not None and cookies == baseline:
            return
        if dir_ino is not None and self._dir_ino() != dir_ino:
            return
        try:
            with self.connection.locked() as control:
                if control["state"] == "active":
                    if rider and control["rider"] and control["rider"] != rider:
                        return
                    self._store_jar(cookies, generation, baseline, rider=rider, dir_ino=dir_ino)
        except (UberError, OSError):
            # A completed call retains its actual result; a disconnect or unreadable
            # barrier prevents write-back without masking an admitted money outcome.
            return

    @staticmethod
    def _merge_cookies(
        current: list[dict[str, Any]],
        updated: list[dict[str, Any]],
        baseline: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        if baseline is None:
            return updated
        key = lambda c: (c["domain"], c["path"], c["name"])  # noqa: E731
        base_map = {key(c): c for c in baseline}
        upd_map = {key(c): c for c in updated}
        merged = {key(c): c for c in current}
        for k in set(base_map) - set(upd_map):
            if merged.get(k) == base_map[k]:  # what the answer cleared, not what has replaced it since
                del merged[k]
        for k, c in upd_map.items():
            if base_map.get(k) != c:
                merged[k] = c
        return list(merged.values())

    def _store_jar(
        self,
        cookies: list[dict[str, Any]],
        generation: int,
        baseline: list[dict[str, Any]] | None = None,
        *,
        rider: str | None = None,
        dir_ino: int | None = None,
    ) -> None:
        with self._lock:
            held = self._held
            if held is None or held.generation != generation or held.state == "dead":
                return
            expected_rider = rider or held.account.get("uuid")
            if expected_rider and held.account.get("uuid") != expected_rider:
                return
            merged_held = self._merge_cookies(held.cookies, cookies, baseline)
            if merged_held == held.cookies:
                return
            try:
                with locked(self._lock_path):
                    if dir_ino is not None and self._dir_ino() != dir_ino:
                        return
                    self._apply_persisted_refusal(held)
                    if held.state == "dead":
                        return
                    current = self._parse()
                    if current["generation"] != generation:
                        return  # a newer sign-in won; the next call adopts it
                    if expected_rider and current["account"].get("uuid") != expected_rider:
                        return  # another rider occupies this slot
                    merged_disk = self._merge_cookies(current["cookies"], cookies, baseline)
                    held.cookies = merged_disk
                    self._write({**current, "cookies": merged_disk})
                    self._file = file_key(self.path)
            except (OSError, ValueError) as exc:  # the in-memory cookies still apply to this process
                log.error("could not persist the session (%s)", type(exc).__name__)

    def save_renewed(
        self, jar: http.cookiejar.CookieJar, before: list[dict[str, Any]], generation: int, *, rider, dir_ino
    ) -> str:
        """Save renewed site cookies, first to disk: "saved"; "superseded" when another process renewed the same sign-in
        first, and its cookies stay; "failed" when the sign-in is no longer this one or saving did not work."""
        after = from_jar(jar)
        try:
            with self.connection.locked() as control, self._lock:
                held = self._held
                if control["state"] != "active" or (control["rider"] and control["rider"] != rider):
                    return "failed"
                if held is None or held.generation != generation or held.state == "dead":
                    return "failed"
                with locked(self._lock_path):
                    if dir_ino is not None and self._dir_ino() != dir_ino:
                        return "failed"
                    self._apply_persisted_refusal(held)
                    if held.state == "dead":
                        return "failed"
                    current = self._parse()
                    if current["generation"] != generation or current["account"].get("uuid") != rider:
                        return "failed"
                    if any(site_cookie(current["cookies"], s) != site_cookie(before, s) for s in SITES):
                        return "failed" if sites_to_renew(current["cookies"], self._clock()) else "superseded"
                    merged = self._merge_cookies(current["cookies"], after, before)
                    self._write({**current, "cookies": merged})
                    held.cookies, self._file = merged, file_key(self.path)
                    return "saved"
        except (UberError, OSError, ValueError) as exc:
            log.error("could not save the renewed sign-in (%s)", type(exc).__name__)
            return "failed"

    def mark(
        self,
        state: str,
        generation: int,
        *,
        sent: tuple[str, str | None] | None = None,
        reason: str | None = None,
        dir_ino: int | None = None,
    ) -> bool:
        """What Uber said about ``generation``: "live" (a read worked as the rider) or "dead" (refused). ``sent``:
        the site and its cookie a refusal is about; False when a newer one, or a new sign-in, has replaced it."""
        with ExitStack() as locks:
            if state == "dead":
                try:
                    if not locks.enter_context(self.refusal_guard()):
                        return False
                except OSError:
                    log.error("could not verify the account instance for a refusal")
                    return False
            locks.enter_context(self._lock)
            if sent is not None:
                # Serialize the comparison and recording with same-generation
                # renewal. A replacement account may reuse the generation.
                if dir_ino is not None and self._dir_ino() != dir_ino:
                    return False
                try:
                    locks.enter_context(locked(self._lock_path))
                except OSError:
                    # Preserve the in-memory verdict on storage failure.
                    log.error("could not lock session to record refusal")
                if dir_ino is not None and self._dir_ino() != dir_ino:
                    return False
                self._refresh()
                if self._error:
                    return False
            elif self._held is not None and self._held.state != "dead":
                self._apply_persisted_refusal(self._held)
            held = self._held
            if sent is not None and held is not None and held.generation > generation:
                return False
            if held is None or held.generation != generation or held.state == "dead":
                return True
            if sent is not None and site_cookie(held.cookies, sent[0]) != sent[1]:
                return False
            held.state = state
            if state == "live":
                held.verified_at = self._clock()
            else:
                persisted = self._record_refusal(generation, self._clock(), sanitize_refusal_reason(reason))
                held.dead_at = persisted["at"]
                held.dead_reason = persisted["reason"]
                log.warning("session generation %d refused by Uber (%s)", generation, held.dead_reason)
            return True

    @property
    def account(self) -> dict[str, str] | None:
        with self._lock:
            self._refresh()
            return dict(self._held.account) if self._held and not self._error else None

    def awaiting_verification(self) -> bool:
        with self._lock:
            self._refresh()
            return self._error is None and self._held is not None and self._held.state == "unverified"

    def sites_to_renew(self, before: float = RENEW_BEFORE) -> list[str]:
        with self._lock:
            self._refresh()
            if self._error or self._held is None or self._held.state == "dead":
                return []
            return sites_to_renew(self._held.cookies, self._clock(), before)

    def never_signed_in(self) -> bool:
        return not self.path.exists()

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            held, error = self._held, self._error
            if held is None or error:
                return {"signed_in": False, "state": error or "none", "generation": 0}
            expiry = {}
            for name in AUTH_COOKIES:
                sites = ("uber.com",) if name == "sid" else SITES  # Uber's other sites have a csid too
                times = [
                    c["expires"]
                    for c in held.cookies
                    if c["name"] == name and c["expires"] and c["domain"].lstrip(".") in sites
                ]
                expiry[name] = min(times) if times else None
            # jwt-session is renewed on reads and csid well ahead (Uber.renew): one that ends soon was not renewed.
            lasting = [cookie_end(held.cookies, "sid", "uber.com")]
            lasting += [cookie_end(held.cookies, "csid", site) for site in SITES]
            first = min(lasting)
            ends = None if first == float("inf") else first or self._clock()  # a missing one has ended
            return {
                "signed_in": held.state == "live",
                "state": held.state,
                "generation": held.generation,
                "account": mask_name(held.account.get("name", "")),
                "saved_at": held.saved_at,
                "verified_at": held.verified_at,
                "dead_at": held.dead_at,
                "dead_reason": held.dead_reason,
                "cookie_expiry": expiry,
                "sign_in_ends": ends,
                "sign_in_ends_soon": ends is not None and ends - self._clock() < EXPIRES_SOON,
            }


def mask_name(name: str) -> str:
    return f"{name[:1]}•••" if name else "•••"


def file_mode_ok(path: Path) -> bool:
    """POSIX: only the owner may read the session file (Windows has no modes)."""
    if os.name == "nt":  # pragma: no cover
        return True
    try:
        return (os.stat(path).st_mode & 0o077) == 0
    except OSError:
        return True
