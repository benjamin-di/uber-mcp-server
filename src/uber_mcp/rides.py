"""Ride options with live prices for a trip, and the rider's live ride.

Prices are Uber's own: ``fixed`` is an upfront price Uber holds for a few minutes (``quote_expires_at``); ``range``
is a metered product (a taxi on the meter) where Uber shows a range and the meter decides; Uber's amount for a range
is its high end. ``reserve_only`` options can only be booked ahead in the Uber app.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from .errors import UberError
from .places import trip_location, view

QUOTE_FALLBACK = 180  # seconds a quote is assumed to hold when Uber does not say
MONEY = re.compile(r"\d[\d,]*(?:\.\d+)?")
DASH = re.compile("[-\u2013\u2014]")


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds") if ts else None


def cents_from_e5(value: Any) -> int | None:
    """Uber's fareAmountE5 (the amount times 100,000) in minor units."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int((Decimal(int(value)) / 1000).to_integral_value())


def _meta(fare: dict[str, Any]) -> dict[str, Any]:
    try:
        meta = json.loads(fare.get("meta") or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def price(product: dict[str, Any], fare: dict[str, Any]) -> dict[str, Any]:
    display = str(fare.get("fare") or "")
    upfront = bool(_meta(fare).get("upfrontFare"))
    numbers = MONEY.findall(display)
    if upfront:
        kind = "fixed"
    elif len(numbers) >= 2 and DASH.search(display):
        kind = "range"
    else:
        kind = "estimate"
    out: dict[str, Any] = {
        "display": display,
        "cents": cents_from_e5(fare.get("fareAmountE5")),
        "currency": product.get("currencyCode"),
        "kind": kind,
    }
    if kind == "range":
        low = Decimal(numbers[0].replace(",", "")) * 100
        out["low_cents"] = int(low)
    return out


def held_until(fare: dict[str, Any]) -> float | None:
    """Until when Uber itself says it honours this price; None when it does not say."""
    expires = ((_meta(fare).get("upfrontFare") or {}).get("signature") or {}).get("expiresAt")
    if not isinstance(expires, bool) and isinstance(expires, int | float) and math.isfinite(expires) and expires > 0:
        return float(expires)
    return None


def quote_expiry(fare: dict[str, Any], quoted_at: float) -> float:
    return held_until(fare) or quoted_at + QUOTE_FALLBACK


def options(raw: dict[str, Any], quoted_at: float) -> list[dict[str, Any]]:
    """Every product Uber offers for the trip, once each, in Uber's order. ``_quote`` is what a booking needs and is
    stripped before results leave the server."""
    tiers = (raw.get("products") or {}).get("tiers")
    if not isinstance(tiers, list):
        raise UberError("schema_changed", log_detail="Products without tiers")
    seen: set[str] = set()
    out = []
    for tier in tiers:
        for p in (tier or {}).get("products") or []:
            if not isinstance(p, dict) or not p.get("productUuid") or p["productUuid"] in seen:
                continue
            seen.add(p["productUuid"])
            fares = p.get("fares") or []
            fare = fares[0] if fares and isinstance(fares[0], dict) else {}
            reserve_only = p.get("isAvailable") is False or str(fare.get("fare") or "").lower() == "select time"
            trip_seconds = p.get("estimatedTripTime")
            option = {
                "id": p["productUuid"],
                "name": p.get("displayName"),
                "tier": (tier or {}).get("title"),
                "description": p.get("detailedDescription") or p.get("description"),
                "seats": fare.get("capacity"),
                "price": None if reserve_only else price(p, fare),
                "pickup_in_min": p.get("etaInMin"),
                "arrive_at": iso(quoted_at + trip_seconds) if isinstance(trip_seconds, int | float) else None,
                "reserve_only": reserve_only or None,
                "badges": [b.get("text") for b in p.get("badges") or [] if isinstance(b, dict) and b.get("text")]
                or None,
                "_quote": {
                    "meta": fare.get("meta"),
                    "vehicle_view_id": p.get("id"),
                    "vehicle_description": p.get("description"),
                    "is3p": bool(p.get("is3p")),
                    "capacity": fare.get("capacity"),
                    "expires_at": quote_expiry(fare, quoted_at),
                    "held_until": held_until(fare),
                },
            }
            out.append({k: v for k, v in option.items() if v is not None})
    return out


def public(option: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in option.items() if not k.startswith("_")}


def pick(found: list[dict[str, Any]], choice: str) -> dict[str, Any]:
    """An option by its id, or by name in any script (exact, then prefix, ignoring case and punctuation)."""

    def squash(s: Any) -> str:
        text = unicodedata.normalize("NFKC", str(s or "")).casefold()
        return "".join(c for c in text if unicodedata.category(c)[0] in "LMN")

    needle = squash(choice)
    for test in (
        lambda o: o["id"] == choice.strip(),
        lambda o: needle and squash(o.get("name")) == needle,
        lambda o: needle and squash(o.get("name")).startswith(needle),
    ):
        match = next((o for o in found if test(o)), None)
        if match is not None:
            return match
    raise UberError("option_not_found")


def profile_fields(profile: dict[str, Any] | None) -> dict[str, str]:
    """The rider profile fields Uber takes. Without a profile m.uber.com sends an empty UUID, so this does too."""
    if profile is None:
        return {"profileType": "Personal", "profileUUID": ""}
    return {"profileType": profile["type"], "profileUUID": profile["uuid"]}


def products_variables(
    pickup: dict[str, Any], dropoff: dict[str, Any], payment: dict[str, Any], stops: Sequence[dict[str, Any]] = ()
) -> dict[str, Any]:
    pay = {"paymentProfileUUID": payment["method"]["id"], **profile_fields(payment["profile"])}
    return {
        "pickup": dict(trip_location(pickup)["coordinate"]),
        "destinations": [dict(trip_location(place)["coordinate"]) for place in (*stops, dropoff)],
        "includeRecommended": False,
        "isHcv": False,
        **pay,
        "payment": {**pay, "uberCashToggleOn": False},
    }


def trip_view(pickup: dict[str, Any], dropoff: dict[str, Any], stops: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"pickup": view(pickup, airlines=False)}
    if stops:
        out["stops"] = [view(stop, airlines=False) for stop in stops]
    return {**out, "dropoff": view(dropoff, airlines=False)}


# -- the live ride --------------------------------------------------------------------------------------------


def _duration(value: Any, maximum: int) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    # Refuse malformed durations rather than turn them into misleading dates.
    return value if 0 <= value <= maximum and math.isfinite(value) else None


def arrivals(trip: dict[str, Any], now: float) -> dict[str, Any]:
    """Pickup is minutes; destination is seconds. State and display mode establish their meaning."""
    state = trip.get("clientStatus")
    driver = trip.get("driver") or {}
    mode = (trip.get("statusMessage") or {}).get("detailMode")
    pickup: dict[str, Any] = {"state": "unavailable"}
    destination: dict[str, Any] = {"state": "unavailable"}
    if state == "OnTrip":
        pickup = {"state": "picked_up"}
        destination = {"state": "in_progress"}
        remaining = _duration(trip.get("etaToDestination"), 7 * 86400)
        if remaining is not None and mode in {None, "TimeOfDropoff"}:
            destination.update(eta_seconds=remaining, estimated_at=iso(now + remaining))
        if mode in {None, "TimeOfDropoff"} and trip.get("etaStringShort"):
            destination["display"] = trip["etaStringShort"]
    elif state in {"WaitingForPickup", "ArrivingAtPickup"}:
        destination = {"state": "not_started"}
        if driver.get("status") == "Arrived":
            pickup = {"state": "arrived"}
        else:  # ArrivingAtPickup: there "or shortly will be", so not yet somewhere to walk up to
            pickup = {"state": "arriving" if state == "ArrivingAtPickup" else "on_the_way"}
            remaining = _duration(trip.get("eta"), 7 * 24 * 60)
            if remaining is not None and mode in {None, "MinutesToPickup"}:
                pickup.update(eta_minutes=remaining, estimated_at=iso(now + remaining * 60))
            if mode in {None, "MinutesToPickup"} and trip.get("etaStringShort"):
                pickup["display"] = trip["etaStringShort"]
    elif state in {"Looking", "Dispatching", "Holding"}:  # Holding: a cheaper ride waits before Uber looks
        pickup = {"state": "finding_driver"}
        destination = {"state": "not_started"}
    elif state == "Upcoming":
        pickup = {"state": "not_started"}
        destination = {"state": "not_started"}
    return {"pickup_arrival": pickup, "destination_arrival": destination}


def live_trip(trip: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    vehicle, driver = trip.get("vehicle") or {}, trip.get("driver") or {}
    timing = arrivals(trip, now)
    out = {
        "id": trip.get("uuid"),
        "status": trip.get("clientStatus"),
        "headline": (trip.get("statusMessage") or {}).get("title"),
        "detail": (trip.get("statusMessage") or {}).get("subtitle"),
        "fare": trip.get("fareString"),
        "checked_at": iso(now),
        **timing,
        "pickup_eta": timing["pickup_arrival"].get("display"),
        "arrive_at": timing["destination_arrival"].get("estimated_at"),
        "cancelable": trip.get("cancelable"),
        "pin": (trip.get("pinVerification") or {}).get("pin"),
        "driver": {"name": driver.get("name"), "rating": driver.get("rating")} if driver.get("name") else None,
        "vehicle": {
            "description": " ".join(
                str(v) for v in (vehicle.get("colorTranslatedName"), vehicle.get("make"), vehicle.get("model")) if v
            )
            or vehicle.get("description"),
            "plate": vehicle.get("licensePlate"),
        }
        if vehicle
        else None,
        "stops": [
            {"title": w.get("title"), "type": w.get("type")}
            for w in trip.get("waypoints") or []
            if isinstance(w, dict) and w.get("title")
        ]
        or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def phase(state: Any, trip: dict[str, Any] | None, idle: bool) -> str | None:
    """Changes when the ride moves on (driver found or replaced, arrived, under way); estimates do not change it."""
    if trip is None:
        return None if idle else str(state)
    driver, vehicle = trip.get("driver") or {}, trip.get("vehicle") or {}
    who = json.dumps([trip["uuid"], driver.get("uuid"), driver.get("name"), vehicle.get("licensePlate")])
    pickup = arrivals(trip, 0)["pickup_arrival"]["state"]
    return f"{trip.get('clientStatus')}.{pickup}.{hashlib.sha256(who.encode()).hexdigest()[:8]}"


def _own_now(trip: Any) -> bool:
    """``trips`` also lists rides others share with the rider (with a ``shareToken``) and can list later ones."""
    return (
        isinstance(trip, dict) and bool(trip) and not trip.get("shareToken") and trip.get("clientStatus") != "Upcoming"
    )


def _listed(status: dict[str, Any]) -> list[dict[str, Any]]:
    listed = status.get("trips")
    return [trip for trip in listed if _own_now(trip)] if isinstance(listed, list) else []


def active_trips(status: dict[str, Any]) -> list[dict[str, Any]]:
    """The rides under way, the one to show and act on first: the rider's own, Uber's current one before the others.
    Uber's current ride always counts, even marked as shared or later: better a ride too many than a second car."""
    current = status.get("trip")
    found: dict[str, dict[str, Any]] = {}
    for trip in [*([current] if isinstance(current, dict) else []), *_listed(status)]:
        if trip.get("uuid"):
            found.setdefault(trip["uuid"], trip)
    return sorted(found.values(), key=lambda trip: not _own_now(trip))


def unidentified(status: dict[str, Any]) -> bool:
    """Uber lists a ride of the rider's without its id: too little to act on, and no proof of an idle account."""
    return any(not trip.get("uuid") for trip in _listed(status))


def to_cancel(status: dict[str, Any]) -> dict[str, Any] | None:
    """The ride "cancel my ride" means; None when there is none. Never another one in place of a ride without its id."""
    trip = next(iter(active_trips(status)), None)
    if unidentified(status) and not _own_now(trip):
        raise UberError("schema_changed", log_detail="a listed trip without its id")
    return trip


def status_view(status: dict[str, Any], partial: bool = False) -> dict[str, Any]:
    """The ride now. ``active`` is false only on Uber's word (idle, and a trip that was read and is null); with neither
    that nor a ride it is left out: someone checking an uncertain booking must not be told there is none."""
    trip, *others = active_trips(status) or [None]
    idle = status.get("clientStatus") == "Looking" and "trip" in status and status["trip"] is None and not partial
    idle = idle and not unidentified(status)
    last = status.get("lastRequest") or {}
    state = status.get("clientStatus")
    out = {
        "active": True if trip else False if idle else None,
        "state": state,
        "phase": phase(state, trip, idle),
        "trip": live_trip(trip) if trip else None,
        "other_trips": [live_trip(other) for other in others] or None,
        "last_request": last.get("message") or None,
    }
    return {k: v for k, v in out.items() if v is not None}
