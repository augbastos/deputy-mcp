"""Client write-method tests: the write gate, exact documented payloads, cache
invalidation and adversarial permission/edge cases of Deputy's write endpoints.

Coverage spans (1) every write raising :class:`DeputyWritesDisabledError` before any
HTTP call when ``DEPUTY_ALLOW_WRITES`` is false, (2) the paths that do NOT resolve the
caller's employee id (``clock_out`` with an explicit timesheet id, input validation),
and (3) the employee-id-resolving paths (claim/unavail/clock-in), each asserting
its documented payload, cache invalidation, and 403 -> :class:`DeputyPermissionError`
mapping. The caller's own ``Employee.Id`` is resolved via ``own_employee_id()`` (the
whoami-derived cache on :class:`DeputyClient`).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from deputy_mcp.client import (
    DeputyClient,
    DeputyConfig,
    DeputyError,
    DeputyPermissionError,
    DeputyWritesDisabledError,
)
from deputy_mcp.client.writes import _parse_recurrence

PayloadFactory = Callable[..., dict[str, Any]]
ConfigFactory = Callable[..., DeputyConfig]


@pytest.fixture
async def write_client(make_config: ConfigFactory) -> AsyncIterator[DeputyClient]:
    """A writes-ENABLED client for the fictional install."""
    instance = DeputyClient(make_config(allow_writes=True))
    try:
        yield instance
    finally:
        await instance.aclose()


@pytest.fixture
async def disabled_client(make_config: ConfigFactory) -> AsyncIterator[DeputyClient]:
    """A writes-DISABLED client (the safe default)."""
    instance = DeputyClient(make_config(allow_writes=False))
    try:
        yield instance
    finally:
        await instance.aclose()


def _posted_body(route: respx.Route) -> Any:
    """Return the JSON body of the most recent request captured by ``route``."""
    return json.loads(route.calls.last.request.content)


def _mock_whoami(deputy_api: respx.MockRouter, make_whoami: PayloadFactory) -> None:
    """Wire the ``/api/v1/me`` probe used to resolve the caller's own employee id."""
    deputy_api.get("/me").mock(return_value=httpx.Response(200, json=make_whoami()))


# -- the write gate (green: raises before any HTTP call) ---------------------


async def test_claim_open_shift_gated_when_writes_disabled(
    disabled_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    with pytest.raises(DeputyWritesDisabledError) as exc:
        await disabled_client.claim_open_shift(9001)
    assert exc.value.hint is not None  # tells the user how to enable writes
    assert not deputy_api.calls  # gate short-circuits before touching the network


async def test_set_unavailability_gated_when_writes_disabled(
    disabled_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    with pytest.raises(DeputyWritesDisabledError):
        await disabled_client.set_unavailability(
            datetime(2025, 1, 6, 9, 0, tzinfo=UTC),
            datetime(2025, 1, 6, 17, 0, tzinfo=UTC),
        )
    assert not deputy_api.calls


async def test_clock_in_gated_when_writes_disabled(
    disabled_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    with pytest.raises(DeputyWritesDisabledError):
        await disabled_client.clock_in(opunit_id=11)
    assert not deputy_api.calls


async def test_clock_out_gated_when_writes_disabled(
    disabled_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    with pytest.raises(DeputyWritesDisabledError):
        await disabled_client.clock_out(timesheet_id=7001)
    assert not deputy_api.calls


# -- clock_out with an explicit id (green: no employee-id resolution) ---------


async def test_clock_out_explicit_payload(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_timesheet: PayloadFactory,
) -> None:
    route = deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(200, json=make_timesheet(Id=7001, IsInProgress=False))
    )
    result = await write_client.clock_out(timesheet_id=7001, mealbreak_minutes=30)
    assert result.Id == 7001
    assert _posted_body(route) == {"intTimesheetId": 7001, "intMealbreakMinute": 30}


async def test_clock_out_explicit_without_mealbreak(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_timesheet: PayloadFactory,
) -> None:
    route = deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(200, json=make_timesheet(Id=7001))
    )
    await write_client.clock_out(timesheet_id=7001)
    assert _posted_body(route) == {"intTimesheetId": 7001}


async def test_clock_out_negative_mealbreak_rejected(
    write_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    with pytest.raises(DeputyError) as exc:
        await write_client.clock_out(timesheet_id=7001, mealbreak_minutes=-5)
    assert "negative" in str(exc.value).lower()
    assert not deputy_api.calls  # validated before any request


async def test_clock_out_invalidates_cache(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_timesheet: PayloadFactory,
) -> None:
    deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(200, json=make_timesheet(Id=7001))
    )
    # Prime the read cache with a sentinel entry; a successful write must clear it.
    write_client._http._cache["sentinel"] = (time.monotonic(), {"stale": True})
    await write_client.clock_out(timesheet_id=7001)
    assert write_client._http._cache == {}


async def test_clock_out_403_maps_to_permission_error(
    write_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(403, text="You are not allowed to edit this timesheet")
    )
    with pytest.raises(DeputyPermissionError) as exc:
        await write_client.clock_out(timesheet_id=7001)
    assert exc.value.status_code == 403
    assert exc.value.hint is not None  # actionable guidance, not a bare traceback


# -- set_unavailability input validation (green: before employee-id lookup) --


async def test_set_unavailability_end_before_start_rejected(
    write_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    start = datetime(2025, 1, 6, 17, 0, tzinfo=UTC)
    end = datetime(2025, 1, 6, 9, 0, tzinfo=UTC)
    with pytest.raises(DeputyError) as exc:
        await write_client.set_unavailability(start, end)
    assert "after start" in str(exc.value).lower()
    assert not deputy_api.calls


# -- recurrence payload builder (green: tested directly) ---------------------


def test_parse_recurrence_weekly() -> None:
    assert _parse_recurrence("FREQ=WEEKLY;INTERVAL=1;BYDAY=MO") == {
        "FREQ": "WEEKLY",
        "INTERVAL": 1,
        "BYDAY": "MO",
    }


def test_parse_recurrence_monthly_bymonthday() -> None:
    assert _parse_recurrence("FREQ=MONTHLY;BYMONTHDAY=6") == {
        "FREQ": "MONTHLY",
        "INTERVAL": 1,
        "BYMONTHDAY": 6,
    }


@pytest.mark.parametrize(
    "repeat",
    [
        "INTERVAL=1",  # no FREQ
        "FREQ=YEARLY",  # unsupported FREQ
        "FREQ=WEEKLY;INTERVAL=zero",  # non-integer interval
        "FREQ=WEEKLY;BYDAY=XX",  # invalid day token
        "FREQ=MONTHLY;BYMONTHDAY=40",  # out-of-range day
        "no-equals-token",  # malformed token
        "FREQ=WEEKLY;BYDAY=MO;COUNT=4",  # an end we do not send would be a block without end
        "FREQ=WEEKLY;BYDAY=MO;UNTIL=20270131T000000Z",
        "FREQ=WEEKLY;BYDAYS=MO",  # a typo would silently drop the day
    ],
)
def test_parse_recurrence_malformed_rejected(repeat: str) -> None:
    with pytest.raises(DeputyError):
        _parse_recurrence(repeat)


# -- write payloads that resolve the caller's own employee id ----------------
# Each mocks WhoAmI (own_employee_id -> 101) and asserts the documented body.


@pytest.mark.parametrize("published", [True, False, None])
async def test_claim_open_shift_payload_preserves_time_area_and_publication(
    published: bool | None,
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_roster: PayloadFactory,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    # The shift is read first; its StartTime/EndTime/OperationalUnit must be echoed
    # back on the update so a full upsert cannot blank them.
    deputy_api.get("/resource/Roster/9001").mock(
        return_value=httpx.Response(
            200,
            json=make_roster(
                Id=9001,
                Open=True,
                Published=published,
                Employee=0,
                StartTime=1609459200,
                EndTime=1609488000,
                OperationalUnit=11,
            ),
        )
    )
    route = deputy_api.post("/supervise/roster").mock(return_value=httpx.Response(200))
    await write_client.claim_open_shift(9001)
    expected = {
        "intRosterId": 9001,
        "intRosterEmployee": 101,
        "blnOpen": 0,
        "intStartTimestamp": 1609459200,
        "intEndTimestamp": 1609488000,
        "intOpunitId": 11,
    }
    if published:
        expected["blnPublish"] = 1
    assert _posted_body(route) == expected


async def test_claim_open_shift_refuses_non_open_shift(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_roster: PayloadFactory,
) -> None:
    # An already-assigned (not open) shift must not be silently overwritten -- that
    # would clobber a colleague, contradicting destructiveHint=false.
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.get("/resource/Roster/9001").mock(
        return_value=httpx.Response(200, json=make_roster(Id=9001, Open=False, Employee=102))
    )
    update_route = deputy_api.post("/supervise/roster").mock(return_value=httpx.Response(200))
    with pytest.raises(DeputyError) as exc:
        await write_client.claim_open_shift(9001)
    assert "not an open shift" in str(exc.value).lower()
    assert not update_route.called  # never touched the roster


async def test_claim_open_shift_403_maps_to_permission_error(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_roster: PayloadFactory,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.get("/resource/Roster/9001").mock(
        return_value=httpx.Response(200, json=make_roster(Id=9001, Open=True, Employee=0))
    )
    deputy_api.post("/supervise/roster").mock(return_value=httpx.Response(403))
    with pytest.raises(DeputyPermissionError):
        await write_client.claim_open_shift(9001)


async def test_set_unavailability_payload(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    route = deputy_api.post("/supervise/unavail").mock(
        return_value=httpx.Response(200, json={"Id": 88, "Type": 1})
    )
    start = datetime(2025, 1, 6, 9, 0, tzinfo=UTC)
    end = datetime(2025, 1, 6, 17, 0, tzinfo=UTC)
    unavail = await write_client.set_unavailability(
        start, end, reason="Holiday", repeat="FREQ=WEEKLY;INTERVAL=1;BYDAY=MO"
    )
    assert unavail.Id == 88
    assert _posted_body(route) == {
        "blnSubmitSuperUnavail": True,
        "intAssignedEmployeeId": 101,
        "start": {"timestamp": str(int(start.timestamp()))},
        "end": {"timestamp": str(int(end.timestamp()))},
        "strComment": "Holiday",
        "recurrence": {"FREQ": "WEEKLY", "INTERVAL": 1, "BYDAY": "MO"},
    }


async def test_clock_in_payload_with_area_and_roster(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_timesheet: PayloadFactory,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    route = deputy_api.post("/supervise/timesheet/start").mock(
        return_value=httpx.Response(
            200, json=make_timesheet(Id=7100, EndTime=None, IsInProgress=True)
        )
    )
    result = await write_client.clock_in(opunit_id=11, roster_id=9001)
    assert result.Id == 7100
    assert _posted_body(route) == {
        "intEmployeeId": 101,
        "intOpunitId": 11,
        "intRosterId": 9001,
    }


async def test_clock_in_auto_resolves_single_area(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_operational_unit: PayloadFactory,
    make_timesheet: PayloadFactory,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.post("/resource/OperationalUnit/QUERY").mock(
        return_value=httpx.Response(200, json=[make_operational_unit(Id=11)])
    )
    route = deputy_api.post("/supervise/timesheet/start").mock(
        return_value=httpx.Response(
            200, json=make_timesheet(Id=7101, EndTime=None, IsInProgress=True)
        )
    )
    await write_client.clock_in()
    assert _posted_body(route) == {"intEmployeeId": 101, "intOpunitId": 11}


async def test_clock_in_ambiguous_area_rejected(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_operational_unit: PayloadFactory,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.post("/resource/OperationalUnit/QUERY").mock(
        return_value=httpx.Response(
            200,
            json=[make_operational_unit(Id=11), make_operational_unit(Id=12)],
        )
    )
    with pytest.raises(DeputyError):
        await write_client.clock_in()


async def test_clock_out_finds_in_progress_timesheet(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_timesheet: PayloadFactory,
) -> None:
    # The in-progress timesheet is read from /me's InProgressTS (reachable by any employee
    # token), not the admin Timesheet/QUERY that 403s for a shift worker.
    deputy_api.get("/me").mock(
        return_value=httpx.Response(200, json=make_whoami(InProgressTS=7200))
    )
    end_route = deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(200, json=make_timesheet(Id=7200))
    )
    result = await write_client.clock_out()
    assert result.Id == 7200
    assert _posted_body(end_route) == {"intTimesheetId": 7200}


async def test_clock_out_no_in_progress_timesheet_errors(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
) -> None:
    # /me carries no InProgressTS -> the caller is not clocked in -> actionable error.
    deputy_api.get("/me").mock(return_value=httpx.Response(200, json=make_whoami()))
    with pytest.raises(DeputyError) as exc:
        await write_client.clock_out()
    assert "in-progress" in str(exc.value).lower()


async def test_claim_rechecks_the_shift_instead_of_trusting_the_cache(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_roster: PayloadFactory,
) -> None:
    # The preview reads the shift while it is open; a colleague takes it before the claim.
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.get("/resource/Roster/9001").mock(
        side_effect=[
            httpx.Response(200, json=make_roster(Id=9001, Open=True, Employee=0)),
            httpx.Response(200, json=make_roster(Id=9001, Open=False, Employee=102)),
        ]
    )
    claim = deputy_api.post("/supervise/roster").mock(return_value=httpx.Response(200))
    await write_client.get_open_shift(9001)
    with pytest.raises(DeputyError, match="not an open shift"):
        await write_client.claim_open_shift(9001)
    assert claim.call_count == 0


async def test_clock_out_sees_a_clock_in_made_elsewhere_moments_ago(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_timesheet: PayloadFactory,
) -> None:
    deputy_api.get("/me").mock(
        side_effect=[
            httpx.Response(200, json=make_whoami(InProgressTS=None)),
            httpx.Response(200, json=make_whoami(InProgressTS=8001)),
        ]
    )
    end = deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(200, json=make_timesheet(Id=8001))
    )
    await write_client.whoami()  # cached: not clocked in
    await write_client.clock_out()
    assert _posted_body(end) == {"intTimesheetId": 8001}


async def test_set_unavailability_compares_mixed_naive_and_aware_times(
    write_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    aware = datetime(2026, 7, 20, 9, 0, tzinfo=UTC)
    with pytest.raises(DeputyError, match="after start"):
        await write_client.set_unavailability(aware, datetime(2026, 7, 20, 8, 0))


async def test_clock_in_never_guesses_the_area_from_an_employees_own_shifts(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_roster: PayloadFactory,
) -> None:
    # An employee cannot list the install's areas; one upcoming shift is not proof that
    # its area is the only one, so the caller has to name it.
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.post("/resource/OperationalUnit/QUERY").mock(return_value=httpx.Response(403))
    deputy_api.get("/my/roster").mock(return_value=httpx.Response(200, json=[make_roster()]))
    start = deputy_api.post("/supervise/timesheet/start")
    with pytest.raises(DeputyError, match="which area"):
        await write_client.clock_in()
    assert start.call_count == 0


@pytest.mark.parametrize("record", [{"Id": {"x": 1}}, None, []])
async def test_accepted_write_with_an_unreadable_answer_says_it_may_have_applied(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    record: Any,
) -> None:
    _mock_whoami(deputy_api, make_whoami)
    deputy_api.post("/supervise/timesheet/start").mock(
        return_value=httpx.Response(200, json=record)
    )
    with pytest.raises(DeputyError) as exc:
        await write_client.clock_in(opunit_id=11)
    assert "may still have applied" in (exc.value.hint or "")


async def test_a_read_in_flight_during_a_write_is_not_cached(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_timesheet: PayloadFactory,
) -> None:
    release = asyncio.Event()

    async def slow_then_fresh(_request: httpx.Request) -> httpx.Response:
        if not release.is_set():
            await release.wait()
            return httpx.Response(200, json=make_whoami(InProgressTS=7001))
        return httpx.Response(200, json=make_whoami(InProgressTS=None))

    deputy_api.get("/me").mock(side_effect=slow_then_fresh)
    deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(200, json=make_timesheet(Id=7001))
    )
    stale = asyncio.create_task(write_client.whoami())
    await asyncio.sleep(0)
    await write_client.clock_out(timesheet_id=7001)
    release.set()
    await stale
    assert (await write_client.whoami()).model_extra["InProgressTS"] is None


# -- a second clock-in is refused --------------------------------------------


@pytest.mark.parametrize(
    ("started", "since"),
    [
        ({"StartTimeLocalized": "2021-01-01T09:02:00+00:00"}, " since 2021-01-01 09:02 (time"),
        ({"StartTimeLocalized": None, "StartTime": 1609491600}, " since 2021-01-01 09:00 UTC ("),
        (None, "clocked in (timesheet 7001)"),
    ],
)
async def test_clock_in_when_already_clocked_in_starts_nothing(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_timesheet: PayloadFactory,
    started: dict[str, Any] | None,
    since: str,
) -> None:
    deputy_api.get("/me").mock(
        side_effect=[
            httpx.Response(200, json=make_whoami(InProgressTS=None)),
            httpx.Response(200, json=make_whoami(InProgressTS=7001)),
        ]
    )
    deputy_api.get("/my/timesheets").mock(
        return_value=httpx.Response(403)
        if started is None
        else httpx.Response(200, json=[make_timesheet(Id=7001, EndTime=None, **started)])
    )
    start = deputy_api.post("/supervise/timesheet/start")
    await write_client.whoami()  # cached before they clocked in on another device
    with pytest.raises(DeputyError, match="already clocked in") as exc:
        await write_client.clock_in(opunit_id=11)
    assert since in exc.value.message
    assert not start.called


# -- removing unavailability -------------------------------------------------


def _mock_blocks(deputy_api: respx.MockRouter, *answers: list[dict[str, Any]]) -> None:
    """Wire the caller's unavailability list, one answer per read."""
    deputy_api.get(path__regex=r"/my/unavail/[\d-]+/[\d-]+$").mock(
        side_effect=[httpx.Response(200, json=answer) for answer in answers]
    )


async def test_remove_unavailability_gated_when_writes_disabled(
    disabled_client: DeputyClient, deputy_api: respx.MockRouter
) -> None:
    with pytest.raises(DeputyWritesDisabledError):
        await disabled_client.remove_unavailability(242)
    assert not deputy_api.calls


async def test_remove_unavailability_reports_the_dates_left_in_the_series(
    write_client: DeputyClient, deputy_api: respx.MockRouter, make_unavailability: PayloadFactory
) -> None:
    # 241 is over and 240 is the block's own record: neither is a date still blocked.
    later = 4_100_000_000
    series = [
        make_unavailability(Id=n, Type=kind, Schedule=55, EndTime=end)
        for n, kind, end in ((242, 2, later), (240, 1, later), (241, 2, 1), (243, 2, later))
    ]
    other = make_unavailability(Id=300)
    _mock_blocks(deputy_api, [*series, other], [*series[1:], other])
    delete = deputy_api.delete("/my/unavail/242").mock(return_value=httpx.Response(200, text=""))
    left = await write_client.remove_unavailability(242)
    assert [block.Id for block in left] == [243]
    assert delete.call_count == 1


async def test_remove_one_off_unavailability_leaves_no_series(
    write_client: DeputyClient, deputy_api: respx.MockRouter, make_unavailability: PayloadFactory
) -> None:
    # Unrelated one-off blocks share Schedule 0, which is not a series.
    _mock_blocks(
        deputy_api,
        [make_unavailability(), make_unavailability(Id=300)],
        [make_unavailability(Id=300)],
    )
    deputy_api.delete("/my/unavail/242").mock(return_value=httpx.Response(200, json={}))
    assert await write_client.remove_unavailability(242) == []


async def test_remove_unavailability_refuses_an_id_that_is_not_the_users(
    write_client: DeputyClient, deputy_api: respx.MockRouter, make_unavailability: PayloadFactory
) -> None:
    _mock_blocks(deputy_api, [make_unavailability()])
    delete = deputy_api.delete("/my/unavail/999")
    with pytest.raises(DeputyError, match="no unavailability 999"):
        await write_client.remove_unavailability(999)
    assert not delete.called


async def test_remove_unavailability_that_deputy_kept_is_an_error(
    write_client: DeputyClient, deputy_api: respx.MockRouter, make_unavailability: PayloadFactory
) -> None:
    _mock_blocks(deputy_api, [make_unavailability()], [make_unavailability()])
    deputy_api.delete("/my/unavail/242").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(DeputyError, match="still there"):
        await write_client.remove_unavailability(242)


@pytest.mark.parametrize(
    "answer", [httpx.Response(200, text="Deleted"), httpx.Response(504), httpx.ReadTimeout("slow")]
)
async def test_remove_unavailability_trusts_the_list_over_a_lost_answer(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_unavailability: PayloadFactory,
    answer: Any,
) -> None:
    _mock_blocks(deputy_api, [make_unavailability()], [])
    deputy_api.delete("/my/unavail/242").mock(side_effect=[answer])
    assert await write_client.remove_unavailability(242) == []


async def test_remove_unavailability_that_cannot_be_checked_says_it_may_be_gone(
    write_client: DeputyClient, deputy_api: respx.MockRouter, make_unavailability: PayloadFactory
) -> None:
    deputy_api.get(path__regex=r"/my/unavail/[\d-]+/[\d-]+$").mock(
        side_effect=[httpx.Response(200, json=[make_unavailability()]), httpx.Response(403)]
    )
    deputy_api.delete("/my/unavail/242").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(DeputyError, match="could not be checked") as exc:
        await write_client.remove_unavailability(242)
    assert "may be gone already" in (exc.value.hint or "")


async def test_two_clock_ins_sent_together_start_one_timesheet(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_timesheet: PayloadFactory,
) -> None:
    running = make_timesheet(Id=7001, EndTime=None, IsInProgress=True)
    start = deputy_api.post("/supervise/timesheet/start").mock(
        return_value=httpx.Response(200, json=running)
    )
    deputy_api.get("/me").mock(
        side_effect=lambda _request: httpx.Response(
            200, json=make_whoami(InProgressTS=7001 if start.called else None)
        )
    )
    deputy_api.get("/my/timesheets").mock(return_value=httpx.Response(200, json=[running]))
    results = await asyncio.gather(
        write_client.clock_in(opunit_id=11),
        write_client.clock_in(opunit_id=11),
        return_exceptions=True,
    )
    assert start.call_count == 1
    assert [type(result).__name__ for result in results] == ["Timesheet", "DeputyError"]


@pytest.mark.parametrize("unclear", [{}, {"InProgressTS": {"State": "running"}}])
@pytest.mark.parametrize("on_the_clock", [True, False, None])
async def test_clock_in_asks_the_timesheets_when_me_does_not_say(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_timesheet: PayloadFactory,
    unclear: dict[str, Any],
    on_the_clock: bool | None,
) -> None:
    deputy_api.get("/me").mock(
        return_value=httpx.Response(200, json={"EmployeeId": 101, **unclear})
    )
    sheet = make_timesheet(Id=7001, IsInProgress=on_the_clock)
    deputy_api.get("/my/timesheets").mock(
        return_value=httpx.Response(403)
        if on_the_clock is None
        else httpx.Response(200, json=[sheet])
    )
    start = deputy_api.post("/supervise/timesheet/start").mock(
        return_value=httpx.Response(200, json=sheet)
    )
    if on_the_clock is False:
        await write_client.clock_in(opunit_id=11)
        assert start.call_count == 1
        return
    reason = "Could not tell" if on_the_clock is None else "already clocked in since"
    with pytest.raises(DeputyError, match=reason):
        await write_client.clock_in(opunit_id=11)
    assert not start.called


@pytest.mark.parametrize(("running", "says"), [(None, "off the clock now"), (7001, "HTTP 412")])
async def test_clock_out_that_deputy_rejects_says_whether_the_shift_ended(
    write_client: DeputyClient,
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    running: int | None,
    says: str,
) -> None:
    # A live install ends and drops a timesheet under 15 minutes, answering 412.
    deputy_api.get("/me").mock(
        side_effect=[
            httpx.Response(200, json=make_whoami(InProgressTS={"Id": 7001})),
            httpx.Response(200, json=make_whoami(InProgressTS=running)),
        ]
    )
    deputy_api.post("/supervise/timesheet/end").mock(
        return_value=httpx.Response(412, json={"error": {"message": "less than 15 minutes"}})
    )
    with pytest.raises(DeputyError, match="less than 15 minutes") as exc:
        await write_client.clock_out()
    assert says in exc.value.message
    assert ("off the clock" in exc.value.message) is (running is None)
