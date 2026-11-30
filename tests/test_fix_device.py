"""harmony_fix_device: resend one device's power or input toward what the running activity expects.

The refusals matter more than the happy path: the tool sends power commands on the caller's word, so every
case where that word and the hub's expectation don't line up must send nothing. Each refusal test checks
the fake hub saw no press at all.

Fixtures (sim/fixtures/living_room.json): "Watch Shield" wants the Onkyo on at STRM BOX (discrete PowerOn and
PowerOff, InputStrmBox), the Shield on (no power commands) and the TV on at HDMI 1 (PowerToggle only, relative
power, InputHdmi1). "Listen to Music" wants the Onkyo on at NET and the Shield and TV off. Other shapes (no
fixit, hand-powered, stepped inputs, an unmatched input) are made per test from a copy.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from harmony_mcp import server
from harmony_mcp.catalog import Catalog, Command, Device
from harmony_mcp.fix import input_command
from harmony_mcp.ratelimit import TokenBucket
from harmony_mcp.remote import tier_of

from .conftest import LISTEN_MUSIC, LIVING, ONKYO, SAMPLE_CONFIG, TV, WATCH_SHIELD, FakeHarmonyAPI
from .test_tools import connect, text, tools

pytestmark = pytest.mark.anyio

RECORDED = Path(__file__).parent / "fixtures" / "recorded"


def config_with(activity_id: int, fixit: dict[str, Any] | None = None, **entries: dict[str, Any]) -> dict[str, Any]:
    """A copy of the Living Room config. fixit=None with no entries removes the activity's fixit; each
    entries key ("d71000003") replaces that device's fixit entry."""
    cfg = copy.deepcopy(SAMPLE_CONFIG)
    act = next(a for a in cfg["activity"] if a["id"] == str(activity_id))
    if fixit is None and not entries:
        act["fixit"] = None
    for key, entry in entries.items():
        did = key.removeprefix("d")
        act["fixit"][did] = {"id": did, **entry}
    return cfg


def add_commands(cfg: dict[str, Any], device_id: int, *names: str) -> dict[str, Any]:
    dev = next(d for d in cfg["device"] if d["id"] == str(device_id))
    fns = [
        {"name": n, "label": n, "action": json.dumps({"command": n, "type": "IRCommand", "deviceId": str(device_id)})}
        for n in names
    ]
    dev["controlGroup"].append({"name": "Extra", "function": fns})
    return cfg


async def client_for(monkeypatch, factory, fakes, *, running: int | None, config: dict[str, Any] | None = None):
    """An MCP client on the Living Room hub, already on `running` (None: off)."""
    fake = FakeHarmonyAPI(SAMPLE_CONFIG if config is None else config, "Living Room")
    fake.activity_id = -1 if running is None else running
    fakes[LIVING] = fake
    return await connect(monkeypatch, factory), fake


class Clients:
    """Builds MCP clients on the Living Room hub and closes whatever a test left open.

    One at a time: the server's hub registry is a module global, so close one before building the next.
    """

    def __init__(self, monkeypatch, factory, fakes) -> None:
        self.args = (monkeypatch, factory, fakes)
        self.open: list[Any] = []

    async def __call__(self, running: int | None = WATCH_SHIELD, config: dict[str, Any] | None = None):
        c, fake = await client_for(*self.args, running=running, config=config)
        self.open.append(c)
        return c, fake

    async def close(self, c) -> None:
        self.open.remove(c)
        await c.__aexit__(None, None, None)


@pytest.fixture
async def make(settings, factory, fakes, monkeypatch):
    clients = Clients(monkeypatch, factory, fakes)
    yield clients
    for c in list(clients.open):
        await clients.close(c)


async def fix(c, device: str, problem: str, **args):
    return await c.call_tool("harmony_fix_device", {"device": device, "problem": problem, **args})


def refused(result, *fragments: str) -> str:
    assert result.is_error, result.structured_content
    msg = text(result)
    for f in fragments:
        assert f in msg, msg
    return msg


# --- the contract the model sees --------------------------------------------------------------
async def test_schema_tier_and_annotations(make):
    c, _ = await make()
    t = (await tools(c))["harmony_fix_device"]
    props = t.input_schema["properties"]
    assert t.input_schema["required"] == ["device", "problem"]
    assert set(props["problem"]["enum"]) == {"is_off", "is_on", "wrong_input"}
    assert "hub" in props
    # Not idempotent: a toggle sent twice undoes itself. Never destructive, like every tool here.
    assert t.annotations.idempotent_hint is False and t.annotations.destructive_hint is False
    assert tier_of(server.harmony_fix_device).tier == "everyday"  # it can turn things on, like send_command


async def test_problem_outside_the_enum_is_rejected_before_anything_runs(make):
    c, fake = await make()
    r = await fix(c, "Onkyo AV Receiver", "is_broken")
    assert r.is_error and fake.presses() == []


# --- each problem, discrete and toggle-only ---------------------------------------------------
async def test_is_off_sends_the_discrete_power_on(make):
    c, fake = await make()
    r = await fix(c, "Onkyo AV Receiver", "is_off")
    assert not r.is_error, text(r)
    sc = r.structured_content
    assert sc["outcome"] == "done" and "PowerOn" in sc["detail"] and "Watch Shield expects it on" in sc["detail"]
    assert "toggle" not in sc["detail"]
    assert fake.presses() == [(ONKYO, "PowerOn")]
    assert fake.started == []  # the activity is not restarted


async def test_is_off_with_only_a_toggle_sends_the_toggle_and_warns(make):
    c, fake = await make()
    r = await fix(c, "Living Room TV", "is_off")
    detail = r.structured_content["detail"]
    assert "PowerToggle" in detail and "second toggle undoes the first" in detail
    assert fake.presses() == [(TV, "PowerToggle")]


async def test_is_on_sends_the_discrete_power_off(make):
    cfg = config_with(LISTEN_MUSIC, d71000001={"Power": "Off"})
    c, fake = await make(LISTEN_MUSIC, cfg)
    r = await fix(c, "Onkyo AV Receiver", "is_on")
    assert "PowerOff" in r.structured_content["detail"]
    assert fake.presses() == [(ONKYO, "PowerOff")]


async def test_is_on_with_only_a_toggle_sends_the_toggle(make):
    c, fake = await make(LISTEN_MUSIC)
    r = await fix(c, "Living Room TV", "is_on")
    assert "Listen to Music expects it off" in r.structured_content["detail"]
    assert fake.presses() == [(TV, "PowerToggle")]


async def test_wrong_input_resends_the_expected_input(make):
    c, fake = await make()
    r = await fix(c, "Onkyo AV Receiver", "wrong_input")
    assert "InputStrmBox" in r.structured_content["detail"] and "STRM BOX" in r.structured_content["detail"]
    r = await fix(c, "Living Room TV", "wrong_input")
    assert "InputHdmi1" in r.structured_content["detail"]
    assert fake.presses() == [(ONKYO, "InputStrmBox"), (TV, "InputHdmi1")]
    assert fake.started == []


async def test_a_ref_and_hub_work_like_any_device_name(make):
    c, fake = await make()
    await fix(c, "Living Room/Onkyo AV Receiver", "wrong_input")
    await fix(c, "onkyo av receiver", "wrong_input", hub="Living Room")
    assert fake.presses() == [(ONKYO, "InputStrmBox")] * 2


# --- refusals: each sends nothing -------------------------------------------------------------
async def test_refuses_a_report_that_agrees_with_the_expectation(make):
    c, fake = await make(LISTEN_MUSIC)
    # The activity leaves the TV off: "it's off" is how it should be. A toggle here would turn it on.
    refused(await fix(c, "Living Room TV", "is_off"), "expects Living Room TV to be off", "nothing was sent")
    # The activity wants the Onkyo on: "it's on" is right, and the hint points at the input.
    refused(await fix(c, "Onkyo AV Receiver", "is_on"), "to be on", "problem='wrong_input'")
    assert fake.presses() == []


async def test_refuses_when_the_activity_has_no_fixit(make):
    c, fake = await make(WATCH_SHIELD, config_with(WATCH_SHIELD))
    for problem in ("is_off", "is_on", "wrong_input"):
        refused(await fix(c, "Onkyo AV Receiver", problem), "has no fixit", "won't guess")
    assert fake.presses() == []


async def test_refuses_when_the_devices_power_is_unknown(make):
    # An entry with no Power (and not hand-powered): unknown, so no direction to fix toward.
    c, fake = await make(WATCH_SHIELD, config_with(WATCH_SHIELD, d71000001={"Input": "STRM BOX"}))
    refused(await fix(c, "Onkyo AV Receiver", "is_off"), "on or off", "won't guess")
    refused(await fix(c, "Onkyo AV Receiver", "wrong_input"), "on or off")
    assert fake.presses() == []


async def test_a_routed_device_fixit_leaves_out_is_unknown_not_uninvolved(make):
    # Watch Shield routes Pause to the Shield; with the Shield's fixit entry gone, describe says "unknown".
    cfg = copy.deepcopy(SAMPLE_CONFIG)
    act = next(a for a in cfg["activity"] if a["id"] == str(WATCH_SHIELD))
    del act["fixit"]["71000002"]
    c, fake = await make(WATCH_SHIELD, cfg)
    refused(await fix(c, "NVIDIA Shield", "is_off"), "on or off")
    assert fake.presses() == []


async def test_refuses_a_device_the_activity_does_not_involve(make):
    cfg = copy.deepcopy(SAMPLE_CONFIG)
    act = next(a for a in cfg["activity"] if a["id"] == str(LISTEN_MUSIC))
    del act["fixit"]["71000003"]  # Listen to Music routes nothing to the TV either
    c, fake = await make(LISTEN_MUSIC, cfg)
    refused(await fix(c, "Living Room TV", "is_on"), "doesn't involve Living Room TV", "harmony_describe_activity")
    assert fake.presses() == []


async def test_refuses_a_hand_powered_device(make):
    cfg = config_with(WATCH_SHIELD, d71000001={"isManualPower": True, "Power": "On", "Input": "STRM BOX"})
    c, fake = await make(WATCH_SHIELD, cfg)
    for problem in ("is_off", "is_on", "wrong_input"):
        refused(await fix(c, "Onkyo AV Receiver", problem), "powered by hand", "Switch it yourself")
    assert fake.presses() == []


async def test_refuses_wrong_input_on_a_stepped_input_device(make):
    cfg = config_with(
        WATCH_SHIELD, d71000003={"Power": "On", "Input": "HDMI 1", "isRelativePower": True, "isRelativeInput": True}
    )
    c, fake = await make(WATCH_SHIELD, cfg)
    refused(await fix(c, "Living Room TV", "wrong_input"), "relative input", "no single command")
    assert fake.presses() == []
    # Power on the same device is still fine: only its input is stepped.
    await fix(c, "Living Room TV", "is_off")
    assert fake.presses() == [(TV, "PowerToggle")]


async def test_refuses_wrong_input_where_the_activity_sets_none_or_leaves_it_off(make):
    c, fake = await make()
    refused(await fix(c, "NVIDIA Shield", "wrong_input"), "doesn't set an input on NVIDIA Shield")
    await make.close(c)
    c, fake = await make(LISTEN_MUSIC)
    refused(await fix(c, "Living Room TV", "wrong_input"), "leaves Living Room TV off", "problem='is_on'")
    assert fake.presses() == []


async def test_refuses_a_device_with_no_power_command(make):
    # The Shield's only command is Pause: there is nothing to turn it on with.
    c, fake = await make()
    refused(await fix(c, "NVIDIA Shield", "is_off"), "no PowerOn or PowerToggle command", "Nothing was sent")
    assert fake.presses() == []


async def test_never_uses_a_lookalike_power_command(make):
    # "Zone 2 Power" and "Power" are not PowerOn: with neither PowerOn nor PowerToggle, refuse.
    cfg = add_commands(copy.deepcopy(SAMPLE_CONFIG), 71000002, "Zone 2 Power", "Power", "power_on_2")
    c, fake = await make(WATCH_SHIELD, cfg)
    refused(await fix(c, "NVIDIA Shield", "is_off"), "no PowerOn or PowerToggle command")
    assert fake.presses() == []


async def test_refuses_with_no_activity_running(make):
    c, fake = await make(running=None)
    refused(await fix(c, "Onkyo AV Receiver", "is_off"), "No activity is running on Living Room")
    assert fake.presses() == []


async def test_refuses_while_an_activity_is_starting_or_powering_off(make):
    c, fake = await make(LISTEN_MUSIC)
    # Mid-switch the running activity is still the old one, whose expectations would be wrong now.
    fake.push_starting(WATCH_SHIELD)
    refused(await fix(c, "Onkyo AV Receiver", "wrong_input"), "busy starting Watch Shield")
    fake.push_starting(-1)
    refused(await fix(c, "Living Room TV", "is_on"), "busy powering off")
    assert fake.presses() == []


# --- input matching ---------------------------------------------------------------------------
async def test_an_unmatched_input_sends_nothing_and_lists_the_input_commands(make):
    # What a real LG did: fixit says "Smart TV", and no command is named after it. InputTv is the antenna.
    cfg = add_commands(
        config_with(WATCH_SHIELD, d71000003={"Power": "On", "Input": "Smart TV", "isRelativePower": True}),
        TV,
        "InputTv",
        "Input",
    )
    c, fake = await make(WATCH_SHIELD, cfg)
    msg = refused(
        await fix(c, "Living Room TV", "wrong_input"), "'Smart TV'", "nothing was sent", "harmony_send_command"
    )
    assert "InputHdmi1, InputHdmi2, InputTv, Input" in msg
    assert fake.presses() == []


async def test_two_commands_for_one_input_is_ambiguous(make):
    cfg = add_commands(copy.deepcopy(SAMPLE_CONFIG), TV, "Input HDMI-1")
    c, fake = await make(WATCH_SHIELD, cfg)
    msg = refused(await fix(c, "Living Room TV", "wrong_input"), "No single command", "'HDMI 1'")
    assert "InputHdmi1" in msg and "Input HDMI-1" in msg
    assert fake.presses() == []


def _device(*names: str) -> Device:
    return Device(1, "TV", "", "", tuple(Command(n, n, 1, "Misc") for n in names))


@pytest.mark.parametrize(
    ("label", "names", "want"),
    [
        ("HDMI 1", ("InputHdmi1", "InputHdmi2"), "InputHdmi1"),
        ("BD/DVD", ("InputBd/Dvd", "InputCbl/Sat"), "InputBd/Dvd"),
        ("STRM BOX", ("InputStrmBox",), "InputStrmBox"),
        ("TV", ("InputTV", "Input"), "InputTV"),
        ("Smart TV", ("InputTv", "Input"), None),  # never a "close enough"
        ("HDMI", ("InputHdmi1",), None),  # a prefix is not a match
        ("-", ("Input", "InputNext"), None),  # nothing left after normalising: never the bare stepping button
        ("HDMI 1", ("HDMI1",), None),  # only the Input-prefixed convention, not the bare label
    ],
)
def test_input_matching_is_conservative(label, names, want):
    cmd, listed = input_command(_device(*names), label)
    assert (cmd.name if cmd else None) == want
    assert listed == ([] if want else [n for n in names if n.lower().startswith("input")])


@pytest.mark.parametrize(
    ("hub", "device", "label", "want"),
    [
        ("office-hub", "Onkyo AV Receiver", "BD/DVD", "InputBd/Dvd"),
        ("office-hub", "Onkyo AV Receiver", "TV", "InputTv"),
        ("office-hub", "LG TV", "HDMI 2", "InputHdmi2"),
        ("office-hub", "LG TV", "Smart TV", None),
        ("bedroom-hub", "Polk Audio Amp", "TV", "InputTV"),
        ("bedroom-hub", "LG OLED TV", "HDMI 1", "InputHdmi1"),
        ("bedroom-hub", "LG OLED TV", "Smart TV", None),
    ],
)
def test_input_matching_on_recorded_configs(hub, device, label, want):
    # ASSUMPTION H-COMMAND-NAMES: the convention, as the real 4.15.600 configs name things.
    cat = Catalog.from_config(json.loads((RECORDED / f"{hub}.json").read_text())["config"])
    d = cat.device(device)
    assert d is not None
    cmd, _ = input_command(d, label)
    assert (cmd.name if cmd else None) == want


# --- the same paths as any press: dry run and the rate limit ----------------------------------
async def test_dry_run_reports_and_sends_nothing(make, monkeypatch):
    monkeypatch.setenv("HARMONY_DRY_RUN", "1")
    c, fake = await make()
    r = await fix(c, "Living Room TV", "is_off")
    sc = r.structured_content
    assert sc["outcome"] == "dry_run" and sc["detail"].startswith("DRY RUN, nothing sent: would send PowerToggle")
    assert sc["sent"] == ["holdAction press+release Living Room TV/PowerToggle"]
    assert fake.presses() == []


async def test_rate_limit_refuses_and_sends_nothing(make):
    c, fake = await make()
    hub = server.hubs().hubs[0]
    now = [0.0]
    hub.press_bucket = TokenBucket(capacity=1, rate=0.01, clock=lambda: now[0])
    await fix(c, "Onkyo AV Receiver", "is_off")
    refused(await fix(c, "Onkyo AV Receiver", "wrong_input"), "Rate limit")
    assert fake.presses() == [(ONKYO, "PowerOn")]


async def test_unreachable_hub_is_refused(make):
    c, fake = await make()
    fake.push_disconnect()
    refused(await fix(c, "Onkyo AV Receiver", "is_off"), "Can't reach")
    assert fake.presses() == []


# --- the prompt -------------------------------------------------------------------------------
async def test_fix_activity_prompt(make):
    c, _ = await make()
    prompts = {p.name for p in (await c.list_prompts()).prompts}
    assert {"fix_activity", "fix_stuck_remote"} <= prompts
    body = (await c.get_prompt("fix_activity", {"hub": "Living Room"})).messages[0].content.text
    assert "the hub 'Living Room'" in body
    for step in ("harmony_describe_activity", "harmony_fix_device", "ask me what I see", "fix_stuck_remote"):
        assert step in body, step
    # The restart is the last resort, after the per-device fix.
    assert body.index("harmony_fix_device") < body.index("harmony_power_off")
    body = (await c.get_prompt("fix_activity", {})).messages[0].content.text
    assert "ask me which if several are" in body
