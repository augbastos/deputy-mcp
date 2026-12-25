# Changelog

All notable changes to Deputy MCP. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/) (pre-1.0: a minor version may break).

## [Unreleased]

## [0.5.0] — 2026-12-26

Found by an audit of the whole project, then by running it against a live install with a
manager's API token. What that run left out is listed in the [roadmap](ROADMAP.md) and is
covered by automated tests only.

### Changed

- `deputy_set_unavailability` needs a UTC offset on both times
  (`2026-07-20T09:00:00+01:00`). A time without one was stored as UTC, so the wrong hours
  were blocked anywhere outside UTC, and mixing the two forms failed without a reason.
- `deputy_clock_in` refuses to start a second timesheet and says since when you are clocked
  in. Nothing stopped a repeated request from starting another.
- `deputy_clock_in` no longer picks an area for an employee from their upcoming shifts; it
  asks for one unless the install's area list shows there is only one.
- "Today" and "this week" follow the date of the machine running the server, not UTC. In
  Sydney on a Monday morning, "this week" was last week.
- JSON answers no longer include `_DPMetaData`, where Deputy attaches the profile and photo
  link of the employee and of whoever created the record.
- A team roster of 2000 shifts or more is refused with advice to narrow it. It was cut at
  2000 without saying so.
- A `.env` picked up from the working directory can no longer expand `${OTHER_VARIABLE}`.

### Fixed

Actions:

- Claiming an open shift could overwrite a colleague: the check after your confirmation
  used a copy up to 30 seconds old. It now asks Deputy again, and so does clock-out.
- A clock-in or other action that times out now says it may still have been applied, and
  the next read is fresh, so checking before a retry shows the truth.
- An action Deputy accepted with an answer that cannot be read says it may have applied.
- Clocking out of a timesheet shorter than Deputy's minimum (15 minutes on the install
  tested) says that you are off the clock and that Deputy may not have kept it.
- `deputy_login` as another account now takes effect at once. The server kept answering as
  the previous person, and could clock that person in.
- `deputy_set_unavailability` refuses `COUNT`, `UNTIL` and any other key it does not send.
  They were dropped, and the block repeated without an end.

Answers that were wrong or incomplete:

- A redirect, a maintenance page or a page that is not a calendar is reported as an error,
  not as "no shifts".
- The last day of a range was dropped when Deputy sends dates in its documented long form.
- An employee asking for past shifts is told Deputy only returns upcoming ones, in the
  markdown answers and on the command line.
- `deputy_who_is_working` finds people who have since clocked out when asked about the
  past, and lists only the schedule for the future.
- "Total worked" leaves out discarded timesheets and leave, which are now marked.
- A running timesheet was shown with an end one hour after the start and 1.00 hours of
  work, which Deputy fills in before anyone clocks out. It now has no end and no total.
- Employee lookup named an unrelated area as the person's location when the ids matched.
- Areas and employees whose record has no active flag were shown as inactive.
- One unreadable record is reported by field name, without the values it holds.
- An empty answer about today says that a shift which already ended is not listed.
- iCal mode: cancelled shifts are skipped, an event that names its timezone shows local
  times, one given in UTC falls on this machine's date, `webcal://` links work, and the
  prompts that need other tools are gone.

Setup and command line:

- Browser sign-in could hang when the browser opened a spare connection. The link is
  printed when no browser opens, and a second sign-in on a busy port is refused on Windows.
- `deputy-mcp logout` was undone by a server left open, which stored the sign-in again. That
  server now stops when its access token expires (up to a day), or when you close it.
- `deputy-mcp logout` without the client id said there was nothing to remove while the
  sign-in stayed in the keychain. It now asks for the client id.
- Two programs sharing one sign-in: the one left idle for a day uses the token the other
  stored instead of asking you to sign in again.
- The help shown when nothing is configured lost a word to the secret filter.
- `DEPUTY_BASE_URL` can be pasted from the browser, page path included.
- A `DEPUTY_ENV_FILE` that is not UTF-8 is a clear error.
- An API token copied with a line break is refused. The error used to show its second half.
- Redirected output on Windows no longer crashes on names its code page lacks.
- `roster --area` without `--team` is refused; the filter was ignored.
- `--team`, `who` and `next --employee` show area names when Deputy sends them.

### Added

- `deputy_get_my_unavailability` lists the times you marked as unavailable, and
  `deputy_remove_unavailability` removes one after you confirm it. Deputy removes the
  coming dates of a repeating block together, so the question says so.
- `deputy-mcp doctor` checks the setup step by step and marks what to fix.
- Open shifts show their shift id, which `deputy_claim_open_shift` needs, and
  `deputy_search_shifts` with `open_only` starts today unless you give a date.

## [0.4.2] — 2026-10-21

### Fixed

- Times were shown in UTC, an hour off for Irish summer time. Deputy exposes no install
  timezone, but every shift, timesheet and unavailability carries its own local offset;
  times now use it, DST changes included, with UTC only as a labelled fallback. Checked
  against a live install's app.
- `deputy_whoami` no longer reports "UTC" as the timezone when Deputy does not expose one.

## [0.4.1] — 2026-10-21

Found by installing the desktop bundle in Claude Desktop.

### Fixed

- The bundle failed to start unless every optional setting was filled: Claude Desktop
  passes a blank setting as the literal `${user_config.…}` text, which was read as a value.
- OAuth tokens are now kept per OAuth client in the keychain. Before, every client shared
  one entry, so a second install (for example a test account in the desktop bundle) read
  and could overwrite the first one's token. **Existing OAuth users sign in once again.**
- The sign-in result page no longer assumes a terminal.

### Changed

- README: create the OAuth app at once.deputy.com (an install-only app fails with
  `invalid_client`), and install the bundle by dragging it onto Settings → Extensions.

## [0.4.0] — 2026-10-21

Every manager and write tool was exercised against a live Deputy install; this release
fixes what that run found.

### Removed — breaking

- `deputy_request_shift_swap`. Deputy's public API exposes `RosterSwap` as read-only (no
  create endpoint), so the tool could never succeed; shift swaps stay in the Deputy app.

### Fixed

- `deputy_who_is_working` listed nobody as rostered on real installs: Deputy returns
  `Open` as null on ordinary shifts, and the `Open != true` filter dropped them.
- `deputy_claim_open_shift` assigned the shift but left it unpublished, so it vanished
  from the employee's roster; the shift's published state is now kept.

## [0.3.1] — 2026-10-21

### Added

- `deputy_login` tool (OAuth mode only): signs in from inside an MCP client by opening
  the browser, so the desktop bundle no longer needs a terminal for `deputy-mcp login`.

### Changed

- "Not signed in" and failed-refresh errors point to `deputy_login` as well as the CLI.

## [0.3.0] — 2026-10-21

### Added

- Opt-in local Streamable HTTP transport with `--transport http`, host/port flags,
  and `DEPUTY_MCP_*` environment fallbacks. Non-loopback binds require an explicit
  remote-access override and warn that MCP access has no authentication.
- Tag-triggered builds, PyPI Trusted Publishing, MCP Registry publishing and MCPB
  release bundles. Publication requires the repository's release configuration.
- A desktop bundle manifest with optional credentials and writes disabled by default.
- PyPI install commands and Codex CLI setup instructions.

### Changed

- Canonical repository URLs use `augbastos/deputy-mcp`.

## [0.2.0] — unreleased

### Changed — breaking

- **FastMCP 4 and MCP Python SDK 2.** The server speaks MCP `2026-07-28` with current
  clients and the handshake revisions up to `2025-11-25` with older ones. Requires
  `pydantic>=2.12`.
- **OAuth tokens move to the OS keychain** (Windows Credential Manager, macOS Keychain,
  Secret Service). An existing `~/.deputy-mcp/token.json` is migrated on first use and
  deleted. Set `DEPUTY_TOKEN_STORE` to keep using a plaintext file.
- **`deputy_whoami` JSON is a curated summary** (`name`, `employee_id`, `company_name`,
  `timezone`, `clocked_in`, `calendar_feed_available`) instead of the raw `/me` record,
  and no longer includes the calendar-feed link.
- **Employee JSON is projected** to id, names, active flag, location and role, including
  the employee joined onto rosters and timesheets.

### Added

- Human confirmation, through MCP elicitation, before `deputy_claim_open_shift` assigns a
  shift.
- Central redaction of error text shown to models and printed by the CLI.
- Deterministic agent-interface evals (`pytest -m evals`).
- CI: Windows on Python 3.11 and 3.13, coverage floor, `pip-audit`, CodeQL, gitleaks,
  package and container checks, SBOM, Dependabot.
- `SECURITY.md`, this changelog, human-readable tool titles.

### Fixed

- **OAuth refresh** now calls the user's install (`/oauth/access_token`) with the
  redirect URI, as Deputy documents; it previously posted to the code-exchange endpoint on
  `once.deputy.com`. Not yet re-validated against a live install.
- A token loaded from the keychain or token file is checked against the `*.deputy.com`
  allowlist before use; previously a tampered store could redirect the bearer token.
- A plain `http://` Deputy base URL or OAuth install is refused, so the bearer token is
  never sent unencrypted (unless `DEPUTY_ALLOW_CUSTOM_HOST` is set, e.g. for a local mock).
- In iCal mode, tool descriptions no longer point the model at tools that only exist with
  an API token.
- A login performed while the server runs takes effect without a restart, and a token
  already rotated by another process is adopted instead of refreshed twice. The keychain
  is read in a worker thread, not on the event loop.
- Redaction examines only the head of an error body, so a hostile multi-megabyte body
  can no longer stall the server.
- `deputy-mcp next --employee NAME` no longer picks the first of several matching
  employees.
- Your own shifts read "You" in API mode, as they already did in iCal mode.
- Self-service roster reads no longer make an admin-only area lookup first.
- The server no longer prints FastMCP's banner, which also made an update check to PyPI
  on every start.
- The source distribution contains only the project, not files from the working tree.

## [0.1.0]

First public version: 11 read tools and 5 opt-in write tools over Deputy's API; API
token, OAuth and iCal-feed authentication; standalone async client and CLI.
