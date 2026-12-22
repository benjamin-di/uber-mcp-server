"""The error taxonomy (README "Troubleshooting"). Tools report ``{code, next_step, retryable}`` and nothing else.

Exception text never reaches a tool result: every message a model sees comes from the fixed ``NEXT_STEP`` table
below, plus, for ``invalid_argument``, our own validation text and, for ``uber_refused``, Uber's own error key once
it matches a plain identifier.
"""

from __future__ import annotations

import re
from typing import Any

NEXT_STEP: dict[str, str] = {
    "connection_disconnected": (
        "This Uber connection is disconnected. The account owner must open My connections and explicitly reconnect."
    ),
    "connection_state_invalid": (
        "The account connection controls cannot be read safely. Access is stopped; ask the operator to recover them."
    ),
    "invalid_argument": ("Fix the arguments and call again."),
    "not_signed_in": (
        "No Uber account is signed in yet. Call uber_connect: on a server that offers it, it "
        "gives the authenticated My connections link where the owner signs in to Uber themselves; give them the "
        "link. Otherwise ask the person to run `uber-mcp login` on the computer this server "
        'runs on, or the operator to start a sign-in (README "Signing in").'
    ),
    "session_expired": (
        "Uber ended the sign-in. Call uber_connect for the authenticated My connections link and give it to "
        "the person (or, where it is not offered, ask them to run `uber-mcp login` or the "
        "operator to sign them in). Do not retry until uber_status shows signed_in true."
    ),
    "session_invalid": (
        "The saved Uber session cannot be read (damaged, or saved under another key). Ask the "
        "person to sign in again; tell the operator if it repeats."
    ),
    "blocked": ("Uber pushed back. No Uber calls until the pause ends (uber_status shows when). Do not retry now."),
    "budget_exhausted": ("Today's Uber request budget is spent. It resets at 00:00 UTC (uber_status shows the use)."),
    "busy": ("Another Uber request is still running. Retry in a few seconds."),
    "upstream_error": ("Uber or the network failed. Retry once in a minute."),
    "schema_changed": (
        "Uber's web API changed and this server cannot read it. Tell the operator (README "
        '"Troubleshooting"); other tools may still work.'
    ),
    "place_not_found": (
        "Uber found no place for this. Make it more specific (add the district, street or "
        "city), or pass a saved place's label, a place id from uber_places, or 'lat,lng'."
    ),
    "no_rides": ("Uber offers no rides for this trip right now. Try again in a few minutes or from another pickup."),
    "option_not_found": (
        "That ride option is not offered for this trip right now. Call uber_ride_options and "
        "use one of its options' ids or names."
    ),
    "payment_not_found": ("No payment method on the account matches. uber_account lists them; pass one's id or name."),
    "booking_disabled": (
        "Booking is off on this server (no fare caps are configured, or the operator froze "
        "it). Nothing was booked. The person can book in the Uber app."
    ),
    "over_cap": (
        "The fare exceeds this server's cap (per ride or rolling 24-hour total), uses a different currency, or has no "
        "verifiable price. Nothing was booked. Tell the person; they can book in the Uber app."
    ),
    "price_rose": (
        "The server's fresh quote exceeds the approved price, changed pricing basis, or uses a different currency. "
        "Nothing was submitted to Uber. Compare the amounts, pricing kind and currencies, not just the display text. "
        "Review the fresh preview if provided, otherwise request a new preview. Confirm only after the person "
        "approves its price."
    ),
    "confirm_invalid": (
        "That confirm token is unknown, already used, expired or for another ride. If you already confirmed it, "
        "check uber_ride_status or uber_trips before requesting again; otherwise call again without confirm for a "
        "fresh preview and ask the person."
    ),
    "person_declined": (
        "The person did not approve this. Nothing was sent to Uber, and the preview is used up. Ask what they want."
    ),
    "person_unreachable": (
        "This server only acts when the person approves in the app's own prompt, and this app cannot show one. Nothing "
        "was sent. They can use an app that supports MCP elicitation, or the Uber app."
    ),
    "trip_active": (
        "A ride is already active on this account. Check uber_ride_status; it must end or be "
        "cancelled before another one is requested."
    ),
    "no_active_trip": ("There is no active ride on this account. uber_ride_status shows the current state."),
    "uber_refused": ("Uber did not accept the request; nothing was booked. The person can try in the Uber app."),
    "outcome_unknown": (
        "Uber may have accepted the action. Never repeat it blindly. For a ride now check uber_ride_status over the "
        "next minutes; only if it still shows no ride can a new preview be made. For reservations check uber_trips "
        "and uber_reservation, then ask the operator to resolve any durable attempt before booking again."
    ),
    "request_unsettled": (
        "A ride was requested moments ago and Uber's status may not show it yet, so a car may be coming. Nothing was "
        "sent now. Follow uber_ride_status; if it still shows no ride after retry_after_s, ask the person and call "
        "this again."
    ),
    "terminal_needed": (
        "This airport has several terminals, and Uber's point for it can be far from all of them. Nothing was booked. "
        "Ask the person which terminal (uber_places lists each one's airlines), then pass that terminal's 'lat,lng'."
    ),
    "internal_error": ("uber-mcp failed unexpectedly. Retry once; if it repeats, tell the operator."),
    "account_not_connected": (
        "This person has no Uber account on this server yet. Nothing was done. Tell them to "
        'ask the operator to add their account (README "Accounts"); once it is added, '
        "uber_connect gives them a link to sign in to Uber themselves. Do not retry until "
        "then."
    ),
    "connect_unavailable": (
        "This server does not offer sign-in links. Ask the person to run `uber-mcp login` on "
        'the computer this server runs on, or the operator to sign them in (README "Signing '
        'in").'
    ),
    "connect_limited": (
        "Too many sign-in links were made for this account in the last hour. Give the person "
        "the newest link, or try again later."
    ),
    "reservation_unavailable": (
        "Native Reserve is unavailable for this pickup, time or product, or its terms cannot "
        "be verified. Use Uber's app."
    ),
    "pickup_time_unavailable": (
        "The pickup is outside Uber's current booking window. Choose another time and preview again."
    ),
    "reservation_not_found": (
        "Uber did not return an active reservation on this account (or it is already in a terminal state; check "
        "status if included). Check upcoming trips in Uber; absence is not proof of cancellation."
    ),
    "reservation_conflict": (
        "A reservation already exists near this pickup time. Review upcoming trips before booking another."
    ),
    "terms_changed": (
        "The booking or cancellation terms changed. Nothing was submitted. Preview again and "
        "obtain approval of the new terms."
    ),
    "cancellation_terms_unavailable": (
        "The cancellation fee cannot be verified. Nothing was cancelled. The person can cancel in the Uber app, which "
        "shows any fee."
    ),
    "booking_state_invalid": (
        "The booking ledger cannot be read safely. Booking is stopped; ask the operator to recover its state."
    ),
}

_PAYMENT = "Uber did not accept the payment method: the person can fix it in the Uber app or choose another one."
_IDENTITY = "Uber wants the person to verify themselves first, which only works in the Uber app."
# Why Uber refused a request: the types its web app handles by asking the rider to change something and request again,
# so no ride exists. The types missing here on purpose say no such thing (RAW, UNKNOWN, ORDER_CONFLICT,
# ORDER_NOT_FOUND, STUNT_TIME_NOT_AVAILABLE), and neither does one Uber adds later: those stay outcome_unknown.
UBER_REFUSALS: dict[str, str] = {
    "ADD_PAYMENT": _PAYMENT,
    "ARREARS": "Money from an earlier trip is owed (uber_account shows it): the person can pay it in the Uber app.",
    "CARD_EXPIRED": _PAYMENT,
    "CASH_BLOCKED": _PAYMENT,
    "CHECKOUT_ACTION": "The payment needs a check (such as the bank's confirmation) that only the Uber app can do.",
    "FARE_EXPIRED": "Uber no longer honours the approved price: preview again and ask the person to approve it.",
    "INSUFFICIENT_FUNDS": _PAYMENT,
    "MOBILE_CONFIRMATION": _IDENTITY,
    "OVERLAPPING_SCHEDULE": "Another ride is booked for this time: check uber_trips.",
    "PAYMENT_ERROR_FRAMEWORK": _PAYMENT,
    "PAYMENT_INVALID": _PAYMENT,
    "PAYMENT_NOT_SUPPORTED": _PAYMENT,
    "VERIFY_CC_ONLY": _PAYMENT,
    "VERIFY_CPF": _IDENTITY,
    "VERIFY_NATIONAL_ID": _IDENTITY,
    "VERIFY_SOCIAL": _IDENTITY,
    "VOUCHER_OUT_OF_POLICY": "The voucher does not cover this ride: the person can choose another payment method.",
}

RETRYABLE = frozenset({"busy", "upstream_error", "internal_error"})
# A read that failed for the moment: nothing was decided or sent, so an approval given before it still stands.
TRANSIENT = frozenset({"busy", "upstream_error", "blocked"})
SPENT = (
    "Nothing was sent to Uber, and this confirm token is used up. Call again without confirm for a fresh preview and "
    "ask the person."
)
AGENT_INPUT_CODES = frozenset(
    {
        "invalid_argument",
        "place_not_found",
        "terminal_needed",
        "option_not_found",
        "payment_not_found",
        "confirm_invalid",
    }
)
# Outcomes of the money tools that are answers, not service failures (status's last_error ignores them).
DECISION_CODES = frozenset(
    {
        "over_cap",
        "price_rose",
        "trip_active",
        "request_unsettled",
        "person_declined",
        "person_unreachable",
        "no_active_trip",
        "booking_disabled",
        "no_rides",
        "reservation_unavailable",
        "pickup_time_unavailable",
        "reservation_conflict",
        "terms_changed",
        "cancellation_terms_unavailable",
        "reservation_not_found",
    }
)
UBER_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}\Z")


class UberError(Exception):
    """A classified failure. ``log_detail`` is for logs only and must not carry secrets or personal data."""

    def __init__(
        self,
        code: str,
        detail: str | None = None,
        *,
        log_detail: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if code not in NEXT_STEP:
            raise ValueError(f"unknown error code {code}")
        super().__init__(code)
        self.not_submitted = False  # Set only by a boundary that did not enter the provider opener.
        self.code = code
        self.detail = detail  # invalid_argument: our validation text; uber_refused: Uber's error key
        self.log_detail = log_detail
        self.extra = extra  # structured, our own (a fresh preview for price_rose, the cap for over_cap)
        # The approval is used up though nothing reached Uber: "now" by this failure, "earlier" when this repeats it
        # (its circumstances may have passed). Only a new preview can act.
        self.spent: str | None = None

    def payload(self) -> dict[str, Any]:
        next_step = NEXT_STEP[self.code]
        if self.code == "invalid_argument" and self.detail:
            next_step = f"{self.detail}. {next_step}"
        out: dict[str, Any] = {"code": self.code, "next_step": next_step, "retryable": self.code in RETRYABLE}
        if self.code == "uber_refused" and self.detail and UBER_KEY.match(self.detail):
            out["uber_error"] = self.detail
            if self.detail in UBER_REFUSALS:
                out["next_step"] = f"Uber did not accept the request; nothing was booked. {UBER_REFUSALS[self.detail]}"
        if self.spent:
            out.update(next_step=SPENT if self.spent == "earlier" else f"{next_step} {SPENT}", retryable=False)
        if self.extra:
            out.update(self.extra)
        return out


def invalid(detail: str) -> UberError:
    return UberError("invalid_argument", detail)
