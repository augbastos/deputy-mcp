"""``deputy_login``: present only with OAuth credentials, stdout-clean, stores tokens."""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx
from fastmcp import Client

from deputy_mcp import oauth
from deputy_mcp.client.errors import DeputyAuthError
from deputy_mcp.config import DeputyConfig
from deputy_mcp.server import create_server
from deputy_mcp.token_store import OAuthTokens, resolve_token_store

from . import tool_text

_ORIGIN = "https://acme.eu.deputy.com"


def _store_path():  # type: ignore[no-untyped-def]
    return DeputyConfig.from_env().token_store_path


@pytest.fixture
def oauth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setenv("DEPUTY_OAUTH_CLIENT_SECRET", "client-secret")


async def _tool_names() -> set[str]:
    async with Client(create_server()) as client:
        return {t.name for t in await client.list_tools()}


async def test_login_tool_absent_without_oauth_credentials(deputy_env: dict[str, str]) -> None:
    assert "deputy_login" not in await _tool_names()


async def test_login_tool_stores_tokens_and_keeps_stdout_clean(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tokens = OAuthTokens("acc-new", "ref-new", time.time() + 3600, base_url=_ORIGIN)

    async def fake_flow(config: object, *, open_browser: bool = True) -> OAuthTokens:
        assert open_browser
        print("Opening your browser to authorize Deputy MCP.")
        return tokens

    monkeypatch.setattr(oauth, "run_login_flow", fake_flow)
    async with Client(create_server()) as client:
        assert "deputy_login" in {t.name for t in await client.list_tools()}
        text = tool_text(await client.call_tool("deputy_login", {}))

    assert "Signed in to Deputy" in text
    assert "acc-new" not in text and "ref-new" not in text
    stored = resolve_token_store(_store_path(), "client-id").load()
    assert stored is not None and stored.access_token == "acc-new"
    captured = capsys.readouterr()
    assert "Opening your browser" not in captured.out
    assert "Opening your browser" in captured.err


async def test_login_tool_reports_failure_without_raising(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_flow(config: object, *, open_browser: bool = True) -> OAuthTokens:
        raise DeputyAuthError("Timed out waiting for the Deputy authorization callback.")

    monkeypatch.setattr(oauth, "run_login_flow", failing_flow)
    async with Client(create_server()) as client:
        text = tool_text(await client.call_tool("deputy_login", {}))

    assert text.startswith("Deputy sign-in did not complete: Timed out")
    assert resolve_token_store(_store_path(), "client-id").load() is None


async def test_login_switches_the_running_server_to_the_new_account(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEPUTY_ALLOW_WRITES", "true")
    store = resolve_token_store(_store_path(), "client-id")
    store.save(OAuthTokens("acc-alex", "ref-alex", time.time() + 3600, base_url=_ORIGIN))
    people = {"Bearer acc-alex": (101, "Alex Rivera"), "Bearer acc-sam": (102, "Sam O'Brien")}

    async def fake_flow(config: object, *, open_browser: bool = True) -> OAuthTokens:
        return OAuthTokens("acc-sam", "ref-sam", time.time() + 3600, base_url=_ORIGIN)

    def me(request: httpx.Request) -> httpx.Response:
        employee_id, name = people[request.headers["Authorization"]]
        record = {"EmployeeId": employee_id, "Name": name, "InProgressTS": None}
        return httpx.Response(200, json=record)

    monkeypatch.setattr(oauth, "run_login_flow", fake_flow)
    with respx.mock(base_url=f"{_ORIGIN}/api/v1", assert_all_called=False) as router:
        router.get("/me").mock(side_effect=me)
        router.post("/resource/Company/QUERY").mock(return_value=httpx.Response(200, json=[]))
        start = router.post("/supervise/timesheet/start").mock(
            return_value=httpx.Response(200, json={"Id": 1, "IsInProgress": True})
        )
        async with Client(create_server()) as client:
            await client.call_tool("deputy_clock_in", {"area_id": 11})
            await client.call_tool("deputy_login", {})
            who = tool_text(await client.call_tool("deputy_whoami", {}))
            await client.call_tool("deputy_clock_in", {"area_id": 11})

    assert "Sam O'Brien" in who
    assert json.loads(start.calls.last.request.content)["intEmployeeId"] == 102
