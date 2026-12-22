"""Setup checks behind ``deputy-mcp doctor``.

Walks the path a real request takes (settings, sign-in, Deputy's answer, what this account
may read) and stops at a step that blocks the rest, so what is marked ``fail`` is what to
fix. Changes nothing in Deputy, and no credential is ever part of a result.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Literal, NamedTuple

from deputy_mcp.client import DeputyClient
from deputy_mcp.client.errors import DeputyConfigError, DeputyError, DeputyPermissionError
from deputy_mcp.client.whoami import employee_id_from_whoami, whoami_display_name
from deputy_mcp.config import DeputyConfig
from deputy_mcp.sanitize import redact
from deputy_mcp.token_store import resolve_token_store

__all__ = ["Check", "run_checks"]

#: How far ahead the roster checks look.
_LOOKAHEAD = timedelta(days=7)

_MODES = {
    "static": "API token",
    "oauth": "employee sign-in (OAuth)",
    "ical": "calendar feed (your own roster only, read-only)",
}


class Check(NamedTuple):
    """One line of the report. ``info`` states a fact that is not a fault."""

    name: str
    status: Literal["ok", "fail", "info"]
    detail: str


def _failed(name: str, exc: DeputyError) -> Check:
    return Check(name, "fail", redact(str(exc)))


async def run_checks() -> list[Check]:
    """Run every check that the previous ones make possible, in order."""
    try:
        config = DeputyConfig.from_env()
    except DeputyConfigError as exc:
        return [_failed("Settings", exc)]
    checks = [Check("Settings", "ok", f"Access mode: {_MODES[config.auth_kind]}.")]
    if config.auth_kind == "static" and config.oauth_client_id:
        checks.append(
            Check(
                "Settings",
                "info",
                "DEPUTY_API_TOKEN is set, so the DEPUTY_OAUTH_* settings are ignored.",
            )
        )
    if config.auth_kind == "oauth":
        signed_in = _check_sign_in(config)
        checks.append(signed_in)
        if signed_in.status == "fail":
            return checks
    async with DeputyClient(config) as client:
        checks += await (_check_feed(client) if client.mode == "ical" else _check_api(client))
    return checks


def _check_sign_in(config: DeputyConfig) -> Check:
    """Is there a stored OAuth token? (An expired one is refreshed on first use.)"""
    store = resolve_token_store(config.token_store_path, config.oauth_client_id)
    try:
        tokens = store.load()
    except DeputyError as exc:
        return _failed("Sign-in", exc)
    if tokens is None:
        return Check("Sign-in", "fail", "Not signed in yet. Run 'deputy-mcp login'.")
    return Check("Sign-in", "ok", f"Signed in to {tokens.base_url}.")


async def _check_feed(client: DeputyClient) -> list[Check]:
    today = date.today()
    try:
        shifts = await client.get_my_roster(today, today + _LOOKAHEAD)
    except DeputyError as exc:
        return [_failed("Calendar feed", exc)]
    return [Check("Calendar feed", "ok", f"{len(shifts)} shift(s) in the next 7 days.")]


async def _check_api(client: DeputyClient) -> list[Check]:
    today = date.today()
    try:
        who = await client.whoami()
        name = whoami_display_name(who) or "an unnamed user"
        checks = [Check("Connection", "ok", f"Deputy answers. This account is {name}.")]
    except DeputyError as exc:
        return [_failed("Connection", exc)]
    try:
        employee_id_from_whoami(who)
        shifts = await client.get_my_roster(today, today + _LOOKAHEAD)
        checks.append(Check("Your data", "ok", f"{len(shifts)} shift(s) in the next 7 days."))
    except DeputyError as exc:
        checks.append(_failed("Your data", exc))
    try:
        await client.get_team_roster(today, today)
        checks.append(Check("Team data", "ok", "This account can read the team's roster."))
    except DeputyPermissionError:
        checks.append(
            Check("Team data", "info", "Needs manager access in Deputy; this account has none.")
        )
    except DeputyError as exc:
        checks.append(_failed("Team data", exc))
    if client.config.allow_writes:
        checks.append(Check("Actions", "info", "On: an assistant can change data in Deputy."))
    else:
        checks.append(
            Check(
                "Actions",
                "info",
                "Off (read-only). To allow them, set DEPUTY_ALLOW_WRITES=true in the "
                "environment or in the file named by DEPUTY_ENV_FILE; a .env in the working "
                "folder cannot turn them on.",
            )
        )
    return checks
