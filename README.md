# Uber MCP Server

<!-- mcp-name: io.github.benjamin-di/uber-mcp -->

Compare live Uber fares and pickup times, check on your driver, or pull up an itemized receipt
from your AI assistant. You can also request a ride or schedule one with Uber Reserve.

Runs locally with [MCP](https://modelcontextprotocol.io) clients including Claude Code and Codex.
Sign in through your browser with your Uber rider account. No Uber developer API key required.

[Quick start](#quick-start) · [Booking safety](#booking-safety) · [Self-hosting](#running-it-as-a-server) · [Tool reference](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#tools) · [PyPI](https://pypi.org/project/uber-mcp/)

> **You** Is it worth paying extra for UberX? I need to get to the airport by 8.
>
> **Assistant** The taxi saves you $5. Both rides are estimated to arrive at 7:42 am.
>
> | Ride | Upfront fare | Pickup | Arrival |
> | --- | ---: | ---: | ---: |
> | Taxi | $45 | 4 min | 7:42 am |
> | UberX | $50 | 4 min | 7:42 am |

*Illustrative conversation with invented data.*

**New bookings are off by default.** You can compare fares without setting spending limits.
Cancelling existing rides and reservations is still possible and may incur fees.

Unofficial project, unaffiliated with Uber. It uses Uber’s rider website, which can change or
block access. Use your own account for your own rides. Uber’s terms apply, and automated use
may put your account at risk.

## Quick start

You’ll need [uv](https://docs.astral.sh/uv/) (includes `uvx`), Chrome, and an Uber account
with a payment method in an area where Uber’s rider website (`m.uber.com`) offers rides.
Run these commands on the same computer and under the same user as your MCP client.

### 1. Sign in

```sh
uvx --from "uber-mcp[login]" uber-mcp login
```

Complete sign-in in the separate browser window. When it closes, look for `Signed in as`
and the saved session path in your terminal. [Using Chromium instead?](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#signing-in)

### 2. Connect your assistant

Choose one client. It starts the server for you over stdio.

**Claude Code** — run in the project where you want to use Uber.

```sh
claude mcp add uber -- uvx uber-mcp
```

**Codex CLI** — this adds the server to your user configuration as `uber-rides`.

```sh
codex mcp add uber-rides -- uvx uber-mcp
```

**Claude Desktop or Cursor** — merge the `uber` entry into your MCP configuration.
In Claude Desktop, open Settings → Developer → Edit Config. For Cursor, use `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "uber": {
      "command": "uvx",
      "args": ["uber-mcp"]
    }
  }
}
```

### 3. Try a fare comparison

Restart the client or open a new session. Replace the brackets with places near you.
Getting a fare back confirms that the server can use your saved sign-in.

> Compare rides from [pickup] to [destination]. Show pickup times, estimated arrival and price.
> Flag metered fares. Don’t book anything.

Check the matched addresses. For an airport with multiple terminals, name your terminal.

## What else can I ask?

| Task | Try asking |
| --- | --- |
| Compare a route with a stop | “How much would it cost to stop at the supermarket on the way home?” |
| Check a future fare | “What does Uber Reserve quote for a ride to Terminal 1 tomorrow at 6 am local time?” |
| Find your car | “Has my driver arrived? What car and plate should I look for?” |
| Check your ETA | “When are we expected to reach the hotel?” |
| Review expenses | “Add up my last five completed rides. Keep each currency separate.” |
| Explain a charge | “Show me the fare, tolls and fees on my last receipt.” |

Uber holds [Reserve bookings](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#reserve-a-future-ride)
even when your computer is off. A reservation doesn’t guarantee a driver. This server supports
scheduled airport drop-offs where available. For scheduled airport pickups, use the Uber app.

## Booking safety

**Requesting a ride sends a real car and can spend your money.** To enable new bookings,
set both a per-ride limit and a rolling 24-hour limit in the same currency. For example,
replace the `uber` object in the JSON above with this one. Adjust the example limits first.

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

## Troubleshooting

- **Status says `unverified`?** `uvx uber-mcp status` checks the local file offline. A saved session
  can show `"signed_in": false` and a `saved_at` time. Try the fare comparison to verify it with Uber.
- **Signed out?** Repeat [Sign in](#1-sign-in). If a tool suggests `uber-mcp login`, use the full
  `uvx` command above to include browser support.
- **Client can’t find uvx?** Set `command` to the full path from `command -v uvx` or `where.exe uvx` on Windows.
- **Server already exists?** Update its [existing configuration](https://github.com/benjamin-di/uber-mcp-server/blob/main/docs/reference.md#enable-booking).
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
