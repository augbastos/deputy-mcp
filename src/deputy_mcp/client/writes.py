"""Write operations mixin for the Deputy client.

:class:`WritesMixin` supplies the mutating half of ``DeputyClient`` (the read half
lives in :mod:`deputy_mcp.client.reads`; the two are composed in
:mod:`deputy_mcp.client`). Every method here is opt-in: it first checks
``config.allow_writes`` and raises :class:`DeputyWritesDisabledError` when writes are
disabled, so a misconfigured deployment can never mutate a live install by accident.
The transport drops its read cache after every write, successful or not (Deputy is
real-time; a stale roster/timesheet would mislead the next read).

Permission reality: these are ``/supervise`` manager
endpoints plus generic Resource writes. The token inherits the permissions of the
Deputy user who created it. When that user cannot perform an action Deputy returns
HTTP 403, which the transport maps to :class:`DeputyPermissionError` -- every method's
docstring calls this out rather than pretending the call always succeeds.

Deputy write conventions used below:

* ``/supervise/*`` bodies use imperative ``int*``/``bln*``/``str*`` keys and Unix
  timestamps in seconds.
* Resource writes (``/resource/{Object}``) use the object's PascalCase field names.
* There is **no** employee-facing "claim open shift" endpoint; claiming is modelled as
  a roster update (see :meth:`claim_open_shift`).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

from deputy_mcp.client.errors import (
    DeputyAPIError,
    DeputyError,
    DeputyPermissionError,
    DeputyWritesDisabledError,
)
from deputy_mcp.client.models import DeputyModel, Roster, Timesheet, Unavailability
from deputy_mcp.client.reads import in_progress_timesheet_id
from deputy_mcp.client.whoami import whoami_is_off_the_clock

if TYPE_CHECKING:
    import asyncio

    from deputy_mcp.client.http import DeputyHTTP
    from deputy_mcp.client.models import OperationalUnit, WhoAmI

__all__ = ["WritesMixin"]

_ModelT = TypeVar("_ModelT", bound=DeputyModel)

#: Valid iCal RRULE FREQ values Deputy accepts for recurring unavailability.
_RRULE_FREQS = frozenset({"WEEKLY", "MONTHLY"})

#: How far back and ahead of today a block is looked up before it is removed.
_UNAVAILABILITY_LOOKBACK = timedelta(days=31)
_UNAVAILABILITY_LOOKAHEAD = timedelta(days=366)

#: Valid RRULE BYDAY day tokens.
_RRULE_DAYS = frozenset({"MO", "TU", "WE", "TH", "FR", "SA", "SU"})
_RRULE_KEYS = frozenset({"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY"})


class WritesMixin:
    """Mutating operations mixed into ``DeputyClient``.

    This class is never instantiated on its own; it relies on members provided by the
    composed :class:`~deputy_mcp.client.DeputyClient`:

    * ``_http`` -- the :class:`~deputy_mcp.client.http.DeputyHTTP` transport (also the
      source of ``config``).
    * ``own_employee_id()`` -- async accessor returning the authenticated user's
      ``Employee.Id``.
    * ``every_operational_unit()`` -- the read mixin's install-wide area lookup, used
      only to auto-resolve a sole clock-in area.

    Those members are declared below under ``TYPE_CHECKING`` so static analysis sees
    them without this file importing the composition layer at runtime.
    """

    if TYPE_CHECKING:  # provided by the composed DeputyClient / ReadsMixin
        _http: DeputyHTTP
        _clock_in_lock: asyncio.Lock

        async def own_employee_id(self) -> int: ...

        async def every_operational_unit(self) -> list[OperationalUnit]: ...

        async def whoami(self) -> WhoAmI: ...

        async def _my_timesheets(self) -> list[Timesheet]: ...

        async def _unavailability_records(self, start: date, end: date) -> list[Unavailability]: ...

    # -- public write operations -------------------------------------------

    async def get_open_shift(self, roster_id: int) -> Roster:
        """Read a shift and confirm it is still open (unassigned), without changing it.

        Used to preview a claim before asking a human to approve it, and by
        :meth:`claim_open_shift` itself so the check cannot be skipped.

        Raises:
            DeputyError: The shift exists but is not open.
            DeputyNotFoundError: HTTP 404 -- no roster with that id.
        """
        roster = await self._get_roster(roster_id)
        if not roster.Open:
            raise DeputyError(
                f"Shift {roster_id} is not an open shift; refusing to reassign it.",
                hint=(
                    "Only unassigned open shifts can be claimed. Check the shift id, or "
                    "use the Deputy app to take over an already-assigned shift."
                ),
            )
        return roster

    async def claim_open_shift(self, roster_id: int) -> None:
        """Assign the current user to an open shift, preserving its published status.

        Deputy exposes **no** employee-facing "claim/accept open shift" API endpoint.
        The documented way to fill an open roster is to update it: ``POST
        /supervise/roster`` with ``intRosterId`` set, ``intRosterEmployee`` set to the
        claimant, and ``blnOpen: 0`` to clear the open flag.
        This bypasses the UI's employee-request workflow, so it needs a token whose
        Deputy user may edit that roster.

        The roster is read first, for two safety reasons:

        * ``/supervise/roster`` is the same add-or-update endpoint, and its only
          worked example always carries the shift's ``intStartTimestamp`` /
          ``intEndTimestamp`` / ``intOpunitId``. Those are echoed back on the update so
          an upsert cannot blank the shift's time/area.
        * If the shift is *not* open (a wrong id, or it was filled between listing and
          claiming), the method refuses rather than silently overwriting whoever is
          currently assigned -- which keeps ``destructiveHint=false`` truthful.

        Args:
            roster_id: ``Roster.Id`` of the open shift to take.

        Returns:
            ``None`` -- Deputy answers a successful roster update with HTTP 200 and an
            empty body, so there is nothing to parse. Re-read the roster if you need to
            confirm the assignment.

        Raises:
            DeputyWritesDisabledError: When ``DEPUTY_ALLOW_WRITES`` is not enabled.
            DeputyError: The shift is not an open shift (refusing to reassign it), or
                any other API/transport failure.
            DeputyPermissionError: HTTP 403 -- the user cannot edit this roster (for
                example a plain employee against an "open shift with approval" area,
                whose pick-up must be manager-approved via the UI).
            DeputyNotFoundError: HTTP 404 -- no roster with that id.
        """
        self._require_writes()
        employee_id = await self.own_employee_id()
        roster = await self.get_open_shift(roster_id)
        body: dict[str, Any] = {
            "intRosterId": roster_id,
            "intRosterEmployee": employee_id,
            "blnOpen": 0,
        }
        if roster.Published:
            body["blnPublish"] = 1
        # Preserve the shift's existing time/area so a full upsert cannot blank them.
        if roster.StartTime is not None:
            body["intStartTimestamp"] = roster.StartTime
        if roster.EndTime is not None:
            body["intEndTimestamp"] = roster.EndTime
        if roster.OperationalUnit is not None:
            body["intOpunitId"] = roster.OperationalUnit
        await self._http.request("POST", "/supervise/roster", json_body=body)

    async def set_unavailability(
        self,
        start: datetime,
        end: datetime,
        reason: str | None = None,
        repeat: str | None = None,
    ) -> Unavailability:
        """Record an unavailability window for the current user.

        ``POST /supervise/unavail`` with the documented shape:
        ``start``/``end`` are **objects** wrapping a Unix-seconds ``timestamp`` string,
        ``intAssignedEmployeeId`` is the target employee, and
        ``blnSubmitSuperUnavail: true`` submits it as an approved unavailability.

        Args:
            start: Window start. A naive datetime is interpreted as UTC.
            end: Window end (must be after ``start``).
            reason: Optional comment stored as ``strComment``.
            repeat: Optional iCal RRULE-style string for a recurring block, e.g.
                ``"FREQ=WEEKLY;INTERVAL=1;BYDAY=MO"`` (weekly on Monday) or
                ``"FREQ=MONTHLY;BYMONTHDAY=6"``. ``FREQ`` must be ``WEEKLY`` or
                ``MONTHLY``; omit for a one-off block.

        Returns:
            The created :class:`~deputy_mcp.client.models.Unavailability`
            (``Type`` 0 = one-off, 1 = recurring).

        Raises:
            DeputyWritesDisabledError: When writes are disabled.
            DeputyError: ``end`` not after ``start``, or a malformed ``repeat`` string.
            DeputyPermissionError: HTTP 403 -- the user may not set this unavailability.
        """
        self._require_writes()
        start, end = _aware(start), _aware(end)
        if end <= start:
            raise DeputyError(
                "Unavailability end must be after start.",
                hint="Pass an end datetime later than the start datetime.",
            )
        employee_id = await self.own_employee_id()
        body: dict[str, Any] = {
            "blnSubmitSuperUnavail": True,
            "intAssignedEmployeeId": employee_id,
            "start": {"timestamp": _to_unix_str(start)},
            "end": {"timestamp": _to_unix_str(end)},
        }
        if reason:
            body["strComment"] = reason
        if repeat:
            body["recurrence"] = _parse_recurrence(repeat)
        data = await self._http.request("POST", "/supervise/unavail", json_body=body)
        return _as_model(data, Unavailability)

    async def find_my_unavailability(self, unavailability_id: int) -> Unavailability:
        """Read one of the caller's own blocks, without changing it.

        Used to preview a removal before asking a human to approve it, and by
        :meth:`remove_unavailability` itself so the check cannot be skipped.

        Raises:
            DeputyError: The caller has no such block in the period looked at.
        """
        for block in await self._my_blocks():
            if block.Id == unavailability_id:
                return block
        raise DeputyError(
            f"You have no unavailability {unavailability_id} between the last month and a "
            "year from now.",
            hint="Check the id in your unavailability list, or use the Deputy app.",
        )

    async def remove_unavailability(self, unavailability_id: int) -> list[Unavailability]:
        """Remove one of the caller's own unavailability blocks.

        ``DELETE /my/unavail/{id}`` on any record of a repeating block removes every coming
        date of it, on the live install this was run against (it had no past ones). Deputy
        documents neither that nor the response, so the list is read again afterwards, also
        when the answer to the DELETE was lost or unreadable: the list decides. The upcoming
        dates left in the same series are returned (none is expected).

        Raises:
            DeputyWritesDisabledError: When writes are disabled.
            DeputyError: The block is not the caller's, is still there afterwards, or the
                list could not be read to tell.
            DeputyPermissionError: HTTP 403 -- the user may not remove it.
        """
        self._require_writes()
        block = await self.find_my_unavailability(unavailability_id)
        failure: DeputyAPIError | None = None
        try:
            await self._http.request("DELETE", f"/my/unavail/{unavailability_id}")
        except DeputyAPIError as exc:
            failure = exc
        try:
            left = await self._my_blocks()
        except DeputyError as exc:
            raise DeputyError(
                f"Deputy was asked to remove unavailability {unavailability_id}, but the "
                "result could not be checked.",
                hint="Look at your unavailability in the Deputy app: it may be gone already.",
            ) from (failure or exc)
        if any(other.Id == unavailability_id for other in left):
            raise failure or DeputyError(
                f"Deputy accepted the request, but unavailability {unavailability_id} is "
                "still there.",
                hint="Remove it in the Deputy app.",
            )
        now = datetime.now(UTC).timestamp()
        return [
            other
            for other in left
            if block.Schedule
            and other.Schedule == block.Schedule
            and other.Type != 1  # the block's own record, not one of its dates
            and (other.EndTime is None or other.EndTime > now)
        ]

    async def clock_in(
        self, opunit_id: int | None = None, roster_id: int | None = None
    ) -> Timesheet:
        """Clock the current user in, starting a live timesheet.

        ``POST /supervise/timesheet/start`` needs only ``intEmployeeId`` and
        ``intOpunitId`` -- a roster is optional. If
        ``opunit_id`` is omitted this resolves the area automatically **only** when the
        install has exactly one rosterable area; otherwise it raises so the caller must
        name the area (clocking into the wrong location is a real-world hazard).

        Deputy would start a second timesheet for someone already on the clock, so ``/me``
        is asked first and a running timesheet is refused. One clock-in runs at a time, so
        two requests sent together cannot both pass that check.

        Args:
            opunit_id: ``OperationalUnit.Id`` (the area/location) to clock into. When
                ``None``, auto-resolved iff there is a single rosterable area.
            roster_id: Optional ``Roster.Id`` to link the timesheet to a scheduled
                shift. A bad/foreign roster id is rejected by Deputy.

        Returns:
            The started :class:`~deputy_mcp.client.models.Timesheet`
            (``IsInProgress`` true). **Keep its ``Id`` -- it is required to clock out.**

        Raises:
            DeputyWritesDisabledError: When writes are disabled.
            DeputyError: When the user is already clocked in, or no ``opunit_id`` is given
                and the area cannot be resolved unambiguously.
            DeputyPermissionError: HTTP 403 -- the token's user is not a supervisor of
                this employee (an employee token can generally act on self only).
        """
        self._require_writes()
        async with self._clock_in_lock:
            await self._refuse_second_clock_in()
            employee_id = await self.own_employee_id()
            resolved_opunit = await self._resolve_clock_in_opunit(opunit_id)
            body: dict[str, Any] = {
                "intEmployeeId": employee_id,
                "intOpunitId": resolved_opunit,
            }
            if roster_id is not None:
                body["intRosterId"] = roster_id
            data = await self._http.request("POST", "/supervise/timesheet/start", json_body=body)
        return _as_model(data, Timesheet)

    async def clock_out(
        self, timesheet_id: int | None = None, mealbreak_minutes: int | None = None
    ) -> Timesheet:
        """Clock out, ending a live timesheet.

        ``POST /supervise/timesheet/end`` keyed by ``intTimesheetId``, with optional
        ``intMealbreakMinute``. When ``timesheet_id`` is
        omitted, the current user's in-progress timesheet is read from ``InProgressTS`` on
        ``GET /api/v1/me`` (which a plain employee token can reach, unlike
        ``Timesheet/QUERY``); a clear error is raised when the caller is not clocked in.

        Args:
            timesheet_id: ``Timesheet.Id`` to end. When ``None``, resolved from the
                user's in-progress timesheet.
            mealbreak_minutes: Optional unpaid meal-break length in minutes to record.

        Returns:
            The ended :class:`~deputy_mcp.client.models.Timesheet`
            (``IsInProgress`` false, ``EndTime`` populated).

        Raises:
            DeputyWritesDisabledError: When writes are disabled.
            DeputyError: No in-progress timesheet found (and none supplied), a negative
                ``mealbreak_minutes``, or an error from Deputy that ended it all the same.
            DeputyPermissionError: HTTP 403 -- the user may not edit this timesheet.
        """
        self._require_writes()
        resolved_id = (
            timesheet_id if timesheet_id is not None else await self._find_in_progress_timesheet()
        )
        body: dict[str, Any] = {"intTimesheetId": resolved_id}
        if mealbreak_minutes is not None:
            if mealbreak_minutes < 0:
                raise DeputyError(
                    "mealbreak_minutes cannot be negative.",
                    hint="Pass 0 or a positive number of minutes, or omit it.",
                )
            body["intMealbreakMinute"] = mealbreak_minutes
        try:
            data = await self._http.request("POST", "/supervise/timesheet/end", json_body=body)
        except DeputyAPIError as exc:
            # Seen live: a timesheet under Deputy's minimum length answers 412 and is gone.
            if timesheet_id is not None or not await self._is_off_the_clock():
                raise
            raise DeputyError(
                f"You are off the clock now, but the timesheet may not have been kept. "
                f"{exc.message}",
                hint="Look for it in your timesheets; if it is missing, add the hours in Deputy.",
            ) from exc
        return _as_model(data, Timesheet)

    # -- internal helpers ---------------------------------------------------

    def _require_writes(self) -> None:
        """Gate: raise unless ``DEPUTY_ALLOW_WRITES`` is enabled."""
        if not self._http.config.allow_writes:
            raise DeputyWritesDisabledError()

    async def _my_blocks(self) -> list[Unavailability]:
        """The caller's blocks that can be removed here, never from the cache."""
        self._http.invalidate()
        today = date.today()
        return await self._unavailability_records(
            today - _UNAVAILABILITY_LOOKBACK, today + _UNAVAILABILITY_LOOKAHEAD
        )

    async def _refuse_second_clock_in(self) -> None:
        """Raise when the caller is already on the clock, saying since when if known.

        The cache is dropped first, since they may have clocked in on another device. When
        ``/me`` does not say, their timesheets decide; when those cannot be read either,
        the clock-in is refused rather than risk a second timesheet.
        """
        self._http.invalidate()
        who = await self.whoami()
        if whoami_is_off_the_clock(who):
            return
        timesheet_id = in_progress_timesheet_id(who)
        try:
            sheets = await self._my_timesheets()
        except DeputyError as exc:
            if timesheet_id is None:
                raise DeputyError(
                    "Could not tell whether you are already clocked in, so no timesheet was "
                    "started.",
                    hint="Clock in with the Deputy app.",
                ) from exc
            sheets = []  # the start time is a detail; the refusal stands
        if timesheet_id is None:
            running = next((sheet for sheet in sheets if sheet.IsInProgress), None)
        else:
            running = next((sheet for sheet in sheets if sheet.Id == timesheet_id), None)
        since = ""
        if running is not None:
            timesheet_id = running.Id
            if running.StartTimeLocalized:
                since = f" since {running.StartTimeLocalized[:16].replace('T', ' ')}"
            elif running.StartTime is not None:
                started = datetime.fromtimestamp(running.StartTime, UTC)
                since = f" since {started:%Y-%m-%d %H:%M} UTC"
        elif timesheet_id is None:
            return
        raise DeputyError(
            f"You are already clocked in{since} (timesheet {timesheet_id}); a second "
            "timesheet was not started.",
            hint="Clock out first, or correct the running timesheet in the Deputy app.",
        )

    async def _resolve_clock_in_opunit(self, opunit_id: int | None) -> int:
        """Return an area id to clock into, auto-selecting a sole rosterable area.

        Auto-resolution is intentionally conservative: it succeeds only when exactly
        one candidate area exists, otherwise it raises so the caller picks explicitly.
        A user who may not list the install's areas always has to pick: the areas of
        their own upcoming shifts do not prove there is no other.
        """
        if opunit_id is not None:
            return opunit_id
        try:
            units = await self.every_operational_unit()
        except DeputyPermissionError:
            units = []
        candidates = [
            unit.Id
            for unit in units
            if unit.Id is not None and unit.Active is not False and unit.RosterActive is not False
        ]
        if len(candidates) == 1:
            return candidates[0]
        raise DeputyError(
            "Could not determine which area to clock in to.",
            hint="Pass an explicit area id (opunit_id); list areas with get_operational_units().",
        )

    async def _get_roster(self, roster_id: int) -> Roster:
        """Read a single roster by id, never from the cache: a claim decides on it."""
        data = await self._http.request("GET", f"/resource/Roster/{roster_id}")
        return Roster.from_api(data)

    async def _is_off_the_clock(self) -> bool:
        """Whether Deputy says, right now, that the caller has no running timesheet."""
        self._http.invalidate()
        try:
            return whoami_is_off_the_clock(await self.whoami())
        except DeputyError:
            return False

    async def _find_in_progress_timesheet(self) -> int:
        """Find the current user's single open (in-progress) timesheet id via ``/me``.

        ``GET /api/v1/me`` carries ``InProgressTS`` — the caller's currently-running
        timesheet — and works for a plain employee token. The previous approach queried
        ``Timesheet/QUERY`` filtered by employee id, which 403s ("Access to object-type
        denied") for a non-admin employee, so clock-out was broken for its primary
        audience. ``/me`` exposes exactly the caller's single in-progress timesheet, so the
        old "more than one open" ambiguity cannot arise here. Raises when the caller is
        not clocked in. The cache is dropped first, since they may have clocked in or out
        on another device moments ago.
        """
        self._http.invalidate()
        timesheet_id = in_progress_timesheet_id(await self.whoami())
        if timesheet_id is None:
            raise DeputyError(
                "No in-progress timesheet found to clock out of.",
                hint="Clock in first, or pass an explicit timesheet_id.",
            )
        return timesheet_id


def _as_model(data: Any, model_cls: type[_ModelT]) -> _ModelT:
    """Validate a Deputy write response into ``model_cls``.

    Deputy write endpoints return the affected record as a JSON object; a few wrap it
    in a single-element list. Anything else (empty/None/non-dict) is surfaced as a
    clear error rather than silently producing an empty model. So is a record that cannot
    be read; either way Deputy has already accepted the write, and the error says so.
    """
    record = data[0] if isinstance(data, list) and data else data
    try:
        return model_cls.from_api(record)
    except DeputyError as exc:
        raise DeputyError(
            exc.message, hint="The write may still have applied; re-read to confirm."
        ) from exc


def _aware(moment: datetime) -> datetime:
    """Read a naive datetime as UTC, so the result never depends on the host's timezone."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _to_unix_str(moment: datetime) -> str:
    """Convert an aware datetime to Unix seconds as a string (Deputy's documented form)."""
    return str(int(moment.timestamp()))


def _parse_recurrence(repeat: str) -> dict[str, Any]:
    """Parse an iCal RRULE-style string into Deputy's ``recurrence`` object.

    Accepts ``KEY=VALUE`` pairs separated by ``;`` (case-insensitive keys), e.g.
    ``"FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE"``. The only keys: ``FREQ`` (required,
    ``WEEKLY``/``MONTHLY``), ``INTERVAL`` (positive int, default 1), ``BYDAY``
    (comma-separated MO..SU), ``BYMONTHDAY`` (int). Raises :class:`DeputyError` on any
    malformed input so the failure is actionable rather than a silent bad payload.
    """
    fields: dict[str, str] = {}
    for token in repeat.split(";"):
        token = token.strip()
        if not token:
            continue
        if "=" not in token:
            raise DeputyError(
                f"Malformed recurrence token '{token}'.",
                hint="Use KEY=VALUE pairs, e.g. FREQ=WEEKLY;INTERVAL=1;BYDAY=MO.",
            )
        key, value = token.split("=", 1)
        fields[key.strip().upper()] = value.strip()

    unsupported = sorted(fields.keys() - _RRULE_KEYS)
    if unsupported:
        raise DeputyError(
            f"Unsupported recurrence key(s): {', '.join(unsupported)}.",
            hint=(
                f"Use only {', '.join(sorted(_RRULE_KEYS))}. A repeating block cannot be given "
                "an end here: for a limited period, record each date as its own block."
            ),
        )

    freq = fields.get("FREQ", "").upper()
    if freq not in _RRULE_FREQS:
        raise DeputyError(
            f"Recurrence FREQ must be one of {sorted(_RRULE_FREQS)}.",
            hint="Example: FREQ=WEEKLY;INTERVAL=1;BYDAY=MO",
        )
    recurrence: dict[str, Any] = {"FREQ": freq, "INTERVAL": _parse_interval(fields)}

    byday = fields.get("BYDAY")
    if byday:
        days = [day.strip().upper() for day in byday.split(",") if day.strip()]
        invalid = [day for day in days if day not in _RRULE_DAYS]
        if invalid:
            raise DeputyError(
                f"Invalid recurrence BYDAY value(s): {invalid}.",
                hint=f"Use two-letter days from {sorted(_RRULE_DAYS)}.",
            )
        recurrence["BYDAY"] = ",".join(days)

    bymonthday = fields.get("BYMONTHDAY")
    if bymonthday is not None:
        recurrence["BYMONTHDAY"] = _parse_monthday(bymonthday)

    return recurrence


def _parse_interval(fields: dict[str, str]) -> int:
    """Parse ``INTERVAL`` (default 1); must be a positive integer."""
    raw = fields.get("INTERVAL")
    if raw is None:
        return 1
    try:
        interval = int(raw)
    except ValueError as exc:
        raise DeputyError(
            f"Recurrence INTERVAL must be an integer, got '{raw}'.",
            hint="Example: INTERVAL=2 for fortnightly.",
        ) from exc
    if interval < 1:
        raise DeputyError(
            "Recurrence INTERVAL must be >= 1.",
            hint="Use 1 for weekly, 2 for fortnightly, etc.",
        )
    return interval


def _parse_monthday(raw: str) -> int:
    """Parse ``BYMONTHDAY`` as a day-of-month (1..31)."""
    try:
        day = int(raw)
    except ValueError as exc:
        raise DeputyError(
            f"Recurrence BYMONTHDAY must be an integer, got '{raw}'.",
            hint="Use a day of the month, e.g. BYMONTHDAY=6.",
        ) from exc
    if not 1 <= day <= 31:
        raise DeputyError(
            f"Recurrence BYMONTHDAY must be between 1 and 31, got {day}.",
            hint="Use a valid day of the month.",
        )
    return day
