"""Durable booking state and audit log: pending approvals, spend caps, freeze switch, and action/reservation ledgers."""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import fsio, reservations
from .config import Money
from .errors import NEXT_STEP, UberError
from .fsio import atomic_write_json, locked

log = logging.getLogger(__name__)

TOKEN_TTL = 10 * 60  # a preview waits this long for the person's yes; the price is re-checked at confirm anyway
WINDOW = 24 * 3600
# After a ride request, answered or not, an idle status is not yet proof that no car is coming. Uber takes seconds to
# show a ride it accepted; this leaves ample room, and then the check for an active ride decides.
UNSETTLED = 180
SETTLED_TTL = 48 * 3600  # a settled request, with its places, is replayable this long and then removed
LAST_CHECKS = 4  # tries at a final answer for a reservation whose pickup is more than a day past
CANCELLED = reservations.CANCELLED
RESERVATION_STATUSES = (
    frozenset({"submitting", "unknown", "accepted", "refused", "not_sent", "not_booked"}) | reservations.TERMINAL
)


def error_result(exc: UberError) -> dict[str, Any]:
    return {"error": {"code": exc.code, "detail": exc.detail, "extra": exc.extra}}


def spent(exc: UberError, when: str) -> UberError:
    """``exc`` ended an approval with nothing sent. price_rose says so itself, with the preview to approve."""
    exc.spent = None if exc.code in ("price_rose", "confirm_invalid") else when
    return exc


def recorded_result(result: dict[str, Any], effect: str, when: str) -> dict[str, Any]:
    if "error" in result:
        e = result["error"]
        exc = UberError(e["code"], e.get("detail"), extra=e.get("extra"))
        raise spent(exc, when) if effect == "not_submitted" else exc
    return result["ok"]


def money(cents: int, currency: str) -> dict[str, Any]:
    return {"cents": cents, "currency": currency, "display": Money(currency, cents).display()}


def _write_json(path: Path, data: Any, *, strict: bool = False) -> None:
    writer = atomic_write_json
    if writer is fsio.atomic_write_json:
        booking_mod = sys.modules.get("uber_mcp.booking")
        if booking_mod is not None:
            writer = getattr(booking_mod, "atomic_write_json", writer)
    writer(path, data, strict=strict)


class Ledger:
    "booking.json: pending previews, rides booked (for the 24-hour cap) and the freeze switch; audit.jsonl."

    def __init__(self, state_dir: Path, clock=time.time) -> None:
        self.path = Path(state_dir) / "booking.json"
        self.audit_path = Path(state_dir) / "audit.jsonl"
        self._lock_path = Path(state_dir) / ".booking.lock"
        self._clock = clock
        self._thread = threading.Lock()
        self._action_thread = threading.RLock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise UberError("booking_state_invalid")
            try:
                self._validate_actions(data)
                self._validate_reservations(data)
            except (TypeError, KeyError, AttributeError):
                raise UberError("booking_state_invalid") from None
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise UberError("booking_state_invalid") from None

    @staticmethod
    def _validate_actions(data: dict) -> None:
        if (
            type(data.get("action_schema", 1)) is not int
            or data.get("action_schema", 1) != 1
            or not isinstance(data.get("action_attempts", {}), dict)
            or (data.get("action_attempts") and "action_schema" not in data)
        ):
            raise UberError("booking_state_invalid")
        for token, a in data.get("action_attempts", {}).items():
            if not isinstance(a, dict):
                raise UberError("booking_state_invalid")
            kind, at, settled_at = a.get("kind"), a.get("at"), a.get("settled_at", 0)
            if not isinstance(token, str):
                raise UberError("booking_state_invalid")
            if (
                kind not in {"rq", "cx", "rc"}
                or not token.startswith(kind + "_")
                or not isinstance(a.get("id"), str)
                or len(a["id"]) != 24
                or isinstance(at, bool)
                or not isinstance(at, int | float)
                or not math.isfinite(at)
                or isinstance(settled_at, bool)
                or not isinstance(settled_at, int | float)
                or not math.isfinite(settled_at)
                or a.get("effect") not in {"unknown", "accepted", "refused", "not_submitted", "cancelled"}
                or not isinstance(a.get("approval"), dict)
                or not isinstance(a.get("result"), dict)
            ):
                raise UberError("booking_state_invalid")
            result = a["result"]
            if ("ok" in result) == ("error" in result):
                raise UberError("booking_state_invalid")
            if "error" in result and (
                not isinstance(result["error"], dict) or result["error"].get("code") not in NEXT_STEP
            ):
                raise UberError("booking_state_invalid")
            if a["approval"].get("kind") != kind:
                raise UberError("booking_state_invalid")
            effect = a["effect"]
            if effect == "unknown" and result.get("error", {}).get("code") != "outcome_unknown":
                raise UberError("booking_state_invalid")
            if effect == "refused" and result.get("error", {}).get("code") != "uber_refused":
                raise UberError("booking_state_invalid")
            if effect in {"accepted", "cancelled"} and not isinstance(result.get("ok"), dict):
                raise UberError("booking_state_invalid")
            if kind == "rq":
                if effect == "cancelled":
                    raise UberError("booking_state_invalid")
                if effect == "accepted" and (
                    result["ok"].get("requested") is not True
                    or not isinstance(result["ok"].get("trip_id"), str)
                    or not reservations.TRIP_ID.fullmatch(result["ok"]["trip_id"])
                ):
                    raise UberError("booking_state_invalid")
                auth = a.get("authorization")
                if auth is not None and (
                    not isinstance(auth, dict)
                    or type(auth.get("cents")) is not int
                    or auth["cents"] <= 0
                    or not isinstance(auth.get("currency"), str)
                    or len(auth["currency"]) != 3
                ):
                    raise UberError("booking_state_invalid")
                if auth is not None and (
                    set(a["approval"].get("inputs", {})) != {"pickup", "dropoff", "option", "payment"}
                    or not all(isinstance(v, str) for v in a["approval"].get("inputs", {}).values())
                    or not isinstance(a["approval"].get("payment"), dict)
                ):
                    raise UberError("booking_state_invalid")
                if a["effect"] in {"unknown", "accepted"} and auth is None:
                    raise UberError("booking_state_invalid")
            else:
                target = a.get("target")
                if (
                    not isinstance(target, str)
                    or not reservations.TRIP_ID.fullmatch(target)
                    or a["approval"].get("trip" if kind == "cx" else "reservation") != target
                    or type(a.get("acknowledged")) is not bool
                    or type(a.get("observed_cancelled")) is not bool
                    or a["acknowledged"] != (effect == "accepted")
                ):
                    raise UberError("booking_state_invalid")
                if effect == "accepted" and (
                    result["ok"].get("cancelled" if kind == "cx" else "cancellation_accepted") is not True
                    or result["ok"].get("trip_id" if kind == "cx" else "reservation_id") != target
                ):
                    raise UberError("booking_state_invalid")
                if effect == "cancelled" and (
                    result["ok"].get("observed_cancelled") is not True
                    or result["ok"].get("target_id") != target
                    or not a["observed_cancelled"]
                ):
                    raise UberError("booking_state_invalid")

    @staticmethod
    def _validate_reservations(data: dict) -> None:
        if "reservation_attempts" not in data:
            return
        attempts = data["reservation_attempts"]
        if not isinstance(attempts, dict):
            raise UberError("booking_state_invalid")
        accepted_statuses = {"accepted"} | reservations.TERMINAL | {reservations.ENDED}
        for key, a in attempts.items():
            if not isinstance(key, str) or not isinstance(a, dict):
                raise UberError("booking_state_invalid")
            status = a.get("status")
            cents = a.get("cents")
            currency = a.get("currency")
            if (
                not isinstance(status, str)
                or status not in RESERVATION_STATUSES
                or type(cents) is not int
                or cents <= 0
                or not isinstance(currency, str)
                or len(currency) != 3
            ):
                raise UberError("booking_state_invalid")
            if "at" in a:
                at = a["at"]
                if isinstance(at, bool) or not isinstance(at, int | float) or not math.isfinite(at):
                    raise UberError("booking_state_invalid")
            if "resolved_at" in a and a["resolved_at"] is not None:
                resolved_at = a["resolved_at"]
                if (
                    isinstance(resolved_at, bool)
                    or not isinstance(resolved_at, int | float)
                    or not math.isfinite(resolved_at)
                ):
                    raise UberError("booking_state_invalid")
            if ("pickup_at" in a) != ("timezone" in a):
                raise UberError("booking_state_invalid")
            if "pickup_at" in a:
                if (
                    not isinstance(a["pickup_at"], str)
                    or not a["pickup_at"]
                    or not isinstance(a["timezone"], str)
                    or not a["timezone"]
                ):
                    raise UberError("booking_state_invalid")
                try:
                    dt = datetime.fromisoformat(a["pickup_at"])
                    ZoneInfo(a["timezone"])
                except (ValueError, TypeError, ZoneInfoNotFoundError):
                    raise UberError("booking_state_invalid") from None
                if dt.tzinfo is None:
                    raise UberError("booking_state_invalid")
            rid = a.get("reservation_id")
            if rid is not None and (not isinstance(rid, str) or not reservations.TRIP_ID.fullmatch(rid)):
                raise UberError("booking_state_invalid")
            if status in accepted_statuses:
                if rid is None:
                    raise UberError("booking_state_invalid")
            elif rid is not None:
                raise UberError("booking_state_invalid")
            if status == "accepted" and "pickup_at" not in a:
                raise UberError("booking_state_invalid")

    @staticmethod
    def _settled(data: dict, now: float) -> tuple[list[str], list[dict]]:
        """What has served its purpose: settled ride requests, and the places kept with cancellations.
        Unresolved attempts stay whole for the operator, and cancellations stay as the barrier to a second one."""
        old = {
            t: a
            for t, a in data.get("action_attempts", {}).items()
            if a["effect"] != "unknown" and a.get("settled_at", a["at"]) <= now - SETTLED_TTL
        }
        cancelled = [a for a in old.values() if a["kind"] != "rq"]
        placed = [a for a in cancelled if "about" in a["approval"] or "reservation" in (a["result"].get("ok") or {})]
        return [t for t, a in old.items() if a["kind"] == "rq"], placed

    def prune(self) -> None:
        """Drop expired previews and settled requests (they hold places) when no booking does it on the way."""

        def due(data: dict) -> bool:
            now = self._clock()
            return any(p.get("expires_at", 0) <= now for p in (data.get("pending") or {}).values()) or any(
                self._settled(data, now)
            )

        if self._read(due):
            self._change(lambda _: None)

    def _read(self, fn):
        with self._thread, locked(self._lock_path):
            return fn(self._load())

    def actions(self) -> dict[str, dict]:
        return self._read(lambda d: d.get("action_attempts", {}))

    def pending(self, token: str, kind: str) -> dict | None:
        def read(data):
            p = data.get("pending", {}).get(token)
            if (
                p
                and p.get("kind") == kind
                and p.get("expires_at", 0) > self._clock()
                and (kind != "rq" or "payment" in p)
                and (kind != "cx" or "fee" in p)
            ):
                return p
            return None

        return self._read(read)

    @staticmethod
    def _spent(data: dict, currency: str, now: float) -> int:
        return (
            sum(
                b["cents"]
                for b in data.get("booked") or []
                if b.get("currency") == currency and b.get("at", 0) > now - WINDOW
            )
            + sum(
                a["cents"]
                for a in (data.get("reservation_attempts") or {}).values()
                if a.get("currency") == currency and a.get("status") in {"submitting", "unknown"}
            )
            + sum(
                a["authorization"]["cents"]
                for a in data.get("action_attempts", {}).values()
                if a["kind"] == "rq"
                and a["effect"] == "unknown"
                and a["at"] > now - WINDOW
                and a["authorization"]["currency"] == currency
            )
        )

    @staticmethod
    def _unsettled(data: dict, now: float) -> float:
        """Seconds until an idle status can be trusted again after the last ride request that Uber accepted or left
        without an answer; 0 when it can. A ride cancelled here since is over."""
        attempts = data.get("action_attempts", {}).values()
        over = {a["target"] for a in attempts if a["kind"] == "cx" and (a["acknowledged"] or a["observed_cancelled"])}
        waits = (
            a["at"] + UNSETTLED - now
            for a in attempts
            if a["kind"] == "rq"
            and (a["effect"] == "unknown" or (a["effect"] == "accepted" and a["result"]["ok"]["trip_id"] not in over))
        )
        return max(0, min(UNSETTLED, max(waits, default=0)))

    def unsettled(self) -> float:
        return self._read(lambda d: self._unsettled(d, self._clock()))

    def begin_action(self, token, kind, binding, approval, *, authorization=None, caps=None, failure=None):
        """Consume approval, result and hold in the same fresh durable replacement; caller owns action."""

        def begin(data):
            if token in data.get("action_attempts", {}):
                raise UberError("confirm_invalid")
            expected = (
                approval.get("inputs")
                if kind == "rq"
                else {"reservation": approval.get("reservation")}
                if kind == "rc"
                else {}
            )
            if binding != expected or data["pending"].get(token) != approval or approval.get("kind") != kind:
                raise UberError("confirm_invalid")
            if kind == "rq" and failure is None:
                if data.get("frozen") or caps is None:
                    raise UberError("booking_disabled")
                ride, day = caps
                cents, cur = authorization["cents"], authorization["currency"]
                if type(cents) is not int or cents <= 0 or cur != ride.currency or cur != day.currency:
                    raise UberError("over_cap")
                if cents > ride.cents or self._spent(data, cur, self._clock()) + cents > day.cents:
                    raise UberError("over_cap")
                if any(
                    a.get("status") in {"submitting", "unknown"}
                    for a in (data.get("reservation_attempts") or {}).values()
                ):
                    raise UberError("outcome_unknown")
                if self._unsettled(data, self._clock()):
                    raise UberError("request_unsettled")
            target = approval.get("trip") if kind == "cx" else approval.get("reservation")
            if (
                kind != "rq"
                and failure is None
                and any(
                    a["kind"] == kind
                    and a.get("target") == target
                    and (a["effect"] not in {"not_submitted", "refused"} or a.get("observed_cancelled"))
                    for a in data.get("action_attempts", {}).values()
                )
            ):
                raise UberError("outcome_unknown")
            operation = secrets.token_hex(12)
            attempt = {
                "id": operation,
                "kind": kind,
                "at": self._clock(),
                "approval": data["pending"].pop(token),
                "effect": "not_submitted" if failure else "unknown",
                "result": error_result(failure or UberError("outcome_unknown", extra={"operation_id": operation})),
            }
            if kind == "rq":
                attempt["authorization"] = authorization
            else:
                attempt.update(target=target, acknowledged=False, observed_cancelled=False)
            attempt["approval"].pop("quote", None)  # served its purpose, or never will
            data["action_schema"] = 1
            data.setdefault("action_attempts", {})[token] = attempt
            return attempt

        return self._change(begin)

    def finish_action(self, token, effect, result, *, evidence=None):
        """No stale snapshot writes: only the current unknown record may transfer its hold once."""

        def finish(data):
            a = data["action_attempts"][token]
            if a["effect"] != "unknown":
                return a["result"]
            a.update(effect=effect, result=result)
            if effect != "unknown":
                a["settled_at"] = self._clock()  # an operator can settle it days after ``at``
            if evidence:
                a["evidence"] = evidence
            if a["kind"] == "rq" and effect == "accepted":
                data["booked"].append({"at": a["at"], **a["authorization"], "trip": result["ok"]["trip_id"]})
            elif a["kind"] != "rq":
                a["acknowledged"] = effect == "accepted"
                a["observed_cancelled"] = a.get("observed_cancelled", False) or effect == "cancelled"
            return a["result"]

        return self._change(finish)

    def attach_cancel_observation(self, token: str, detail: dict[str, Any]) -> None:
        """Attach the post-cancel reservation detail onto an accepted cancellation attempt."""

        def attach(data: dict[str, Any]) -> None:
            a = data.get("action_attempts", {}).get(token)
            if a and a.get("effect") == "accepted" and isinstance(a.get("result", {}).get("ok"), dict):
                a["result"]["ok"]["reservation"] = detail

        self._change(attach)

    def held_actions(self) -> list[dict]:
        fields = ("id", "kind", "at", "effect", "authorization", "target", "acknowledged", "observed_cancelled")
        return [{k: a[k] for k in fields if k in a} for a in self.actions().values() if a["effect"] == "unknown"]

    def claim_reservation(self, key, target, now, interval):
        def claim(data):
            current = data.get("reservation_attempts", {}).get(key)
            if (
                not current
                or current.get("status") != "accepted"
                or current.get("reservation_id") != target
                or (current.get("monitor_disabled") and current.get("last_checks", 0) >= LAST_CHECKS)
                or now - current.get("last_checked_at", 0) < interval
            ):
                return False
            current["last_checked_at"] = now
            return True

        return self._change(claim)

    def observe_reservation(
        self, key, target, *, detail=None, error=None, aged=False, checked_at=None, conclusive=False
    ):
        """Caller holds action across its read. Terminal state wins on every observation path."""

        def observe(data):
            current = data.get("reservation_attempts", {}).get(key)
            if not current or current.get("reservation_id") != target or current.get("status") != "accepted":
                return
            if checked_at is not None:
                current["last_checked_at"] = checked_at
            if aged:
                checks = LAST_CHECKS if conclusive else current.get("last_checks", 0) + 1
                current.update(attention="verification_required", monitor_disabled=True, last_checks=checks)
                return
            if error:
                current.update(attention="status_unavailable", monitor_error=error)
                return
            if not detail or detail.get("reservation_id") != target:
                raise UberError("reservation_not_found")
            status = detail["status"]
            intended = current.get("cancellation_requested") or any(
                a["kind"] == "rc" and a.get("target") == target and a["effect"] not in {"not_submitted", "refused"}
                for a in data.get("action_attempts", {}).values()
            )
            if status in CANCELLED:
                for a in data.get("action_attempts", {}).values():
                    if a["kind"] == "rc" and a.get("target") == target:
                        a["observed_cancelled"] = True
            current.update(observed_status=status, driver_assigned=detail["driver_assigned"])
            current.pop("monitor_error", None)
            remaining = reservations.pickup_time(current["pickup_at"], current["timezone"])["timestamp"] - self._clock()
            if status in reservations.TERMINAL:
                current.update(
                    status=status,
                    attention=(
                        "reservation_failed"
                        if status in {"FAILED", "EXPIRED", "UNFULFILLED"} or (status in CANCELLED and not intended)
                        else None
                    ),
                )
            elif status == reservations.ENDED:
                current["attention"] = "verification_required"
            else:
                current["attention"] = (
                    "driver_not_assigned" if remaining < 1800 and not detail["driver_assigned"] else None
                )

        self._change(observe)

    def _change(self, fn):  # type: ignore[no-untyped-def]
        with self._thread, locked(self._lock_path):
            data = self._load()
            now = self._clock()
            data["pending"] = {t: p for t, p in (data.get("pending") or {}).items() if p.get("expires_at", 0) > now}
            data["booked"] = [b for b in data.get("booked") or [] if b.get("at", 0) > now - WINDOW]
            requests, placed = self._settled(data, now)
            for token in requests:
                del data["action_attempts"][token]
            for a in placed:
                a["approval"].pop("about", None)
                (a["result"].get("ok") or {}).pop("reservation", None)
            # Old immediate previews lack exact payment/fee binding. They cannot authorize new writes.
            data["pending"] = {
                t: p
                for t, p in data["pending"].items()
                if (p.get("kind") != "rq" or "payment" in p) and (p.get("kind") != "cx" or "fee" in p)
            }
            result = fn(data)
            self._validate_actions(data)
            self._validate_reservations(data)
            # Genuine post-replace sync errors propagate. The new file may already be visible;
            # callers must never restore their old snapshot over it.
            _write_json(self.path, data, strict=True)
            return result

    @contextmanager
    def action(self) -> Iterator[None]:
        with self._action_thread, locked(self.path.parent / ".booking-action.lock"):
            yield

    def attempts(self) -> dict[str, dict]:
        return self._read(lambda d: dict(d.get("reservation_attempts") or {}))

    def record_attempt(self, token: str, record: dict) -> None:
        self._change(lambda d: d.setdefault("reservation_attempts", {}).__setitem__(token, record))

    def begin_reservation(
        self, attempt: str, record: dict[str, Any], caps: tuple[Money, Money], token: str, approval: dict[str, Any]
    ) -> None:
        """Atomically re-check freeze/holds/caps, use up the Reserve approval and record submitting."""

        def begin(data: dict[str, Any]) -> None:
            if data.get("frozen"):
                raise UberError("booking_disabled")
            if any(
                a.get("status") in {"submitting", "unknown"} for a in (data.get("reservation_attempts") or {}).values()
            ):
                raise UberError("outcome_unknown")
            ride, day = caps
            cents, cur = record["cents"], record["currency"]
            if type(cents) is not int or cents <= 0 or cur != ride.currency or cur != day.currency:
                raise UberError("over_cap")
            if cents > ride.cents or self._spent(data, cur, self._clock()) + cents > day.cents:
                raise UberError("over_cap")
            if data["pending"].get(token) != approval:
                raise UberError("confirm_invalid")
            del data["pending"][token]
            data.setdefault("reservation_attempts", {})[attempt] = record

        self._change(begin)

    def accept_reservation(self, attempt: str, reservation_id: str) -> None:
        """Transfer the reservation hold to booked and persist the returned ID atomically."""

        def accept(data: dict[str, Any]) -> None:
            current = data["reservation_attempts"][attempt]
            current.update(status="accepted", reservation_id=reservation_id)
            data["booked"].append(
                {
                    "at": current.get("at", self._clock()),
                    "cents": current["cents"],
                    "currency": current["currency"],
                    "trip": reservation_id,
                }
            )

        self._change(accept)

    def resolve_reservation_attempt(self, attempt: str, reservation_id: str | None) -> None:
        """Operator resolution of an unresolved reservation attempt, transferring or releasing its hold."""

        def resolve(data: dict[str, Any]) -> None:
            now = self._clock()
            current = data["reservation_attempts"][attempt]
            current.update(
                status="accepted" if reservation_id else "not_booked",
                reservation_id=reservation_id,
                resolved_at=now,
            )
            if reservation_id:
                data["booked"].append(
                    {
                        "at": current.get("at", now),
                        "cents": current["cents"],
                        "currency": current["currency"],
                        "trip": reservation_id,
                    }
                )

        self._change(resolve)

    def update_attempt(self, token: str, **updates: Any) -> None:
        self._change(lambda d: d["reservation_attempts"][token].update(updates))

    def add_pending(self, kind: str, record: dict[str, Any]) -> str:
        token = f"{kind}_{secrets.token_urlsafe(12)}"
        now = self._clock()
        self._change(lambda d: d["pending"].__setitem__(token, {**record, "kind": kind, "created_at": now,
                                                                 "expires_at": now + TOKEN_TTL}))  # fmt: skip
        return token

    def take_pending(self, token: str, kind: str) -> dict[str, Any] | None:
        """The pending preview, once: a second confirm with the same token finds nothing."""

        def take(d: dict[str, Any]) -> dict[str, Any] | None:
            if not isinstance(token, str):
                return None
            record = d["pending"].get(token)
            if record and record.get("kind") == kind:
                return d["pending"].pop(token)
            return None

        return self._change(take)

    def booked(self, cents: int, currency: str, trip: str) -> None:
        self._change(lambda d: d["booked"].append({"at": self._clock(), "cents": cents, "currency": currency,
                                                   "trip": trip}))  # fmt: skip

    def spent_24h(self, currency: str) -> int:
        return self._read(lambda d: self._spent(d, currency, self._clock()))

    def frozen(self) -> str | None:
        data = self._read(lambda d: d.get("frozen"))
        return data if isinstance(data, str) else None

    def freeze(self, reason: str | None) -> int:
        """Freeze (reason) or unfreeze (None); freezing also drops every pending preview. Returns how many."""

        def change(d: dict[str, Any]) -> int:
            dropped = 0
            if reason is None:
                d.pop("frozen", None)
            else:
                d["frozen"] = reason[:200] or "frozen"
                dropped, d["pending"] = len(d["pending"]), {}
            return dropped

        return self._change(change)

    def audit(self, action: str, outcome: str, **detail: Any) -> None:
        entry = {"at": round(self._clock(), 3), "action": action, "outcome": outcome, **detail}
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.audit_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.error("could not append to audit.jsonl (%s)", type(exc).__name__)

    def recent_audit(self, limit: int) -> list[dict[str, Any]]:
        try:
            lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return [json.loads(line) for line in lines[-limit:] if line.strip()]
