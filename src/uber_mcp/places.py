"""Places: the rider's saved places, Uber's place search, and turning what an agent passes into an exact location.

A pickup or drop-off can be a saved place's label ("Home", or one the rider named), ``lat,lng``, a place id
(Uber's search uses Google place ids, ``ChIJ...``, the same ones Google Maps tools return) or free text (Uber's top
match, echoed back with alternatives so the agent can check it).
"""

from __future__ import annotations

import copy
import math
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from .errors import UberError, invalid
from .uber import Uber

COORDINATES = re.compile(r"\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*\Z")
PLACE_ID = re.compile(r"(?:ChIJ|Ei|Eh|Gh|Ej|Ek|EX)[A-Za-z0-9_-]{10,250}\Z")
NEAR_TTL = 3600  # the rider's approximate position (Uber's own guess) is re-read hourly
SAVED_TTL = 600
# A place just looked up is the same place in the preview and the booking that follow.
LOOKUP_TTL, LOOKUPS = 600, 64
AT_TERMINAL = 500  # metres: a place this near one of the airport's terminals is that terminal
TERMINAL = re.compile(r"\bterminal\s*-?\s*(\d+[a-z]?|[a-z])\b|\bt\s?(\d+[a-z]?)\b", re.IGNORECASE)
MAX_STOPS = 4  # before the drop-off: Uber's web app takes five destinations


def coordinate(lat: float, lng: float) -> dict[str, float]:
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise invalid("coordinates out of range")
    return {"latitude": lat, "longitude": lng}


def view(raw: dict[str, Any], label: str | None = None, *, airlines: bool = True) -> dict[str, Any]:
    """A place as tools return it; ``airlines=False`` keeps an airport's terminals without their airline lists."""
    c = raw.get("coordinate") or {}
    meta = raw.get("savedPlacesMeta") or {}
    out = {
        "id": raw.get("id"),
        "name": raw.get("addressLine1"),
        "address": raw.get("addressLine2"),
        "label": label or meta.get("label"),
        "kind": (raw.get("tag") or "").lower() or None,
        "latitude": c.get("latitude"),
        "longitude": c.get("longitude"),
        "terminals": terminals(raw.get("airportTerminals"), airlines),
    }
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def terminals(raw: Any, airlines: bool = True) -> list[dict[str, Any]] | None:
    """An airport's drop-off points as Uber lists them per airline, grouped by terminal: pass a terminal's
    ``lat,lng`` as the drop-off to be set down at it."""
    groups: dict[str, dict[str, Any]] = {}
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        for t in entry.get("terminals") or []:
            c = (t or {}).get("coordinate") or {}
            name = (t or {}).get("addressLine1")
            if not name or not isinstance(c.get("latitude"), int | float):
                continue
            group = groups.setdefault(name, {"name": name, "latitude": c["latitude"], "longitude": c["longitude"],
                                             "airlines": []})  # fmt: skip
            if entry.get("airline") and entry["airline"] not in group["airlines"]:
                group["airlines"].append(entry["airline"])
    out = list(groups.values())
    if not airlines:
        out = [{k: v for k, v in g.items() if k != "airlines"} for g in out]
    return out or None


def terminal_choice(text: str, match: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The terminals to choose from, when ``match`` is an airport with several and nothing says which one: Uber's point
    for the airport can be far from all of them, and a search for the airport can answer with any of them.
    A point or a saved place is the person's own choice."""
    raw = match["raw"]
    found = terminals(raw.get("airportTerminals"), airlines=False) or []
    if len(found) < 2 or match["matched_by"] in ("coordinates", "saved_place"):
        return None
    nearest = min(found, key=lambda t: _metres(raw["coordinate"], t))
    if _metres(raw["coordinate"], nearest) > AT_TERMINAL:
        return found
    return None if match["matched_by"] == "place_id" or _names(text, nearest["name"]) else found


def _names(text: str, terminal: str) -> bool:
    """Whether ``text`` names this terminal: the same number or letter, or its whole name where it has neither."""

    def marks(s: str) -> set[str]:
        return {(m[1] or m[2]).casefold() for m in TERMINAL.finditer(s)}

    return marks(text) == marks(terminal) if marks(terminal) else terminal.casefold() in text.casefold()


def _metres(a: dict[str, Any], b: dict[str, Any]) -> float:
    lat = math.radians(b["latitude"] - a["latitude"])
    lng = math.radians(b["longitude"] - a["longitude"]) * math.cos(math.radians(a["latitude"]))
    return 6371000 * math.hypot(lat, lng)


def _named(hits: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """``hits`` with the first one called exactly ``text`` in front: Uber can rank an airline's desk above the airport.
    Failing that, one that only adds the airport's code, as in "(ABC)"."""
    wanted = " ".join(text.casefold().split())
    names = [" ".join(str(hit.get("addressLine1") or "").split()) for hit in hits]
    bare = [re.sub(r"\s*\([A-Z]{3}\)$", "", name) for name in names]
    at = next((i % len(hits) for i, name in enumerate([*names, *bare]) if name.casefold() == wanted), 0)
    return [*hits[at : at + 1], *hits[:at], *hits[at + 1 :]]


def trip_location(raw: dict[str, Any]) -> dict[str, Any]:
    """The InputLocation a ride request takes (Uber's own fields)."""
    c = raw["coordinate"]
    return {
        "addressLine1": raw.get("addressLine1") or "",
        "addressLine2": raw.get("addressLine2") or "",
        "coordinate": {"latitude": c["latitude"], "longitude": c["longitude"]},
        "id": raw.get("id") or "",
        "provider": raw.get("provider") or "",
        "source": raw.get("source") or "SEARCH",
    }


def matched(side: str, match: dict[str, Any]) -> dict[str, Any]:
    """How ``side`` ("pickup" or "dropoff") was understood, for the person to check."""
    out = {f"{side}_matched_by": match["matched_by"]}
    for key in ("alternatives", "searched_around"):
        if match.get(key):
            out[f"{side}_{key}"] = match[key]
    return out


class Places:
    def __init__(self, uber: Uber, clock=time.time) -> None:
        self.uber = uber
        self._clock = clock
        self._lock = threading.Lock()
        self._near: tuple[int, float, dict[str, float], dict[str, Any]] | None = None
        self._saved: tuple[int, float, list[dict[str, Any]]] | None = None
        self._lookups: dict[tuple, tuple[int, float, dict[str, Any]]] = {}

    def _generation(self) -> int:
        status = self.uber.session.status()
        if status.get("state") in ("dead", "session_invalid", "not_signed_in", "none"):
            return 0
        return int(status.get("generation") or 0)

    def _remember(self, key: tuple, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """``fn``'s answer, kept in memory for this sign-in only."""
        gen = self._generation()
        with self._lock:
            kept = self._lookups.get(key)
            if gen > 0 and kept and kept[0] == gen and self._clock() - kept[1] < LOOKUP_TTL:
                return copy.deepcopy(kept[2])
        answer = fn()
        if gen > 0 and self._generation() == gen:
            with self._lock:
                self._lookups.pop(key, None)
                while len(self._lookups) >= LOOKUPS:
                    del self._lookups[next(iter(self._lookups))]
                self._lookups[key] = (gen, self._clock(), copy.deepcopy(answer))
        return answer

    # -- reads ------------------------------------------------------------------------------------------------

    def here(self) -> tuple[dict[str, float], dict[str, Any]]:
        """Uber's guess of where the rider is (the web app asks the same way) and the city it is in."""
        gen = self._generation()
        with self._lock:
            if gen > 0 and self._near and self._near[0] == gen and self._clock() - self._near[1] < NEAR_TTL:
                return self._near[2], self._near[3]
        status = self.uber.graphql("GetStatus", {"latitude": 0, "longitude": 0}).get("status") or {}
        c, city = status.get("coordinate") or {}, status.get("city") or {}
        if not isinstance(c.get("latitude"), int | float) or not isinstance(c.get("longitude"), int | float):
            raise UberError("schema_changed", log_detail="GetStatus without coordinate")
        near = coordinate(float(c["latitude"]), float(c["longitude"]))
        if gen > 0 and self._generation() == gen:
            with self._lock:
                self._near = (gen, self._clock(), near, city)
        return near, city

    def saved(self) -> list[dict[str, Any]]:
        gen = self._generation()
        with self._lock:
            if gen > 0 and self._saved and self._saved[0] == gen and self._clock() - self._saved[1] < SAVED_TTL:
                return list(self._saved[2])
        places = self.uber.graphql("SavedPlaces").get("savedPlaces") or []
        places = [p for p in places if isinstance(p, dict) and p.get("id")]
        if gen > 0 and self._generation() == gen:
            with self._lock:
                self._saved = (gen, self._clock(), places)
        return list(places)

    def search(self, query: str, near: dict[str, float] | None = None, kind: str = "DROPOFF") -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            raise invalid("query is empty")
        near = near or self.here()[0]
        hits = self.uber.graphql("PudoLocationSearch", {**near, "query": query, "type": kind}).get("pudoLocationSearch")
        if not isinstance(hits, list):
            raise UberError("schema_changed", log_detail="PudoLocationSearch not a list")
        return [h for h in hits if isinstance(h, dict) and h.get("id")]

    def resolve_id(self, place_id: str, provider: str = "google_places", source: str = "SEARCH") -> dict[str, Any]:
        return self._remember(("id", place_id, provider, source), lambda: self._resolve_id(place_id, provider, source))

    def _resolve_id(self, place_id: str, provider: str, source: str) -> dict[str, Any]:
        raw = self.uber.graphql(
            "PudoResolveLocationPudoFragment",
            {"id": place_id, "provider": provider, "source": source, "includeTimezone": True,
             "includeAirportTerminals": True},
        ).get("pudoResolveLocation")  # fmt: skip
        coord = raw.get("coordinate") if isinstance(raw, dict) else None
        lat = coord.get("latitude") if isinstance(coord, dict) else None
        lng = coord.get("longitude") if isinstance(coord, dict) else None
        if (
            not isinstance(raw, dict)
            or isinstance(lat, bool)
            or isinstance(lng, bool)
            or not isinstance(lat, int | float)
            or not isinstance(lng, int | float)
            or not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180)
        ):
            raise UberError("place_not_found", log_detail="resolve without coordinate")
        return raw

    def resolve_point(self, at: dict[str, float]) -> dict[str, Any]:
        return self._remember(("point", at["latitude"], at["longitude"]), lambda: self._resolve_point(at))

    def _resolve_point(self, at: dict[str, float]) -> dict[str, Any]:
        raw = self.uber.graphql(
            "PudoResolveLocationPudoFragment", {**at, "includeTimezone": True, "includeAirportTerminals": True}
        ).get("pudoResolveLocation")
        if not isinstance(raw, dict) or not raw.get("addressLine1"):
            # Uber knows no address here: the exact point still works as a pickup or drop-off.
            return {"addressLine1": f"{at['latitude']:.6f},{at['longitude']:.6f}", "addressLine2": "",
                    "coordinate": at, "id": "", "provider": "", "source": "SEARCH"}  # fmt: skip
        return {**raw, "coordinate": at}  # the point asked for, not Uber's snapped one

    # -- what an agent passes -----------------------------------------------------------------------------------

    def near_point(self, near: str | None) -> dict[str, float] | None:
        """``near`` for a search: ``lat,lng`` or a saved place's label; None: Uber's guess of the rider's position."""
        if not near:
            return None
        m = COORDINATES.fullmatch(near)
        if m:
            return coordinate(float(m.group(1)), float(m.group(2)))
        saved = self._match_saved(near)
        if saved is None:
            raise invalid("near must be 'lat,lng' or a saved place's label")
        resolved = self.resolve_id(
            saved["id"], saved.get("provider") or "google_places", saved.get("source") or "SEARCH"
        )
        return {"latitude": resolved["coordinate"]["latitude"], "longitude": resolved["coordinate"]["longitude"]}

    def _match_saved(self, text: str) -> dict[str, Any] | None:
        needle = text.strip().casefold()
        places = self.saved()
        for p in places:
            label = ((p.get("savedPlacesMeta") or {}).get("label") or "").casefold()
            tag = (p.get("tag") or "").casefold()
            if needle and needle in (label, tag):
                return p
        return None

    def resolve(self, text: str, kind: str, near: dict[str, float] | None = None) -> dict[str, Any]:
        """An exact location for ``text``, with how it was matched (and alternatives for a free-text match)."""
        text = (text or "").strip()
        if not text or len(text) > 200:
            raise invalid("a place must be 1-200 characters")
        m = COORDINATES.fullmatch(text)
        if m:
            raw = self.resolve_point(coordinate(float(m.group(1)), float(m.group(2))))
            return {"raw": raw, "matched_by": "coordinates"}
        if PLACE_ID.fullmatch(text):
            return {"raw": self.resolve_id(text), "matched_by": "place_id"}
        saved = self._match_saved(text)
        if saved is not None:
            raw = self.resolve_id(
                saved["id"], saved.get("provider") or "google_places", saved.get("source") or "SEARCH"
            )
            label = (saved.get("savedPlacesMeta") or {}).get("label")
            return {"raw": {**raw, "savedPlacesMeta": {"label": label}}, "matched_by": "saved_place"}
        city = None
        if near is None:  # Uber's guess can be far from a person who is travelling: name the city searched
            near, here = self.here()
            city = here.get("name")
        key = ("text", text.casefold(), kind, near["latitude"], near["longitude"], city is not None)
        return self._remember(key, lambda: self._first_hit(text, kind, near, city))

    def resolve_way(
        self, pickup: str, stops: list[str] | None, dropoff: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        """The pickup, each stop in order and the drop-off, all but the first searched around the pickup."""
        stops = stops or []
        if len(stops) > MAX_STOPS or not all(isinstance(s, str) and 0 < len(s.strip()) <= 200 for s in stops):
            raise invalid(f"stops must be at most {MAX_STOPS} places of 1-200 characters")
        start = self.resolve(pickup, "PICKUP")
        c = start["raw"]["coordinate"]
        near = {"latitude": c["latitude"], "longitude": c["longitude"]}
        return start, [self.resolve(s, "DROPOFF", near) for s in stops], self.resolve(dropoff, "DROPOFF", near)

    def _first_hit(self, text: str, kind: str, near: dict[str, float], city: Any) -> dict[str, Any]:
        hits = self.search(text, near, kind)
        if not hits:
            raise UberError("place_not_found", log_detail="no search hits")
        hits = _named(hits, text)
        top = hits[0]
        raw = self.resolve_id(top["id"], top.get("provider") or "google_places", top.get("source") or "SEARCH")
        return {
            "raw": raw,
            "matched_by": "search",
            "alternatives": [view(h) for h in hits[1:4]],
            "searched_around": city.replace("_", " ") if isinstance(city, str) else None,
        }
