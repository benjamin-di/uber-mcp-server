# Changelog

## [0.14.0] - 2026-12-28

### Added

- See when renewal needs you to sign in while your current access still works. The status tool distinguishes that request from an inconclusive renewal.
- A refused sign-in records its first rejection time and a safe reason for that generation. Restarting the service keeps the refusal in effect.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.2. It reads the same session files and ignores the new status fields. It may check a refused sign-in again after restart, so reconnect first if access ended.

## [0.13.2] - 2026-12-26

### Fixed

- The MCP Registry listing now passes `--read-only` as a standalone flag for clients that honor package arguments. The CLI default and existing saved configurations are unchanged.
- The quick start explains session storage and data access before sign-in. A runnable example shows how to review six rides, separate currencies and flag missing receipts without an Uber account.

### Upgrade

- Action required: none.
- Rollback: compatible with the previous version. The previous listing omits the flag. Keep `--read-only` in the client command and verify `booking.read_only` with `uber_status` to block ride requests and cancellations.

## [0.13.1] - 2026-12-26

### Changed

- Link to the hosted sign-in library and explain how the server checks the rider before saving a session.

### Upgrade

- Action required: none.
- Rollback: compatible with v0.13.0. No runtime changes.

## [0.13.0] - 2026-12-26

### Added

- Start with `uvx uber-mcp --read-only` or `uber-mcp --read-only serve` for HTTP to compare fares, track rides and read receipts without allowing ride requests, reservations or cancellations on any account. Check `booking.read_only` in `uber_status`.
- Try the read-only quick start with examples comparing a stop and explaining a receipt.

### Fixed

- Local sign-in instructions include the browser dependency. A missing dependency now points to the complete login command.
- Account administration now distinguishes missing fare caps from read-only mode. Without the flag, cancellations remain possible even without caps.

### Upgrade

- Action required: none.
- Rollback: compatible with the previous version for existing configurations and stored data. Older versions reject `--read-only`. Keep read-only instances stopped until a supporting version is available. Removing the flag permits cancellations and restores normal booking rules.

## [0.12.3] - 2026-12-26

### Changed

- Extracted `booking_ledger.py` from `booking.py` and pure HTML state views into `connections_views.py` without changing external schemas or rollback compatibility.

### Fixed

- Reservation ledger records are validated on load and save while tolerating historical timezone offset drift, Reserve uses the ledger clock consistently, storage and recovery failures preserve `attempt_id`, on-demand pre-submit schema errors consume the approval, and active-connection checks run inside the action lock.
- Connections portal handlers offload blocking I/O and the full locked mutation to worker threads so request cancellation cannot release the lifecycle lock early.
- Confirmation-prompt helper lookups no longer clear `last_error` on success, and `serve_stdio()` / `serve_http()` cleanly stop and join the keepalive thread on exit.

### Upgrade

- Action required: None.
- Rollback: Compatible with the previous version.

## [0.12.2] - 2026-12-26

### Changed

- The quick start now walks through a fare comparison in Claude Code, Codex, Claude Desktop or Cursor before enabling new bookings. It explains how to update an existing entry, require a human prompt and check cancellation permissions.
- The tool, hosting and troubleshooting guides now live in the reference. Release metadata includes the MCP Registry listing for the local PyPI package.

### Upgrade

- Action required: None.
- Rollback: Compatible with the previous version.

## [0.12.1] - 2026-12-23

### Fixed

- Trying a sign-in again while another one is open no longer uses up the link: it keeps working once the other sign-in has ended.

### Upgrade

- Action required: None.
- Rollback: compatible with the previous version.

## [0.12.0] - 2026-12-23

### Changed

- A price that rose since the preview no longer stops a confirmation while Uber still honours the approved quote (about ten minutes for a fixed price): exactly the approved quote is booked, for rides now and for Reserve. A lower price still books at the lower price.
- `pickup_arrival.state` is `arriving` when the car is nearly there, and `arrived` only once Uber reports the driver at pickup.

### Added

- `terminal_needed`: an airport with several terminals needs one before booking, for the pickup, stops and drop-off. Uber's own point for an airport can be kilometres from its terminals. The error lists the terminals, and `uber_ride_options` marks such sides.
- `request_unsettled`: for three minutes after requesting a ride now, no other ride now is requested unless that one was cancelled here, so a second car cannot be sent while Uber's status lags. `uber_ride_status` then shows `unsettled_request` instead of saying there is no ride. Reserve is not affected, and no operator is needed.
- `payment_check`: a ride Uber accepted but wants the payment confirmed for in its app is now reported as booked, with its trip id, instead of as an unknown outcome.
- `uber_ride_status` shows `other_trips` when more than one ride is under way, and finds a ride Uber lists only there.

### Fixed

- Uber's own refusals (money owed, an expired card, a check to pass) are reported as `uber_refused` with the reason and what to do, and no longer count towards the 24-hour cap.
- A place called exactly what was searched is taken before Uber's first hit, which could be an airline's desk for an airport's name.
- Ride options with names in non-Latin scripts are matched by their own name.
- A ride Uber is holding before it looks for a driver is shown as `finding_driver`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.11.1. It reads the same booking file.

## [0.11.1] - 2026-12-22

### Security

- Update FastMCP to 4.2.11, dnspython to 2.9.2 and opentelemetry-api to 1.46.2, which fix published vulnerabilities (excessive memory and CPU use, quadratic-time header parsing, component authorization).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.11.0. Restore the preceding application and its locked dependencies together.

## [0.11.0] - 2026-12-22

### Added

- Rides with stops on the way: `uber_ride_options` and `uber_request_ride` take up to four `stops`, in order. The price is for the whole way, the preview lists every stop, and the approval covers exactly these stops. The request is built as Uber's web app builds it; after booking, check with `uber_ride_status` that Uber lists every stop. Reserve does not take stops yet and says so.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.10.0. It reads the same booking file, and refuses a pending approval with stops instead of booking the ride without them.

## [0.10.0] - 2026-12-22

### Added

- Renew the sign-in without the person: Uber's two sites want a new cookie every 30 days, and the server now fetches it through Uber's own sign-on from ten days before, for as long as the sign-in itself lasts (some 180 days so far). The new cookies are saved only once both sites accepted them for the same rider. `uber_status` shows `sign_in_renewed_at`.

### Fixed

- A server that was off when a site's cookie ran out renews it before its first question instead of ending the sign-in.
- `sign_in_expiry` and `cookie_expiry` no longer count the cookie of an Uber site the server does not use.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.9.0. The session file keeps its format, and renewed cookies keep working; 0.9.0 only stops renewing them.

## [0.9.1] - 2026-12-22

### Fixed

- Move to signin-window 1.0: a sign-in is no longer lost when a reply is lost, or blocked when the server restarts during it.
- The login service cancels a sign-in window that nobody has followed for two minutes, so a crash no longer blocks the next sign-in until the time limit.

### Upgrade

- Action required: None.
- Rollback: compatible with the previous version.

## [0.9.0] - 2026-12-22

### Security

- Settled ride requests leave `booking.json` after 48 hours, and expired previews within minutes even when nothing else is booked; both hold places. Entries kept by earlier versions are removed on the first run.

### Changed

- Price checks and previews are much faster: up to 8 requests may follow each other closely (sustained use stays at about one a second), and a preview reuses the places the price check just looked up.
- A confirm that fails for the moment before anything is sent (`busy`, `upstream_error`, `blocked`) keeps its approval usable until it expires. Every check runs again, and a token still books at most once.
- `uber_trip` and detailed `uber_trips` no longer include `map_image` (kilobytes per trip); ask with `uber_trip(include_map=true)`.
- Price checks and previews show the caps without the reservation log, which stays in `uber_status` and `uber_account`.
- Refresh Uber's GraphQL documents.

### Added

- `uber_ride_status(wait_seconds, last_phase)` waits up to 45 seconds and answers as soon as a driver is found, arrives, or the trip starts or ends; `active` says plainly whether there is a ride.
- `uber_trip(include_receipt=true)` returns the itemised receipt: total, fare lines, fees, tolls and payments.
- `sign_in_expiry` in `uber_status` names when the sign-in's first lasting cookie ends; from five days before, it and price checks carry a reminder to sign in again.
- `UBER_PERSON_CONFIRMS=1` makes the server put every confirm to the person in the app's own prompt (MCP elicitation), which a model cannot answer; an app without such prompts cannot book. Off by default.
- `pickup_searched_around` names the city a free-text pickup was searched in, so a person who is travelling notices a wrong one.

### Fixed

- Repeating a confirm that booked nothing no longer answers "retry in a minute" forever; it says to preview again.
- Recognise finished reservations: Uber can list one as active a day after the ride and later as `TERMINAL`; the outcome now comes from its trip. Reservations left at `verification_required` by earlier versions are checked again.
- Recognise price ranges written with an en or em dash.
- `scripts/sync-operations.py` drops comments, which would have disabled the rest of a flattened document.

### Upgrade

- Action required: none. `UBER_PERSON_CONFIRMS` is new and off by default. Clients that read `map_image` must ask for it with `include_map`.
- Rollback: compatible with 0.8.4. It reads the same booking, session and connection files and ignores the added fields; it goes back to keeping settled requests and to listing finished reservations as `verification_required`.

## [0.8.4] - 2026-12-21

### Fixed

- Support accounts whose `currentUser.profiles` is an explicit empty list (`[]`) by sending `profileType: "Personal"` with `profileUUID: ""` in `Products` and `TripRequest`, while continuing to fail closed on missing, null, or malformed profile data (thanks @BearTS).
- Prefer exact trimmed case-insensitive payment method name matches over partial matches so `"Cash"` selects Cash instead of `"Uber Cash"` when both exist (thanks @BearTS).

### Upgrade

- Action required: None.
- Rollback: compatible with 0.8.3.

## [0.8.3] - 2026-12-12

### Fixed

- Open the application directly through ordinary single sign-on and keep it signed out after local logout until the user starts sign-in again.

### Upgrade

- Action required: None.
- Rollback: compatible with 0.8.2. Restore the preceding application and its locked dependencies together.

## [0.8.2] - 2026-11-29

### Fixed

- Upgrade `signin-window[oidc]` to `>=0.17.1,<0.18` for 12-hour browser sessions, atomic per-state pending OIDC login tracking, and OIDC Back-Channel Logout (`/connections/backchannel-logout`).

### Upgrade

- Action required: None.
- Rollback: compatible with 0.8.1.

## [0.8.1] - 2026-11-27

### Changed

- Keep HTTP keep-alive connections open for 65 seconds in uvicorn (`timeout_keep_alive=65`) so reverse proxies can reuse idle upstream connections without closing races.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.8.0; saved sessions, account controls and configuration formats are unchanged.

## [0.8.0] - 2026-11-27

### Changed

- Serve the browser home page at canonical root `/` using `signin-window` `0.15.0` (`BrowserAuth(..., home="/")`), while keeping OIDC (`/connections/login`, `/connections/callback`, `/connections/logout`), POST action routes, `/mcp`, and `/connect` unchanged.
- Redirect legacy `GET /connections` and `GET /connections/` requests to `/` with `308 Permanent Redirect` (`Cache-Control: no-store`) and point post-action redirects and back links to `/`.

### Upgrade

- Action required: none. Existing Pocket ID client callbacks (`/connections/callback`) are unchanged; old `/connections/` bookmarks redirect automatically.
- Rollback: compatible with `v0.7.0`.

## [0.7.0] - 2026-11-27

### Changed

- Redesign the hosted Uber Connections pages on `signin-window` 0.13.0 with the shared component kit: a status card, account facts, connection steps, and matching dark and phone layouts. Routes, forms and revisions are unchanged.
- Show the optional app switcher when `SIGNIN_WINDOW_SUITE` is configured.
- The sign-in confirmation and wrong-account pages now name the connection and the masked Uber account.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.6.1; no storage, route or wire-format changes.

## [0.6.1] - 2026-11-24

### Fixed

- Remove the spoofed Android mobile User-Agent on `"phone"` sign-in windows (aligning window size to `500x900` with `user_agent=None`), eliminating contradictory Client Hints and platform signals that triggered repeated anti-bot puzzle loops on mobile logins.
- Switch `Dockerfile.login` from Chrome for Testing to SHA-256-verified pinned `google-chrome-stable` (`channel="chrome"`) with Mesa/Vulkan libraries and `--enable-unsafe-swiftshader` WebGL fallback so remote sign-in windows report a genuine Chrome brand and working WebGL.
- Upgrade `signin-window` to `0.10.0`, fixing desktop viewer over-scaling and vertical clipping (1:1 aspect-fit with centered framing and fine-pointer toolbar auto-hide), adding a one-click layout-mismatch switcher, header Restart button, one-tap mobile Paste, and an inline passkey notice.
- Surface the active sign-in view layout (`mobile view` / `desktop view`) and a `Start new sign-in` control alongside `Continue sign-in` on `/connections/`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.6.0 (verified by `make rollback-check`); saved sessions, connection controls, and booking/audit storage formats are unchanged. Upgrading `signin-window` to `0.10.0` adds `revocations` and `session_families` tables to the OIDC `browser-sessions` SQLite store that 0.6.0 ignores while continuing to read and write sessions and pending states (already-logged-out sessions are deleted from `sessions`). Wait 10 minutes after a Connections sign-out or clear `browser-sessions/` before starting 0.6.0 if an in-flight OAuth callback revocation must remain fenced.

## [0.6.0] - 2026-11-24

### Security

- Enforce durable rider binding on session checkout and durably invalidate generations on proven rider mismatch across processes and restarts.
- Bind cookie write-back and invalidation atomically to checkout identity (`generation`, rider UUID, directory inode), and serialize account creation/removal with credential adoption.
- Strip `UBER_LOGIN_TOKEN` from the login browser environment via `signin_window.browser.browser_environment()` and disable redirects on proof requests.
- Use strict directory fsync on connection control writes and generation-bound private caches for places and account data.
- Enforce cross-account rider uniqueness in CLI login independent of booking-cap parsing, and reject Business-only rider profiles.

### Changed

- Trim MCP server `INSTRUCTIONS` (~2.5 KB to ~0.9 KB) to reduce aggregate context size while preserving two-step preview/confirm money safety, Reserve rules, and `uber_connect` guidance.

### Added

- Document all Reserve tool parameters (`uber_reserve_ride`, `uber_reservation`, `uber_cancel_reservation`) and pin an MCP tool-surface size budget.
- Surface free-text place-match alternatives on Reserve options and previews, proposed fare on `over_cap`, old/new prices on on-demand `price_rose`, and provider readback / terminal status on Reserve cancellation.

### Fixed

- Initialize newly created private staging directories during hosted sign-in adoption so `CONNECTIONS_REQUIRE_CONTROLS=1` works for Connect and Reconnect.
- Require verifiable cancellation fees on on-demand rides (preserving explicit `chargeFee=false` and comparing fee type and value strictly).
- Reject fixed-to-metered pricing basis changes at confirmation, enforce quote expiry immediately before dispatch, and fail closed on incomplete `GetStatus` or `Activities` responses.
- Atomically re-check freeze, holds, and caps when recording Reserve submission after constructing and validating mutation variables; preserve original attempt timestamp on operator resolution and keep wrong-kind tokens intact in `take_pending`.
- Eliminate unnecessary `booking.json` rewrites on read-only `caps()` and idle reservation monitoring, skip unchanged cookie disk writes with delta merges, publish 429 and challenge pauses inside the transport lock, and move Connections viewer authorization off the ASGI event loop.
- Fix Connections portal handling for unreadable sessions (`session_invalid`), expired POSTs (401 recovery HTML), rate-limited starts (429), mobile sign-in help text, and stale `not_signed_in`/`session_expired`/`confirm_invalid` guidance.
- Keep `uber-mcp admin freeze` resilient to unreadable named-account configs and route CLI recovery commands through the shared `Accounts` transport and budget.
- Accept equatorial latitude `0.0` in place resolution and preserve explicit past quote expiry timestamps.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.7; saved sessions, connection controls, and booking/audit storage formats are compatible. Quiesce money-tool calls and let all pending previews (ride and cancellation) expire (10 min) or clear them via freeze/unfreeze before starting 0.5.7 so 0.5.7 does not evaluate them under its older pricing-basis and fee comparisons.

## [0.5.7] - 2026-11-23

### Changed

- Move the two-image release to native `mainCandidate` promotion (6ff1ae0).

### Fixed

- Count unknown on-demand ride outcomes toward fare caps and fence cancellations (ee8aef9).
- Mark `uber_connect` read-only and idempotent (50efcc3).

### Upgrade

- Action required: none.
- Rollback: do not roll back to 0.5.6 while unresolved on-demand `action_attempts` holds or cancellation fences exist in `booking.json`; 0.5.6 ignores those records. Quiesce older money writers before upgrading and preserve current `booking.json` and `audit.jsonl` (see `docs/booking-recovery.md`).

## [0.5.6] - 2026-11-15

### Fixed

- Keep disposable-download Connections acceptance working with the Bash 3.2 shipped on macOS (089f5eb).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.5; saved sessions, connection controls and storage formats are unchanged.

## [0.5.5] - 2026-11-15

### Fixed

- Correct editable-checkout file URLs on Windows while retaining installed-package identity validation (924786c).
- Make synthetic CI report checks independent of GNU timeout and platform line endings (924786c).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.4; saved sessions, connection controls and storage formats are unchanged.

## [0.5.4] - 2026-11-15

### Fixed

- Use the compact mobile sign-in viewer with native keyboard input, Paste and Zoom (21653b9)
- Preserve editor focus while allowing touch controls to activate on WebKit (21653b9)

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.3; saved sessions, connection controls and storage formats are unchanged.

## [0.5.3] - 2026-11-14

### Fixed

- Require signin-window 0.8.2 for package installations, so an existing 0.8.1 installation cannot miss the mobile remote-input fix.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.2; saved sessions, account controls and storage formats are unchanged.

## [0.5.2] - 2026-11-14

### Security

- Refuse HTTP requests without the configured account header instead of selecting the default account. Explicit account selection, standalone HTTP without an account-header configuration and stdio behavior are preserved (#7).

### Fixed

- Use signin-window 0.8.2 so phone users can open a keyboard in remote sign-in and edits remain bound to their original viewer.

### Upgrade

- Action required: multi-user HTTP callers must send their configured account header on every request.
- Rollback: compatible with 0.5.1 saved state. Preserve credentials, owner/rider bindings, disconnect controls and booking history. Rolling back restores the previous missing-header fallback.

## [0.5.1] - 2026-11-12

_Publishes the changes since the last public release, which the public mirror did not receive; the package is unchanged from 0.5.0._

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.0.

[0.5.1]: https://github.com/benjamin-di/uber-mcp-server/releases/tag/v0.5.1

## [0.5.0] - 2026-11-12

### Added

- Show the serving application's version and source revision on owned Connections pages and retained diagnostics; native MCP initialization advertises the same product version (#3)
- Stamp both images and published Python distributions before installation, and verify their installed identity offline before promotion (#3)

### Fixed

- Attribute connection-control initialization diagnostics without exposing rejected values (#3)
- Preserve enclosing Rich console capture and recording while attributing diagnostics, and retain native sink-error handling and terminal rendering (#3)

### Upgrade

- Action required: none for published images. Non-editable source installations require the publisher's build stamp; editable development runs report an unknown source revision.
- Rollback: compatible with 0.4.9; preserve current credentials, connection controls and owner bindings.

## [0.4.9] - 2026-11-03

### Fixed

- Use signin-window 0.7.1 for consistent mobile action widths, readable long labels and accessible checkbox touch targets.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.8; preserve current credentials, connection controls and owner bindings.

[0.4.9]: https://github.com/benjamin-di/uber-mcp-server/releases/tag/v0.4.9
