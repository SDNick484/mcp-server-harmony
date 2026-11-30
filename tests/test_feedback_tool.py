"""harmony_send_feedback: the off-by-default pilot of the shared feedback module (feedback.py).

The shared module's own behaviour (caps, duplicates, the link) is tested in test_feedback.py; this is the
wiring: the switch, the tool's contract, what is scrubbed, and that a failure never becomes an error.
"""

from __future__ import annotations

import json
import stat
import sys
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from harmony_mcp import __version__, feedback, remote, server
from harmony_mcp.config import HubSettings, Settings
from harmony_mcp.tools import ACT, trim_description

from .conftest import LIVING
from .test_tools import TOOL_NAMES, connect, text, tools

pytestmark = pytest.mark.anyio

NAME = "harmony_send_feedback"
REPORT = {"kind": "improvement", "summary": "harmony_list_commands has no filter", "tool": "harmony_list_commands"}


@pytest.fixture
def feedback_on(config_dir, monkeypatch):
    monkeypatch.setenv("HARMONY_FEEDBACK", "on")


@pytest.fixture
async def client(settings, factory, monkeypatch, feedback_on):
    c = await connect(monkeypatch, factory)
    yield c
    await c.__aexit__(None, None, None)


def lines(config_dir) -> list[dict]:
    path = config_dir / server.FEEDBACK_FILE
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# --- the switch --------------------------------------------------------------
async def test_off_by_default_the_tool_is_not_listed(settings, factory, monkeypatch):
    c = await connect(monkeypatch, factory)
    try:
        assert set(await tools(c)) == TOOL_NAMES
        result = await c.call_tool(NAME, REPORT)
        assert result.is_error  # not "saved: false": there is no such tool
    finally:
        await c.__aexit__(None, None, None)


async def test_on_adds_exactly_this_tool(client):
    assert set(await tools(client)) == TOOL_NAMES | {NAME}


async def test_the_config_file_switch_works_too(config_dir, factory, monkeypatch):
    (config_dir / "config.json").write_text(json.dumps({"hubs": [{"host": LIVING}], "feedback": True}))
    c = await connect(monkeypatch, factory)
    try:
        assert NAME in await tools(c)
    finally:
        await c.__aexit__(None, None, None)


async def test_the_environment_can_switch_it_off_again(config_dir, factory, monkeypatch):
    (config_dir / "config.json").write_text(json.dumps({"hubs": [{"host": LIVING}], "feedback": True}))
    monkeypatch.setenv("HARMONY_FEEDBACK", "off")
    c = await connect(monkeypatch, factory)
    try:
        assert set(await tools(c)) == TOOL_NAMES
    finally:
        await c.__aexit__(None, None, None)


async def test_stopping_the_server_takes_the_tool_away(settings, factory, monkeypatch, feedback_on):
    c = await connect(monkeypatch, factory)
    assert NAME in await tools(c)
    await c.__aexit__(None, None, None)
    assert server.mcp._tool_manager.get_tool(NAME) is None and server._feedback is None


# --- the tool's contract (the same checks every tool gets in test_tools) ------------------
async def test_title_description_annotations_and_schema(client):
    t = (await tools(client))[NAME]
    assert t.title and t.description == trim_description(feedback.DESCRIPTION)
    a = t.annotations
    # Nothing leaves the machine: not read-only (it writes a file), not destructive, not open-world.
    assert (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint) == (
        ACT.read_only_hint,
        ACT.destructive_hint,
        ACT.idempotent_hint,
        False,
    )
    schema = t.input_schema
    assert schema["required"] == ["kind", "summary"]
    props = schema["properties"]
    assert tuple(props["kind"]["enum"]) == feedback.KINDS and tuple(props["source"]["enum"]) == feedback.SOURCES
    assert props["source"]["default"] == "agent"
    assert props["summary"]["maxLength"] == feedback.MAX_SUMMARY and props["summary"]["minLength"] == 1
    assert props["detail"]["maxLength"] == feedback.MAX_DETAIL and props["tool"]["maxLength"] == feedback.MAX_TOOL
    assert "hub" not in props  # a report is about the server, not about one hub


async def test_it_is_an_everyday_tool_so_an_automated_caller_cannot_file_by_default(client):
    registered = server.mcp._tool_manager.get_tool(NAME)
    spec = remote.tier_of(registered.fn)
    assert spec is not None and spec.tier == "everyday"
    assert "everyday" not in remote.DEFAULT_AUTOMATION_TIERS


@pytest.mark.parametrize(
    "args",
    [
        {"kind": "praise", "summary": "x"},
        {"kind": "bug", "summary": ""},
        {"kind": "bug", "summary": "x" * (feedback.MAX_SUMMARY + 1)},
        {"kind": "bug", "summary": "x", "tool": "not a tool name"},
        {"kind": "bug", "summary": "x", "source": "robot"},
    ],
)
async def test_arguments_are_constrained(client, config_dir, args):
    assert (await client.call_tool(NAME, args)).is_error
    assert lines(config_dir) == []


# --- a call ------------------------------------------------------------------
async def test_a_call_saves_one_line_and_returns_the_link_to_offer(client, config_dir):
    result = await client.call_tool(NAME, REPORT)
    r = result.structured_content
    assert not result.is_error and (r["saved"], r["status"], r["occurrences"]) == (True, "new", 1)
    [record] = lines(config_dir)
    assert (record["kind"], record["tool"], record["source"]) == ("improvement", "harmony_list_commands", "agent")
    assert (record["server"], record["version"]) == ("harmony", __version__)
    # The link is for this repository, taken from the package metadata, and carries the report.
    homepage = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["urls"]["Homepage"]
    url = urlsplit(r["issue_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == homepage + "/issues/new"
    assert "no filter" in parse_qs(url.query)["title"][0]
    assert "do not open it yourself" in r["hint"] and "read the text first" in r["hint"]
    mode = stat.S_IMODE((config_dir / server.FEEDBACK_FILE).stat().st_mode)
    assert sys.platform == "win32" or mode == 0o600  # owner only, like history.jsonl


async def test_a_repeat_counts_against_the_first(client, config_dir):
    await client.call_tool(NAME, REPORT)
    again = (
        await client.call_tool(NAME, {**REPORT, "summary": "Harmony_list_commands has NO filter!"})
    ).structured_content
    assert (again["saved"], again["status"], again["occurrences"]) == (True, "duplicate", 2)
    assert "issue_url" in again
    [record] = lines(config_dir)
    assert record["occurrences"] == 2


async def test_an_address_never_reaches_the_file_or_the_link(client, config_dir):
    detail = (
        f"The hub at {LIVING} (aa:bb:cc:dd:ee:ff) answered; contact me at alex@example.com. "
        "Authorization: Bearer hunter2hunter2"
    )
    r = (
        await client.call_tool(NAME, {**REPORT, "detail": detail, "summary": f"{LIVING} refused it"})
    ).structured_content
    assert r["saved"] is True
    stored = (config_dir / server.FEEDBACK_FILE).read_text()
    for secret in (LIVING, "aa:bb:cc:dd", "alex@example.com", "hunter2hunter2"):
        assert secret not in stored
        assert secret not in r["issue_url"]
        assert secret.replace(":", "%3A").replace("@", "%40") not in r["issue_url"]
    assert "<hub>" in stored  # the configured hub's address is taken out whole, not just masked


def test_the_scrub_removes_a_configured_hub_name_and_masks_the_rest():
    scrub = server._feedback_scrub(Settings(hubs=(HubSettings("Den-Hub.example.com"), HubSettings("192.0.2.9"))))
    out = scrub("den-hub.example.com is at 198.51.100.7, and 192.0.2.9 is the other")
    assert "example.com" not in out and "198.51.100.7" not in out and "192.0.2.9" not in out
    assert out.count("<hub>") == 2


async def test_a_write_failure_is_reported_in_the_result_not_raised(client, config_dir):
    (config_dir / server.FEEDBACK_FILE).mkdir()  # a directory where the file should be: every write fails
    result = await client.call_tool(NAME, REPORT)
    assert not result.is_error, text(result)
    r = result.structured_content
    assert r["saved"] is False and r["status"] == "error" and "issue_url" not in r and "occurrences" not in r
    assert "could not be saved" in r["message"]


async def test_other_tools_are_unaffected_by_a_failed_write(client, config_dir):
    (config_dir / server.FEEDBACK_FILE).mkdir()
    await client.call_tool(NAME, REPORT)
    assert not (await client.call_tool("harmony_get_status", {})).is_error


async def test_no_tool_reads_a_report_back(client):
    # A report is model-written text for a person to judge; nothing hands it back to a model as fact.
    assert [n for n in await tools(client) if "feedback" in n] == [NAME]
    assert not any("feedback" in str(t.output_schema) for n, t in (await tools(client)).items() if n != NAME)
