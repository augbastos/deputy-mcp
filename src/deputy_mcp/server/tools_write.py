"""MCP write tools for Deputy (opt-in, gated behind ``DEPUTY_ALLOW_WRITES``).

This module registers the five *mutating* tools. It is imported and wired by
:mod:`deputy_mcp.server.app` **only when** ``config.allow_writes`` is true, so the
write tools are entirely invisible to a client when writes are disabled -- the
safest default for a workforce system a language model can drive.

Every tool is a thin, honest wrapper over a :class:`~deputy_mcp.client.DeputyClient`
write method (see :mod:`deputy_mcp.client.writes`). The client layer owns the Deputy
API reality; the tool layer owns argument validation, actionable error text, and
dual markdown/JSON rendering via :mod:`deputy_mcp.server.formatting`. A raw traceback
is never returned to the model: any :class:`~deputy_mcp.client.errors.DeputyError`
becomes a short, actionable string.

Tool annotations (MCP hints): ``readOnlyHint=false`` (they change state),
``destructiveHint=false`` except for ``deputy_remove_unavailability``, the one that
deletes, ``idempotentHint=false`` (calling twice is not a no-op), and
``openWorldHint=true`` (they reach an external system, the Deputy install).

Two tools ask the user to confirm through MCP elicitation
(:mod:`deputy_mcp.server._confirm`): ``deputy_claim_open_shift``, which skips a Deputy
approval step, and ``deputy_remove_unavailability``, which cannot be undone. Clock in/out
and setting unavailability act on the user's own record and are routine, so an extra
prompt there would add friction without adding protection.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Annotated, Any

from fastmcp import Context
from mcp.types import InputRequiredResult
from pydantic import Field

from deputy_mcp.client.errors import DeputyError
from deputy_mcp.sanitize import redact
from deputy_mcp.server._confirm import confirm
from deputy_mcp.server.formatting import ResponseFormat, fmt_record_time, record_time_label, render
from deputy_mcp.server.tools_read import _FORMAT_FIELD, resolve_client_timezone

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    from deputy_mcp.client import DeputyClient
    from deputy_mcp.client.models import Unavailability

__all__ = ["register"]

#: Zero-argument provider handed to :func:`register`; returns the shared, already-open
#: :class:`~deputy_mcp.client.DeputyClient` that ``app.py`` builds once in its lifespan.
ClientProvider = Callable[[], "DeputyClient"]


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #
def _write_annotations(title: str, *, destructive: bool = False) -> ToolAnnotations:
    """MCP behaviour hints shared by every write tool (see the module docstring)."""
    from mcp.types import ToolAnnotations

    return ToolAnnotations(
        title=title,
        read_only_hint=False,
        destructive_hint=destructive,
        idempotent_hint=False,
        open_world_hint=True,
    )


def register(mcp: FastMCP[Any], get_client: ClientProvider) -> None:
    """Register the five Deputy write tools on ``mcp``.

    Called by :func:`deputy_mcp.server.app.create_server` **only** when
    ``DEPUTY_ALLOW_WRITES`` is enabled, so absence of these tools is itself the
    write-disabled signal to a connected client.

    Args:
        mcp: The :class:`fastmcp.FastMCP` server to attach the tools to.
        get_client: Zero-arg provider returning the shared, open ``DeputyClient``.
    """

    @mcp.tool(
        name="deputy_claim_open_shift",
        annotations=_write_annotations("Claim open shift"),
    )
    async def deputy_claim_open_shift(
        shift_id: Annotated[
            int,
            Field(description="Roster.Id of the open (unassigned) shift to take.", gt=0),
        ],
        ctx: Context,
        response_format: Annotated[ResponseFormat, _FORMAT_FIELD] = "markdown",
    ) -> str | InputRequiredResult:
        """Assign the signed-in user to an open shift, after the user confirms it.

        Deputy has **no** employee "accept open shift" API, so this fills the open
        roster by updating it (sets the employee, clears the open flag). It therefore
        needs a token whose Deputy user may edit that shift and it **bypasses** any
        "open shift with approval" request flow -- the assignment is applied directly.
        Because of that, the tool first shows the shift to the user and asks them to
        approve it through the MCP client (elicitation); nothing changes unless they
        accept, and clients without elicitation support cannot claim shifts.

        When NOT to use: to find shifts (use deputy_search_shifts), to *offer* one
        of your own shifts to others (use
        the Deputy app), or when a manager must approve pick-ups (that
        pathway is UI-only and not exposed here).

        Returns markdown (a confirmation, or why nothing was claimed; Deputy returns an
        empty body on success, so re-read the roster to verify it stuck) or, with
        response_format="json", the object ``{"shift_id", "claimed", "reason"}``.
        """
        try:
            client = get_client()
            shift = await client.get_open_shift(shift_id)
            tz, tz_label = await resolve_client_timezone(client)
            decision = await confirm(
                ctx,
                _claim_prompt(
                    shift_id,
                    fmt_record_time(
                        shift.StartTime, shift.StartTimeLocalized, tz, fallback_label=tz_label
                    ),
                    fmt_record_time(
                        shift.EndTime, shift.EndTimeLocalized, tz, fallback_label=tz_label
                    ),
                    record_time_label([shift], tz_label),
                ),
                action_id=f"claim-open-shift:{shift_id}",
            )
            if not isinstance(decision, str):
                return decision  # 2026-07-28: the client asks the user and calls again
            if decision != "approved":
                data: dict[str, Any] = {
                    "shift_id": shift_id,
                    "claimed": False,
                    "reason": decision,
                }
                return render(data, lambda: _md_not_claimed(data), response_format)
            await client.claim_open_shift(shift_id)
        except DeputyError as exc:
            return _format_error(exc)
        data = {"shift_id": shift_id, "claimed": True, "reason": None}
        return render(data, lambda: _md_claim(data), response_format)

    @mcp.tool(
        name="deputy_set_unavailability",
        annotations=_write_annotations("Set unavailability"),
    )
    async def deputy_set_unavailability(
        start: Annotated[
            str,
            Field(
                description=(
                    "Window start, ISO 8601 with the workplace's UTC offset, "
                    "e.g. 2026-07-20T09:00:00+01:00."
                )
            ),
        ],
        end: Annotated[
            str,
            Field(description="Window end, same format; must be after start."),
        ],
        reason: Annotated[
            str | None,
            Field(description="Optional comment stored with the record.", max_length=500),
        ] = None,
        repeat: Annotated[
            str | None,
            Field(
                description=(
                    "Optional iCal RRULE for a recurring block, e.g. "
                    "'FREQ=WEEKLY;INTERVAL=1;BYDAY=MO' or 'FREQ=MONTHLY;BYMONTHDAY=6'. "
                    "FREQ must be WEEKLY or MONTHLY. The block repeats without an end (no "
                    "COUNT or UNTIL): for a limited period, record each date separately. "
                    "Omit for a one-off block."
                ),
            ),
        ] = None,
        response_format: Annotated[ResponseFormat, _FORMAT_FIELD] = "markdown",
    ) -> str:
        """Record an unavailability window for the signed-in user.

        Submits an approved unavailability (one-off, or recurring when ``repeat`` is
        given). Times are ISO 8601 and need the workplace's UTC offset on that date; the
        user's shifts show it (deputy_get_my_roster), or ask the user. The end must be
        strictly after the start.

        When NOT to use: to see or undo a block (use deputy_get_my_unavailability,
        deputy_remove_unavailability), to give
        away one shift you are already rostered on (use
        the Deputy app), or to request leave (not modelled here) -- this
        blocks your availability for the whole window.

        Returns markdown (a confirmation of the recorded window) or, with
        response_format="json", the object ``{"unavailability_id", "recurring", "start",
        "end", "timezone", "reason"}``.

        Args:
            start: Window start (ISO 8601).
            end: Window end (ISO 8601), after ``start``.
            reason: Optional comment.
            repeat: Optional RRULE string; see the field description.
            response_format: ``markdown`` (default) or ``json``.
        """
        try:
            client = get_client()
            start_dt = _parse_iso(start, "start")
            end_dt = _parse_iso(end, "end")
            unavail = await client.set_unavailability(start_dt, end_dt, reason, repeat)
            tz, tz_label = await resolve_client_timezone(client)
        except DeputyError as exc:
            return _format_error(exc)
        record = unavail.model_dump(mode="json")
        record_type = record.get("Type")
        data = {
            "unavailability_id": record.get("Id"),
            "recurring": bool(record_type) if record_type is not None else bool(repeat),
            "start": fmt_record_time(
                _to_unix(start_dt), unavail.StartTimeLocalized, tz, fallback_label=tz_label
            ),
            "end": fmt_record_time(
                _to_unix(end_dt), unavail.EndTimeLocalized, tz, fallback_label=tz_label
            ),
            "timezone": record_time_label([unavail], tz_label),
            "reason": reason,
        }
        return render(data, lambda: _md_unavail(data), response_format)

    @mcp.tool(
        name="deputy_remove_unavailability",
        annotations=_write_annotations("Remove unavailability", destructive=True),
    )
    async def deputy_remove_unavailability(
        unavailability_id: Annotated[
            int,
            Field(description="Id of the block, from deputy_get_my_unavailability.", gt=0),
        ],
        ctx: Context,
        response_format: Annotated[ResponseFormat, _FORMAT_FIELD] = "markdown",
    ) -> str | InputRequiredResult:
        """Remove one of the signed-in user's unavailability blocks, after they confirm it.

        Shows the block to the user and asks them to approve through the MCP client
        (elicitation); nothing changes unless they accept, and clients without elicitation
        support cannot remove blocks. Covers blocks from the last month to a year ahead.
        Removing any date of a repeating block removes all of its coming dates.

        When NOT to use: to free one date of a repeating block (it cannot; tell the user),
        to find the id (use deputy_get_my_unavailability), or to add a block (use
        deputy_set_unavailability). Leave is cancelled in the Deputy app.

        Returns markdown (a confirmation, or why nothing was removed) or, with
        response_format="json", the object ``{"unavailability_id", "repeating", "removed",
        "reason", "dates_left"}``.
        """
        data: dict[str, Any] = {
            "unavailability_id": unavailability_id,
            "repeating": False,
            "removed": False,
            "reason": None,
            "dates_left": None,
        }
        try:
            client = get_client()
            block = await client.find_my_unavailability(unavailability_id)
            data["repeating"] = block.repeats
            tz, tz_label = await resolve_client_timezone(client)
            decision = await confirm(
                ctx,
                _remove_prompt(block, tz, tz_label),
                action_id=f"remove-unavailability:{unavailability_id}",
            )
            if not isinstance(decision, str):
                return decision  # 2026-07-28: the client asks the user and calls again
            if decision != "approved":
                data["reason"] = decision
                return render(data, lambda: _md_not_removed(data), response_format)
            left = await client.remove_unavailability(unavailability_id)
        except DeputyError as exc:
            return _format_error(exc)
        data["removed"] = True
        data["dates_left"] = len(left)
        return render(data, lambda: _md_removed(data), response_format)

    @mcp.tool(
        name="deputy_clock_in",
        annotations=_write_annotations("Clock in"),
    )
    async def deputy_clock_in(
        area_id: Annotated[
            int | None,
            Field(
                description=(
                    "OperationalUnit.Id (the area/location) to clock into. Omit only "
                    "if the install has a single rosterable area; otherwise required."
                ),
                gt=0,
            ),
        ] = None,
        response_format: Annotated[ResponseFormat, _FORMAT_FIELD] = "markdown",
    ) -> str:
        """Clock the signed-in user in, starting a live timesheet.

        Starts an unscheduled timesheet against the given area, now. If ``area_id`` is
        omitted it is auto-resolved **only** when exactly one rosterable area exists;
        otherwise the tool returns an error asking for one (clocking into the wrong
        location is a real hazard). No roster is required. A user who is already clocked
        in is told since when, and no second timesheet is started.

        When NOT to use: to record a past shift after the fact (use a full-timesheet
        edit in Deputy), or to end a shift (use deputy_clock_out).

        Returns markdown (a confirmation with the timesheet id and start time) or, with
        response_format="json", the object ``{"timesheet_id", "area_id", "in_progress",
        "start_time", "timezone"}``.

        Args:
            area_id: The area/location ``OperationalUnit.Id`` to clock into.
            response_format: ``markdown`` (default) or ``json``.
        """
        try:
            client = get_client()
            timesheet = await client.clock_in(area_id)
            tz, tz_label = await resolve_client_timezone(client)
        except DeputyError as exc:
            return _format_error(exc)
        record = timesheet.model_dump(mode="json")
        start_unix = record.get("StartTime")
        data = {
            "timesheet_id": record.get("Id"),
            "area_id": record.get("OperationalUnit"),
            "in_progress": record.get("IsInProgress"),
            "start_time": fmt_record_time(start_unix, timesheet.StartTimeLocalized, tz)
            if isinstance(start_unix, int)
            else None,
            "timezone": record_time_label([timesheet], tz_label, ("StartTime",)),
        }
        return render(data, lambda: _md_clock_in(data), response_format)

    @mcp.tool(
        name="deputy_clock_out",
        annotations=_write_annotations("Clock out"),
    )
    async def deputy_clock_out(
        mealbreak_minutes: Annotated[
            int | None,
            Field(description="Optional unpaid meal-break length, in minutes, to record.", ge=0),
        ] = None,
        response_format: Annotated[ResponseFormat, _FORMAT_FIELD] = "markdown",
    ) -> str:
        """Clock the signed-in user out, ending their live timesheet.

        Ends the user's own in-progress timesheet, which Deputy reports on /me, so no
        timesheet id is needed. A clear error is returned if the user is not clocked in.
        Optionally records an unpaid meal break.

        When NOT to use: to start working (use deputy_clock_in), or to end someone
        else's timesheet or edit a past one -- this only closes your running timesheet.

        Returns markdown (a confirmation with the ended timesheet id, end time and total
        hours) or, with response_format="json", the object ``{"timesheet_id",
        "in_progress", "end_time", "timezone", "total_hours", "mealbreak_minutes"}``.

        Args:
            mealbreak_minutes: Optional unpaid meal-break minutes.
            response_format: ``markdown`` (default) or ``json``.
        """
        try:
            client = get_client()
            timesheet = await client.clock_out(mealbreak_minutes=mealbreak_minutes)
            tz, tz_label = await resolve_client_timezone(client)
        except DeputyError as exc:
            return _format_error(exc)
        record = timesheet.model_dump(mode="json")
        end_unix = record.get("EndTime")
        data = {
            "timesheet_id": record.get("Id"),
            "in_progress": record.get("IsInProgress"),
            "end_time": fmt_record_time(end_unix, timesheet.EndTimeLocalized, tz)
            if isinstance(end_unix, int)
            else None,
            "timezone": record_time_label([timesheet], tz_label, ("EndTime",)),
            "total_hours": record.get("TotalTime"),
            "mealbreak_minutes": mealbreak_minutes,
        }
        return render(data, lambda: _md_clock_out(data), response_format)


# --------------------------------------------------------------------------- #
# Markdown renderers (each paired with its tool's summary ``data`` dict)
# --------------------------------------------------------------------------- #
def _md_claim(data: dict[str, Any]) -> str:
    """Confirmation for a claimed open shift."""
    return (
        f"**Open shift {data['shift_id']} claimed.**\n\n"
        "You are now assigned to this shift. Deputy returns no body on success, so "
        "re-read the roster if you need to confirm the change."
    )


def _claim_prompt(shift_id: int, start: str, end: str, tz_label: str) -> str:
    """The question the user approves before an open shift is assigned to them."""
    return (
        f"Claim open shift #{shift_id} ({start} to {end}, {tz_label})? Deputy will assign "
        "it to you directly, skipping any manager approval step for open shifts."
    )


def _md_not_claimed(data: dict[str, Any]) -> str:
    """Explanation when the user did not approve, or could not be asked."""
    if data.get("reason") == "unsupported":
        return (
            f"**Open shift {data['shift_id']} was not claimed.**\n\n"
            "Claiming needs your confirmation, but this MCP client does not support "
            "elicitation, so it cannot ask you. Claim the shift in Deputy instead."
        )
    return f"**Open shift {data['shift_id']} was not claimed** -- the request was declined."


def _remove_prompt(block: Unavailability, tz: tzinfo, tz_label: str) -> str:
    """The question the user approves before one of their blocks is removed."""
    start = fmt_record_time(block.StartTime, block.StartTimeLocalized, tz)
    end = fmt_record_time(block.EndTime, block.EndTimeLocalized, tz)
    comment = f', "{block.Comment}"' if block.Comment else ""
    details = f"#{block.Id} ({start} to {end}, {record_time_label([block], tz_label)}{comment})"
    if block.repeats:
        return (
            f"Remove EVERY date of the repeating unavailability that includes {details}? "
            "Deputy removes them together. You can then be given shifts at those times."
        )
    return f"Remove your unavailability {details}? You can then be given shifts at that time."


def _md_not_removed(data: dict[str, Any]) -> str:
    """Explanation when the user did not approve, or could not be asked."""
    block = f"**Unavailability {data['unavailability_id']} was not removed**"
    if data.get("reason") == "unsupported":
        return (
            f"{block}\n\nRemoving needs your confirmation, but this MCP client does not "
            "support elicitation, so it cannot ask you. Remove it in Deputy instead."
        )
    return f"{block} -- the request was declined."


def _md_removed(data: dict[str, Any]) -> str:
    """Confirmation for a removed block, read back from Deputy."""
    text = f"**Unavailability {data['unavailability_id']} removed.**"
    if data["dates_left"]:
        text += (
            f"\n\n{data['dates_left']} other date(s) of the same repeating block are still "
            "blocked in the coming year."
        )
    elif data["repeating"]:
        text += "\n\nIt was a repeating block: none of its coming dates is blocked any more."
    return text


def _md_unavail(data: dict[str, Any]) -> str:
    """Confirmation for a recorded unavailability window."""
    kind = "recurring" if data.get("recurring") else "one-off"
    tz = data.get("timezone")
    lines = [
        f"**Unavailability recorded (#{data.get('unavailability_id')}, {kind}).**",
        "",
        f"- From: {data.get('start')} ({tz})",
        f"- To: {data.get('end')} ({tz})",
    ]
    if data.get("reason"):
        lines.append(f"- Reason: {data['reason']}")
    return "\n".join(lines)


def _md_clock_in(data: dict[str, Any]) -> str:
    """Confirmation for a started timesheet."""
    lines = [
        f"**Clocked in.** Timesheet #{data.get('timesheet_id')} is now running.",
        "",
        f"- Area: {data.get('area_id')}",
    ]
    if data.get("start_time"):
        lines.append(f"- Started: {data['start_time']} ({data.get('timezone')})")
    return "\n".join(lines)


def _md_clock_out(data: dict[str, Any]) -> str:
    """Confirmation for an ended timesheet."""
    lines = [f"**Clocked out.** Timesheet #{data.get('timesheet_id')} is closed.", ""]
    if data.get("end_time"):
        lines.append(f"- Ended: {data['end_time']} ({data.get('timezone')})")
    if data.get("total_hours") is not None:
        lines.append(f"- Total worked: {data['total_hours']} h")
    if data.get("mealbreak_minutes"):
        lines.append(f"- Meal break: {data['mealbreak_minutes']} min")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Internal helpers
# --------------------------------------------------------------------------- #
def _format_error(exc: DeputyError) -> str:
    """Render a :class:`DeputyError` as a short, actionable string for the model."""
    lines = [f"Deputy write was not confirmed: {exc.message}"]
    if exc.hint:
        lines.append(f"Hint: {exc.hint}")
    return redact("\n".join(lines))


def _parse_iso(value: str, field: str) -> datetime:
    """Parse an ISO 8601 date-time argument, raising an actionable error on failure."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DeputyError(
            f"Could not parse {field} as an ISO 8601 date-time: {value!r}.",
            hint="Use e.g. 2026-07-20T09:00:00+01:00.",
        ) from exc
    if parsed.tzinfo is None:
        raise DeputyError(
            f"The {field} time {value!r} has no UTC offset, so the hour is ambiguous.",
            hint="Add the workplace's offset on that date, e.g. 2026-07-20T09:00:00+01:00.",
        )
    return parsed


def _to_unix(moment: datetime) -> int:
    """Convert an aware datetime to unix seconds."""
    return int(moment.timestamp())
