"""Pure HTML body renderers for owner-authenticated Uber connection states."""

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

FormBuilder = Callable[..., str]
BadgeBuilder = Callable[[str, str], str]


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


def _facts(rows: list[tuple[str, str]]) -> str:
    items = "".join(f"<dt>{html.escape(label)}</dt><dd>{value}</dd>" for label, value in rows)
    return f'<dl class="facts">{items}</dl>'


def render_connected(
    state: dict[str, Any],
    person: dict[str, Any],
    *,
    form: FormBuilder,
    badge: BadgeBuilder,
    escaped_account: str,
    disconnect_block: str,
    callout: str,
    logout_row: str,
) -> str:
    hero = (
        '<section class="panel hero"><div class="card-head"><h2>Uber account</h2>'
        + badge("Connected", "ok")
        + "</div>"
        + (f"<p><b>Rider {escaped_account}</b></p>" if escaped_account else "<p><b>Connected</b></p>")
        + '<p class="muted">Ready for rides, trip status and reservations. '
        "Uber access is checked when used.</p>"
        '<div class="actions">' + form("start", "Reconnect", revision=state["revision"]) + "</div></section>"
    )
    rows = [("Uber account", f"Rider {escaped_account}" if escaped_account else "Connected")]
    if state.get("saved_at"):
        rows.append(("Saved", _time_html(state["saved_at"])))
    rows.append(("Last checked", _time_html(state["verified_at"]) if state.get("verified_at") else "When used"))
    rows.append(("Signed in as", html.escape(person["name"])))
    details = f"<article><h2>Connection details</h2>{_facts(rows)}{disconnect_block}</article>"
    return hero + details + callout + logout_row


def render_connecting(
    state: dict[str, Any],
    person: dict[str, Any],
    *,
    form: FormBuilder,
    badge: BadgeBuilder,
    escaped_account: str,
    rider_linked: bool,
    disconnect_block: str,
    callout: str,
    logout_row: str,
) -> str:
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
        + form("start", "Start new sign-in", revision=state["revision"])
        + "</div></section>"
    )
    rows = [
        ("Uber account", f"Rider {escaped_account}" if escaped_account else "Pending sign-in"),
        ("Signed in as", html.escape(person["name"])),
    ]
    details = f"<article><h2>Connection details</h2>{_facts(rows)}{disconnect_block}</article>"
    return hero + details + callout + logout_row


def render_saving(
    state: dict[str, Any],
    person: dict[str, Any],
    *,
    badge: BadgeBuilder,
    escaped_account: str,
    disconnect_block: str,
    callout: str,
    logout_row: str,
) -> str:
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
    details = f"<article><h2>Connection details</h2>{_facts(rows)}{disconnect_block}</article>"
    return hero + details + callout + logout_row


def render_disconnecting(
    state: dict[str, Any],
    *,
    form: FormBuilder,
    badge: BadgeBuilder,
    logout_row: str,
) -> str:
    hero = (
        '<section class="panel hero"><div class="card-head"><h2>Finish disconnecting Uber</h2>'
        + badge("Access stopped", "warn")
        + "</div><p>Access to Uber has been stopped, but cleanup did not finish.</p>"
        '<p class="muted">Select Finish disconnecting to clear the saved session. '
        "Rides, booking history and limits are not affected.</p>"
        '<div class="actions">'
        + form("disconnect", "Finish disconnecting", revision=state["revision"])
        + "</div></section>"
    )
    return hero + logout_row


def render_session_invalid(
    *,
    badge: BadgeBuilder,
    disconnect_block: str,
    logout_row: str,
) -> str:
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
    return hero + details + logout_row


def render_disconnected(
    state: dict[str, Any],
    person: dict[str, Any],
    *,
    form: FormBuilder,
    badge: BadgeBuilder,
    rider_linked: bool,
    callout: str,
    logout_row: str,
) -> str:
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
        + form("start", "Connect", revision=state["revision"])
        + "</div></section>"
    )
    rows = [("Uber account", acct_fact), ("Signed in as", html.escape(person["name"]))]
    details = f"<article><h2>Connection details</h2>{_facts(rows)}</article>"
    return hero + details + callout + logout_row


def render_sign_in_needed(
    state: dict[str, Any],
    person: dict[str, Any],
    *,
    form: FormBuilder,
    badge: BadgeBuilder,
    escaped_account: str,
    rider_linked: bool,
    disconnect_block: str,
    callout: str,
    logout_row: str,
) -> str:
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
        + form("start", "Connect", revision=state["revision"])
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
        return hero + guide + logout_row
    rows = [("Uber account", f"Rider {escaped_account}" if escaped_account else "Linked account")]
    if state.get("saved_at"):
        rows.append(("Saved", _time_html(state["saved_at"])))
    if state.get("verified_at"):
        rows.append(("Last checked", _time_html(state["verified_at"])))
    rows.append(("Signed in as", html.escape(person["name"])))
    details = f"<article><h2>Connection details</h2>{_facts(rows)}{disconnect_block}</article>"
    return hero + details + callout + logout_row


def render_state_body(
    state: dict[str, Any],
    person: dict[str, Any],
    *,
    form: FormBuilder,
    badge: BadgeBuilder,
) -> str:
    rider_linked = bool(state.get("rider_linked"))
    account_name = state.get("account")
    escaped_account = html.escape(account_name) if account_name else ""
    disconnect_block = (
        form("disconnect", "Disconnect Uber", revision=state["revision"])
        if state["state"] not in ("disconnected", "disconnecting")
        else ""
    )
    callout = (
        '<div class="callout info"><p>Connecting Uber does not give an assistant permission to use it '
        "or change booking limits and confirmations.</p></div>"
    )
    logout_row = '<div class="actions">' + form("logout", "Sign out") + "</div>"
    kind = state["state"]
    if kind == "connected":
        return render_connected(
            state,
            person,
            form=form,
            badge=badge,
            escaped_account=escaped_account,
            disconnect_block=disconnect_block,
            callout=callout,
            logout_row=logout_row,
        )
    if kind == "connecting":
        return render_connecting(
            state,
            person,
            form=form,
            badge=badge,
            escaped_account=escaped_account,
            rider_linked=rider_linked,
            disconnect_block=disconnect_block,
            callout=callout,
            logout_row=logout_row,
        )
    if kind == "saving":
        return render_saving(
            state,
            person,
            badge=badge,
            escaped_account=escaped_account,
            disconnect_block=disconnect_block,
            callout=callout,
            logout_row=logout_row,
        )
    if kind == "disconnecting":
        return render_disconnecting(state, form=form, badge=badge, logout_row=logout_row)
    if kind == "session_invalid":
        return render_session_invalid(badge=badge, disconnect_block=disconnect_block, logout_row=logout_row)
    if kind == "disconnected":
        return render_disconnected(
            state,
            person,
            form=form,
            badge=badge,
            rider_linked=rider_linked,
            callout=callout,
            logout_row=logout_row,
        )
    return render_sign_in_needed(
        state,
        person,
        form=form,
        badge=badge,
        escaped_account=escaped_account,
        rider_linked=rider_linked,
        disconnect_block=disconnect_block,
        callout=callout,
        logout_row=logout_row,
    )
