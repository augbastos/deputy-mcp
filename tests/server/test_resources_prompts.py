"""In-memory FastMCP tests for the Deputy resources and prompts.

Resources render the caller's weekly roster as markdown (mocked API); prompts are
static message templates that steer the assistant toward the right tools. Both are
driven through the real :class:`fastmcp.Client`.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client

from deputy_mcp.server import _read_helpers, create_server
from deputy_mcp.server.resources import _week_bounds

from . import tool_text

pytestmark = pytest.mark.usefixtures("config")

_THIS_WEEK = "deputy://my/roster/this-week"
_NEXT_WEEK = "deputy://my/roster/next-week"


def _wire_roster(
    router: respx.MockRouter,
    roster: dict[str, Any],
    company: dict[str, Any],
    whoami: dict[str, Any],
) -> None:
    """Mock the endpoints a weekly-roster resource reads.

    ``get_my_roster`` reads the self-service ``/my/roster`` for a current/future window
    and only falls back to the admin ``Roster/QUERY`` when the window reaches the past, so
    both are wired to the same in-window shift. Identity resolves from ``/me`` and the
    timezone from ``Company/QUERY`` (``/me`` here omits ``CompanyObject``).
    """
    router.get("/me").mock(return_value=httpx.Response(200, json=whoami))
    router.get("/my/roster").mock(return_value=httpx.Response(200, json=[roster]))
    router.post("/resource/Roster/QUERY").mock(return_value=httpx.Response(200, json=[roster]))
    router.post("/resource/Company/QUERY").mock(return_value=httpx.Response(200, json=[company]))


# --------------------------------------------------------------------------- #
# Resources
# --------------------------------------------------------------------------- #
async def test_resources_are_listed() -> None:
    server = create_server()
    async with Client(server) as client:
        uris = {str(res.uri) for res in await client.list_resources()}
    assert _THIS_WEEK in uris
    assert _NEXT_WEEK in uris


@pytest.mark.parametrize(("uri", "offset"), [(_THIS_WEEK, 0), (_NEXT_WEEK, 1)])
async def test_weekly_roster_resource_renders(
    uri: str,
    offset: int,
    deputy_api: respx.MockRouter,
    make_roster: Any,
    make_company: Any,
    make_whoami: Any,
) -> None:
    # Date the mocked shift inside the requested week so it survives the client-side
    # window filter regardless of whether the /my/roster or Roster/QUERY path is taken.
    start, _ = _week_bounds(offset)
    roster = make_roster(Date=(start + timedelta(days=1)).isoformat())
    _wire_roster(deputy_api, roster, make_company(), make_whoami())
    server = create_server()
    async with Client(server) as client:
        contents = await client.read_resource(uri)
    body = contents[0].text
    assert "My roster" in body
    assert "the workplace's local time (UTC+00:00)" in body


async def test_resource_error_is_graceful(deputy_api: respx.MockRouter) -> None:
    """A failing read degrades to an explanatory document, not an exception."""
    # get_my_roster reads /me (past-window path) or /my/roster (future path); a 401 on
    # either fails the whole read, so both are wired to reject regardless of the weekday.
    deputy_api.get("/me").mock(return_value=httpx.Response(401))
    deputy_api.get("/my/roster").mock(return_value=httpx.Response(401))
    server = create_server()
    async with Client(server) as client:
        contents = await client.read_resource(_THIS_WEEK)
    body = contents[0].text
    assert "Could not load roster" in body
    assert "401" in body


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #
async def test_prompts_are_listed() -> None:
    server = create_server()
    async with Client(server) as client:
        names = {prompt.name for prompt in await client.list_prompts()}
    assert {"summarize_my_week", "coverage_check"} <= names


async def test_summarize_my_week_prompt() -> None:
    server = create_server()
    async with Client(server) as client:
        result = await client.get_prompt("summarize_my_week", {})
    text = result.messages[0].content.text
    assert "deputy_get_my_roster" in text
    assert "deputy_get_my_timesheets" in text


async def test_coverage_check_prompt_embeds_date() -> None:
    server = create_server()
    async with Client(server) as client:
        result = await client.get_prompt("coverage_check", {"date": "2026-07-20"})
    text = result.messages[0].content.text
    assert "2026-07-20" in text
    assert "deputy_get_team_roster" in text
    assert "deputy_search_shifts" in text


# --------------------------------------------------------------------------- #
# What an employee account cannot see is said, not shown as "no shifts"
# --------------------------------------------------------------------------- #
async def test_employee_is_told_that_past_shifts_are_not_available(
    deputy_api: respx.MockRouter, make_whoami: Any
) -> None:
    deputy_api.get("/me").mock(return_value=httpx.Response(200, json=make_whoami()))
    deputy_api.get("/my/roster").mock(return_value=httpx.Response(200, json=[]))
    deputy_api.post(path__regex=r"/QUERY$").mock(return_value=httpx.Response(403))
    today = date.today()
    past = {"start_date": str(today - timedelta(days=7)), "end_date": str(today)}
    async with Client(create_server()) as client:
        upcoming = tool_text(await client.call_tool("deputy_get_my_roster", {}))
        text = tool_text(await client.call_tool("deputy_get_my_roster", past))
    note = "only returns upcoming shifts"
    assert note in text
    assert note not in upcoming


async def test_an_empty_today_says_that_an_ended_shift_is_not_listed(
    deputy_api: respx.MockRouter, make_roster: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEPUTY_CACHE_TTL", "0")
    today = date.today()
    shifts = [make_roster(Date=f"{today + timedelta(days=1)}T00:00:00+00:00")]
    deputy_api.get("/me").mock(return_value=httpx.Response(403))  # the timezone lookup
    deputy_api.post(path__regex=r"/QUERY$").mock(return_value=httpx.Response(403))
    deputy_api.get("/my/roster").mock(side_effect=lambda _: httpx.Response(200, json=shifts))
    async with Client(create_server()) as client:
        without_today = tool_text(await client.call_tool("deputy_get_my_roster", {}))
        ahead = {"start_date": str(today + timedelta(days=1))}
        tomorrow = tool_text(await client.call_tool("deputy_get_my_roster", ahead))
        shifts.append(make_roster(Date=f"{today}T00:00:00+00:00"))
        with_today = tool_text(await client.call_tool("deputy_get_my_roster", {}))
    note = "already ended today is not listed"
    assert note in without_today
    assert note not in tomorrow
    assert note not in with_today


def test_default_dates_follow_the_calendar_of_the_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Monday morning in Sydney is still Sunday in UTC; "this week" must be the new one.
    class _Monday(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 12, 21)

    monkeypatch.setattr(_read_helpers, "date", _Monday)
    assert _read_helpers.today() == date(2026, 12, 21)
    assert _week_bounds(0) == (date(2026, 12, 21), date(2026, 12, 27))
