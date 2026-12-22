"""ng_client.NgApi, the native Harmony-NG backend, against the fake hub over real HTTP and a real WebSocket.

The fake (sim/fake_ng_hub.py) serves Harmony-NG's API the way its docs/API.md (tag v4.0.0) describes it, so
these pin the client's side of every Harmony-NG assumption: what it reads (H-NG-INVENTORY), how it authenticates
and what it does on a refusal (H-NG-AUTH), how pushed state becomes callbacks (H-NG-STATE, H-NG-PROGRESS,
H-NG-CONFIG-PUSH), when a start counts as done (H-NG-START), and how presses become frames (H-NG-SEND).
Everything listens on 127.0.0.1 with its own port, so all of it runs without extra loopback addresses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
from aioharmony.const import ClientCallbackType, SendCommandDevice
from aiohttp import web

from harmony_mcp.catalog import POWER_OFF_ID
from harmony_mcp.ng_client import (
    UNKNOWN_TARGET,
    KeyAnswer,
    NgApi,
    NgAuthError,
    NgError,
    NgKeyRefused,
    _frames,
    _hub_text,
    catalog_from_ng,
)
from harmony_mcp.sim.fake_ng_hub import FakeHarmonyNg, load_ng_fixture

from .test_contract import eventually

pytestmark = pytest.mark.anyio

# Made up, shaped like a Harmony-NG personal access token (docs/API.md 11.3).
TOKEN = "pat_" + "c0ffee" * 5 + "ab"
WATCH_TV, WATCH_SHIELD, MUSIC = 1, 2, 3
TV, SHIELD, BAR = 3, 4, 5


class Recorder:
    """The callbacks HubClient would get, in order."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def callbacks(self) -> ClientCallbackType:
        def rec(kind: str) -> Any:
            return lambda arg: self.events.append((kind, arg))

        return ClientCallbackType(
            connect=rec("connect"),
            disconnect=rec("disconnect"),
            new_activity_starting=rec("starting"),
            new_activity=rec("activity"),
            config_updated=rec("config"),
        )

    def of(self, kind: str) -> list[Any]:
        return [arg for k, arg in self.events if k == kind]


@pytest.fixture
async def hub() -> AsyncIterator[FakeHarmonyNg]:
    fake = FakeHarmonyNg(token=TOKEN)
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def rec() -> Recorder:
    return Recorder()


@pytest.fixture
async def api(hub, rec) -> AsyncIterator[NgApi]:
    a = NgApi("127.0.0.1", token=TOKEN, port=hub.port, callbacks=rec.callbacks())
    assert await a.connect()
    yield a
    await a.close()


# --- the catalog (pure) ---------------------------------------------------------------------------
def test_catalog_from_the_inventory():
    data = load_ng_fixture()
    cat = catalog_from_ng({"devices": data["devices"]}, {"activities": data["activities"]})
    assert cat.origin == "harmony-ng"
    assert [(a.activity_id, a.name, a.device_ids) for a in cat.activities] == [
        (WATCH_TV, "Watch TV", (TV, BAR)),
        (WATCH_SHIELD, "Watch Shield", (TV, SHIELD, BAR)),
        (MUSIC, "Listen to Music", (BAR,)),
    ]
    assert all(a.commands == () and a.expected is None for a in cat.activities)  # no buttons, no fixit
    tv = cat.device("Office TV")
    assert tv is not None and (tv.device_id, tv.manufacturer, tv.model) == (TV, "LG", "OLED55C1")
    assert [c.name for c in tv.commands][:3] == ["PowerOn", "PowerOff", "InputHdmi1"]
    assert {c.device_id for c in tv.commands} == {TV} and {c.group for c in tv.commands} == {""}
    # Names only: the codes behind them never reach the Catalog.
    assert "0000 006d" not in repr(cat) and "keyCode" not in repr(cat)


def test_ids_that_dont_round_trip_are_skipped():
    """ASSUMPTION H-NG-INVENTORY: decimal ids. "007" would be sent back as "7", so it isn't taken at all."""
    cat = catalog_from_ng(
        {"devices": [{"id": "007", "name": "A"}, {"id": "x", "name": "B"}, {"id": "8", "name": "C"}, "junk"]},
        {"activities": [{"id": "-1", "name": "PowerOff"}, {"id": "2", "name": "Go", "deviceIds": ["8", "08", 9]}]},
    )
    assert [d.name for d in cat.devices] == ["C"]
    assert [(a.name, a.device_ids) for a in cat.activities] == [("Go", (8, 9))]
    assert catalog_from_ng(None, "nonsense").activities == ()


# --- connecting and authentication ------------------------------------------------------------------
async def test_connect_reads_the_hub_and_sends_the_token_only_in_the_header(hub, api, rec):
    """ASSUMPTION H-NG-AUTH, H-NG-STATE: REST reads, then the WebSocket and its snapshot."""
    assert (api.name, api.fw_version, api.current_activity) == ("Office", "4.0.0", (POWER_OFF_ID, "PowerOff"))
    assert [a.name for a in api.catalog.activities] == ["Watch TV", "Watch Shield", "Listen to Music"]
    assert hub.requests == ["/api/status", "/api/inventory", "/api/activities", "/api/activity", "/ws"]
    assert set(hub.auth) == {"bearer"}  # never the ?token= form, which would put it in a URL
    assert hub.ws_upgrades == 1 and rec.of("connect") == ["127.0.0.1"]
    assert TOKEN not in repr(api)


async def test_a_hub_with_authentication_off_works_too(rec):
    """After install a Harmony-NG hub has no accounts: every client is admin (docs/API.md 11). The header is ignored."""
    fake = FakeHarmonyNg(token=None)
    await fake.start()
    a = NgApi("127.0.0.1", token=TOKEN, port=fake.port, callbacks=rec.callbacks())
    try:
        assert await a.connect() and a.catalog.activities
    finally:
        await a.close()
        await fake.stop()


async def test_a_wrong_token_is_refused_once_and_never_retried(hub, rec):
    a = NgApi("127.0.0.1", token="pat_" + "f" * 32, port=hub.port, callbacks=rec.callbacks())
    with pytest.raises(NgAuthError) as err:
        await a.connect()
    assert err.value.status == 401 and a.auth_failed == 401
    assert hub.auth == ["wrong"] and hub.ws_upgrades == 0 and rec.events == []
    await asyncio.sleep(0.2)
    assert hub.auth == ["wrong"]  # nothing tried again
    await a.close()


@contextlib.asynccontextmanager
async def tiny_hub(routes: dict[str, web.StreamResponse]) -> AsyncIterator[tuple[int, list[str]]]:
    """A server answering each path with a fixed response (404 otherwise); yields its port and the paths asked."""
    seen: list[str] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        seen.append(request.path)
        if request.path in routes:
            return routes[request.path]
        return web.json_response({"devices": [], "activities": [], "activity": "-1", "state": 0})

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port: int = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
    try:
        yield port, seen
    finally:
        await runner.cleanup()


async def test_403_is_a_refusal_too():
    async with tiny_hub({"/api/status": web.json_response({"ok": False}, status=403)}) as (port, seen):
        a = NgApi("127.0.0.1", token=TOKEN, port=port)
        with pytest.raises(NgAuthError, match="403"):
            await a.connect()
        assert a.auth_failed == 403 and seen == ["/api/status"]
        await a.close()


async def test_no_redirect_is_followed_on_rest_or_the_websocket():
    """The Authorization header would go wherever a redirect points: neither a REST read nor the upgrade follows one."""
    moved = web.Response(status=302, headers={"Location": "/elsewhere"})
    async with tiny_hub({"/api/status": moved}) as (port, seen):
        a = NgApi("127.0.0.1", token=TOKEN, port=port)
        assert await a.connect() is False and "redirect" in (a.last_error or "")
        assert "/elsewhere" not in seen
        await a.close()
    async with tiny_hub({"/ws": web.Response(status=302, headers={"Location": "/elsewhere"})}) as (port, seen):
        a = NgApi("127.0.0.1", token=TOKEN, port=port)
        assert await a.connect() is False
        assert "/ws" in seen and "/elsewhere" not in seen
        await a.close()


async def test_an_unreachable_hub_is_false_not_an_error():
    a = NgApi("127.0.0.1", token=TOKEN, port=1)
    assert await a.connect() is False and a.last_error is not None and "127.0.0.1" not in a.last_error
    await a.close()


# --- pushed state ---------------------------------------------------------------------------------
async def test_a_start_from_the_remote_arrives_as_callbacks(hub, api, rec):
    """ASSUMPTION H-NG-STATE, H-NG-PROGRESS: not ours, so unnamed until the progress frames name it."""
    await hub.remote_start(str(WATCH_SHIELD))
    await eventually(lambda: api.current_activity[0] == WATCH_SHIELD)
    starting = rec.of("starting")
    assert starting[0] == (UNKNOWN_TARGET, "an activity") and starting[-1] == (WATCH_SHIELD, "Watch Shield")
    assert rec.of("activity") == [(WATCH_SHIELD, "Watch Shield")] and api.transition is None
    await hub.remote_start("-1")
    await eventually(lambda: api.current_activity[0] == POWER_OFF_ID)
    assert rec.of("starting")[-1] == (POWER_OFF_ID, "PowerOff") and rec.of("activity")[-1] == (-1, "PowerOff")


async def test_a_config_change_reloads_the_catalog(hub, api, rec):
    """ASSUMPTION H-NG-CONFIG-PUSH."""
    hub.activities[0]["name"] = "Watch Cable"
    await hub.push_config_changed("activities")
    await eventually(lambda: bool(rec.of("config")))
    assert [a.name for a in rec.of("config")[-1].activities][0] == "Watch Cable"
    assert api.catalog.activity("Watch Cable") is not None
    await hub.push_config_changed("settings")  # not the inventory: nothing to reload
    await asyncio.sleep(0.1)
    assert len(rec.of("config")) == 1


async def test_a_drop_reconnects_and_says_so(hub, api, rec):
    await hub.drop()
    await eventually(lambda: rec.of("disconnect") == ["127.0.0.1"])
    await eventually(lambda: len(rec.of("connect")) == 2)
    assert hub.ws_upgrades == 2 and api.connected
    assert await api.ping()


async def test_a_revoked_token_ends_the_reconnects(hub, api, rec, caplog):
    """The hub closes the socket (1008) and refuses the upgrade after; one try, then nothing."""
    caplog.set_level(logging.DEBUG)
    await hub.revoke()
    await eventually(lambda: api.auth_failed == 401)
    tries = len(hub.auth)
    await asyncio.sleep(0.3)  # far longer than reconnect_delay (conftest: 0.05 s)
    assert len(hub.auth) == tries and not api.connected and len(rec.of("connect")) == 1
    assert TOKEN not in caplog.text


# --- starts and power offs ------------------------------------------------------------------------
async def test_a_start_returns_when_the_hub_says_it_is_running(hub, api, rec):
    """ASSUMPTION H-NG-START: the ack comes first; the answer waits for the running state."""
    hub.gate = asyncio.Event()
    run = asyncio.ensure_future(api.start_activity(WATCH_TV))
    await eventually(lambda: api.transition == WATCH_TV)
    assert not run.done() and rec.of("starting") == [(WATCH_TV, "Watch TV")]  # ours: named at once
    hub.gate.set()
    assert await run == (True, None)
    assert api.current_activity == (WATCH_TV, "Watch TV") and hub.started == ["1"]


async def test_a_power_off_while_off_settles_at_once(hub, api):
    """Nothing to stop pushes nothing on the fake; the get_state after the ack settles it."""
    assert await asyncio.wait_for(api.start_activity(POWER_OFF_ID), 1) == (True, None)


async def test_a_start_behind_another_is_queued_and_still_answered(hub, api):
    hub.gate = asyncio.Event()
    remote = asyncio.ensure_future(hub.remote_start(str(WATCH_SHIELD)))
    await eventually(lambda: api.transition is not None)
    run = asyncio.ensure_future(api.start_activity(MUSIC))
    await eventually(lambda: hub.queued == str(MUSIC))
    hub.gate.set()
    await remote
    assert await asyncio.wait_for(run, 2) == (True, None)
    assert hub.started == ["2", "3"] and api.current_activity[0] == MUSIC


async def test_a_cancelled_start_is_reported_as_not_done(hub, api):
    hub.gate = asyncio.Event()
    run = asyncio.ensure_future(api.start_activity(WATCH_TV))
    await eventually(lambda: hub.busy())
    other = NgApi("127.0.0.1", token=TOKEN, port=hub.port)  # someone cancels it (docs/API.md 4.5)
    assert await other.connect()
    assert (await other._request({"action": "cancel_activity"}))["ok"] is True
    await other.close()
    assert await asyncio.wait_for(run, 2) == (False, "the hub ended on PowerOff instead")


async def test_an_unknown_activity_is_refused_by_the_hub(api):
    ok, msg = await api.start_activity(99)
    assert not ok and msg == "could not build the transition (code 500)"


async def test_a_drop_mid_start_answers_instead_of_hanging(hub, api):
    hub.gate = asyncio.Event()
    run = asyncio.ensure_future(api.start_activity(WATCH_TV))
    await eventually(lambda: hub.busy())
    await hub.drop()
    ok, msg = await asyncio.wait_for(run, 2)
    assert not ok and "lost" in (msg or "")
    hub.gate.set()


# --- presses ------------------------------------------------------------------------------------------
def press(device: int, command: str, hold: float = 0.0) -> SendCommandDevice:
    return SendCommandDevice(device=device, command=command, delay=hold)


def test_frames():
    """ASSUMPTION H-NG-SEND: aioharmony's list (presses, pauses) as send_command frames."""
    one = _frames([press(TV, "Mute")])
    assert [(g, f) for g, f, _ in one] == [(0.0, {"action": "send_command", "deviceId": "3", "command": "Mute"})]
    rep = _frames([press(TV, "VolumeUp", 0.5), 0.4, press(TV, "VolumeUp", 0.5), 0.4, press(TV, "VolumeUp", 0.5)])
    assert [f for _, f, _ in rep] == [
        {
            "action": "send_command",
            "deviceId": "3",
            "command": "VolumeUp",
            "num_repeats": 3,
            "delay_secs": 0.4,
            "hold_secs": 0.5,
        }
    ]
    digits = _frames([press(TV, "7"), 0.4, press(TV, "0"), 0.4, press(TV, "2")])
    assert [f["command"] for _, f, _ in digits] == [["7", "0", "2"]]
    mixed = _frames([press(TV, "PowerOn"), 1.0, press(BAR, "PowerToggle")])
    assert [(g, f["deviceId"], f["command"]) for g, f, _ in mixed] == [(0.0, "3", "PowerOn"), (1.0, "5", "PowerToggle")]
    assert _frames([0.5]) == []


async def test_presses_go_out_as_one_job(hub, api):
    assert await api.send_commands([press(TV, "VolumeUp"), 0.1, press(TV, "VolumeUp")]) == []
    assert hub.presses == [
        {"action": "send_command", "deviceId": "3", "command": "VolumeUp", "num_repeats": 2, "delay_secs": 0.1}
    ]


async def test_a_refused_press_comes_back_and_stops_the_rest(hub, api):
    errors = await api.send_commands([press(TV, "NoSuchButton")])
    assert [(e.command.command, e.code, e.msg) for e in errors] == [
        ("NoSuchButton", "404", "unknown device or command")
    ]
    hub.failing_commands = {"PowerOn"}
    errors = await api.send_commands([press(TV, "PowerOn"), 0.1, press(BAR, "PowerToggle")])
    assert [(e.command.command, e.code) for e in errors] == [("PowerOn", "500")]
    assert hub.presses == []  # PowerToggle never went out after the failure


async def test_a_press_without_a_connection_is_an_error_not_an_exception(hub, rec):
    a = NgApi("127.0.0.1", token=TOKEN, port=hub.port, callbacks=rec.callbacks())
    errors = await a.send_commands([press(TV, "Mute")])
    assert [(e.code, e.msg) for e in errors] == [("connection", "not connected to the hub")]
    assert await a.start_activity(WATCH_TV) == (False, "not connected to the hub")
    assert await a.ping() is False


# --- activity keys (docs/API.md 4.12, 10.7f at tag v4.0.1) --------------------------------------------
# ASSUMPTION H-NG-ACTIVITY-KEYS: the capability flag, the key list, one tap answered with what it ran, the refusals.
WATCH_TV_KEYS = [
    "Blue",
    "ChannelDown",
    "ChannelUp",
    "Green",  # the map's "-1" entry: bound in every activity and while off
    "Guide",  # a layer toggle: listed only while an activity runs
    "Info",
    *[f"Number{d}" for d in range(10)],  # Watch TV's numpadDevice, the TV: its 0 to 9
    "NumberPlus",  # the TV's "-"; it has no Enter, so no NumberEnter
    "PowerOffActivity",  # while an activity runs
    "Red",
    "Select",
    "VolumeDown",
    "VolumeMute",
    "VolumeUp",
    "Yellow",
]


async def test_the_capability_comes_from_the_status(hub, api):
    assert api.activity_keys_supported and "activity_keys" in api.capabilities
    hub.capabilities.remove("activity_keys")
    await api.refresh()
    assert not api.activity_keys_supported


async def test_the_key_list_follows_the_running_activity(hub, api):
    assert await api.activity_keys(1) == ["Green"]  # nothing runs: the fallback entry only
    assert (await api.start_activity(WATCH_TV))[0]
    assert await api.activity_keys(1) == WATCH_TV_KEYS
    assert hub.requests[-1] == "/api/activity-keys" and set(hub.auth) == {"bearer"}
    assert hub.key_requests == []  # reading the list presses nothing


async def test_a_tap_answers_what_the_hub_sent(hub, api):
    assert (await api.start_activity(WATCH_TV))[0]
    answer = await api.press_activity_key(1, "VolumeUp")
    assert answer == KeyAnswer(button="VolumeUp", kind="command", device_id=BAR, command="VolumeUp")
    assert hub.key_requests == [{"slot": 1, "button": "VolumeUp", "action": "tap"}]  # a tap, always
    number = await api.press_activity_key(1, "NumberPlus")  # the numpadDevice's "-" (7.6)
    assert (number.device_id, number.command) == (TV, "-")
    assert hub.presses == []  # the hub sent them; no send_command frame of ours


async def test_names_that_are_not_key_names_are_never_sent(hub, api):
    for bad in ("Volume Up", "", "x" * 64, "Vol/Up"):
        with pytest.raises(ValueError):
            await api.press_activity_key(1, bad)
    with pytest.raises(ValueError):
        await api.press_activity_key(7, "VolumeUp")
    assert hub.key_requests == []


async def test_the_hubs_refusals_keep_their_reason(hub, api):
    async def refused(slot: int, key: str) -> tuple[int, str]:
        with pytest.raises(NgKeyRefused) as exc:
            await api.press_activity_key(slot, key)
        return exc.value.status, exc.value.reason

    assert await refused(1, "VolumeUp") == (409, "no_activity")  # nothing runs, and "-1" doesn't bind it
    assert (await api.start_activity(WATCH_TV))[0]
    assert await refused(1, "Play") == (409, "unbound")  # Watch TV binds no Play
    assert await refused(2, "VolumeUp") == (404, "no_map")  # no map saved for slot 2
    hub.failing_commands.add("VolumeUp")
    assert await refused(1, "VolumeUp") == (500, "failed")
    hub.rf_running = False
    assert await refused(1, "VolumeDown") == (503, "rf_unavailable")
    assert hub.key_presses == []  # nothing ran
    for slot, reason in ((1, "rf_unavailable"), (2, "no_map")):
        hub.rf_running = slot == 2  # hub_rf down for slot 1; up, without a map, for slot 2
        with pytest.raises(NgKeyRefused) as exc:
            await api.activity_keys(slot)
        assert exc.value.reason == reason


async def test_the_hubs_own_text_is_cut_and_made_printable(hub, api):
    assert (await api.start_activity(WATCH_TV))[0]
    hub.failing_commands.add("VolumeUp")
    with pytest.raises(NgKeyRefused) as exc:
        await api.press_activity_key(1, "VolumeUp")
    assert exc.value.error == "IR transmit failed"
    assert _hub_text("a\nb" + "c" * 500) == "a b" + "c" * 157 and _hub_text(None) == "no reason given"


async def test_a_key_bound_to_an_activity_start_settles_like_a_start(hub, api, rec):
    assert (await api.start_activity(WATCH_TV))[0]
    answer = await api.press_activity_key(1, "Red")
    assert (answer.kind, answer.activity, answer.state) == ("activity_start", WATCH_SHIELD, "starting")
    assert await api.settle_key_transition(WATCH_SHIELD) == (True, None)
    assert api.current_activity == (WATCH_SHIELD, "Watch Shield") and api.transition is None
    assert rec.of("starting")[-1] == (WATCH_SHIELD, "Watch Shield")  # named, not "an activity"
    assert hub.started == ["1", "2"]
    off = await api.press_activity_key(1, "PowerOffActivity")  # the client never sends it; the hub would stop
    assert off.kind == "activity_stop" and await api.settle_key_transition(POWER_OFF_ID) == (True, None)


async def test_help_and_the_hubs_sleep_timer_are_answered_as_such(hub, api):
    assert (await api.start_activity(WATCH_TV))[0]
    help_ = await api.press_activity_key(1, "Info")
    assert (help_.kind, help_.activity, help_.devices) == ("help", WATCH_TV, ("Office Sound Bar",))
    timer = await api.press_activity_key(1, "Yellow")
    assert (timer.kind, timer.minutes) == ("sleep_timer", 30) and hub.sleep_timer == 30
    layer = await api.press_activity_key(1, "Guide")
    assert (layer.kind, layer.layer_on) == ("layer", True)
    # The layer is the activity's own: VolumeUp now goes to the TV, until Guide again.
    assert (await api.press_activity_key(1, "VolumeUp")).device_id == TV


async def test_firmware_without_activity_keys(rec):
    fake = FakeHarmonyNg(token=TOKEN)
    fake.capabilities.remove("activity_keys")
    await fake.start()
    a = NgApi("127.0.0.1", token=TOKEN, port=fake.port, callbacks=rec.callbacks())
    try:
        assert await a.connect() and not a.activity_keys_supported
        with pytest.raises(NgError, match="HTTP 404"):
            await a.activity_keys(1)
        with pytest.raises(NgKeyRefused) as exc:
            await a.press_activity_key(1, "VolumeUp")
        assert (exc.value.status, exc.value.reason, exc.value.error) == (400, "unknown", "unknown action")
    finally:
        await a.close()
        await fake.stop()


async def test_a_refused_token_on_the_key_list_is_an_auth_error(hub, api):
    await hub.revoke()
    with pytest.raises(NgAuthError):
        await api.activity_keys(1)
    assert api.auth_failed == 401
