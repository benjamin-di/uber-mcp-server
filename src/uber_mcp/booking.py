"""Requesting and cancelling a real ride: the only module sending TripRequest or TripCancel (tests/test_safety.py).

Every money action is two calls. The first only previews: a fresh price, the places, the payment method, and a
single-use ``confirm_token`` bound to exactly those inputs. Only a second call with that token acts, and only if:
booking is on (both caps configured) and not frozen; no ride is active; the token is unused, unexpired and the
inputs are the same; the price is not above the one the person approved (a fresh quote for the same option, or the
approved quote itself while Uber still honours it; for a metered taxi, the range's high end); no other request was
sent moments ago that Uber's status may not show yet; and the ride stays within the per-ride cap and the 24-hour
total. Every attempt is appended to ``audit.jsonl``. Cancelling previews too (with Uber's cancellation fee) and works
even when booking is frozen. Read-only mode blocks all four actions before preview or confirmation.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os  # noqa: F401 — re-exported for test monkeypatching
import secrets
import time
from collections.abc import Sequence
from typing import Any

from . import reservations, rides
from .account import Account
from .booking_ledger import (
    CANCELLED,
    LAST_CHECKS,
    SETTLED_TTL,
    TOKEN_TTL,
    UNSETTLED,
    WINDOW,
    Ledger,
    error_result,
    money,
    recorded_result,
    spent,
)
from .config import Money, Settings
from .errors import TRANSIENT, UBER_KEY, UberError
from .fsio import atomic_write_json  # noqa: F401 — re-exported for test monkeypatching
from .places import Places, matched, terminal_choice, trip_location
from .uber import Uber

__all__ = [
    "CANCELLED",
    "LAST_CHECKS",
    "PAYMENT_CHECK",
    "QUOTE_MARGIN",
    "SETTLED_TTL",
    "TOKEN_TTL",
    "UNSETTLED",
    "WINDOW",
    "Booking",
    "Ledger",
    "approved_quote",
    "error_result",
    "money",
    "recorded_result",
    "refusal",
    "request_effect",
    "spent",
]

log = logging.getLogger(__name__)

QUOTE_MARGIN = 10  # an approved quote with less than this left is not booked any more
PAYMENT_CHECK = (
    "Uber accepted this but wants a payment check (such as the bank's confirmation) that only the Uber app can do. "
    "Tell the person to open the Uber app now, or Uber may cancel it."
)


def request_effect(answer: Any) -> str:
    """Only called after Uber has qualified the complete money HTTP/GraphQL envelope."""
    if not isinstance(answer, dict):
        return "unknown"
    code, target = answer.get("errorCode"), answer.get("uuid")
    if code not in (None, "") and (not isinstance(code, str) or not UBER_KEY.fullmatch(code)):
        return "unknown"
    if target not in (None, "") and (not isinstance(target, str) or not reservations.TRIP_ID.fullmatch(target)):
        return "unknown"
    # A trip id is the ride, whatever Uber still wants to ask the rider about it (its web app reads it the same way).
    if isinstance(target, str) and reservations.TRIP_ID.fullmatch(target) and not code and not answer.get("errorKey"):
        return "accepted"
    if any(answer.get(k) for k in ("checkoutActionParameters", "plusOne")):
        return "unknown"
    if target in (None, "") and isinstance(code, str) and UBER_KEY.fullmatch(code):
        return "refused"
    return "unknown"


def refusal(answer: dict[str, Any]) -> UberError:
    key = answer.get("errorKey")
    return UberError("uber_refused", key if isinstance(key, str) and UBER_KEY.fullmatch(key) else answer["errorCode"])


def approved_quote(pending: dict[str, Any], fresh: dict[str, Any], now: float) -> dict[str, Any] | None:
    """The option at exactly the price and quote the person approved, when the price rose since and Uber's own expiry
    says it still honours that quote; None when only the fresh price can be booked."""
    approved, price, quote = pending["price"], fresh.get("price") or {}, pending.get("quote")
    if not isinstance(quote, dict) or approved.get("kind") != "fixed" or price.get("kind") != "fixed":
        return None
    cents, until = price.get("cents"), quote.get("held_until")
    if price.get("currency") != approved["currency"] or type(cents) is not int or cents <= approved["cents"]:
        return None
    if not quote.get("meta") or not isinstance(until, int | float) or until <= now + QUOTE_MARGIN:
        return None
    return {**fresh, "price": approved, "_quote": {**quote, "expires_at": until - QUOTE_MARGIN}}


class Booking:
    def __init__(self, uber: Uber, places: Places, account: Account, ledger: Ledger, settings: Settings) -> None:
        self.uber, self.places, self.account, self.ledger, self.settings = uber, places, account, ledger, settings

    # -- shared checks ----------------------------------------------------------------------------------------

    def _require_actions(self) -> None:
        if self.settings.read_only:
            raise UberError("read_only")

    def approval_text(self, kind: str, confirm: str, binding: dict[str, Any] | None = None) -> str | None:
        """What the person is asked to approve, from the stored preview itself and never from the caller's words.
        None when this confirm cannot act (unknown, used, or for something else): there is nothing to approve."""
        p = self.ledger.pending(confirm, kind)
        if p is None or (binding is not None and any(p.get(k) != v for k, v in binding.items())):
            return None
        if kind in ("cx", "rc"):
            fee = p["fee"]["fee"]
            cost = {False: "Uber charges no fee.", True: "Uber charges a cancellation fee."}.get(
                fee if isinstance(fee, bool) else None, f"Uber's cancellation fee: {fee}."
            )
            what = "Cancel the current Uber ride" if kind == "cx" else "Cancel the Uber reservation"
            messages = [m[:200] for m in p["fee"].get("messages", [])[:5]]
            return " ".join([f"{what}{p.get('about') or ''}?", cost, *messages])
        price = p["price"]
        amount = money(price["cents"], price["currency"])["display"]
        if price["kind"] == "range":
            amount = f"up to about {amount} (the meter decides)"
        elif price["kind"] != "fixed":
            amount = f"about {amount} (an estimate)"
        way = [("pickup", p["pickup"]), *(("stop", s) for s in p.get("stops") or []), ("dropoff", p["dropoff"])]
        when = f" for {p['when']['pickup_at']} ({p['when']['timezone']})" if kind == "rs" else " now"
        places = []
        for _, raw in way:
            text = ", ".join(str(raw[k])[:120] for k in ("addressLine1", "addressLine2") if raw.get(k))
            at = raw["coordinate"]  # always: two terminals can share an address
            places.append(f"{text} ({at['latitude']}, {at['longitude']})")
        via = "".join(f"via {place} " for place in places[1:-1])
        return (
            f"{'Reserve' if kind == 'rs' else 'Request'} {str(p.get('option_name') or 'this Uber ride')[:80]}{when}: "
            f"{amount}, from {places[0]} {via}to {places[-1]}, paid with {str(p['payment']['method']['name'])[:80]}?"
        )

    def decline(self, kind: str, confirm: str) -> bool:
        """End the approval; False when it was already used, so nobody is told that nothing was sent."""
        action = {"rq": "request", "rs": "reserve", "cx": "cancel", "rc": "cancel_reservation"}[kind]
        with self.ledger.action():  # a confirm in progress finishes first
            if self.ledger.take_pending(confirm, kind) is None:
                return False
            self.ledger.audit(action, "refused", reason="person_declined")
            return True

    @staticmethod
    def ride_inputs(
        pickup: str, dropoff: str, option: str, payment: str | None, stops: list[str] | None = None
    ) -> dict[str, str]:
        """What a confirm must repeat. Stops are bound as part of the drop-off, which keeps the ledger's shape. The
        space before them is on purpose: every version strips the drop-off it is given, so no text can stand for
        stops, and a version that does not know them cannot confirm the ride without them."""
        end = dropoff.strip()
        if stops:
            end = " " + json.dumps({"stops": [str(s).strip() for s in stops], "dropoff": end})
        return {"pickup": pickup.strip(), "dropoff": end, "option": option.strip(), "payment": (payment or "").strip()}

    def _enabled(self) -> tuple[Money, Money]:
        if not self.settings.booking_enabled or self.settings.max_fare is None or self.settings.max_fare_24h is None:
            raise UberError("booking_disabled", log_detail="no caps configured")
        if self.ledger.frozen():
            raise UberError("booking_disabled", log_detail="frozen")
        if any(a.get("status") in {"submitting", "unknown"} for a in self.ledger.attempts().values()):
            raise UberError("outcome_unknown")
        return self.settings.max_fare, self.settings.max_fare_24h

    def _status_settled(self) -> None:
        if wait := self.ledger.unsettled():
            raise UberError("request_unsettled", extra={"retry_after_s": math.ceil(wait)})

    def _no_active_trip(self) -> None:
        status = self.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}, strict=True).get("status")
        if not isinstance(status, dict) or "trip" not in status:
            raise UberError("schema_changed", log_detail="status or trip missing")
        client_status = status.get("clientStatus")
        trip = status["trip"]
        if trip is None:
            if client_status != "Looking":
                raise UberError("schema_changed", log_detail="unrecognized idle clientStatus")
            if rides.active_trips(status):
                raise UberError("trip_active")
            if rides.unidentified(status):
                raise UberError("schema_changed", log_detail="a listed trip without its id")
            return
        if not isinstance(trip, dict) or not isinstance(trip.get("uuid"), str) or not trip["uuid"]:
            raise UberError("schema_changed", log_detail="malformed active trip")
        raise UberError("trip_active")

    def caps(self, *, brief: bool = False) -> dict[str, Any]:
        """The caps and what they hold. ``brief`` (beside prices) leaves out the reservation log and what is empty."""
        mode = {"read_only": True} if self.settings.read_only else {}
        if not self.settings.max_fare or not self.settings.max_fare_24h:
            return {"enabled": False, **mode}
        cur = self.settings.max_fare.currency
        attempts = self.ledger.attempts()
        unresolved = [
            {"attempt_id": key, **{k: a.get(k) for k in ("status", "cents", "currency", "pickup_at")}}
            for key, a in attempts.items()
            if a.get("status") in {"submitting", "unknown"}
        ]
        out = {
            **mode,
            "enabled": self.settings.booking_enabled and not self.ledger.frozen() and not unresolved,
            "unresolved_reservations": unresolved,
            "held_actions": self.ledger.held_actions(),
            "reservations": [
                {
                    "attempt_id": key,
                    **{
                        k: rides.iso(a.get(k)) if k == "last_checked_at" else a.get(k)
                        for k in (
                            "reservation_id",
                            "pickup_at",
                            "timezone",
                            "status",
                            "cents",
                            "currency",
                            "last_checked_at",
                            "observed_status",
                            "driver_assigned",
                            "attention",
                        )
                    },
                }
                for key, a in attempts.items()
                if a.get("status") == "accepted" or a.get("attention")
            ],
            "frozen": self.ledger.frozen(),
            "per_ride": money(self.settings.max_fare.cents, cur),
            "per_24h": money(self.settings.max_fare_24h.cents, cur),
            "spent_24h": money(self.ledger.spent_24h(cur), cur),
        }
        if brief:
            del out["reservations"]
            out = {k: v for k, v in out.items() if v or k == "enabled"}
        return out

    def _within_caps(self, price: dict[str, Any], per_ride: Money, per_24h: Money) -> None:
        cents, currency = price.get("cents"), price.get("currency")
        if not isinstance(cents, int) or cents <= 0:
            raise UberError("over_cap", log_detail="no price to check", extra={"reason": "no_price"})
        proposed = money(cents, currency) if isinstance(currency, str) and len(currency) == 3 else None
        if currency != per_ride.currency:
            cap = money(per_ride.cents, per_ride.currency)
            extra: dict[str, Any] = {"reason": "currency", "cap": cap}
            if proposed:
                extra["fare"] = proposed
            raise UberError("over_cap", log_detail="currency", extra=extra)
        if cents > per_ride.cents:
            raise UberError(
                "over_cap", extra={"reason": "per_ride", "fare": proposed, "cap": money(per_ride.cents, currency)}
            )
        spent = self.ledger.spent_24h(currency)
        if spent + cents > per_24h.cents:
            raise UberError(
                "over_cap",
                extra={
                    "reason": "per_24h",
                    "fare": proposed,
                    "cap": money(per_24h.cents, currency),
                    "spent_24h": money(spent, currency),
                },
            )

    def _quote(
        self,
        pickup: dict[str, Any],
        dropoff: dict[str, Any],
        payment: dict[str, Any],
        choice: str,
        stops: Sequence[dict[str, Any]] = (),
    ) -> dict:
        quoted_at = time.time()
        found = rides.options(
            self.uber.graphql("Products", rides.products_variables(pickup, dropoff, payment, stops)), quoted_at
        )
        if not found:
            raise UberError("no_rides")
        option = rides.pick(found, choice)
        if option.get("reserve_only") or not option.get("price") or not option["_quote"].get("meta"):
            raise UberError("option_not_found", log_detail="reserve only or unpriced")
        return option

    def _verify_payment(self, pending: dict[str, Any]) -> dict[str, Any]:
        """Re-prove the rider and re-select the exact stored payment, never a new default."""
        if not pending.get("payment"):
            raise UberError("confirm_invalid")
        self.account.user(fresh=True)
        pay = self.account.payment(pending["payment"]["method"]["id"])
        if pay["profile"] != pending["payment"]["profile"] or any(
            pay["method"].get(k) != pending["payment"]["method"].get(k) for k in ("id", "type", "name")
        ):
            raise UberError("terms_changed")
        return pay

    def _apply_approved_quote(
        self, kind: str, pending: dict[str, Any], fresh_option: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        approved = pending["price"]
        fresh_price = fresh_option.get("price") or {}
        if held := approved_quote(pending, fresh_option, self.ledger._clock()):
            action = {"rq": "request", "rs": "reserve"}.get(kind, kind)
            self.ledger.audit(action, "approved_quote", approved=approved["cents"], fresh=fresh_price["cents"])
            return held, held["price"]
        return fresh_option, fresh_price

    @staticmethod
    def _trip_request_variables(
        pickup: dict[str, Any],
        destinations: Sequence[dict[str, Any]],
        pay: dict[str, Any],
        quote: dict[str, Any],
        *,
        request_type: str,
        pickup_time_ms: float | None = None,
    ) -> dict[str, Any]:
        try:
            vehicle_view_id = int(quote["vehicle_view_id"])
        except (KeyError, TypeError, ValueError):
            raise UberError("schema_changed", log_detail="invalid vehicle_view_id") from None
        variables: dict[str, Any] = {
            "capacity": quote.get("capacity") or 1,
            "destinations": [trip_location(place) for place in destinations],
            "locationSource": "SEARCH",
            "meta": quote["meta"],
            "origin": {"location": trip_location(pickup)},
            "payment": {
                "paymentMethodDisplayName": pay["method"]["name"],
                "paymentProfileUUID": pay["method"]["id"],
                "profileTokenType": pay["method"]["type"],
                **rides.profile_fields(pay["profile"]),
                "useCredits": False,
            },
            "type": request_type,
            "vehicleView": {
                "description": quote.get("vehicle_description"),
                "id": vehicle_view_id,
                "is3p": False if request_type == "RESERVE" else quote.get("is3p", False),
            },
        }
        if pickup_time_ms is not None:
            variables["pickupTimeMsec"] = pickup_time_ms
        return variables

    # -- request ----------------------------------------------------------------------------------------------

    def request(
        self,
        pickup: str,
        dropoff: str,
        option: str,
        payment: str | None,
        confirm: str | None,
        stops: list[str] | None = None,
    ) -> dict[str, Any]:
        self._require_actions()
        with self.ledger.action():
            self.uber.session.connection.require_active()
            try:
                return self._request(pickup, dropoff, option, payment, confirm, stops)
            except OSError:
                raise self._storage_error(confirm) from None

    def _request(
        self,
        pickup: str,
        dropoff: str,
        option: str,
        payment: str | None,
        confirm: str | None,
        stops: list[str] | None,
    ) -> dict[str, Any]:
        inputs = self.ride_inputs(pickup, dropoff, option, payment, stops)
        if confirm is not None:
            replay = self._replay(confirm, "rq", inputs)
            if replay is not None:
                return replay
        if confirm is None:
            per_ride, per_24h = self._enabled()
            self._status_settled()
            way = (pickup, stops, dropoff)
            return self._preview(inputs, per_ride, per_24h, way=way)
        pending = None
        try:
            per_ride, per_24h = self._enabled()
            pending = self.ledger.pending(confirm, "rq")
            if pending is None or pending.get("inputs") != inputs:
                self.ledger.audit("request", "refused", reason="confirm_invalid")
                raise UberError("confirm_invalid")
            self._status_settled()
            self._no_active_trip()
            pick_up, on_the_way, drop_off = pending["pickup"], pending.get("stops") or [], pending["dropoff"]
            pay = self._verify_payment(pending)
            fresh = self._quote(pick_up, drop_off, pay, pending["option_id"], on_the_way)
            approved = pending["price"]
            fresh, fresh_price = self._apply_approved_quote("rq", pending, fresh)
            if (
                fresh_price.get("currency") != approved["currency"]
                or (fresh_price.get("cents") or 0) > approved["cents"]
                or fresh_price.get("kind") != approved.get("kind")
            ):
                again = self._preview(
                    inputs, per_ride, per_24h, resolved=(pick_up, on_the_way, drop_off), quoted=fresh, payment=pay
                )
                self.ledger.audit("request", "refused", reason="price_rose", approved=approved["cents"],
                                  fresh=fresh_price.get("cents"))  # fmt: skip
                extra: dict[str, Any] = {
                    "approved_price": money(approved["cents"], approved["currency"]),
                    "preview": again,
                }
                if isinstance(fresh_price.get("cents"), int) and isinstance(fresh_price.get("currency"), str):
                    extra["fresh_price"] = money(fresh_price["cents"], fresh_price["currency"])
                raise UberError("price_rose", extra=extra)
            self._within_caps(fresh_price, per_ride, per_24h)
            quote = fresh["_quote"]
            if quote["expires_at"] <= self.ledger._clock():
                raise UberError("upstream_error", log_detail="fresh quote already expired")
            variables = self._trip_request_variables(
                pick_up, (*on_the_way, drop_off), pay, quote, request_type="ON_DEMAND"
            )
        except UberError as exc:
            # Every confirm that books nothing is in the audit log: frozen, over a cap, a ride active, ...
            if exc.code not in ("confirm_invalid", "price_rose"):  # audited above, with their details
                self.ledger.audit("request", "refused", reason=exc.code)
            # Nothing was decided or sent when a read failed for the moment, or when an earlier request still has to
            # show: the approval stands until it expires.
            passing = exc.code in TRANSIENT or exc.code == "request_unsettled"
            if pending and pending.get("inputs") == inputs and not passing:
                self.ledger.begin_action(confirm, "rq", inputs, pending, failure=exc)
                spent(exc, "now")
            raise
        self.ledger.begin_action(
            confirm,
            "rq",
            inputs,
            pending,
            authorization={"cents": fresh["price"]["cents"], "currency": fresh["price"]["currency"]},
            caps=(per_ride, per_24h),
        )
        out: dict[str, Any] = {"requested": True, "ride": rides.public(fresh), "status": None}
        out.update(rides.trip_view(pick_up, drop_off, on_the_way))
        if on_the_way:
            out["next_step"] = (
                "Check with uber_ride_status that Uber lists every stop; the person can fix it in the app."
            )
        return self._perform(confirm, variables, out, deadline=quote["expires_at"])

    def _storage_error(self, token):
        try:
            attempt = self.ledger.actions().get(token)
        except (UberError, OSError):
            return UberError("outcome_unknown")
        if attempt:
            return UberError("outcome_unknown", extra={"operation_id": attempt["id"]})
        return UberError("booking_state_invalid")

    def _replay(self, token, kind, binding):
        attempt = self.ledger.actions().get(token)
        if attempt is None:
            return None
        if attempt["kind"] != kind:
            raise UberError("confirm_invalid")
        expected = (
            attempt["approval"].get("inputs")
            if kind == "rq"
            else {"reservation": attempt["target"]}
            if kind == "rc"
            else {}
        )
        if expected != binding:
            raise UberError("confirm_invalid")
        return recorded_result(attempt["result"], attempt["effect"], "earlier")

    def _perform(self, token, variables, out, *, deadline: float | None = None):
        attempt = self.ledger.actions()[token]
        kind = attempt["kind"]
        action = {"rq": "request", "cx": "cancel", "rc": "cancel_reservation"}[kind]
        audit = {"operation_id": attempt["id"]}
        if kind == "rq":
            audit.update(attempt["authorization"], product=(out.get("ride") or {}).get("name"))
        else:
            audit["trip" if kind == "cx" else "reservation"] = attempt["target"]
        self.ledger.audit(action, "started", **audit)
        evidence = {"source": "unqualified_or_missing_response"}
        try:
            if kind == "rq":
                answer = self.uber.graphql("TripRequest", variables, money=True, deadline=deadline).get("tripRequest")
                effect = request_effect(answer)
                if effect == "accepted":
                    out["trip_id"] = answer["uuid"]
                    if answer.get("checkoutActionParameters"):
                        steps = (PAYMENT_CHECK, out.get("next_step"))
                        out.update(payment_check=True, next_step=" ".join(s for s in steps if s))
                elif effect == "refused":
                    raise refusal(answer)
                else:
                    raise UberError("outcome_unknown")
            else:
                answer = self.uber.graphql("TripCancel", variables, money=True).get("tripCancel")
                if answer is not True:
                    raise UberError("outcome_unknown")
            result, effect = {"ok": out}, "accepted"
            evidence = {"source": "qualified_money_response", "acknowledged": True}
        except UberError as exc:
            refused = kind == "rq" and exc.code == "uber_refused"  # raised only for an answer that says so
            effect = "refused" if refused else ("not_submitted" if exc.not_submitted else "unknown")
            result = error_result(
                exc if effect != "unknown" else UberError("outcome_unknown", extra={"operation_id": attempt["id"]})
            )
            if refused:
                evidence = {"source": "qualified_operation_refusal", "error_code": exc.detail}
            elif exc.not_submitted:
                evidence = {"source": "local_before_open", "code": exc.code}
        except Exception:
            effect, result = (
                "unknown",
                error_result(UberError("outcome_unknown", extra={"operation_id": attempt["id"]})),
            )
        # If this replacement fails after rename, acceptance may already be visible.
        # Never catch it by writing the old unknown snapshot back over the new state.
        try:
            stored = self.ledger.finish_action(token, effect, result, evidence=evidence)
        except OSError:
            raise UberError("outcome_unknown", extra={"operation_id": attempt["id"]}) from None
        outcome = (
            ("accepted" if kind == "rc" else "succeeded")
            if effect == "accepted"
            else ("refused_by_uber" if effect == "refused" else "failed")
        )
        if "error" in stored:
            audit["reason"] = stored["error"]["code"]
        elif kind == "rq":
            audit["trip"] = stored["ok"]["trip_id"]
        self.ledger.audit(action, outcome, **audit)
        return recorded_result(stored, effect, "now")

    def _preview(
        self,
        inputs: dict[str, str],
        per_ride: Money,
        per_24h: Money,
        *,
        way: tuple[str, list[str] | None, str] | None = None,
        resolved: tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]] | None = None,
        quoted: dict[str, Any] | None = None,
        payment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if resolved is None:
            self._no_active_trip()
            assert way is not None
            start, on_the_way, end = self.places.resolve_way(*way)
            resolved = (start["raw"], [stop["raw"] for stop in on_the_way], end["raw"])
            matches = {"pickup": start, **{f"stop_{n}": s for n, s in enumerate(on_the_way, 1)}, "dropoff": end}
            self._terminals_named(dict(zip(matches, (way[0], *(way[1] or []), way[2]), strict=True)), matches)
        else:
            matches = {}
        pay = payment or self.account.payment(inputs["payment"] or None)
        option = quoted or self._quote(resolved[0], resolved[2], pay, inputs["option"], resolved[1])
        self._within_caps(option["price"], per_ride, per_24h)
        price = option["price"]
        token = self.ledger.add_pending(
            "rq",
            {
                "inputs": inputs,
                "payment": pay,
                "pickup": resolved[0],
                **({"stops": resolved[1]} if resolved[1] else {}),
                "dropoff": resolved[2],
                "option_id": option["id"],
                "option_name": option.get("name"),
                "price": price,
                "quote": option["_quote"],
            },
        )
        out = {
            "preview": True,
            "confirm_token": token,
            "token_expires_in_s": 600,
            "ride": rides.public(option),
            **rides.trip_view(resolved[0], resolved[2], resolved[1]),
            "payment": pay["method"]["name"],
            "caps": self.caps(brief=True),
            "next_step": (
                "Nothing is booked yet. Show the person the ride, price, pickup, drop-off and payment above and ask "
                "them. Only after they say yes, call uber_request_ride again with the same arguments and "
                "confirm=<confirm_token>. Never confirm on your own."
                + (
                    " This is a metered taxi: the meter decides the fare; the range's high end is the ceiling."
                    if price["kind"] == "range"
                    else ""
                )  # fmt: skip
            ),
        }
        for side, match in matches.items():
            out.update(matched(side, match))
        return out

    @staticmethod
    def _terminals_named(texts: dict[str, str], matches: dict[str, dict[str, Any]]) -> None:
        for side, match in matches.items():
            if choice := terminal_choice(texts[side], match):
                raise UberError("terminal_needed", extra={"place": side, "terminals": choice})

    @staticmethod
    def _point(raw: dict[str, Any]) -> dict[str, float]:
        c = raw["coordinate"]
        return {"latitude": c["latitude"], "longitude": c["longitude"]}

    # -- cancel -----------------------------------------------------------------------------------------------

    def cancel(self, confirm: str | None) -> dict[str, Any]:
        self._require_actions()
        with self.ledger.action():
            self.uber.session.connection.require_active()
            if confirm is not None:
                replay = self._replay(confirm, "cx", {})
                if replay is not None:
                    return replay
            try:
                return self._cancel(confirm)
            except OSError:
                raise self._storage_error(confirm) from None

    def _cancel(self, confirm: str | None) -> dict[str, Any]:
        try:
            status = self.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}).get("status")
            if not isinstance(status, dict):
                raise UberError("schema_changed", log_detail="status missing")
            trip = rides.to_cancel(status)
            if trip is None:
                self._status_settled()  # a ride just requested may be missing here only for now
                raise UberError("no_active_trip")
            fee = self._fee(trip)
        except UberError as exc:
            if confirm is not None:
                self.ledger.audit("cancel", "refused", reason=exc.code)
            raise
        if confirm is None:
            token = self.ledger.add_pending("cx", {"trip": trip["uuid"], "fee": fee, "about": self._about(trip)})
            return {
                "preview": True,
                "confirm_token": token,
                "trip": rides.live_trip(trip),
                "cancellation": fee,
                "next_step": "Nothing is cancelled. Show the fee, ask for approval, then confirm this token.",
            }
        pending = self.ledger.pending(confirm, "cx")
        if pending is None or pending.get("trip") != trip["uuid"]:
            self.ledger.audit("cancel", "refused", reason="confirm_invalid")
            raise UberError("confirm_invalid")
        if not reservations.fees_equal(fee, pending["fee"]):
            raise UberError("terms_changed")
        self.ledger.begin_action(confirm, "cx", {}, pending)
        return self._perform(
            confirm, {"current": True, "uuid": trip["uuid"]}, {"cancelled": True, "trip_id": trip["uuid"]}
        )

    def _fee(self, trip: dict[str, Any]) -> dict[str, Any]:
        """Uber's own cancellation notice (fee, messages): must be verifiable before preview or cancel."""
        info = self.uber.graphql(
            "CancellationInformation", {"tripUUID": trip["uuid"], "reservationUUID": ""}, strict=True
        ).get("cancellationInformation")
        if not isinstance(info, dict) or "chargeFee" not in info or not reservations.valid_fee(info["chargeFee"]):
            raise UberError("cancellation_terms_unavailable")
        out: dict[str, Any] = {"fee": info["chargeFee"]}
        if info.get("title"):
            out["title"] = info["title"]
        messages = [m for m in info.get("messages") or [] if isinstance(m, str)]
        if messages:
            out["messages"] = messages
        return out

    # -- native Reserve ---------------------------------------------------------------------------------------

    def _reserve_storage_error(self, *, attempt_id: str | None = None) -> UberError:
        if attempt_id is None:
            return UberError("outcome_unknown")
        try:
            found = self.ledger.attempts().get(attempt_id)
        except (UberError, OSError):
            return UberError("outcome_unknown", extra={"attempt_id": attempt_id})
        if found is not None:
            return UberError("outcome_unknown", extra={"attempt_id": attempt_id})
        return UberError("booking_state_invalid")

    def reserve(self, pickup, dropoff, option, pickup_at, timezone, payment, confirm) -> dict:
        self._require_actions()
        try:
            return self._reserve(pickup, dropoff, option, pickup_at, timezone, payment, confirm)
        except UberError as exc:
            if confirm is not None and exc.code != "price_rose":  # price comparison is audited with its amounts
                self.ledger.audit("reserve", "refused_or_uncertain", reason=exc.code)
            raise
        except OSError:
            if confirm is not None:
                self.ledger.audit("reserve", "uncertain")
                raise self._reserve_storage_error() from None
            raise
        except Exception:
            if confirm is not None:
                self.ledger.audit("reserve", "uncertain")
                raise UberError("outcome_unknown") from None
            raise

    def _reserve(
        self,
        pickup: str | None,
        dropoff: str | None,
        option: str | None,
        pickup_at: str | None,
        timezone: str | None,
        payment: str | None,
        confirm: str | None,
    ) -> dict:
        with self.ledger.action():
            self.uber.session.connection.require_active()
            if confirm is not None and any(
                v is not None for v in (pickup, dropoff, option, pickup_at, timezone, payment)
            ):
                raise UberError("invalid_argument", "confirmation takes only the preview's confirm token")
            per_ride, per_day = self._enabled()
            native = reservations.Reservations(self.uber)
            if confirm is None:
                if not all((pickup, dropoff, option, pickup_at, timezone)):
                    raise UberError(
                        "invalid_argument", "a preview needs pickup, dropoff, option, pickup_at and timezone"
                    )
                when = reservations.pickup_time(pickup_at, timezone)
                pick_up = self.places.resolve(pickup, "PICKUP")
                drop_off = self.places.resolve(dropoff, "DROPOFF", self._point(pick_up["raw"]))
                matches = {"pickup": pick_up, "dropoff": drop_off}
                self._terminals_named({"pickup": pickup, "dropoff": dropoff}, matches)
                start, end = pick_up["raw"], drop_off["raw"]
                pay = self.account.payment(payment)
                quote = native.quote(start, end, pay, when)
                selected = rides.pick(quote["options"], option)
                return self._reserve_preview(
                    start,
                    end,
                    pay,
                    when,
                    selected,
                    quote,
                    per_ride,
                    per_day,
                    matches=matches,
                )
            pending = self.ledger.pending(confirm, "rs")
            if pending is None:
                raise UberError("confirm_invalid")
            attempt: str | None = None
            try:
                pay = self._verify_payment(pending)
                quote = native.quote(pending["pickup"], pending["dropoff"], pay, pending["when"])
                selected = rides.pick(quote["options"], pending["option_id"])
                approved = pending["price"]
                selected, fresh = self._apply_approved_quote("rs", pending, selected)
                if fresh.get("currency") != approved["currency"] or (fresh.get("cents") or 0) > approved["cents"]:
                    self.ledger.audit(
                        "reserve",
                        "refused",
                        reason="price_rose",
                        approved=approved["cents"],
                        fresh=fresh.get("cents"),
                        approved_currency=approved["currency"],
                        fresh_currency=fresh.get("currency"),
                    )
                    self.ledger.take_pending(confirm, "rs")  # decided: whatever happens to the new preview
                    if not isinstance(fresh.get("cents"), int) or not fresh.get("currency"):
                        raise UberError("price_rose")  # no usable fresh price to offer for approval
                    prices = {
                        "approved_price": money(approved["cents"], approved["currency"]),
                        "fresh_price": money(fresh["cents"], fresh["currency"]),
                    }
                    try:
                        prices["preview"] = self._reserve_preview(
                            pending["pickup"], pending["dropoff"], pay, pending["when"], selected, quote,
                            per_ride, per_day,
                        )  # fmt: skip
                    except UberError as exc:
                        if exc.code not in TRANSIENT:
                            raise
                    raise UberError("price_rose", extra=prices)
                if quote["terms"] != pending["terms"]:
                    raise UberError("terms_changed")
                self._reserve_price(selected, per_ride, per_day)
                self._reservation_conflict(pending["when"]["timestamp"])
                q = selected["_quote"]
                if q["expires_at"] <= self.ledger._clock():
                    raise UberError("upstream_error", log_detail="fresh reserve quote already expired")
                variables = self._trip_request_variables(
                    pending["pickup"],
                    (pending["dropoff"],),
                    pay,
                    q,
                    request_type="RESERVE",
                    pickup_time_ms=pending["when"]["timestamp"] * 1000,
                )
                attempt = secrets.token_hex(12)
                record = {
                    "at": self.ledger._clock(),
                    "status": "submitting",
                    "cents": fresh["cents"],
                    "currency": fresh["currency"],
                    "pickup_at": pending["when"]["pickup_at"],
                    "timezone": pending["when"]["timezone"],
                    "reservation_id": None,
                }
                self.ledger.begin_reservation(attempt, record, (per_ride, per_day), confirm, pending)
            except OSError:
                raise self._reserve_storage_error(attempt_id=attempt) from None
            except BaseException as exc:
                # As for a ride now: a read that failed for the moment decided nothing, anything else ends the approval.
                if not isinstance(exc, UberError) or exc.code not in TRANSIENT:
                    self.ledger.take_pending(confirm, "rs")
                    if isinstance(exc, UberError):
                        spent(exc, "now")
                raise
            self.ledger.audit("reserve", "started", attempt=attempt, cents=fresh["cents"], currency=fresh["currency"])
            try:
                answer = self.uber.graphql("TripRequest", variables, money=True, deadline=q["expires_at"]).get(
                    "tripRequest"
                )
            except UberError as exc:
                refused = exc.code == "uber_refused"
                state = "refused" if refused else "not_sent" if exc.not_submitted else "unknown"
                try:
                    self.ledger.update_attempt(attempt, status=state)
                except (OSError, UberError):
                    raise UberError("outcome_unknown", extra={"attempt_id": attempt}) from None
                self.ledger.audit("reserve", state, attempt=attempt)
                if refused:
                    raise
                if state == "not_sent":
                    raise spent(exc, "now") from None
                raise UberError("outcome_unknown", extra={"attempt_id": attempt}) from None
            except Exception:
                try:
                    self.ledger.update_attempt(attempt, status="unknown")
                except (OSError, UberError):
                    pass
                self.ledger.audit("reserve", "unknown", attempt=attempt)
                raise UberError("outcome_unknown", extra={"attempt_id": attempt}) from None
            if request_effect(answer) == "refused":
                try:
                    self.ledger.update_attempt(attempt, status="refused")
                except (OSError, UberError):
                    raise UberError("outcome_unknown", extra={"attempt_id": attempt}) from None
                self.ledger.audit("reserve", "refused", attempt=attempt)
                raise refusal(answer)
            if request_effect(answer) != "accepted":
                try:
                    self.ledger.update_attempt(attempt, status="unknown")
                except (OSError, UberError):
                    raise UberError("outcome_unknown", extra={"attempt_id": attempt}) from None
                raise UberError("outcome_unknown", extra={"attempt_id": attempt})
            rid = answer["uuid"]
            try:
                self.ledger.accept_reservation(attempt, rid)
            except (OSError, UberError):
                raise UberError("outcome_unknown", extra={"attempt_id": attempt}) from None
            self.ledger.audit("reserve", "accepted", attempt=attempt, reservation=rid)
            result: dict[str, Any] = {
                "reserved": True,
                "reservation_id": rid,
                "attempt_id": attempt,
                "pickup_at": pending["when"]["pickup_at"],
                "timezone": pending["when"]["timezone"],
                "price": fresh,
                "next_step": (
                    "Uber accepted the reservation; a driver is not guaranteed. Check uber_reservation before pickup."
                ),
            }
            if answer.get("checkoutActionParameters"):
                result.update(payment_check=True, next_step=f"{PAYMENT_CHECK} {result['next_step']}")
            try:
                result["reservation"] = self.reservation(rid)
            except (UberError, OSError, KeyError, TypeError, ValueError, AttributeError):
                result["verification"] = "status_unavailable"
            return result

    def _reserve_preview(
        self,
        start: dict,
        end: dict,
        pay: dict,
        when: dict,
        selected: dict,
        quote: dict,
        per_ride: Money,
        per_day: Money,
        *,
        matches: dict[str, dict[str, Any]] | None = None,
    ) -> dict:
        """Bind approval to this exact quote, including when a confirmation discovers a higher fare."""
        self._reserve_price(selected, per_ride, per_day)
        self._reservation_conflict(when["timestamp"])
        self._enabled()
        token = self.ledger.add_pending(
            "rs",
            {
                "pickup": start,
                "dropoff": end,
                "payment": pay,
                "when": when,
                "option_id": selected["id"],
                "option_name": selected.get("name"),
                "price": selected["price"],
                "quote": selected["_quote"],
                "terms": quote["terms"],
            },
        )
        out = {
            "preview": True,
            "confirm_token": token,
            "token_expires_in_s": TOKEN_TTL,
            **rides.trip_view(start, end),
            "ride": rides.public(selected),
            **{k: v for k, v in quote.items() if k != "options"},
            "payment": pay["method"]["name"],
            "caps": self.caps(brief=True),
            "next_step": (
                "Nothing is reserved. Show the exact pickup date, time, timezone, route, price, "
                "payment and reservation terms. After the person's explicit approval, call "
                "uber_reserve_ride with only confirm=<confirm_token>."
            ),
        }
        for side, match in (matches or {}).items():
            out.update(matched(side, match))
        return out

    def _reserve_price(self, option: dict, per_ride: Money, per_day: Money) -> None:
        if not option.get("bookable"):
            raise UberError("reservation_unavailable")
        self._within_caps(option["price"], per_ride, per_day)

    def _reservation_conflict(self, timestamp: float) -> None:
        # A different future journey is fine. Refuse the same pickup time, including app-created bookings.
        from . import trips

        native = reservations.Reservations(self.uber)
        for key, record in self.ledger.attempts().items():
            if record.get("status") != "accepted":
                continue
            booked_at = reservations.pickup_time(record["pickup_at"], record["timezone"])["timestamp"]
            if abs(booked_at - timestamp) >= 3600:
                continue
            try:
                raw = native.raw(record["reservation_id"], strict=True)
            except UberError as exc:
                self.ledger.observe_reservation(key, record["reservation_id"], error=exc.code)
                raise
            detail, _ = native.settled(raw, booked_at)
            self.ledger.observe_reservation(key, record["reservation_id"], detail=detail)
            if detail["status"] in reservations.TERMINAL:  # over without an outcome is not enough to book again
                continue
            raise UberError("reservation_conflict")
        upcoming = trips.trips(self.uber, 1, None, require_upcoming=True)["upcoming"]
        for item in upcoming:
            rid = item.get("reservation_id")
            if not rid:
                raise UberError("reservation_unavailable", log_detail="upcoming reservation id unavailable")
            raw = native.raw(rid, strict=True)
            when = raw.get("targetPickupTimeMS")
            if isinstance(when, bool) or not isinstance(when, int | float) or not math.isfinite(when):
                raise UberError("reservation_unavailable", log_detail="upcoming time unavailable")
            if abs(when / 1000 - timestamp) < 3600 and native.outcome(raw)[0] not in reservations.TERMINAL:
                raise UberError("reservation_conflict")

    def cancel_reservation(self, value: str, confirm: str | None) -> dict:
        self._require_actions()
        try:
            return self._cancel_reservation(value, confirm)
        except UberError as exc:
            if confirm is not None:
                self.ledger.audit("cancel_reservation", "refused_or_uncertain", reason=exc.code)
            raise
        except Exception:
            if confirm is not None:
                self.ledger.audit("cancel_reservation", "uncertain")
                raise self._storage_error(confirm) from None
            raise

    def _cancel_reservation(self, value: str, confirm: str | None) -> dict:
        with self.ledger.action():
            self.uber.session.connection.require_active()
            if confirm is not None:
                replay = self._replay(confirm, "rc", {"reservation": value})
                if replay is not None:
                    return replay
            native = reservations.Reservations(self.uber)
            raw = native.raw(value)
            if not raw.get("isUberReserve"):
                raise UberError("reservation_unavailable")
            detail, _ = native.settled(raw, self._booked_for(value))
            if detail["status"] in reservations.TERMINAL:
                self._observe_target(value, detail=detail)
                raise UberError("reservation_not_found", extra={"status": detail["status"]})
            fee = native.cancellation(raw)
            if confirm is None:
                token = self.ledger.add_pending(
                    "rc",
                    {
                        "reservation": value,
                        "job": raw["jobUUID"],
                        "fee": fee,
                        "about": self._about_reservation(detail, raw.get("targetPickupTimeMS")),
                    },
                )
                return {
                    "preview": True,
                    "confirm_token": token,
                    "reservation": reservations.view(raw),
                    "cancellation": fee,
                    "next_step": "Nothing is cancelled. Show the fee and obtain approval before confirming.",
                }
            pending = self.ledger.pending(confirm, "rc")
            if not pending or pending["reservation"] != value or pending["job"] != raw["jobUUID"]:
                raise UberError("confirm_invalid")
            if not reservations.fees_equal(fee, pending["fee"]):
                raise UberError("terms_changed")
            self.ledger.begin_action(confirm, "rc", {"reservation": value}, pending)
            out = self._perform(
                confirm,
                {"current": False, "uuid": value},
                {"cancellation_accepted": True, "reservation_id": value},
            )
            # Acknowledgement is already durable. Observation failure cannot turn it into failure.
            try:
                detail = self.reservation(value)
                out["reservation"] = detail
                self._observe_target(value, detail=detail)
                try:
                    self.ledger.attach_cancel_observation(confirm, detail)
                except (UberError, OSError):
                    pass
            except UberError as exc:
                try:
                    self._observe_target(value, error=exc.code)
                except (UberError, OSError):
                    pass  # Observation storage cannot mask the already recorded acknowledgement.
            except (OSError, KeyError, TypeError, ValueError, AttributeError):
                pass
            return out

    def reservation(self, value: str) -> dict:
        """A reservation as it stands, whoever made it."""
        native = reservations.Reservations(self.uber)
        return native.settled(native.raw(value), self._booked_for(value))[0]

    def _booked_for(self, value: str) -> float | None:
        """The pickup time booked here for this reservation; None when it was made elsewhere."""
        record = next((r for r in self.ledger.attempts().values() if r.get("reservation_id") == value), None)
        return reservations.pickup_time(record["pickup_at"], record["timezone"])["timestamp"] if record else None

    @staticmethod
    def _about(trip: dict[str, Any]) -> str:
        stops = [str(w["title"])[:120] for w in trip.get("waypoints") or [] if isinstance(w, dict) and w.get("title")]
        return f" to {stops[-1]}" if stops else ""

    @staticmethod
    def _about_reservation(detail: dict[str, Any], pickup_ms: Any) -> str:
        """Which reservation, for the person asked to cancel it; removed with the other places."""
        product = f" ({str(detail['product'])[:80]})" if detail.get("product") else ""
        when = f"{detail.get('pickup_at')} ({detail.get('timezone')})" if detail.get("pickup_at") else None
        if when is None and not isinstance(pickup_ms, bool) and isinstance(pickup_ms, int | float):
            with contextlib.suppress(ValueError, OverflowError, OSError):
                when = rides.iso(pickup_ms / 1000)
        ends = []
        for word, side in (("from", "pickup"), ("to", "dropoff")):
            place = detail.get(side) if isinstance(detail.get(side), dict) else {}
            if place.get("title") or place.get("address"):
                ends.append(f" {word} {str(place.get('title') or place['address'])[:120]}")
        # Its id always, whatever else Uber left out.
        return f"{product} for {when or 'an unknown time'}{''.join(ends)} [{detail['reservation_id']}]"

    def _observe_target(self, target, *, detail=None, error=None):
        for key, record in self.ledger.attempts().items():
            if record.get("reservation_id") == target:
                self.ledger.observe_reservation(key, target, detail=detail, error=error)

    def monitor_reservations(self) -> None:
        # Candidate discovery too is under action; every decision uses a fresh record/time.
        def watched(record: dict | None) -> bool:
            # monitor_disabled without last_checks: given up by a version that never asked for the trip's outcome.
            return bool(record) and record.get("status") == "accepted" and record.get("last_checks", 0) < LAST_CHECKS

        with self.ledger.action():
            candidates = tuple(key for key, record in self.ledger.attempts().items() if watched(record))
        for key in candidates:
            with self.ledger.action():
                record = self.ledger.attempts().get(key)
                if not watched(record):
                    continue
                target = record.get("reservation_id")
                if not target:
                    continue
                now = self.ledger._clock()
                remaining = reservations.pickup_time(record["pickup_at"], record["timezone"])["timestamp"] - now
                aged = remaining < -86400
                interval = 21600 if aged else 300 if abs(remaining) < 7200 else 900 if remaining < 86400 else 21600
                if not self.ledger.claim_reservation(key, target, now, interval):
                    continue
                native = reservations.Reservations(self.uber)
                try:
                    detail, consulted = native.settled(native.raw(target), now + remaining)
                except (UberError, TypeError, ValueError, KeyError, AttributeError) as exc:
                    failed = exc.code if isinstance(exc, UberError) else "schema_changed"
                    self.ledger.observe_reservation(key, target, error=failed, checked_at=now, aged=aged)
                else:
                    self.ledger.observe_reservation(key, target, detail=detail, checked_at=now)
                    if aged:  # still no outcome a day after pickup: stop, and say so (a settled one ignores this)
                        self.ledger.observe_reservation(key, target, aged=True, conclusive=consulted)

    def resolve_action(self, operation: str, *, target=None, not_submitted=False, evidence: str):
        """Local operator recovery, never sends. Evidence must independently establish correlation/non-submission."""
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 2000:
            raise UberError("invalid_argument", "provide specific independent evidence (at most 2000 characters)")
        with self.ledger.action():
            found = [(token, a) for token, a in self.ledger.actions().items() if a["id"] == operation]
            if len(found) != 1 or found[0][1]["effect"] != "unknown":
                raise UberError("invalid_argument", "operation must be a recorded held attempt")
            token, attempt = found[0]
            if bool(target) == bool(not_submitted):
                raise UberError("invalid_argument", "choose a correlated target or proven non-submission")
            proof = {"source": "operator_independent_evidence", "detail": evidence.strip(), "at": self.ledger._clock()}
            if not_submitted:
                result, effect = error_result(UberError("confirm_invalid")), "not_submitted"
            else:
                from . import trips

                # Existence is verification of the independently supplied correlation, never its source.
                if attempt["kind"] == "rq":
                    detail = trips.trip(self.uber, target)
                    if detail.get("id") != target:
                        raise UberError("invalid_argument", "returned trip id does not match the correlated target")
                    result, effect = {"ok": {"requested": True, "trip_id": target}}, "accepted"
                else:
                    if target != attempt["target"]:
                        raise UberError("invalid_argument", "cancellation target must match the approved target")
                    detail = self.reservation(target) if attempt["kind"] == "rc" else trips.trip(self.uber, target)
                    if (detail.get("reservation_id") if attempt["kind"] == "rc" else detail.get("id")) != target:
                        raise UberError("invalid_argument", "returned id does not match the cancellation target")
                    if detail.get("status") not in CANCELLED:
                        raise UberError("outcome_unknown")
                    result, effect = {"ok": {"observed_cancelled": True, "target_id": target}}, "cancelled"
                    if attempt["kind"] == "rc":
                        self._observe_target(target, detail=detail)
                proof["correlated_target"] = target
            self.ledger.finish_action(token, effect, result, evidence=proof)

    def resolve_reservation(self, attempt: str, value: str | None) -> None:
        """Operator-only: attest non-acceptance or bind an independently checked reservation. Never retry."""
        with self.ledger.action():
            held = self.ledger.attempts().get(attempt)
            if not held or held.get("status") not in {"submitting", "unknown"}:
                raise UberError("invalid_argument", "attempt must be an unresolved reservation attempt")
            if value is not None:
                raw = reservations.Reservations(self.uber).raw(value)
                target = reservations.pickup_time(held["pickup_at"], held["timezone"])["timestamp"] * 1000
                if not raw.get("isUberReserve") or raw.get("targetPickupTimeMS") != target:
                    raise UberError("invalid_argument", "reservation must match the attempted pickup instant")

            self.ledger.resolve_reservation_attempt(attempt, value)
            self.ledger.audit("reserve", "operator_resolved", attempt=attempt, reservation=value)
