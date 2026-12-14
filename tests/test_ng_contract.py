"""Every tool on a Harmony-NG hub, through the MCP layer, with the real NgApi talking to the fake hub over sockets.

The registry is mixed, as a household's would be: the Living Room is a stock hub, the Den a stock-protocol hub
that has nothing on 8089 (what Melodious looks like to the probe), both through conftest's in-process aioharmony
fakes; the Office runs Harmony-NG (sim/fake_ng_hub.py on 127.0.0.1 with its own port, so this runs without
extra loopback addresses). The point is that every rule in CLAUDE.md applies to the Office unchanged (the busy
guard, rate limits, dry run, the multi-hub rules, the sleep timer, history), and that the tools Harmony-NG has
nothing for say so instead of guessing. The stock hubs' own tests run unchanged elsewhere.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from harmony_mcp import firmware, server
from harmony_mcp.client import HubClient
from harmony_mcp.config import load_settings
from harmony_mcp.doctor import render, run_doctor, to_json
from harmony_mcp.firmware import Firmware
from harmony_mcp.hubs import HubRegistry
from harmony_mcp.ng_client import NgApi
from harmony_mcp.sim.fake_ng_hub import FakeHarmonyNg

from .conftest import DEN, LIVING, WATCH_SHIELD
from .test_contract import eventually

pytestmark = pytest.mark.anyio

TOKEN = "pat_" + "0123456789abcdef" * 2  # made up, shaped like a real one (docs/API.md 11.3)
OFFICE = "127.0.0.1"
NG = Firmware("harmony-ng", "4.0.0", "hub_daemon answered /health on port 8089")
MELODIOUS = Firmware("stock", detail="nothing answered on port 8089 (connection refused)")


def probe_by_host(ng_hosts: set[str]) -> Callable[..., Any]:
    async def probe(host: str, *, port: int) -> Firmware:
        return NG if host in ng_hosts else MELODIOUS

    return probe


@pytest.fixture
async def office() -> AsyncIterator[FakeHarmonyNg]:
    fake = FakeHarmonyNg(name="Office", token=TOKEN)
    await fake.start()
    yield fake
    await fake.stop()


def write(config_dir: Any, office: FakeHarmonyNg, **entry: Any) -> None:
    hub = {"host": OFFICE, "name": "Office", "token": TOKEN, **entry}
    if hub["token"] is None:
        del hub["token"]
    path = config_dir / "config.json"
    path.write_text(json.dumps({"hubs": [{"host": LIVING}, {"host": DEN, "name": "Den"}, hub], "ng_port": office.port}))
    path.chmod(0o600)


async def open_client(monkeypatch: pytest.MonkeyPatch, factory: Any) -> Any:
    from mcp import Client

    monkeypatch.setattr(firmware, "probe", probe_by_host({OFFICE}))
    monkeypatch.setattr(server, "HubRegistry", lambda s: HubRegistry(s, api_factory=factory))
    c = Client(server.mcp)
    await c.__aenter__()
    await eventually(lambda: all(h.tried.is_set() for h in server.hubs().hubs))
    return c


@pytest.fixture
async def mcp(config_dir, office, factory, monkeypatch) -> AsyncIterator[Any]:
    write(config_dir, office)
    c = await open_client(monkeypatch, factory)
    await eventually(lambda: all(h.available for h in server.hubs().hubs))
    yield c
    await c.__aexit__(None, None, None)


def ng_hub() -> HubClient:
    return server.hubs().hubs[2]


async def call(c: Any, tool: str, **args: Any) -> Any:
    """structured_content, or the error text."""
    r = await c.call_tool(tool, args)
    return r.content[0].text if r.is_error else r.structured_content


# --- reads ------------------------------------------------------------------------------------------
async def test_status_of_a_mixed_registry(mcp, office, fakes):
    hubs = (await call(mcp, "harmony_get_status"))["hubs"]
    assert [(h["hub"], h["reachable"], h["backend"], h["firmware"], h["problem"]) for h in hubs] == [
        ("Living Room", True, "stock", "4.15.600", None),
        ("Den", True, "stock", "4.15.600", None),  # nothing on 8089: Melodious or stock, the Logitech protocol
        ("Office", True, "harmony-ng", "4.0.0", None),
    ]
    assert fakes[LIVING].connect_calls == 1 and fakes[DEN].connect_calls == 1


async def test_lists(mcp):
    acts = await call(mcp, "harmony_list_activities", hub="Office")
    assert [(a["name"], a["ref"], a["running"]) for a in acts["result"]] == [
        ("Watch TV", "Office/Watch TV", False),
        ("Watch Shield", "Office/Watch Shield", False),
        ("Listen to Music", "Office/Listen to Music", False),
    ]
    devs = (await call(mcp, "harmony_list_devices", hub="Office"))["result"]
    assert [(d["name"], d["manufacturer"], d["commands"]) for d in devs][0] == ("Office TV", "LG", 21)
    cmds = await call(mcp, "harmony_list_commands", target="Office/Office Sound Bar")
    assert [c["name"] for c in cmds["commands"]] == ["PowerToggle", "VolumeUp", "VolumeDown", "Mute", "InputOptical"]
    assert {c["device"] for c in cmds["commands"]} == {"Office Sound Bar"}
    text = await call(mcp, "harmony_list_commands", target="Office/Watch TV")
    assert "runs Harmony-NG, whose activities don't say which device gets which button" in text
    assert "Watch TV uses Office TV, Office Sound Bar" in text


async def test_describe_lists_devices_with_unknown_state(mcp):
    d = await call(mcp, "harmony_describe_activity", activity="Office/Watch Shield")
    assert d["expected_state"] == "unknown" and d["buttons"] == []
    assert [(x["name"], x["power"], x["input"]) for x in d["devices"]] == [
        ("Office TV", "unknown", None),
        ("Office Shield", "unknown", None),
        ("Office Sound Bar", "unknown", None),
    ]
    assert d["note"].startswith("This hub runs Harmony-NG")


# --- activities -------------------------------------------------------------------------------------
async def test_start_switch_and_power_off(mcp, office):
    r = await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    assert (r["outcome"], r["sent"]) == ("done", ["start_activity activity=1 (Watch TV)"])
    r = await call(mcp, "harmony_start_activity", activity="Watch TV", hub="Office")  # the Den has one too
    assert r["outcome"] == "unchanged" and office.started == ["1"]
    r = await call(mcp, "harmony_start_activity", activity="Office/Watch Shield")
    assert r["outcome"] == "done"
    status = (await call(mcp, "harmony_get_status"))["hubs"][2]
    assert (status["power"], status["current_activity"]) == ("on", {"id": 2, "name": "Watch Shield"})
    r = await call(mcp, "harmony_power_off")  # the one hub that is on
    assert r["results"] == [
        {"hub": "Office", "outcome": "done", "detail": "Power off Office", "sent": ["stop_activity (power off)"]}
    ]
    assert office.started == ["1", "2", "-1"]
    r = await call(mcp, "harmony_power_off", hub="Office")
    assert r["results"][0]["outcome"] == "unchanged"


async def test_a_name_on_two_hubs_is_never_guessed(mcp, office, fakes):
    text = await call(mcp, "harmony_start_activity", activity="Watch Shield")
    assert "exists on Living Room, Office; pass hub to choose" in text
    assert office.started == [] and fakes[LIVING].started == []
    r = await call(mcp, "harmony_start_activity", activity="Watch Shield", hub="Living Room")
    assert r["outcome"] == "done" and fakes[LIVING].started == [WATCH_SHIELD] and office.started == []
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    text = await call(mcp, "harmony_power_off")  # two hubs on now
    assert "Several hubs are on (Living Room, Office)" in text


async def test_dry_run_sends_nothing(mcp, office):
    ng_hub().dry_run = True
    r = await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    assert (r["outcome"], r["sent"]) == ("dry_run", ["start_activity activity=1 (Watch TV)"])
    r = await call(mcp, "harmony_send_command", command="Mute", device="Office/Office TV")
    assert (r["outcome"], r["sent"]) == ("dry_run", ["send_command Office TV/Mute"])
    assert office.started == [] and office.presses == []


# --- presses ----------------------------------------------------------------------------------------
async def test_presses_need_a_device(mcp, office):
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    text = await call(mcp, "harmony_send_command", command="VolumeUp")
    assert (
        "can't send through Watch TV. Name the device (device=...): Watch TV uses Office TV, Office Sound Bar" in text
    )
    r = await call(mcp, "harmony_send_command", command="volume up", device="Office Sound Bar", repeat=3, delay_ms=250)
    assert r["outcome"] == "done" and r["sent"] == ["send_command Office Sound Bar/VolumeUp"] * 3
    assert office.presses == [
        {"action": "send_command", "deviceId": "5", "command": "VolumeUp", "num_repeats": 3, "delay_secs": 0.25}
    ]
    r = await call(mcp, "harmony_send_command", command="OK", device="Office TV", hold_ms=800)
    assert office.presses[-1] == {"action": "send_command", "deviceId": "3", "command": "OK", "hold_secs": 0.8}
    text = await call(mcp, "harmony_send_command", command="Explode", device="Office TV")
    assert "Explode" in text and "harmony_list_commands" in text  # resolved through the Catalog, never sent


async def test_tune_channel(mcp, office):
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    text = await call(mcp, "harmony_tune_channel", channel="702")
    assert "Name the device" in text and office.presses == []
    r = await call(mcp, "harmony_tune_channel", channel="7-2", device="Office TV", enter=True)
    assert r["outcome"] == "done"
    assert office.presses == [
        {"action": "send_command", "deviceId": "3", "command": ["7", "-", "2", "OK"], "delay_secs": 0.4}
    ]


async def test_fix_device_refuses_and_sends_nothing(mcp, office):
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    text = await call(mcp, "harmony_fix_device", device="Office TV", problem="is_off")
    assert "doesn't record what each activity expects of a device" in text and office.presses == []


async def test_the_busy_guard_holds_while_the_hub_reports_a_transition(mcp, office):
    """A start from the remote: the hub's pushed activity_state is what makes the Office busy here."""
    office.gate = asyncio.Event()
    remote = asyncio.ensure_future(office.remote_start("2"))
    await eventually(lambda: ng_hub().starting_id is not None)
    status = (await call(mcp, "harmony_get_status"))["hubs"][2]
    assert status["transition"] in ("starting Watch Shield", "starting an activity")
    text = await call(mcp, "harmony_send_command", command="Mute", device="Office TV")
    assert "Office is busy starting" in text
    text = await call(mcp, "harmony_start_activity", activity="Office/Listen to Music")
    assert "Office is busy starting" in text
    assert office.presses == [] and office.started == ["2"]
    office.gate.set()
    await remote
    await eventually(lambda: ng_hub().starting_id is None)
    assert (await call(mcp, "harmony_send_command", command="Mute", device="Office TV"))["outcome"] == "done"


async def test_force_skips_our_guard_and_the_hub_queues_it(mcp, office):
    """H-FORCE-OFF on Harmony-NG: the power off goes out mid-start and the hub runs it after the start."""
    office.gate = asyncio.Event()
    start = asyncio.ensure_future(call(mcp, "harmony_start_activity", activity="Office/Watch TV"))
    await eventually(lambda: office.busy())
    off = asyncio.ensure_future(call(mcp, "harmony_power_off", hub="Office", force=True))
    await eventually(lambda: office.queued == "-1")
    office.gate.set()
    assert "interrupted by a later power off" in await start
    assert (await off)["results"][0]["outcome"] == "done"
    assert office.started == ["1", "-1"] and office.activity == "-1"


async def test_rate_limits_apply(mcp, office):
    for _ in range(2):
        assert (await call(mcp, "harmony_send_command", command="Mute", device="Office TV", repeat=10))["outcome"] == (
            "done"
        )
    text = await call(mcp, "harmony_send_command", command="Mute", device="Office TV", repeat=10)
    assert "Rate limit" in text and len(office.presses) == 2


async def test_volume_up_is_capped(mcp, office):
    ng_hub().volume_up_window.limit = 3
    assert (await call(mcp, "harmony_send_command", command="VolumeUp", device="Office TV", repeat=3))[
        "outcome"
    ] == "done"
    text = await call(mcp, "harmony_send_command", command="VolumeUp", device="Office Sound Bar")
    assert "Volume-up limit on Office" in text and len(office.presses) == 1


# --- the sleep timer and history ---------------------------------------------------------------------
async def test_the_sleep_timer_powers_the_office_off(mcp, office, monkeypatch):
    monkeypatch.setattr(HubClient, "sleep_unit", 0.05)
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    r = await call(mcp, "harmony_set_sleep_timer", minutes=1)  # the one hub that is on
    assert (r["hub"], r["outcome"]) == ("Office", "set")
    await eventually(lambda: ng_hub().sleep_last is not None)
    last = (await call(mcp, "harmony_get_status"))["hubs"][2]["last_sleep_timer"]
    assert (last["outcome"], last["detail"]) == ("fired", "The hub was powered off.")
    assert office.started == ["1", "-1"]


async def test_the_remote_turning_it_off_drops_the_timer(mcp, office):
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    await call(mcp, "harmony_set_sleep_timer", minutes=30, hub="Office")
    await office.remote_start("-1")
    await eventually(lambda: ng_hub().sleep_last is not None)
    assert ng_hub().sleep_last["outcome"] == "cancelled" and office.started == ["1", "-1"]  # type: ignore[index]


async def test_history_records_ours_and_the_remotes_once_each(mcp, office):
    await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    await office.remote_start("3")
    await eventually(lambda: ng_hub().activity_id == 3)
    events = (await call(mcp, "harmony_get_history", hub="Office"))["events"]
    assert [(e["kind"], e["from_activity"], e["to_activity"], e["source"]) for e in reversed(events)] == [
        ("recording_started", None, None, None),
        ("change", None, "Watch TV", "this_server"),
        ("change", "Watch TV", "Listen to Music", "elsewhere"),
    ]


async def test_a_change_while_disconnected_is_found_after_the_reconnect(mcp, office, monkeypatch):
    monkeypatch.setattr(NgApi, "reconnect_delay", 0.3)
    await office.drop()
    await eventually(lambda: not ng_hub().available)
    office.activity, office.state = "1", 2  # the remote, while nobody listened: nothing pushed, nothing replayed
    await eventually(lambda: ng_hub().available and ng_hub().activity_id == 1)
    events = (await call(mcp, "harmony_get_history", hub="Office"))["events"]
    assert (events[0]["to_activity"], events[0]["noticed_late"]) == ("Watch TV", True)
    assert ng_hub().reconnect_count == 1


# --- authentication ---------------------------------------------------------------------------------
async def test_a_revoked_token_becomes_the_problem(mcp, office, caplog):
    caplog.set_level(logging.DEBUG)
    await office.revoke()
    await eventually(lambda: ng_hub().problem is not None)
    status = (await call(mcp, "harmony_get_status"))["hubs"][2]
    assert status["reachable"] is False
    assert status["problem"].startswith("Office runs Harmony-NG and refused this server's token (HTTP 401)")
    text = await call(mcp, "harmony_start_activity", activity="Office/Watch TV")
    assert text.endswith(status["problem"]) or status["problem"] in text
    tries = len(office.auth)
    await asyncio.sleep(0.3)
    assert len(office.auth) == tries  # no retry loop
    assert (await call(mcp, "harmony_start_activity", activity="Den/Watch TV"))["outcome"] == "done"  # others fine
    assert TOKEN not in caplog.text


async def test_a_missing_token_is_the_problem_and_nothing_is_asked(config_dir, office, factory, monkeypatch):
    write(config_dir, office, token=None)
    c = await open_client(monkeypatch, factory)
    try:
        status = (await call(c, "harmony_get_status"))["hubs"][2]
        assert (status["reachable"], status["backend"], status["firmware"]) == (False, "harmony-ng", "4.0.0")
        assert "config.json has none for this hub" in status["problem"] and "role user" in status["problem"]
        assert office.requests == []  # the probe here is the test's; nothing reached the hub
    finally:
        await c.__aexit__(None, None, None)


async def test_a_wrong_token_at_startup(config_dir, office, factory, monkeypatch):
    write(config_dir, office, token="pat_" + "e" * 32)
    c = await open_client(monkeypatch, factory)
    try:
        await eventually(lambda: ng_hub().problem is not None)
        assert "refused this server's token (HTTP 401)" in (await call(c, "harmony_get_status"))["hubs"][2]["problem"]
        assert office.auth == ["wrong"]
    finally:
        await c.__aexit__(None, None, None)


async def test_the_token_never_shows(mcp, office, caplog):
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []
    for tool, args in [
        ("harmony_get_status", {}),
        ("harmony_list_devices", {"hub": "Office"}),
        ("harmony_start_activity", {"activity": "Office/Watch TV"}),
        ("harmony_send_command", {"command": "Mute", "device": "Office TV"}),
        ("harmony_send_command", {"command": "Mute"}),
        ("harmony_describe_activity", {"activity": "Office/Watch TV"}),
        ("harmony_power_off", {"hub": "all"}),
    ]:
        r = await mcp.call_tool(tool, args)
        seen.append(json.dumps(r.structured_content) + " ".join(getattr(p, "text", "") for p in r.content))
    seen.append(json.dumps((await mcp.read_resource("harmony://hubs")).contents[0].text))
    seen.append(caplog.text)
    assert seen and all(TOKEN not in s for s in seen)
    assert set(office.auth) == {"bearer"}


# --- doctor ----------------------------------------------------------------------------------------------
async def test_doctor_checks_a_harmony_ng_hub_on_8089(config_dir, office, monkeypatch):
    monkeypatch.setattr(firmware, "probe", probe_by_host({OFFICE}))
    write(config_dir, office)
    (config_dir / "config.json").write_text(
        json.dumps({"hubs": [{"host": OFFICE, "name": "Office", "token": TOKEN}], "ng_port": office.port})
    )
    report = await run_doctor(load_settings(), timeout=2)
    (hub,) = report.hubs
    assert [(c.step, c.ok) for c in hub.checks] == [
        ("firmware", True),
        ("token", True),
        ("api", True),
        ("catalog", True),
    ]
    assert hub.activities == ["Watch TV", "Watch Shield", "Listen to Music"]
    text = render(report)
    assert "Harmony-NG 4.0.0; running: nothing (off)" in text and "3 activities, 3 devices" in text
    assert TOKEN not in text + to_json(report)
    await office.revoke()
    report = await run_doctor(load_settings(), timeout=2)
    assert [(c.step, c.ok) for c in report.hubs[0].checks] == [("firmware", True), ("token", False)]
    assert "the hub refused the token (HTTP 401)" in render(report)
