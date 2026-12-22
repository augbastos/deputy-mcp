# Design notes

The reference behind the [README](../README.md): how Deputy MCP is built, why, and every
option in detail.

## Architecture

```mermaid
flowchart LR
    Agent["MCP client<br/>Claude, IDE, agent"] -- "MCP over stdio" --> Server

    subgraph Local["deputy-mcp process, on your machine"]
        Server["server/<br/>FastMCP tools, resources, prompts<br/>elicitation, redaction"]
        Client["client/<br/>async Deputy client<br/>no MCP dependency"]
        Store[("OS keychain<br/>OAuth tokens")]
        Server --> Client
        Client <--> Store
    end

    Client -- "HTTPS only, Bearer token<br/>https://*.deputy.com" --> Deputy["Your Deputy install<br/>/api/v1"]
    Client -- "HTTPS" --> Feed["Personal iCal feed"]
```

- `client/` is a typed, async Deputy client (httpx + pydantic) with retries, a bounded
  read cache, pagination over Deputy's 500-record limit, and OAuth refresh. It has no
  MCP dependency and backs the CLI as well.
- `server/` adapts it to MCP with FastMCP 4: argument validation, tool descriptions a
  model can choose between, markdown or JSON output, and the confirmation gate.
- One renderer (`render.py`) serves both surfaces. Times use the local offset each Deputy
  record carries; one without it is shown in the install's timezone if the server can read
  that, otherwise in UTC, and labelled either way.

## Engineering decisions

**The Deputy client knows nothing about MCP.** `client/` never imports `server/`, and a
test enforces that importing the server factory does not load FastMCP. API knowledge
(Deputy's QUERY DSL, the `/my/*` versus `/resource` permission split, envelope quirks)
lives in one place and is reusable from scripts and the CLI; the MCP layer owns only
what a model needs: descriptions, validation, rendering, confirmation.

**Write tools are absent, not disabled.** A tool a model can list is a tool it may try.
With writes off the tools are never registered, and the client's own gate refuses a
write even if the MCP layer were bypassed. With writes on, the action that bypasses
a Deputy approval flow and the one that deletes need explicit human confirmation,
implemented with MCP elicitation on both protocol eras: `ctx.elicit()` on handshake connections, and an
`InputRequiredResult` whose approval is bound to the exact record through FastMCP's
sealed `request_state` on `2026-07-28`. Routine self-service writes (clock in/out,
setting unavailability) deliberately do not prompt: friction without protection trains people
to click "yes".

**Retries follow idempotency, not status codes.** GETs and Deputy's read-only QUERY
POSTs retry on 429, 502–504 and timeouts with full-jitter exponential backoff that
honours `Retry-After`. Write POSTs are never retried on those: a timeout can hide a
mutation Deputy already applied, and replaying a clock-in creates a second timesheet.
The one replay is an OAuth request rejected with 401 before Deputy processed it, sent
again once after a token refresh.

**Hosts are an allowlist that fails closed.** The bearer token is only ever sent to
`https://*.deputy.com` unless `DEPUTY_ALLOW_CUSTOM_HOST` is set; a plain `http://` base
URL is refused. The same check covers the
install host returned by the OAuth token endpoint and the host recorded with a stored
token, before that token is used or refreshed, so neither a tampered response nor a
tampered token store can redirect credentials.

**Credentials are handled as data that must not escape.** Tokens and secrets are
pydantic `SecretStr` or redacted in `repr`. OAuth tokens live in the OS keychain through
`keyring`, with no custom cryptography; the plaintext file store is an explicit opt-in.
Keychain reads run in a worker thread, never on the event loop. Refresh follows
Deputy's rotating-refresh-token model: refreshes are serialised per process, the store
is re-read first so a token another process already rotated is adopted rather than spent
twice, and the new pair is persisted immediately. Every error
message the tools, resources and CLI render passes through one sanitiser that
removes bearer tokens, JWTs, OAuth codes, client secrets, emails, calendar-feed paths and
query strings while keeping status codes and Deputy's own wording.

**Protocol changes are absorbed by the framework.** The server uses FastMCP 4 and the
MCP Python SDK 2 rather than hand-rolled protocol code. The same tool definitions are
served over the stateless `2026-07-28` revision and the handshake-era revisions. Tests
check that both eras advertise identical tools and hide write tools when writes are off,
and exercise the open-shift confirmation on both.

**Tests are layered by what they can prove.**
- *Unit, client and server tests* mock Deputy at the HTTP layer with respx and run a real
  in-memory FastMCP client against the real server. They cover retries, pagination,
  OAuth refresh and rotation, keychain migration, redaction and tool error handling.
- *Agent-interface evals* (`pytest -m evals`) are deterministic checks of what a model
  sees: that "my next shift" reaches only self-service endpoints, that read tools never
  send a write, that write tools are absent when disabled, that ambiguous names never
  resolve silently, that each read tool's JSON object has exactly the keys its
  description documents, and that descriptions point only at tools registered in the
  same configuration, iCal mode included.
- *Live smoke tests* (`pytest -m live`) are read-only, opt-in, and never run in CI or
  with committed credentials.

## Tools

Every tool takes `response_format`: `"markdown"` (default) or `"json"`. Dates are
ISO `YYYY-MM-DD`; times are the workplace's local time as each record states it. In iCal
mode they are local when the event names its timezone, otherwise UTC.

### Read tools — always registered

| Tool | Arguments | Access |
|---|---|---|
| `deputy_whoami` | — | any, iCal |
| `deputy_get_my_roster` | `start_date`, `end_date` | any, iCal |
| `deputy_next_shift` | `employee` (omit for yourself) | any, iCal; manager for others |
| `deputy_get_my_timesheets` | `start_date`, `end_date` | any |
| `deputy_get_my_colleagues` | `same_workplace_only` | any; no contact details |
| `deputy_get_my_unavailability` | `start_date`, `end_date` | any |
| `deputy_get_my_calendar_url` | — | any, iCal |
| `deputy_get_areas` | — | any (lists your own areas without manager access) |
| `deputy_get_team_roster` | `date` or `start_date`/`end_date`, `area_id` | manager |
| `deputy_who_is_working` | `at` | manager |
| `deputy_get_employee_info` | `name_or_id` | manager |
| `deputy_search_shifts` | `employee`, `area_id`, `start_date`, `end_date`, `open_only`, `limit`, `offset` | manager |

In iCal mode only the four tools marked *iCal* are registered.

### Write tools — only with `DEPUTY_ALLOW_WRITES=true`

| Tool | Arguments | Behaviour |
|---|---|---|
| `deputy_claim_open_shift` | `shift_id` | Asks the user to confirm, then assigns the open shift to them |
| `deputy_set_unavailability` | `start`, `end`, `reason`, `repeat` (RRULE) | Records a one-off or recurring block; both times need a UTC offset |
| `deputy_remove_unavailability` | `unavailability_id` | Asks the user to confirm, removes the block (all its coming dates, if it repeats) and reads the list back |
| `deputy_clock_in` | `area_id` | Starts a timesheet now; refused when one is already running |
| `deputy_clock_out` | `mealbreak_minutes` | Ends your running timesheet |

Write tools are annotated `readOnlyHint=false` and `idempotentHint=false`, so clients can
treat them accordingly. Only `deputy_remove_unavailability` deletes, and it alone carries
`destructiveHint=true`. Removing one date of a repeating block removes all the coming ones:
Deputy does not document that, but a live install does it, so the question put to the user
says so.
The list is still read back, and the answer counts any upcoming date that stayed.

### Resources and prompts

- `deputy://my/roster/this-week` and `deputy://my/roster/next-week` — your roster as
  markdown.
- `summarize_my_week` and `coverage_check` — prompt templates that chain the tools (not
  in iCal mode, which lacks the tools they call).

## Configuration

Values come from the environment, or from a dotenv file named by `DEPUTY_ENV_FILE` or
found in the working directory. Real environment variables win. A `.env` picked up
from the working directory cannot enable writes, allow custom hosts, or move the token
store: those three are honoured only from the environment or an explicitly named file.
See [`.env.example`](../.env.example).

| Variable | Default | Purpose |
|---|---|---|
| `DEPUTY_API_TOKEN` | — | API token mode. |
| `DEPUTY_BASE_URL` | — | Install origin for API token mode, e.g. `https://your-company.eu.deputy.com`. |
| `DEPUTY_OAUTH_CLIENT_ID` | — | OAuth mode. |
| `DEPUTY_OAUTH_CLIENT_SECRET` | — | OAuth mode. |
| `DEPUTY_OAUTH_REDIRECT_PORT` | `8823` | Loopback port of the OAuth redirect URI. |
| `DEPUTY_TOKEN_STORE` | OS keychain | A file path selects the plaintext file store instead. |
| `DEPUTY_CALENDAR_URL` | — | iCal feed mode. |
| `DEPUTY_ALLOW_WRITES` | `false` | Register the write tools. |
| `DEPUTY_ALLOW_CUSTOM_HOST` | `false` | Allow an install host outside `*.deputy.com`. |
| `DEPUTY_CACHE_TTL` | `30` | Read cache lifetime in seconds; `0` disables it. |
| `DEPUTY_TIMEOUT` | `30` | Per-request timeout in seconds. |
| `DEPUTY_MAX_RETRIES` | `3` | Retries for idempotent requests on 429, 502–504 and timeouts. |
| `DEPUTY_ENV_FILE` | — | Dotenv file to load. |

## Other ways to install

### Claude Desktop

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "deputy": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/augbastos/deputy-mcp", "deputy-mcp"],
      "env": {
        "DEPUTY_OAUTH_CLIENT_ID": "your-client-id",
        "DEPUTY_OAUTH_CLIENT_SECRET": "your-client-secret"
      }
    }
  }
}
```

With OAuth, run `uvx --from git+https://github.com/augbastos/deputy-mcp deputy-mcp login`
once, with the same two variables set, before starting the client.

### Other MCP clients

Run `uvx --from git+https://github.com/augbastos/deputy-mcp deputy-mcp` as a stdio
server with the `DEPUTY_*` variables from [Configuration](#configuration). The server negotiates MCP `2026-07-28` with
current clients and the handshake revisions up to `2025-11-25` with older ones.

### Docker

```bash
docker build -t deputy-mcp .
docker run -i --rm --env-file .env deputy-mcp
```

The image runs as an unprivileged user and fails closed without credentials. A container
has no keychain, so for OAuth mount a volume and point `DEPUTY_TOKEN_STORE` at it; token
and iCal modes need nothing extra.

## CLI

### Local HTTP transport

Stdio remains the default. To serve Streamable HTTP locally, run
`deputy-mcp --transport http --host 127.0.0.1 --port 8000` and connect your MCP
client to `http://127.0.0.1:8000/mcp`. An explicit `serve` subcommand also accepts
these flags. `DEPUTY_MCP_TRANSPORT`, `DEPUTY_MCP_HOST`, and `DEPUTY_MCP_PORT`
provide environment fallbacks; command-line flags win. Defaults are `stdio`,
`127.0.0.1`, and `8000`. Transport settings are read from the process environment,
not dotenv files. Startup status goes to stderr.

There is no MCP-level authentication. HTTP hosts other than `127.0.0.1`, `::1`,
and `localhost` are refused unless `--allow-remote` or
`DEPUTY_MCP_ALLOW_REMOTE=true` is set. With that override, startup warns that
anyone who can reach the port acts with the configured Deputy credentials.
Keep this listener local unless you provide appropriate access controls.

Every request has its `Host` and `Origin` headers checked (FastMCP's strict
host/origin guard), so a web page cannot reach the listener through DNS rebinding:
an unknown `Host` gets 421 and a foreign `Origin` gets 403. Loopback names and the
bind address are accepted; bind a specific interface address rather than `0.0.0.0`
when using `--allow-remote`.

### Read commands

The same client ships as a command-line tool:

```bash
deputy-mcp doctor            # check the setup and say what to fix
deputy-mcp whoami            # who the credentials belong to
deputy-mcp roster [--team]   # your roster, or everyone's with manager access
deputy-mcp next [--employee NAME_OR_ID]
deputy-mcp timesheets | who | areas
deputy-mcp login [--no-browser] | logout
```

Add `--json` for machine output. With no subcommand, `deputy-mcp` starts the MCP server.

`doctor` follows the path of a real request: settings, sign-in, Deputy's answer, and what
the account may read. It changes nothing in Deputy, prints no credential, and exits 1 when a step
fails. Run it with the same `DEPUTY_*` values the MCP client passes to the server.

## Using the client from Python

The client works on its own:

```python
import asyncio

from deputy_mcp.client import DeputyClient


async def main() -> None:
    async with DeputyClient.from_env() as deputy:
        print(await deputy.next_shift())


asyncio.run(main())
```

## Quality gates

Every pull request to `main` runs: ruff lint and format, mypy `--strict`, pytest on
Linux (Python 3.11, 3.12, 3.13) and Windows (3.11, 3.13), a branch-coverage floor,
the agent evals, a package build with `twine check`, an install-and-run of the built
wheel, a CycloneDX SBOM, a container build, `pip-audit` over the full lockfile, CodeQL,
and a gitleaks scan of the entire history. Dependabot keeps the lockfile, pinned action
SHAs and the base image current.

## Status and validation

The self-service read paths (`/me`, `/my/roster`, `/my/timesheets`, `/my/colleague`),
OAuth login and the employee-level permission degradation were validated in July 2026
against a real Deputy install using an employee account. The manager-only reads and the
write tools were exercised against a live install in October 2026, which produced the
fixes in 0.4.0. The unreleased changes were run in December 2026 with a manager's API token:
the read tools, `doctor`, setting, listing and removing unavailability, clocking in, and a
clock-out Deputy rejected as too short. What has not been run live, such as the OAuth refresh
endpoint corrected in 0.2.0 to follow Deputy's documentation, is listed in
[ROADMAP.md](../ROADMAP.md) with the planned work. Changes are listed in
[CHANGELOG.md](../CHANGELOG.md).

Deputy MCP is an independent open-source project and is not affiliated with Deputy.
