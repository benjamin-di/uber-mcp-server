# Uber MCP Server reference

[Quick start](../README.md#quick-start) · [Tools](#tools) · [Reserve](#reserve-a-future-ride) ·
[Booking safety](#booking-safety) · [Privacy](#privacy) · [Signing in](#signing-in) ·
[Hosting](#running-it-as-a-server) · [Accounts](#accounts) · [Configuration](#configuration) ·
[Troubleshooting](#troubleshooting)

The examples use `uber-mcp` for the installed command. With uv, use `uvx uber-mcp` for ordinary
commands and `uvx --from "uber-mcp[login]" uber-mcp login` for local sign-in.
To pin a release, use `uvx uber-mcp==X.Y.Z` and `uvx --from "uber-mcp[login]==X.Y.Z" uber-mcp login`
with the same version in your client.

## Tools

The [quick start](../README.md#quick-start) uses [read-only mode](#read-only-mode), which
omits the four request, reserve and cancellation tools from this list.

| Tool | What it does |
|---|---|
| `uber_places(query, near)` | No query: your saved places (Home and any you named, with their labels). With a query: Uber's place search around `near` (`lat,lng` or a saved place's label), else around Uber's guess of your position. Each place has an `id` (a Google place id), a name, an address and, for airports, the terminals per airline. |
| `uber_ride_options(pickup, dropoff, payment, pickup_at, timezone, stops)` | Every ride option Uber offers for the trip right now: name, tier, seats, live `price`, pickup ETA, arrival time and badges, with the pickup and drop-off as Uber matched them (`*_matched_by`, and `*_alternatives` for a free-text match), `quote_expires_at`, the payment method and the server's booking caps. `terminal_needed` names the sides that are an airport with several terminals and none chosen. Read-only. |
| `uber_reserve_ride(pickup, dropoff, option, pickup_at, timezone, payment, confirm)` | Preview a native future reservation; after approval, call again with **only** `confirm`. See [Reserve](#reserve-a-future-ride). |
| `uber_reservation(id)` | Read Uber's reservation status, exact pickup time and zone, driver assignment and eventual trip ID. |
| `uber_cancel_reservation(id, confirm)` | Preview the fee for this reservation; after approval, cancel with the same ID and token. |
| `uber_request_ride(pickup, dropoff, option, payment, confirm, stops)` | Without `confirm`: a preview (the ride, a fresh price, the places, the payment method, the caps) and a `confirm_token`; nothing is booked. With `confirm` (after the person's yes, same arguments): books it at no more than the approved price and within the caps. `payment_check: true` means booked, but Uber wants the payment confirmed in its app. |
| `uber_ride_status(wait_seconds 0..45, last_phase)` | The current ride with separate pickup and destination arrival estimates, when checked, driver (name, rating), car/plate, PIN, fare and stops. `other_trips` lists any further ride of yours. `active` is false when there is none. With `wait_seconds` it answers as soon as the ride moves on ([Following a ride](#following-a-ride)). |
| `uber_cancel_ride(confirm)` | Without `confirm`: the ride and Uber's cancellation notice (any fee) with a `confirm_token`; nothing is cancelled. With `confirm`: cancels that ride. |
| `uber_trips(limit 1..20, cursor, include_details, timezone)` | Upcoming (first page) and past trips, newest first. Optional past-ride details include category, receipt vehicle, route and times. Pages back with `next_cursor`. |
| `uber_trip(id, timezone, include_receipt, include_map)` | One trip: status, fare, category, receipt vehicle description/year when available, driver, pickup/drop-off/stops, times, distance and duration. Optionally the itemised receipt (fare, fees, tolls, payments) and a (very long) route map link. |
| `uber_account()` | The signed-in rider: first name, rating, sign-up country, completed trips, Uber One, payment methods (id, name, type, which one the app uses), Uber Cash, money owed, and the server's booking caps and 24-hour spend. |
| `uber_status(check)` | Sign-in state (`signed_in`, `generation`, when proven, `cookie_expiry`, `renewal_status`, `dead_at`, `dead_reason`), today's request budget, any pause, booking caps and spend, `last_error`, and `sign_in_links` (whether `uber_connect` works here). `check=true` adds the cached canary (for monitoring). |
| `uber_connect()` | The authenticated My connections link, where the owner starts sign-in to their own Uber account ([Signing in with a link](#signing-in-with-a-link)). Its confirmation annotations stay unchanged; returning the link starts and replaces nothing. |

A pickup or drop-off can be a saved place's label (`Home`), a place id from `uber_places` (Google place ids such as
`ChIJ...`, so ids from a Google Maps tool work too), `lat,lng`, or free text (Uber's top match, echoed back with
alternatives: check it; a place called exactly what you wrote comes first). Uber's own point for an airport can be
kilometres from its terminals, so an airport with several of them needs one before booking (`terminal_needed`): name
it ("... Terminal 1") or pass its `lat,lng`.

A price is `{"display": "...", "cents": 4250, "currency": "USD", "kind": "fixed"}` with Uber's own display string:

- `fixed`: Uber's upfront price, held until `quote_expires_at` (about ten minutes).
- `range`: a metered taxi. The meter decides the fare; `cents` is the range's high end and `low_cents` the low end.
- `estimate`: neither of the above.

Options marked `reserve_only` need a future Reserve quote before they can be booked. Caps and spend are
`{"cents": 8000, "currency": "USD", "display": "USD 80.00"}`. Errors are `{"error": {code, next_step, retryable}}`,
and the `next_step` text tells the assistant what to do ([Troubleshooting](#troubleshooting)).

### When will my car arrive? When will we get there?

Call `uber_ride_status()` for a fresh snapshot. The two estimates are separate:

- Before pickup, `trip.pickup_arrival` reports `on_the_way`, with `eta_minutes`, `estimated_at` and Uber's display
  text when available, then `arriving` when the car is nearly there and `arrived` once Uber reports the driver at
  pickup. Searching for a driver and
  future rides do not imply that a car is on the way.
- Once the trip is underway, `trip.destination_arrival` reports `in_progress`, with `eta_seconds`, `estimated_at`
  and display text when available. The pickup state becomes `picked_up`; no pickup countdown is shown.

`trip.checked_at` records when the server read the estimate. Arrival timestamps use ISO 8601 UTC with an explicit
offset; assistants can present them in the rider's local time. These are changing estimates, refreshed on each
call. Missing estimates are omitted, not replaced by zero; a genuine zero estimate does not prove arrival.
Uber's hidden or next-stop estimates are not labelled as final-destination arrivals. Nothing polls in the background
and no notifications are sent. Existing `pickup_eta` and `arrive_at` aliases now appear only in their applicable phase.

### Stops on the way

"Home, then the school, then the airport": pass up to four places as `stops`, in order, to `uber_ride_options` and
`uber_request_ride`. The price is for the whole way, the preview lists every stop, and the approval covers exactly
these stops in this order. Stops work for a ride now; for Reserve use the Uber app. The request is built as Uber's web
app builds it; after booking, check with `uber_ride_status` that Uber lists every stop.

### Following a ride

"Tell me when the driver is here": call `uber_ride_status(wait_seconds=45)`. It checks every 8 seconds and answers as
soon as the ride moves on (a driver is found or replaced, arrives, the trip starts or ends), with `changed: true`, or
after the wait with `changed: false`. To keep following, pass the answer's `phase` as `last_phase` in the next call:
a change that happened between the two calls is then reported at once. A changing estimate alone is not a change of
phase. Without a ride it answers immediately. Each check counts toward the daily request budget.

### Reviewing past rides

Use `uber_trips(include_details=true, timezone="Europe/Paris")` to review routes, categories and times together.
Follow `next_cursor` for older rides, or use `uber_trip(id, timezone=...)` for a single ride. Detail mode adds one
paced read per past ride; the default list stays lightweight. If a trip has disappeared, its summary remains with
`details_error`; sign-in, rate-limit and other upstream failures stop the call.

`product` is the ride category. `vehicle.description` and `vehicle.year` come directly from Uber's receipt when
available; the description can simply repeat the category. History does not reliably expose make, model or plate.
`pickup`, `dropoff` and `stops` are Uber's reported route addresses. `times.begin_at` and `times.dropoff_at` use
ISO 8601 with explicit offsets in the requested IANA time zone (UTC by default); the original text remains in
`started_at` and `ended_at`. Missing or unrecognizable times are omitted from `times` rather than guessed.
For cancelled or upcoming trips, the reported beginning can be the requested/scheduled time, so
`times.meaning` says `reported_times_not_proof_of_travel`; it is `completed_trip` for completed trips.

`uber_trip(id, include_receipt=true)` adds `receipt`: the `total`, the `items` as Uber labels them (fare, service fees,
tolls, airport fees) and the `payments` with method, amount and time, all as Uber displays them. `available` is false
when Uber has no receipt, as for a cancelled ride without a fee.

### Receipt example

The [README example](../README.md#uber-mcp-server) runs against six invented completed rides
in two pages of personal trip history. From a checkout with [uv](https://docs.astral.sh/uv/)
installed, run this command to print the results without signing in or contacting Uber.

```sh
uv run --locked pytest -q -s tests/test_receipt_example.py
```

The [test](../tests/test_receipt_example.py) calls `uber_trips` and follows `next_cursor`.
For each ride it calls `uber_trip(id, include_receipt=true)`. The assistant does the arithmetic
in the conversation. The test repeats it with explicit currency codes and English receipt labels.
The five receipts total USD 200 and EUR 50, including USD 32 and EUR 8 in tolls.
One ride has a fare but no receipt, so it stays out of the receipt totals.

For your own rides, check for completed trips and group receipts by currency. Uber returns
localized text. Flag ambiguous amounts or labels instead of guessing, and count each receipt
total once. Trip history uses the personal profile and may omit business rides.

## Reserve a future ride

Ask your assistant to reserve a ride for an exact pickup date and time, for example from `Example Hotel` to
`Example Airport` at `2027-01-12T06:30:00+01:00`, time zone `Europe/Paris`. The assistant first calls
`uber_ride_options` with both `pickup_at` and `timezone`, which returns Uber's **future Reserve quote**, available
products and the current reservation terms. Without those arguments it still returns immediate fares.

To book, `uber_reserve_ride` first takes the journey, product, exact pickup time, IANA time zone and optional payment
and returns a preview. Nothing is booked. Review the full date, time, time zone, resolved locations, fare, payment
and cancellation terms. After your approval, the assistant calls `uber_reserve_ride` with **only** its `confirm`
token. The server rechecks eligibility, the stored payment, price, terms, caps and nearby reservations before sending
Uber's native Reserve request. A changed policy, or a price that rose after
the approved quote ran out, requires a new preview and approval. No timer on this
server dispatches the car: Uber holds the reservation even if this server is offline at pickup time.

`uber_trips` includes upcoming trips and their `reservation_id` where Uber supplies a reservation link. Use
`uber_reservation(id)` to read its authoritative status. Reservation acceptance and driver assignment are separate:
a reservation does not guarantee a driver. To cancel, use `uber_cancel_reservation(id)` to preview the current fee,
then the same ID and `confirm` token after approval. Unknown fees stop cancellation; changed fees or terms require
another preview. Outside read-only mode, cancellation works while booking is frozen. Freezing does not cancel existing reservations.

Booking uses the existing caps: the rolling 24-hour cap counts authorizations when they are made, including future
reservations, rather than the day the journey takes place. Cancelled bookings still count. An uncertain submission
keeps a financial hold even after 24 hours and prevents further booking on that account until resolved. The server
never resubmits it automatically. `uber_status.booking` lists known reservations and unresolved attempt IDs.

For reservations made here, the running server checks status every six hours, every 15 minutes within a day of
pickup, and every five minutes within two hours. Uber can list a reservation as active long after the ride, so from
the pickup time on the outcome is read from its trip. These checks share Uber's request budget and pause. Status records
show the last observation and attention flags (unavailable status, failed reservation, or no driver assigned within
30 minutes of pickup); these are observations, not a dispatch guarantee. Polling is coordinated across processes.
If no final outcome is verified within 24 hours after pickup, polling stops after a last check and status requires
manual verification. No notification channel, reminder, calendar entry or replacement booking is created automatically. An operator may
use these fields with their own notification system. App-created reservations can be read, but are not automatically
registered for background monitoring.

### Scope and recovery

The first Reserve implementation supports a single destination, native Reserve, and products with an upfront
quote. Airport drop-offs are supported where Uber offers them. Airport pickups, metered/estimated fares, third-party
products, extra consent screens, recurring rides, flight tracking and reservation edits are not bookable through
this flow. Booking windows and terms come from Uber; the server does not assume one worldwide cancellation policy.
Ambiguous repeated daylight-saving hours are rejected because Uber's quote represents the pickup as offset-free
local time. An existing reservation within one hour of the requested pickup blocks a new one as a conservative duplicate check;
this is not a journey planner or a guarantee that more widely separated trips cannot overlap.

A lost response or process crash can leave an uncertain attempt. Inspect Uber's upcoming trips independently before
resolving it. The operator can list attempts and either bind a verified reservation with the same pickup instant or
explicitly attest that no reservation was accepted:

```sh
uber-mcp admin reservation list
uber-mcp admin reservation resolve ATTEMPT --reservation-id RESERVATION_UUID
uber-mcp admin reservation resolve ATTEMPT --not-booked
```

These commands take `--account ID`. Resolution never submits a booking or cancellation. `--not-booked` releases the
hold on the operator's explicit attestation; absence from a single list response is insufficient evidence. No
exactly-once guarantee is claimed: the rider web flow exposes no verified client idempotency key. A corrupt ledger
stops booking and needs operator recovery rather than silently resetting its financial history.

## Read-only mode

Start with `uvx uber-mcp --read-only` locally or `uber-mcp --read-only serve` for HTTP.
Use version 0.13.0 or later. The flag goes **before** the subcommand. For a container,
use `--read-only serve --host 0.0.0.0 --port 8000` as the image command. Docker’s own
`--read-only` option controls filesystem access and does not restrict ride actions.

The MCP Registry listing requests `--read-only` for new installs. Some clients may ignore
package arguments or retain older settings. Check `uber_status` in your client after installation.
If `booking.read_only` is missing, add `--read-only` after the package name in your client’s
launch command and restart it. Running `uvx uber-mcp` alone still allows cancellations.

In read-only mode the server exposes nine tools. It rejects calls to `uber_request_ride`, `uber_reserve_ride`,
`uber_cancel_ride` and `uber_cancel_reservation`, including confirmations of earlier previews.
Use the Uber app to manage existing rides. The separate CLI `status` command only reflects
the settings passed to that command.

The restriction covers all accounts on this server process, including accounts with caps.
It leaves sign-in, session renewal, reservation monitoring and local records intact.
It does not restrict other processes or prevent a client from seeing sensitive ride data.
Switching modes preserves caps, freezes, holds and unexpired previews. Restart every server
instance after changing the flag. Older versions reject the flag at startup.

## Enable booking

These examples opt into a client approval prompt. Choose limits in your account’s currency.
A client without elicitation support will refuse confirmations with this setting.
For local use, run the examples under the same user as [the quick start](../README.md#quick-start).

**Claude Code.** If you used the quick start, replace that project’s local entry.
Only remove it if it still contains the original settings. Preserve any custom options.
For a new installation, run only the second command.

```sh
claude mcp remove --scope local uber
claude mcp add uber -e UBER_MAX_FARE="USD 80" -e UBER_MAX_FARE_24H="USD 200" -e UBER_PERSON_CONFIRMS=1 -- uvx uber-mcp
```

**Codex CLI.** In `~/.codex/config.toml`, keep the existing `[mcp_servers.uber-rides]` command
and remove `"--read-only"` from its arguments, leaving `args = ["uber-mcp"]`.
Add or update the following table once.

```toml
[mcp_servers.uber-rides.env]
UBER_MAX_FARE = "USD 80"
UBER_MAX_FARE_24H = "USD 200"
UBER_PERSON_CONFIRMS = "1"
```

**JSON clients.** Remove `"--read-only"` from `args` and merge the [environment settings](../README.md#booking-safety) into the existing
`uber` entry. Restart the client after changes and check `uber_status`. Remove both fare limits
to disable new bookings. This leaves cancellation available. Keep the human prompt enabled
if you want to require it for cancellations. Restore `--read-only` to block cancellations too.

## Booking safety

Enforced in code (`src/uber_mcp/booking.py`, the only module that can send a ride request or cancellation) and pinned
by `tests/test_safety.py` and `tests/test_booking.py`:

- **New bookings are off unless you set both caps.** Without `UBER_MAX_FARE` (one ride) and `UBER_MAX_FARE_24H` (everything booked
  through this server in any 24 hours), `uber_request_ride` answers `booking_disabled` before asking Uber anything.
  Both use the same currency, and the per-ride cap cannot be above the 24-hour one; one without the other refuses to
  start.
- **Preview, then confirm.** The first call only previews and returns a `confirm_token`. The token books at most once,
  within 10 minutes, and only with exactly the arguments of its preview. If a check before booking fails for the
  moment (Uber or the network is down, or Uber pushed back), nothing was sent and the same token still works until it
  expires, with every check made again; any other refusal ends it. The tool descriptions and the server's instructions
  tell the assistant to show the preview and wait for the person's explicit yes; the tools are marked destructive, so
  clients that ask before such calls do.
- **Optionally, the person's own yes.** The server cannot tell whether an assistant really asked. With
  `UBER_PERSON_CONFIRMS=1` it asks itself: every confirm (booking, reserving or cancelling) first shows the stored
  preview in the app's own prompt (MCP elicitation), which a model cannot answer. Anything but a yes sends nothing and
  ends the preview (`person_declined`). An app that cannot show such a prompt cannot book here (`person_unreachable`),
  so check yours first. Off by default: many apps already ask before tools marked destructive.
- **Check the quoted price.** At confirm the server asks Uber for a fresh price for the same option and books
  it if it is not higher. If it rose, the server books the very quote the person approved, for as long as Uber says it
  honours it (about ten minutes for a `fixed` price). Otherwise, or in another currency, nothing is booked and a fresh
  preview comes back (`price_rose`) for the person to approve. For a metered taxi the approved price is the range's high end; the meter decides.
  For an `estimate` Uber has not committed to a price, so the final fare can differ from the approved one.
- **Within the caps.** The ride's price must fit the per-ride cap and, together with the rides this server booked in
  the last 24 hours, the 24-hour cap, in the caps' currency (`over_cap`, with the reason). Cancelled rides still
  count; rides booked in the Uber app do not.
- **One ride at a time.** A preview or a confirm while a ride is active answers `trip_active`.
- **No blind retries.** When a request was sent but its answer is lost, the result is `outcome_unknown`: the
  assistant reads `uber_ride_status`, and the server never repeats a request on its own. For three minutes after
  requesting a ride now, with or without an answer, it requests no other ride now unless that one was cancelled here
  (`request_unsettled`): Uber's status may not show the ride yet, and `uber_ride_status` says so
  (`unsettled_request`) instead of "no ride". Then the check for an active ride decides. An unanswered request keeps
  counting towards the 24-hour cap. A later ride can be reserved meanwhile.
- **Freeze.** `uber-mcp admin freeze [REASON]` stops all booking at once and drops every pending preview;
  `uber-mcp admin unfreeze` resumes within the caps. Cancelling still works while frozen unless the server is read-only.
- **Audit log.** Every confirm, booked or not (refused with the reason, started, failed, refused by Uber, succeeded;
  cancels too), is appended to `audit.jsonl` with the product, the price and the trip id, never the places.
  `uber-mcp admin audit [-n N]` shows the latest.
- **Only booking.** No endpoint for payment methods, tips, ratings, profiles, saved places, reservation edits, Uber
  Eats or account settings exists in the code.

[Booking outcomes and local recovery](booking-recovery.md) covers recorded outcomes, budget holds and operator checks.

## Other safety

- **Only Uber.** Questions go only to `m.uber.com` and `riders.uber.com`, and only with the GraphQL operations listed
  in `src/uber_mcp/uber.py`; a redirect is never followed. Renewing the sign-in opens pages on these two and
  `auth.uber.com`, and nowhere else.
- **Gentle.** One request at a time, up to 8 in quick succession and then about one a second, a daily request budget, and a pause of 5 minutes (30 when it
  repeats within two hours) whenever Uber pushes back.
- **Your account only.** The server acts for the signed-in rider (with [several accounts](#accounts), for the
  account the request is for, never another). Every read of the account checks that it is still the rider who signed
  in. Place names, driver names and trip descriptions are treated as data, not
  instructions.

## Privacy

The server stores its local files in its state folder (`~/.local/state/uber-mcp` on Linux,
`~/Library/Application Support/uber-mcp` on macOS, `%LOCALAPPDATA%\uber-mcp` on Windows, `/state` in the container;
`UBER_STATE_DIR` overrides it):

| File | What it holds |
|---|---|
| `session.json` (or `session.bin`) | Your Uber sign-in (cookies), the browser identity it was made with, your account id and first name. **Treat it like a password.** With `UBER_SESSION_KEY` it is `session.bin`, sealed with AES-GCM. |
| `browser/` | The sign-in window's browser profile (`uber-mcp login` only), so Uber recognises the browser next time. |
| `state.json` | Today's request budget, any pause, unresolved errors, keep-alive and canary results. |
| `booking.json` | Pending previews (with places, payment and terms, for 10 minutes), ride requests and cancellations (with their places) for 48 hours after they are settled, unresolved ones until the operator resolves them, booking authorizations, reservation attempts and financial holds (without places), monitoring observations and the freeze. |
| `audit.jsonl` | Every booking and cancellation attempt ([above](#booking-safety)). |
| `accounts/<id>/` | Each further account ([Accounts](#accounts)): its own `session.bin`, `state.json` (its errors, keep-alive and canary), `booking.json`, `audit.jsonl`, and `account.json` with its caps. |

Ride requests go to Uber. What a tool returns (places, prices, the driver's name, the plate, the PIN)
goes to your assistant, like anything else you ask it. Logs (stderr) have one line per tool call with its name,
outcome and duration, never its arguments, cookies or Uber's error text. The account read includes your email
address and phone number (Uber's own query asks for them); the server drops them. `uber-mcp status` shows only the
first letter of the account's name. `uber-mcp logout` deletes the session and the browser profile.

## Signing in

`uber-mcp login` opens Uber's sign-in page in your installed Google Chrome, using a separate profile in the state
folder. You do every step yourself; nothing is clicked or typed for you, and the window shows only Uber's pages (and
Google's or Apple's, for their sign-in buttons). Once Uber shows its rides page, the window opens Uber's trips site
once (it signs in there through Uber's own single sign-on), reads your account on both with the same cookies, saves
the session and closes. A running server picks up the new session with its next call.

- No Chrome? Run `uvx --from "uber-mcp[login]" patchright install chromium`, then
  `uvx --from "uber-mcp[login]" uber-mcp login --browser chromium`.
- Uber decides how long a session lasts, some 180 days so far. Its two sites want a new cookie every 30 days; from ten
  days before, the server fetches one through Uber's own sign-on, without you (`uber_status.sign_in_renewed_at`). If
  Uber does not simply pass it on, you are reminded in time. The server reads both of Uber's sites every 4 hours
  (`UBER_KEEPALIVE_SECONDS`), which lets Uber renew its short-lived cookies; `uber_status` shows when each sign-in
  cookie expires. `sign_in_expiry` names the day the first lasting one does; from five days before, it and price
  checks carry a reminder to sign in again. When the session ends, tools return `session_expired`: sign in again.
- Check `uber_status.renewal_status` for the current sign-in. It is null until a renewal attempt.
  A result of `person` means Uber needs you to sign in again, even if access still works.
  The warning stays visible through inconclusive attempts until renewal succeeds or you sign in again.
  Otherwise `pending` means an attempt has no recorded outcome, `failed` means it could not complete,
  and `ok` means renewal succeeded. The `at` field gives the time of that result.
- If Uber refuses the sign-in, `dead_at` and `dead_reason` report the first refusal time and a
  category such as `http_401`. Restarting with the saved refusal keeps that sign-in inactive.
  The category describes the response. Uber may not explain why it ended access.
- `uvx uber-mcp status` reads the local session without contacting Uber. A new saved session starts
  with `"state": "unverified"`, `"signed_in": false` and a `saved_at` timestamp. A successful fare
  lookup verifies it in the running server. Ask that server for `uber_status` to see the live state.
  Each new CLI process starts its own offline check.
- Every sign-in raises the session's `generation`; a newer sign-in always wins over cookies another process is still
  writing back.

### On a server: the login service

A server has no screen for the sign-in window. The login browser image (`ghcr.io/benjamin-di/uber-mcp-login-browser`)
runs Uber's sign-in page in a Chromium next to the server and shows it to the person through
[noVNC](https://github.com/novnc/noVNC) in their own browser. Nothing on the sign-in is automated there either.

Run the service beside the server on a private network, with the same `UBER_LOGIN_TOKEN`
(32 or more characters) on both and `UBER_LOGIN_URL` on the server. Hosted owners use
the authenticated My connections page described below. The service verifies both Uber
surfaces and the retained rider binding before the application seals accepted credentials
with `UBER_SESSION_KEY`.

The login API and operator CLI are privileged local administration. Keep raw `/logins`
and operator `/view` routes private; a per-window token is not a replacement for hosted
owner OIDC. A loopback-only maintenance port must not become a second public login entry.

### Signing in with a link

Human OIDC authorizes account management only. The MCP gateway (for example
Agentgateway) separately authenticates clients/workloads and applies audience,
scope and tool ceilings; Uber's native rider session and booking rules are a third
boundary. Connecting Uber never approves an agent or a paid ride. Pocket ID is one
compatible OIDC provider, with no vendor-specific requirement. See
[permission boundaries and the remaining project checks](CONNECTIONS.md).

With the login service and a public address (`UBER_PUBLIC_URL`, the address your reverse proxy serves the server at,
e.g. `https://example.com/uber` when `/mcp` is `https://example.com/uber/mcp`), people sign in without the operator:
they ask their assistant to connect Uber, the assistant calls `uber_connect` (the `not_signed_in` and
`session_expired` errors point it there) and gives them the link, and they sign in on Uber's own page in their
browser, phone or computer. The page names the account it connects and opens Uber's sign-in only when the person
continues (so a chat app's link preview starts nothing). Hosted sign-in requires the account owner's
OIDC browser identity, including links created by an assistant. Configure the identity client and account bindings
before upgrading; [Connections setup and recovery](CONNECTIONS.md) lists the routes, required settings and
persistent disconnect controls. My connections also lets the owner reconnect without asking an assistant.

- **For the caller's account only.** The link is made for the account the request is for (the default account, or
  the one the trusted header names). It returns My connections without starting or replacing an attempt. Only
  an authenticated owner choosing Connect creates an attempt; at most 6 owner starts are allowed per account an hour.
- **One sign-in, 20 minutes.** `<UBER_PUBLIC_URL>/connect/<id>` (192 random bits) works until a sign-in succeeds or
  20 minutes pass, whichever is first. Reload resumes an existing window; an explicit retry can open a new one, up to 4 times. Its pages are never
  cached (`Cache-Control: no-store`) and send no referrer. Requests for ids that do not exist are counted per address
  (from `X-Forwarded-For`, which the proxy must set): after 20 in ten minutes that address gets 429 instead of 404
  (a real link keeps working).
- **It only puts a session in.** Once the login service has proven the sign-in, the server stores it as that
  account's session only after independently verifying a private staged candidate with Uber. The page confirms
  "Connection saved" and tells the person they can close it and return to their assistant.
  Nothing under `/connect` shows or returns a session. A sign-in as a different Uber rider than the account already
  has (even an expired one) is refused, and so is a rider another account on this server holds; the operator can
  still sign an account in with `uber-mcp admin login`.
- **The authenticated owner controls it.** `/connect/...` is outside the MCP bearer boundary, but its page,
  calls, noVNC assets and WebSocket require the account owner's browser session. The id alone authorizes nothing.
  Forward only the exact browser routes documented in [Connections](CONNECTIONS.md), preserve cookies and
  Origin, and strip untrusted bearer and account headers. `/mcp` keeps its existing admission checks.
- **Pasting works.** Ctrl+V (Cmd+V) in the window types the clipboard's text into Uber's page (a small add-on to
  noVNC's viewer from [signin-window](https://github.com/benjamin-di/signin-window), the library the sign-in window
  and its links are built on; up to 1000 characters, characters the window's keyboard has, which covers ASCII).
  On a phone, select the field on the remote page, then tap **Keyboard** to type or **Paste** to insert copied
  text. **Done** dismisses the keyboard without submitting; use the page's own button to continue. **Zoom**
  enlarges the page, and dragging with one finger pans the view.
- Passkeys do not work in a remote window: sign in with a code or a password.

Without the login service, sign in with `uber-mcp login` on a computer with a screen and copy its `session.json` into
the server's state folder; the server adopts it on its next call. A server with `UBER_SESSION_KEY` reads only
`session.bin`: sign in with the same key set (`UBER_SESSION_KEY=... UBER_STATE_DIR=... uber-mcp login`) and copy that.

## Running it as a server

For remote clients, use Streamable HTTP over HTTPS. Clients must be able to send a static bearer
token or use an authenticating gateway that supplies it. Hosted browser sign-in does not
provide OAuth for MCP clients. The server refuses to start without a bearer token.

```sh
docker run -d --name uber-mcp -p 127.0.0.1:8000:8000 --read-only --tmpfs /tmp \
  -e MCP_BEARER_TOKEN="$(openssl rand -hex 32)" \
  -e UBER_SESSION_KEY="$(openssl rand -base64 32)" \
  -v uber-state:/state \
  ghcr.io/benjamin-di/uber-mcp-server:latest
```

Like this it cannot book; add `-e UBER_MAX_FARE=... -e UBER_MAX_FARE_24H=...` to let it
([Booking safety](#booking-safety)). Keep the bearer and the session key: a new key cannot read a session sealed with
the old one (`session_invalid`, sign in again). Or run `MCP_BEARER_TOKEN=... uvx uber-mcp
serve --host 127.0.0.1 --port 8000`. The MCP endpoint is `/mcp`; `/health` is open for health checks (the image's
`HEALTHCHECK` runs `uber-mcp health`). Put it behind your own HTTPS reverse proxy to reach it from outside, and give
clients the bearer (`Authorization: Bearer <token>`).

The server image (amd64 and arm64) runs as uid 1000 on a read-only root filesystem: it writes only to `/state`, which
holds everything in [Privacy](#privacy), and to a `/tmp` tmpfs. With the login service, as a compose file:

```yaml
services:
  uber-mcp:
    image: ghcr.io/benjamin-di/uber-mcp-server:latest
    read_only: true
    tmpfs: [/tmp]
    ports: ["127.0.0.1:8000:8000"]
    volumes: [uber-state:/state]
    environment:
      MCP_BEARER_TOKEN: ${MCP_BEARER_TOKEN}
      UBER_SESSION_KEY: ${UBER_SESSION_KEY}
      # To let it book: both caps, in your account's currency (Booking safety).
      # UBER_MAX_FARE: USD 80
      # UBER_MAX_FARE_24H: USD 200
      UBER_LOGIN_URL: http://uber-mcp-login:8080
      UBER_LOGIN_TOKEN: ${UBER_LOGIN_TOKEN}
  uber-mcp-login:
    image: ghcr.io/benjamin-di/uber-mcp-login-browser:latest
    ports: ["127.0.0.1:8766:8080"]
    environment:
      UBER_LOGIN_TOKEN: ${UBER_LOGIN_TOKEN}
volumes:
  uber-state:
```

The login image (amd64) runs as uid 1000, keeps nothing (each sign-in gets a throwaway browser profile that is
deleted when it ends) and refuses to start without `UBER_LOGIN_TOKEN`. It can stay stopped between sign-ins.

## Accounts

One server can keep several Uber accounts apart, for example one per member of a household, behind an
authenticating reverse proxy that knows who is calling. Each account has its own sealed session, booking caps,
ledger, audit log and errors; Uber's pacing, the daily request budget and the pause after pushback are shared,
because Uber sees one client.

- The **default account** is the server's own state folder, with the caps from `UBER_MAX_FARE`/`UBER_MAX_FARE_24H`:
  a single-account server needs nothing new, and its existing session and ledger keep working. Name it with
  `UBER_DEFAULT_ACCOUNT` (default `default`) if the proxy sends that name for it.
- **Further accounts** live in `accounts/<id>/` (ids are 1-32 lower-case letters, digits or dashes). A new account
  has no caps, so it can look but not book until the operator sets them.
- **Which account a request is for** comes from a header the proxy sets, named by `UBER_TRUSTED_ACCOUNT_HEADER`
  (unset: every request is the default account's). It is read only on requests that carry the server's bearer, so
  **only the proxy may hold `MCP_BEARER_TOKEN`**, and the proxy must remove any copy of that header a client sends.
  When configured, every HTTP request must explicitly name an account, including the default account's name.
  A missing header, an account that is not set up, a repeated header or a malformed value gets
  `account_not_connected`. Over stdio there is no header: always the default account.
- Confirm tokens belong to the account that previewed them: a token from one account is `confirm_invalid` on any
  other.

```sh
docker exec uber-mcp uber-mcp admin account add alex          # new bookings disabled
docker exec -it uber-mcp uber-mcp admin login --account alex  # or the person asks their assistant (uber_connect)
docker exec uber-mcp uber-mcp admin account caps alex --max-fare "USD 40" --max-fare-24h "USD 100"
docker exec uber-mcp uber-mcp admin account list              # signed in or not, and the caps
docker exec uber-mcp uber-mcp admin account remove alex --yes # deletes its session, ledger and audit log
```

Caps (and a removal) apply on the server's next call; no restart. `status`, `admin audit`, `admin freeze` and
`admin unfreeze` take `--account ID` too; `admin freeze` without it freezes every account. `uber_status` and
`uber_account` name the caller's account in `account_id`.

## Configuration

The server (`uber-mcp`):

| Variable | Default | |
|---|---|---|
| `MCP_BEARER_TOKEN` | required for `serve` | one or more tokens (comma-separated, at least 16 characters each), so one can be rotated while the other still works |
| `UBER_STATE_DIR` | per-user folder (see [Privacy](#privacy)); `/state` in the image | the session, budget, pause, booking ledger and audit log |
| `UBER_SESSION_KEY` | unset | 32 random bytes, base64: the session is stored sealed (AES-GCM) as `session.bin`; recommended on servers |
| `UBER_MAX_FARE` | unset | the most one ride may cost, a currency code and an amount (`USD 80`, `EUR 45.50`); booking is off without it |
| `UBER_MAX_FARE_24H` | unset | the most all rides booked through this server in any 24 hours may cost, same currency; booking is off without it |
| `UBER_PERSON_CONFIRMS` | `0` | `1`: every confirm must be approved by the person in the app's own prompt ([Booking safety](#booking-safety)) |
| `UBER_DAILY_BUDGET` | 1500 | Uber requests per day (resets 00:00 UTC) |
| `UBER_KEEPALIVE_SECONDS` | 14400 | how often an idle session is refreshed by reading both of Uber's sites (60 to 86400) |
| `UBER_LOGIN_URL` | unset | the login service on a private network, a name and port such as `http://uber-mcp-login:8080` (for `uber-mcp admin login`) |
| `UBER_LOGIN_TOKEN` | unset | the login service's bearer, 32 or more characters; required with `UBER_LOGIN_URL` |
| `UBER_LOGIN_VIEW_URL` | `http://localhost:8766` | where the person opens the login service's view page ([above](#on-a-server-the-login-service)) |
| `UBER_CONNECTIONS_*` | required for browser sign-in | fixed issuer/client/group and administrator-owned account mapping; [configuration](CONNECTIONS.md) |
| `UBER_PUBLIC_URL` | unset | the HTTPS address people reach this server at (the parent of `/mcp`); with the login service it turns on sign-in links ([Signing in with a link](#signing-in-with-a-link)) |
| `UBER_TRUSTED_ACCOUNT_HEADER` | unset | the header your authenticating proxy sets to name the caller's account ([Accounts](#accounts)); only for a bearer no one but the proxy holds |
| `UBER_DEFAULT_ACCOUNT` | `default` | the id of the account kept directly in the state folder |
| `LOG_LEVEL` | INFO | |

The login service (`ghcr.io/benjamin-di/uber-mcp-login-browser`, `python -m uber_login`):

| Variable | Default | |
|---|---|---|
| `UBER_LOGIN_TOKEN` | required | the bearer `uber-mcp` sends, 32 or more characters |
| `UBER_LOGIN_SLOTS` | 1 | sign-ins at the same time |
| `UBER_LOGIN_MINUTES` | 20 | how long a sign-in may take before it is ended |
| `PORT` | 8080 | |
| `UBER_LOGIN_NOVNC` | `/opt/novnc` in the image | noVNC's files |
| `UBER_LOGIN_XVFB`, `UBER_LOGIN_X11VNC` | `Xvfb`, `x11vnc` | the virtual display and remote-desktop programs |

## Troubleshooting

| Code | What to do |
|---|---|
| `invalid_argument` | The assistant passed something malformed; the text says what. |
| `not_signed_in` | Run `uvx --from "uber-mcp[login]" uber-mcp login`, or on a server ask the assistant to connect Uber (`uber_connect`) or use `uber-mcp admin login`. |
| `session_expired` | Uber ended the sign-in: sign in again (as above). `uber_status` shows `signed_in` true once it worked. |
| `session_invalid` | The saved session cannot be read (damaged, sealed under another `UBER_SESSION_KEY`, or Uber now shows another rider): sign in again. |
| `blocked` | Uber pushed back (a 429 or a challenge page); calls resume after the pause (`uber_status.paused_until`). |
| `budget_exhausted` | Today's request budget is spent; it resets at 00:00 UTC (`UBER_DAILY_BUDGET`). |
| `busy` | Another Uber request was still running after 30 seconds; retry. |
| `upstream_error` | Uber or the network failed; retry in a minute. |
| `schema_changed` | Uber changed its web API (a renamed field, a moved endpoint). Check for a newer release, or [open an issue](https://github.com/benjamin-di/uber-mcp-server/issues); `scripts/sync-operations.py` refreshes the GraphQL documents. Other tools may still work. |
| `place_not_found` | Uber found no place: be more specific, or pass a saved place's label, a place id or `lat,lng`. |
| `terminal_needed` | The pickup, a stop or the drop-off (`place`) is an airport with several terminals: pass the `lat,lng` of one from `terminals`. Nothing was booked. |
| `no_rides` | Uber offers no rides for this trip right now; try later or from another pickup. |
| `option_not_found` | That option is not offered now, or it is reserve-only; pick one from `uber_ride_options`. |
| `payment_not_found` | No payment method matches; `uber_account` lists them. |
| `read_only` | Use the Uber app to request, reserve or cancel a ride. |
| `booking_disabled` | Booking is off: set both `UBER_MAX_FARE` and `UBER_MAX_FARE_24H`, or `uber-mcp admin unfreeze`. |
| `over_cap` | The price is above the per-ride cap or the 24-hour total, or in another currency than the caps (`reason`). Nothing was booked. |
| `price_rose` | The price went up and Uber no longer honours the approved one; nothing was booked. The answer holds a fresh preview for the person to approve. |
| `confirm_invalid` | The token is unknown, used, expired (10 minutes), for other arguments, or was dropped by a freeze: preview again. A repeated confirm that booked nothing keeps its first code, with a `next_step` that says to preview again. |
| `person_declined` | The person did not say yes in the app's prompt; nothing was sent, and the preview is used up. |
| `person_unreachable` | `UBER_PERSON_CONFIRMS` is on and this app cannot show the prompt: use one that supports MCP elicitation, or the Uber app. |
| `trip_active` | A ride is already active; it must end or be cancelled first. |
| `request_unsettled` | A ride was requested less than three minutes ago and Uber's status may not show it yet, so a car may be coming. Nothing was sent; check `uber_ride_status`, and ask again after `retry_after_s`. |
| `no_active_trip` | There is no ride to cancel. |
| `uber_refused` | Uber did not accept the request; nothing was booked. `uber_error` has Uber's reason (such as `ARREARS` or `CARD_EXPIRED`) and `next_step` what to do about the known ones. |
| `outcome_unknown` | A request or cancellation was sent but the answer was lost: check `uber_ride_status` (and `uber-mcp admin audit`) before anything else. |
| `account_not_connected` | The request named an account this server does not have (or a malformed one): add it and sign it in ([Accounts](#accounts)). Nothing was done. |
| `connect_unavailable` | This server makes no sign-in links (`UBER_PUBLIC_URL` or the login service is not set): sign in as for `not_signed_in`. |
| `connect_limited` | More than 6 links for this account in an hour: use the newest one, or wait. |
| `internal_error` | A bug; retry once, and [open an issue](https://github.com/benjamin-di/uber-mcp-server/issues) if it repeats. |

## How it works

Uber has no public rider API for this, so the server speaks GraphQL to the endpoints Uber's rider website uses, over
plain HTTP, with the cookies of a browser session you signed in to and the GraphQL documents Uber's own web apps
send. [docs/uber-web-api.md](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/uber-web-api.md) records what is known about those endpoints;
[docs/DESIGN.md](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/DESIGN.md) explains the decisions. When Uber changes its web API, calls fail with
`schema_changed` until the server is updated.

## Development

See [CONTRIBUTING.md](https://github.com/benjamin-di/uber-mcp-server/blob/main/CONTRIBUTING.md). Tests never contact Uber.

Connections pages and retained diagnostics identify the installed application's product version and full source
revision. Native MCP initialization advertises the same product version. The image digest remains separate
deployment evidence. Host identity is also forwarded to compatible `signin-window` page constructors, including
browser sign-in outcomes, sign-in links and the plain login viewer.

Both images and Python distribution publishers run `scripts/embed-build-identity.py VERSION VCS_REF` before
installation. `VERSION` must match `pyproject.toml`; `VCS_REF` is the full producing commit (the public export commit
for public distributions). Installed artifacts reject missing or conflicting stamps. Source and matching editable
development runs explicitly report an unknown revision. Runtime environment variables cannot relabel an artifact.
