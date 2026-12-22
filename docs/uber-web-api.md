# Uber's rider web API: what is known

Uber has no public API for riders to book their own rides. This server uses the GraphQL endpoints Uber's rider
website itself calls, and this page records what has been observed about them (October 2026).
`src/uber_mcp/uber.py` is the only module that sends requests; `uber.HOSTS`, `uber.READ_OPERATIONS` and
`uber.MONEY_OPERATIONS` (pinned by `tests/test_safety.py`) list every host and operation it may use. The fakes in
`tests/conftest.py` and `tests/fixtures/uber.py` reproduce the shapes below, so the tests never contact Uber.

When something here stops being true, calls fail with `schema_changed` (or the canary in `uber_status(check=true)`
names the area, such as `places_empty` or `prices_empty`): compare with this page, refresh the documents
(`scripts/sync-operations.py`), fix the module that reads the answer, add a test.

## Hosts

- `m.uber.com`: the rides web app. `POST /go/graphql` serves places, prices, the live ride, requests and
  cancellations. The sign-in starts at `/go/login-redirect?previousPathname=%2Fgo%2Fhome`.
- `riders.uber.com`: the trips site. `POST /graphql` serves the account, payment methods, trips and trip details. A
  browser that signed in on `m.uber.com` gets its cookies here through Uber's single sign-on on its first visit to
  `/trips`.
- `auth.uber.com`: Uber's sign-in pages, shown in the sign-in window. A GraphQL call redirected there is signed out.
  The server opens it only to renew a site's cookie ([Renewal](#renewal)), and only as a page.
- `accounts.google.com`, `appleid.apple.com`: shown in the sign-in window only for Uber's "continue with" buttons.

## Requests

- `POST` with `{"operationName", "query", "variables"}` as JSON. The documents are Uber's own
  (`src/uber_mcp/operations.json`, minified, fragments included); the server never writes its own.
- Headers: `Content-Type: application/json`, `Accept: application/json`, `Origin` and `Referer` of the endpoint's
  own host (`https://m.uber.com`, `https://m.uber.com/`), the `User-Agent` of the browser that signed in, and
  `x-csrf-token: x`. No other header was needed; the server also sends `Accept-Language: en`.
- Each host has its own cookies from the same sign-in; one cookie jar carries both.
- GraphQL answers never redirect. The server refuses bodies over 4 MiB.

## Session cookies

| Cookie | Domain | Lifetime observed | |
|---|---|---|---|
| `sid` | `.uber.com` | about 180 days | the sign-in itself |
| `csid` | `.m.uber.com`, `.riders.uber.com` (one each) | about 30 days | per site; not renewed by reads (seen over 28 days) |
| `jwt-session` | per site | about 1 day | renewed by Uber on reads (`Set-Cookie` on GraphQL answers) |

Only cookies for `uber.com` and its subdomains are kept. The server writes renewed cookies back to the session file,
and its keep-alive reads both sites every 4 hours so `jwt-session` never lapses while the server runs.
`uber_status.cookie_expiry` shows the soonest expiry of each.

### Renewal

A site refuses every call without its `csid` (302 to `auth.uber.com`), though `sid` still has months; reading or opening
its pages does not extend it. `auth.uber.com` has a `csid` of its own that lasts as long as `sid`. Opening
`m.uber.com/go/login-redirect` or `riders.uber.com/trips` without that site's `csid` leads through `auth.uber.com/v2/`
straight back, with a new one for 30 days, by redirects alone (seen December 2026 with plain requests and the browser's
`User-Agent`; `sid` stays the same and the old cookies keep working). Without the sign-on's `csid` it shows the sign-in
page instead. Uber's payments site has a `csid` too, which the server does not need.

## Answers

| Answer | Meaning | Server |
|---|---|---|
| HTTP 401; 403 without a challenge page; a GraphQL error whose `extensions.code` is `unauthorized` or `unauthenticated` (either case); on `riders.uber.com` a 404 or a redirect to `auth.uber.com` | signed out | `session_expired`; the generation stays dead until a new sign-in |
| `CurrentUserRidersWeb` with another `uuid` than the one signed in | another rider | `session_invalid` |
| HTTP 429 | rate limited | `blocked`, pause |
| HTTP 403 or a non-JSON body with a challenge page (`cf-chl`, `challenge-platform`, `captcha`, `px-captcha`, `_pxhd`, or an HTML document) | bot defence, not the sign-in | `blocked`, pause; the session is kept |
| `GRAPHQL_VALIDATION_FAILED`, `GRAPHQL_PARSE_FAILED`, `BAD_USER_INPUT`, or a message starting `Cannot query field`, `Unknown argument`, `Unknown type`, `Variable ` | the document no longer fits Uber's schema | `schema_changed` |
| HTTP 5xx; GraphQL errors with no data | temporary | `upstream_error` |
| Any other redirect; a body that is not a JSON object | the API moved | `schema_changed` |

## Operations

| Operation | Host | Used for |
|---|---|---|
| `CurrentUserRidersWeb` | riders | Who is signed in (`uuid`, `firstName`, `rating`, `signupCountry`), payment profiles (`uuid`, `tokenType`, `displayable.displayName`), `lastSelectedPaymentProfileUuid`, rider profiles (`type: "Personal"`), Uber Cash and Uber One (`includeUserMemberships: true`). Uber's document also asks for the email address and phone number; the server drops them. Every call proves or refutes the session. |
| `GetReceipt` | riders | A trip's receipt as an HTML page (`receiptData`, empty when there is none). The amounts carry machine labels in `data-testid`: `total_fare_amount`, `fare_line_item_label_<key>` with `fare_line_item_amount_<key>`, and `payments_<n>_AmountCharged`, `_date_time` and `_Card.String` (the method). |
| `GetArrears` | riders | Money owed (`hasArrears`, `amountString`, `tripUUID`). |
| `Activities` | riders | Trips: `past` (with `nextPageToken`, the server's `next_cursor`) and `upcoming`, for `orderTypes: [RIDES, TRAVEL]` and the personal profile. A card's `title` is where to, `subtitle` when, `description` the fare, `cardURL` Uber's page. |
| `GetTrip` | riders | One trip by its UUID: status, fare, driver, `waypoints` (plain strings, pickup first, drop-off last), times, surge, `receipt` (distance, duration, `vehicleType`, `carYear`), `mapURL`. |
| `GetStatus` | rides | Called with `latitude: 0, longitude: 0`, as the web app does before it knows the position: `coordinate` is Uber's guess of the rider's position and `city` its city (currency, time zone); `trip` is the active ride (`uuid`, `clientStatus`, `statusMessage`, `driver`, `vehicle` with `licensePlate`, `pinVerification.pin`, `etaStringShort`, `etaToDestination` in seconds, `fareString`, `cancelable`, `waypoints`). |
| `SavedPlaces` | rides | The rider's saved places with `savedPlacesMeta.label`, without coordinates. |
| `PudoLocationSearch` | rides | Place search around `latitude`/`longitude` for `type: PICKUP` or `DROPOFF`; hits without coordinates. |
| `PudoResolveLocationPudoFragment` | rides | A place by `id`, `provider` and `source` (coordinates, address, time zone and, with `includeAirportTerminals`, the terminals per airline), or an address for `latitude`/`longitude`. |
| `Products` | rides | Every ride option and its price for `pickup`, `destinations` and the payment profile ([Prices](#prices)). |
| `CancellationInformation` | rides | Uber's cancellation notice for the active ride (`title`, `chargeFee`, `messages`), with `reservationUUID: ""`. |
| `RiderCompletedTripsCount` | rides | The number of completed trips. |
| `TripRequest` | rides | **Requests a ride** (`booking.py` only). |
| `TripCancel` | rides | **Cancels a ride** (`booking.py` only): `{current: true, uuid}`, answered `true`. |

`TripRequest` takes the fresh quote's `meta` string back unchanged, the option's `vehicleView` (`id`, `description`,
`is3p`), `capacity`, `origin.location` and `destinations` as Uber's own location objects (`addressLine1`,
`addressLine2`, `coordinate`, `id`, `provider`, `source`), `locationSource: SEARCH`, `type: ON_DEMAND` and the payment
(`paymentProfileUUID`, `paymentMethodDisplayName`, `profileTokenType`, `profileType`, `profileUUID`,
`useCredits: false`). Stops go before the drop-off in `destinations`, in order, as the same location objects (the web app
takes five destinations in all; its `waypointSpecs` only carry courier tasks and a note to the driver); `Products` takes
their coordinates the same way and prices the whole way. It answers `tripRequest.uuid` (the trip) or `errorCode` and `errorKey`.

A refusal usually comes as a GraphQL error instead: the web app looks for the first error with `extensions.result`, whose
`type` is one of `ADD_PAYMENT`, `ARREARS`, `CARD_EXPIRED`, `CASH_BLOCKED`, `CHECKOUT_ACTION`, `FARE_EXPIRED`,
`INSUFFICIENT_FUNDS`, `MOBILE_CONFIRMATION`, `ORDER_CONFLICT`, `ORDER_NOT_FOUND`, `OVERLAPPING_SCHEDULE`,
`PAYMENT_ERROR_FRAMEWORK`, `PAYMENT_INVALID`, `PAYMENT_NOT_SUPPORTED`, `RAW`, `STUNT_TIME_NOT_AVAILABLE`, `UNKNOWN`,
`VERIFY_CC_ONLY`, `VERIFY_CPF`, `VERIFY_NATIONAL_ID`, `VERIFY_SOCIAL` or `VOUCHER_OUT_OF_POLICY`. For the ones in
`errors.py` `UBER_REFUSALS` it lets the rider fix the cause and request again; the server calls those refused and leaves
the rest unknown. With a `uuid` the web app counts the request as completed, and opens a payment check when
`checkoutActionParameters` is there too. This was read from the web app's code; no refusal has been provoked in a test.

Some accounts (seen in India) have an explicit empty `currentUser.profiles` list (`[]`). For them `m.uber.com` still
prices and books on-demand rides by sending `profileType: "Personal"` with `profileUUID: ""` (`TripRequest` rejects a
missing `profileUUID` with 400 `BAD_USER_INPUT`), so the server sends those same fields in `Products` and `TripRequest`
(scheduled `RESERVE` requests reuse the same helper, though live behavior for profileless Reserve rides has not been
independently verified). Missing, `null`, or non-list `currentUser.profiles` still fail closed with `schema_changed`.

## Prices

`Products` answers `products.tiers[].products[]`; a product can appear in more than one tier and is listed once. Each
product has `productUuid` (the option's id), `id` (the vehicle view id a request needs), `displayName`,
`currencyCode`, `etaInMin`, `estimatedTripTime` (seconds), `isAvailable`, `badges`, and `fares[0]`:

- `fare`: Uber's display string, in the rider's currency and format.
- `fareAmountE5`: the amount times 100,000 (divided by 1,000 it is in minor units).
- `meta`: a JSON string Uber wants back with the request.

What kind of price it is:

- **Fixed** (upfront): `meta.upfrontFare` is present, with `signature.expiresAt` (Unix seconds) about 600 seconds
  after the quote, for rides now and for Reserve (earlier about 240). A request needs the `meta` of a quote that is
  still valid. The server quotes again at confirm and falls back on the approved quote when the price rose. Without an
  expiry it assumes 180 seconds and never falls back.
- **Range** (a metered taxi): no `upfrontFare`, and the display is a range such as `40-60`. The meter decides the fare;
  `fareAmountE5` is the range's high end.
- **Reserve-only**: `isAvailable: false`, or the display `Select Time`. These can be booked ahead in the Uber app
  only.

## Places

- Uber's place search returns Google place ids (`provider: google_places`): mostly `ChIJ...`; the server also accepts
  the other prefixes Google uses (`Ei`, `Eh`, `Gh`, `Ej`, `Ek`, `EX`). The same ids work in Google Maps tools, so an
  agent can pass one from there.
- The first hit for an airport's name can be an airline's desk or one of the terminals. A hit called exactly what was
  searched, apart from a code in brackets, is taken first.
- Search hits and saved places have no coordinates; resolving the id gives them, with the time zone and, for an
  airport, the terminals per airline (the server groups them by terminal).
- Resolving `latitude`/`longitude` gives the nearest address; the server keeps the point that was asked for, not
  Uber's snapped one, so a terminal's point sets the rider down there. Where Uber knows no address, the point alone
  still works.

## Keeping the documents current

`scripts/sync-operations.py` loads `https://m.uber.com/go/home` and `https://riders.uber.com/trips` with a signed-in
session (the cookies go to Uber's pages only, never to the CDN that serves the bundles), reads the `client-*.js`
bundles and the chunks their runtime lists, finds each wanted `query` or `mutation` and the fragments it spreads, and
writes them minified (without comments, which would swallow the rest of a one-line document) to `operations.json`
with the date. It fails, naming them, when an operation is gone.

## Sign-in

- The sign-in window opens `/go/login-redirect` on `m.uber.com`, which sends the browser to `auth.uber.com` (a code,
  Google, Apple or a QR code, behind Uber's bot checks) and back to `m.uber.com/go/...`.
- Both desktop (`1280×860`) and phone (`500×900`) sign-in windows use the browser's genuine identity without spoofing
  a mobile `User-Agent`; `auth.uber.com` renders responsively at `500×900`.
- The cookies of that browser work over plain HTTP with its `User-Agent`; the session file keeps both.

## Native Reserve

The rider web app quotes native Reserve with `Products(targetProductType: RESERVE, pickupFormattedTime: ...)`.
`pickupFormattedTime` is a pickup-local `yyyy-MM-ddTHH:mm:ss` string without an offset. The application separately
turns that wall time into an instant using the pickup's time zone for `TripRequest.pickupTimeMsec` (milliseconds).
The server requires the caller's explicit offset and IANA zone to agree before deriving either representation.
Repeated daylight-saving wall times are rejected because this quote input cannot unambiguously encode the fold.

`DateTimeReservationData(coordinate)` returns `dateTimeReservationData.type`, `bookingRange.minimum` and
`maximum` (seconds ahead), and `terms.{title,content}`. Only `type: RESERVE` is supported. Recheck this and the product
at confirmation; `reserveEnabled` and availability belong to the selected product. Upfront metadata is sent back
unchanged. The creation mutation is the existing `TripRequest`, with `type: RESERVE` and `pickupTimeMsec`; its `uuid`
is the reservation UUID. No verified client-supplied idempotency key appears in this flow. A lost reply cannot be
safely retried, and quote metadata must not be treated as a deduplication key.

`GetReservation(reservationUUID)` on the rides GraphQL endpoint returns `getReservation.reservation`:
`reservationUUID`, `jobUUID` (different identifiers), `reservationStatus`, `isUberReserve`, `pickupLocation`,
`destinationLocation`, `targetPickupTimeMS`, `pickupTimeWithTimezone.{isoString,timezoneID}`, `upfrontFare`,
`fareEstimate`, `vehicleView`, driver data and reservation messages. `ACTIVE` is a reservation state; it does not
imply a driver is assigned. A cancelled reservation can remain readable with `reservationStatus: CANCELED`. After a
completed ride the status was seen to stay `ACTIVE` for at least a day and later to read `TERMINAL`, with no driver;
`GetTrip(jobUUID)` had the outcome (`COMPLETED`).
A missing UUID can produce an upstream error instead of a null result; neither proves cancellation.

The website's cancellation preview calls `CancellationInformation` with `tripUUID: jobUUID`,
`reservationUUID: reservationUUID` and the pickup location. `chargeFee` can be a boolean: `false` explicitly means
no charge; preserve it rather than dropping falsy values. Show the returned title/messages too. The cancellation
mutation instead uses `TripCancel(current: false, uuid: reservationUUID)`. A `true` response acknowledges cancellation;
read the reservation again to distinguish confirmed cancellation from unavailable verification. Upcoming activity
IDs can be job IDs: extract the reservation UUID from Uber's `/reserved/<uuid>` link rather than substituting them.

Protocol shapes were checked against the rider web application's documents and call sites. Native creation,
independent retrieval, a no-charge cancellation preview, cancellation acknowledgement and subsequent `CANCELED`
status were verified during an explicitly authorized bounded acceptance. No account data or recorded payload from
that acceptance is included here. Further market/product behavior remains conditional on Uber's returned support.

## Past-ride details

`GetTrip.trip.vehicleDisplayName` is the product/category; it can be empty while `receipt.vehicleType` still
names the category. Preserve the receipt vehicle description and year separately without inferring make/model.
`beginTripTime` and `dropoffTime` may be JavaScript Date strings with a numeric GMT offset. Normalize recognized
offset-bearing values to ISO 8601 for `times`, preserving Uber's original text in the existing fields. Do not
assume the rider's current city is the historical trip's time zone. The caller can select an IANA zone; default UTC.
A cancelled Reserve can have a future `beginTripTime` and a single waypoint: that time is not evidence of pickup,
and a missing final waypoint must not be invented. Completed trips, cancelled trips and receipt/category fallbacks
were checked with paced read-only calls; tests contain only synthetic values.

## Live arrival estimates

The rider application's `TripFragment` already selects `eta`, `etaStringShort`, `etaToDestination`,
`clientStatus`, `driver.status` and `statusMessage.detailMode`. Its display code treats `eta` as **minutes until
pickup**, and adds `etaToDestination` as **seconds from now** to display destination arrival. Do not interchange
these units or infer numeric durations by parsing the display string. `etaStringShort` can describe either stage.

`WaitingForPickup` is approaching pickup. `ArrivingAtPickup` covers "has arrived or will be shortly": the server
reports `arriving`, and `arrived` only for `driver.status: Arrived`. `Holding` is a ride (wait and save) Uber has not
started matching yet. `trips` lists every ride under way beside the current `trip`, including rides others share with
the rider, which carry a `shareToken`. `OnTrip` is the destination-arrival phase. A zero countdown alone
does not establish driver arrival. Searching/dispatching, upcoming and unknown phases must not carry stale ETAs.
`MinutesToPickup` and `TimeOfDropoff` establish the matching numeric display; hidden, unknown or next-stop modes
are not presented as pickup or final-destination estimates. Missing mode is supported for older responses.

The server exposes separate `pickup_arrival` and `destination_arrival` objects and a local `checked_at` timestamp
in `live_trip`. It uses the same single `GetStatus` read, without a new operation, background polling or booking.
The units and phases were verified from the application's shipped documents and display call sites; staged
synthetic responses test transitions. An idle-account read verifies only the no-active-ride path, not a live
driver's approach or an in-car estimate.
