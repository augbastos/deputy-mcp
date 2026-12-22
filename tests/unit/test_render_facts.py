"""Renderers state only what the record says: no borrowed names, no invented status."""

from __future__ import annotations

from deputy_mcp.client.models import Employee, OperationalUnit, Roster, Timesheet
from deputy_mcp.render import (
    render_areas,
    render_employee_list,
    render_roster_list,
    render_timesheet_list,
    resolve_timezone,
    to_json,
)


def test_employee_location_is_not_named_after_an_area_with_the_same_id() -> None:
    text = render_employee_list([Employee(Id=102, DisplayName="Sam O'Brien", Company=2)])
    assert "location #2" in text


def test_missing_active_flag_is_not_reported_as_inactive() -> None:
    assert "inactive" not in render_areas([OperationalUnit(Id=11, OperationalUnitName="Kitchen")])
    assert "archived" not in render_employee_list([Employee(Id=102, DisplayName="Sam O'Brien")])
    assert "inactive" in render_areas([OperationalUnit(Id=11, Active=False)])
    assert "archived" in render_employee_list([Employee(Id=102, Active=False)])


def test_discarded_timesheet_is_marked_and_not_counted_as_worked() -> None:
    kept = Timesheet(Id=1, StartTime=0, EndTime=3600, TotalTime=1.0)
    dropped = Timesheet(Id=2, StartTime=0, EndTime=3600, TotalTime=1.0, Discarded=True)
    text = render_timesheet_list([kept, dropped], *resolve_timezone(None))
    assert "Total worked: 1.00h" in text
    assert text.count("[discarded]") == 1


def test_json_drops_deputys_profile_metadata() -> None:
    meta = {"CreatorInfo": {"DisplayName": "Jo Murphy", "Photo": "https://photo.example/signed"}}
    for record in (Roster(Id=1, _DPMetaData=meta), Timesheet(Id=1, _DPMetaData=meta)):
        text = to_json([record])
        assert '"Id": 1' in text
        assert "Jo Murphy" not in text and "photo.example" not in text


def test_area_name_comes_from_the_record_when_no_area_list_was_read() -> None:
    meta = {"OperationalUnitInfo": {"Id": 12, "OperationalUnitName": "Kitchen"}}
    shift = Roster(Id=1, StartTime=0, EndTime=3600, OperationalUnit=12, _DPMetaData=meta)
    text = render_roster_list([shift], *resolve_timezone(None))
    assert "Kitchen" in text and "Area #12" not in text


def test_open_shift_shows_the_id_needed_to_claim_it() -> None:
    shift = Roster(Id=9001, StartTime=0, EndTime=3600, Open=True)
    assert "9001" in render_roster_list([shift], *resolve_timezone(None))


def test_leave_is_marked_and_not_counted_as_worked() -> None:
    leave = Timesheet(Id=3, StartTime=0, EndTime=3600, TotalTime=8.0, LeaveId=4)
    text = render_timesheet_list([leave], *resolve_timezone(None))
    assert "Total worked: 0.00h" in text and "[leave]" in text


def test_deputy_metadata_is_dropped_at_every_depth() -> None:
    area = {
        "Id": 11,
        "_DPMetaData": {"CreatorInfo": {"Photo": "https://example.com/p"}},
        "EmployeeObject": {"Id": 101, "Email": "alex.rivera@example.com"},
    }
    for record in (
        OperationalUnit.from_api(area),
        Roster.from_api({"Id": 9001, "OperationalUnitObject": area}),
    ):
        text = to_json([record])
        assert "example.com" not in text
        assert "11" in text
