"""``deputy-mcp doctor``: each blocking step is named, with its fix, and exits 1."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from deputy_mcp import cli
from deputy_mcp.token_store import FileTokenStore, OAuthTokens

PayloadFactory = Any


@pytest.fixture
def install(
    deputy_env: dict[str, str],
    deputy_api: respx.MockRouter,
    make_whoami: PayloadFactory,
    make_roster: PayloadFactory,
) -> respx.MockRouter:
    """An install that answers everything the checks ask."""
    deputy_api.get("/me").mock(return_value=httpx.Response(200, json=make_whoami()))
    deputy_api.get("/my/roster").mock(return_value=httpx.Response(200, json=[]))
    deputy_api.post("/resource/Roster/QUERY").mock(
        return_value=httpx.Response(200, json=[make_roster()])
    )
    return deputy_api


def _lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return capsys.readouterr().out.splitlines()


def test_a_working_setup_is_ready(
    install: respx.MockRouter, capsys: pytest.CaptureFixture[str], test_token: str
) -> None:
    assert cli.main(["doctor"]) == 0
    lines = _lines(capsys)
    assert lines[0] == "[ok] Settings: Access mode: API token."
    assert "[ok] Team data: This account can read the team's roster." in lines
    assert any(line.startswith("[info] Actions: Off") for line in lines)
    assert lines[-1] == "Ready."
    assert test_token not in "".join(lines)
    assert {c.request.method for c in install.calls if "QUERY" not in c.request.url.path} == {"GET"}


def test_an_employee_without_manager_access_is_still_ready(
    install: respx.MockRouter, capsys: pytest.CaptureFixture[str]
) -> None:
    install.post("/resource/Roster/QUERY").mock(return_value=httpx.Response(403))
    assert cli.main(["doctor"]) == 0
    assert any(line.startswith("[info] Team data: Needs manager") for line in _lines(capsys))


def test_a_rejected_token_is_the_one_failure(
    install: respx.MockRouter, capsys: pytest.CaptureFixture[str]
) -> None:
    install.get("/me").mock(return_value=httpx.Response(401))
    assert cli.main(["doctor", "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)
    assert [check["name"] for check in checks if check["status"] == "fail"] == ["Connection"]
    assert "DEPUTY_API_TOKEN" in checks[-1]["detail"]


def test_missing_settings_say_how_to_start(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor"]) == 1
    lines = _lines(capsys)
    assert lines[0].startswith("[fail] Settings: No Deputy credentials found")
    assert "[REDACTED]" not in lines[0]  # the redaction must not eat our own instructions
    assert lines[-1].startswith("Not ready")


def test_oauth_without_a_sign_in_points_at_login(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_ID", "fictional-client")
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_SECRET", "fictional-secret")
    assert cli.main(["doctor"]) == 1
    assert "[fail] Sign-in: Not signed in yet. Run 'deputy-mcp login'." in _lines(capsys)


def test_oauth_signed_in_reaches_the_install(
    install: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
    install_base: str,
) -> None:
    monkeypatch.delenv("DEPUTY_API_TOKEN")
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_ID", "fictional-client")
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_SECRET", "fictional-secret")
    FileTokenStore(tmp_path / "token.json").save(
        OAuthTokens("fictional-access", "fictional-refresh", 4_100_000_000.0, install_base)
    )
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert f"[ok] Sign-in: Signed in to {install_base}." in out
    assert "fictional-" not in out


def test_an_api_token_that_hides_the_sign_in_is_mentioned(
    install: respx.MockRouter, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_ID", "fictional-client")
    assert cli.main(["doctor"]) == 0
    assert "DEPUTY_OAUTH_* settings are ignored" in capsys.readouterr().out


@pytest.mark.parametrize(("status", "code"), [(200, 0), (404, 1)])
def test_calendar_feed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: int, code: int
) -> None:
    feed = "https://cloud-nine-cafe.eu.deputy.com/ical/feedtoken123.ics"
    monkeypatch.setenv("DEPUTY_CALENDAR_URL", feed)
    with respx.mock:
        respx.get(feed).mock(
            return_value=httpx.Response(status, text="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
        )
        assert cli.main(["doctor"]) == code
    out = capsys.readouterr().out
    assert ("[ok] Calendar feed" if status == 200 else "[fail] Calendar feed") in out
    assert "feedtoken123" not in out
