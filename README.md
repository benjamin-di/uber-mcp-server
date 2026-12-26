# Uber MCP Server

<!-- mcp-name: io.github.benjamin-di/uber-mcp -->

Compare live Uber fares, track your driver and check several receipts at once from
Claude Code, Codex, Claude Desktop or Cursor. The quick start is **read-only**.
You can opt into requesting rides and booking ahead with Uber Reserve.

Runs locally with an [MCP](https://modelcontextprotocol.io) client and your Uber rider
account. No developer API key required.

[Quick start](#quick-start) · [Booking safety](#booking-safety) · [Self-hosting](#running-it-as-a-server) · [Tool reference](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#tools) · [PyPI](https://pypi.org/project/uber-mcp/)

> **You** Check my last six completed rides. How much did I spend in each currency?
> Show the tolls and flag any missing receipts.
>
> **Assistant** I found five receipts. I left the sixth ride out of the totals because
> its receipt was unavailable.
>
> | Currency | Receipts | Total | Tolls included |
> | --- | ---: | ---: | ---: |
> | USD | 4 | 200.00 | 32.00 |
> | EUR | 1 | 50.00 | 8.00 |

*Illustrative answer using synthetic rides. [Reproduce the example without an Uber account](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#receipt-example).*

Unofficial project, unaffiliated with Uber. It uses Uber’s rider website, which can change or
block access. Use your own account for your own rides. Uber’s terms apply, and automated use
may put your account at risk.

## Quick start

You’ll need [uv](https://docs.astral.sh/uv/) (includes `uvx`), Chrome, and an Uber account
with a payment method in an area where Uber’s rider website (`m.uber.com`) offers rides.
Run these commands on the same computer and under the same user as your MCP client.

**Before you sign in**

The server saves your Uber session on this computer.
Even in read-only mode, your assistant can see addresses, trip history, payment labels
and ride PINs. Use a client you trust. [Privacy and sign-out](#privacy)

### 1. Sign in

```sh
uvx --from "uber-mcp[login]" uber-mcp login
```

Complete sign-in in the separate browser window. When it closes, look for `Signed in as`
and the saved session path in your terminal. [Using Chromium instead?](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#signing-in)

### 2. Connect your assistant

Choose one client. It starts the server for you over stdio. With `--read-only`, the server
can show fares, receipts and ride details. It cannot request, reserve or cancel rides,
even if you already have spending limits set.

**Claude Code** — run in the project where you want to use Uber.

```sh
claude mcp add uber -- uvx uber-mcp --read-only
```

**Codex CLI** — this adds the server to your user configuration as `uber-rides`.

```sh
codex mcp add uber-rides -- uvx uber-mcp --read-only
```

**Claude Desktop or Cursor** — merge the `uber` entry into your MCP configuration.
In Claude Desktop, open Settings → Developer → Edit Config. For Cursor, use `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "uber": {
      "command": "uvx",
      "args": ["uber-mcp", "--read-only"]
    }
  }
}
```

### 3. Try a fare comparison

Restart the client or open a new session. Ask your assistant to call `uber_status` first.
Look for `"read_only": true` under `booking`. If it’s missing, check that your client
passes `--read-only` and restart. This also applies to [Registry installs](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#read-only-mode).

Then try this with places near you.

> Compare rides from [pickup] to [destination]. Show pickup times, estimated arrival and price.
> Flag metered fares. Don’t book anything.

A fare confirms that Uber accepted your sign-in. Check the matched addresses and name
your terminal for airport trips.

## What else can I ask?

| Task | Try asking |
| --- | --- |
| Compare a route with a stop | “How much extra would it cost to stop at home on the way to the airport?” |
| Check a future fare | “What does Uber Reserve quote for a ride to Terminal 1 tomorrow at 6 am local time?” |
| Find your car | “Has my driver arrived? What car and plate should I look for?” |
| Check your ETA | “When are we expected to reach the hotel?” |
| Review expenses | “Add up my last five completed rides. Keep each currency separate.” |
| Explain a charge | “Why was my last ride $50 when the fare was $42?” |

Uber holds [Reserve bookings](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#reserve-a-future-ride)
even when your computer is off. A reservation doesn’t guarantee a driver. This server supports
scheduled airport drop-offs where available. For scheduled airport pickups, use the Uber app.

## Booking safety

**Keep `--read-only` unless you want your assistant to act on rides.** Without this flag,
cancellations are available and may incur fees, even when new bookings are disabled.
Existing setups keep their current behavior.

To enable new bookings, remove `--read-only` and set both a per-ride limit and a rolling
24-hour limit in the same currency. A confirmed request can send a real car and spend
your money. For JSON clients, replace the `uber` object above after adjusting these limits.

```json
{
  "command": "uvx",
  "args": ["uber-mcp"],
  "env": {
    "UBER_MAX_FARE": "USD 80",
    "UBER_MAX_FARE_24H": "USD 200",
    "UBER_PERSON_CONFIRMS": "1"
  }
}
```

For [Claude Code and Codex](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#enable-booking),
update the existing entry. Restart the client and check the limits with `uber_status`.

- **Review before confirming.** Requests, reservations and cancellations each require a preview
  and a separate, single-use confirmation. Check the route, time zone, payment, fare and fees.
- **Who confirms?** By default the assistant is instructed to ask you. The server cannot verify
  that it did. The example above requires a separate human prompt in the client (MCP elicitation).
  If the client cannot show it, the action stops.
- **Check the fare type.** The server checks the quote against the approved price and both limits.
  Metered and estimated fares can finish higher. Cancelled bookings still count toward the rolling limit.
- **If the result is uncertain**, check your trips in Uber before trying again.
  [How to resolve an unknown outcome](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/booking-recovery.md)

## Privacy

The local server saves your Uber session on your computer. Treat the session file like a password.
The server sends requests to Uber and returns results to your assistant, which may receive
addresses, trip history, payment labels, driver details and ride PINs. Only connect clients
you trust. Run `uvx uber-mcp logout` to delete the local session and browser profile.
[Storage, retention and optional encryption](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#privacy)

## Running it as a server

For remote clients, [self-host over HTTPS](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#running-it-as-a-server).
The HTTP endpoint requires a bearer token. Clients that require OAuth, including ChatGPT’s
OAuth connector flow, need a compatible gateway. The local commands above do not create a hosted connector.

With [hosted sign-in](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#signing-in-with-a-link),
the rider opens Uber’s sign-in page through [signin-window](https://github.com/benjamin-di/signin-window)
in a browser on the server. Uber MCP verifies the session before saving it. On reconnect,
it also checks that the rider matches the account already linked.

## Troubleshooting

- **Status says `unverified`?** `uvx uber-mcp status` checks the local file offline. A saved session
  can show `"signed_in": false` and a `saved_at` time. Try the fare comparison to verify it with Uber.
- **Signed out?** Repeat [Sign in](#1-sign-in) with the full command to include browser support.
- **Unknown `--read-only` flag?** This requires version 0.13.0 or later. Try
  `uvx --refresh uber-mcp --version` and check any version pinned in your client.
- **Client can’t find uvx?** Set `command` to the full path from `command -v uvx` or `where.exe uvx` on Windows.
- **Server already exists?** Add `--read-only` to its [startup arguments](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#read-only-mode) and restart the client.
- [Error codes and recovery](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#troubleshooting)

## Documentation

[Tools](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#tools) ·
[Signing in with a link](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#signing-in-with-a-link) ·
[Accounts](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#accounts) ·
[Configuration](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#configuration) ·
[Design](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/DESIGN.md) ·
[Contributing](https://github.com/benjamin-di/uber-mcp-server/blob/main/CONTRIBUTING.md) ·
[Changelog](https://github.com/benjamin-di/uber-mcp-server/blob/main/CHANGELOG.md)

## Credits

Built on what [crafter-station/uber-cli](https://github.com/crafter-station/uber-cli) worked out about Uber's rider
web API: `scripts/sync-operations.py` is a port of its script that reads the GraphQL documents from Uber's own web
bundles, and the price and ride request variables follow its code (MIT; [THIRD_PARTY_NOTICES](https://github.com/benjamin-di/uber-mcp-server/blob/main/THIRD_PARTY_NOTICES)).
Design ideas also came from [AriOliv/uber-mcp](https://github.com/AriOliv/uber-mcp) (MIT).

## License

[MIT](https://github.com/benjamin-di/uber-mcp-server/blob/main/LICENSE).
