# Roadmap

What Deputy MCP may do next. Nothing here ships today; for current behaviour see the
[README](README.md), and for what changed between versions see the
[CHANGELOG](CHANGELOG.md). An item moves out of this file when it ships.

## Validation gaps to close first

The self-service reads, OAuth login, employee-level permission handling, manager reads
and write tools had been exercised against a live Deputy install as of 0.4.x, and most of
the unreleased changes in December 2026 with a manager's API token. These have not:

- **The unreleased changes to claiming a shift, browser sign-in and calendar feeds.**
- **The unreleased changes with a plain employee's access,** and a clock-out long enough for
  Deputy to keep the timesheet.
- **Removing a repeating unavailability block that has past dates.** Deputy removes every
  coming date together; what it does to the past ones was not seen.
- **OAuth refresh.** 0.2.0 moved refreshes to the install-scoped token endpoint Deputy
  documents. The next live run should confirm a full 24-hour refresh and rotation cycle.
- **Rate limits and error bodies.** Deputy documents neither. Retry and backoff are
  conservative defaults, and error bodies are treated as untrusted text, until a live
  install shows real throttling behaviour.

## Manager workflows with confirmation

Approving timesheets would turn the server into something a shift manager can run
their day from. These act on other people's pay, so they would reuse the elicitation
gate that open-shift claims already use, sit behind a second opt-in on top of
`DEPUTY_ALLOW_WRITES`, and show
exactly which timesheets a confirmation covers.

Shift swaps stay in the Deputy app: the public API exposes RosterSwap as read-only,
with no swap-create endpoint.

## Change notifications

Every read today is pull-based. Deputy can send webhooks on roster and timesheet
changes; a small, separate receiver could turn "your Saturday shift moved" into an MCP
notification or a recent-changes resource. It needs an inbound public URL and webhook
signature verification, so it would not live in the stdio server.

## Several installs in one server

One process serves one Deputy install. People working across franchises or client
businesses would benefit from named installs selected per call. OAuth already returns
each install's endpoint, so the work is mostly a keyed client pool and a per-install
entry in the token store.

## Remote deployment

stdio and local HTTP serve one person on one machine. A remote deployment would put MCP
authorization in front of the HTTP transport, so that the Deputy OAuth token never
reaches the MCP client. FastMCP 4 provides it; the open questions are hosting and
per-user token isolation.
