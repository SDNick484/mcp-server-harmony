"""Text a hub supplies (names, versions, the sentence of a refusal) is cleaned before a tool result or a log
line carries it, the same way on both backends: printable, one line, cut short. Ids and a command's name, which
go back to the hub as they came, are not."""

from __future__ import annotations

import json
from typing import Any

import pytest
from aioharmony.const import SendCommandDevice, SendCommandResponse

from harmony_mcp.client import HarmonyError, HubClient
from harmony_mcp.config import HubSettings
from harmony_mcp.ng_client import MAX_HUB_TEXT, NgApi, catalog_from_ng

from .conftest import LIVING, wait_until

pytestmark = pytest.mark.anyio

# What a hub could put in any text: a line break, an escape sequence, a NUL, and more than anyone reads.
DIRTY = "Example\nTV\x1b[2J\x00 " + "x" * 400
CLEAN = ("Example TV [2J  " + "x" * 400)[:MAX_HUB_TEXT]


def is_clean(text: str) -> bool:
    return text.isprintable() and len(text) <= MAX_HUB_TEXT


def test_the_dirty_text_is_what_the_helper_strips():
    assert not is_clean(DIRTY) and is_clean(CLEAN)


# --- Harmony-NG (ng_client.py) ------------------------------------------------------------------------
def test_inventory_names_are_cleaned_but_ids_and_command_names_are_not():
    command = "Input\tHdmi1"  # not a name a real hub would hold; it is sent back as it came, so it is kept
    catalog = catalog_from_ng(
        {
            "devices": [
                {
                    "id": "7",
                    "name": DIRTY,
                    "manufacturer": "Example\x07Co",
                    "model": "X\r\n1",
                    "commands": [{"name": command}],
                },
                {"id": "8", "name": "\x00\n", "commands": []},
            ]
        },
        {"activities": [{"id": "2", "name": DIRTY, "deviceIds": ["7"]}, {"id": "3", "name": "\x1b"}]},
    )
    device, unnamed = catalog.devices
    assert (device.device_id, device.name, device.manufacturer, device.model) == (7, CLEAN, "Example Co", "X  1")
    assert (unnamed.device_id, unnamed.name) == (8, "8")  # nothing printable left: the id, as for no name at all
    assert [(c.name, c.label, c.device_id) for c in device.commands] == [(command, "Input Hdmi1", 7)]
    assert [(a.activity_id, a.name, a.device_ids) for a in catalog.activities] == [(2, CLEAN, (7,)), (3, "3", ())]
    # The cleaned label still finds the command, whose name is what would be sent.
    assert catalog.find_command(device.commands, "Input Hdmi1") == device.commands[0]


def ng() -> NgApi:
    return NgApi("192.0.2.30", token="x" * 8)


async def test_the_hubs_name_and_version_are_cleaned(monkeypatch):
    api = ng()
    docs: dict[str, Any] = {"/api/status": {"hub_name": DIRTY, "version": "4.0.0\n\x1b[31m"}}

    async def get(path: str) -> Any:
        return docs.get(path, {})

    monkeypatch.setattr(api, "_get", get)
    await api.refresh()
    assert (api.name, api.fw_version) == (CLEAN, "4.0.0  [31m")
    docs["/api/status"] = {"hub_name": "\x00", "version": "\n"}  # nothing printable: what was known stays
    await api.refresh()
    assert (api.name, api.fw_version) == (CLEAN, "4.0.0  [31m")


def test_the_snapshots_name_is_cleaned():
    api = ng()
    api._dispatch(json.dumps({"type": "snapshot", "hub": {"hub_name": "Example\nHub\x00"}}))
    assert api.name == "Example Hub"
    api._dispatch(json.dumps({"type": "snapshot", "hub": {"hub_name": "\x1b"}}))
    assert api.name == "Example Hub"


def refusing(api: NgApi, monkeypatch: pytest.MonkeyPatch, **ack: Any) -> None:
    async def request(payload: dict[str, Any]) -> dict[str, Any]:
        return {"type": "ack", "ok": False, **ack}

    monkeypatch.setattr(api, "_request", request)


async def test_a_refused_start_carries_the_hubs_sentence_cleaned(monkeypatch):
    api = ng()
    refusing(api, monkeypatch, code="5\n00\x1b", error=DIRTY)
    ok, msg = await api.start_activity(2)
    assert not ok and msg == f"{CLEAN} (code 5 00)"
    refusing(api, monkeypatch, code=0)  # a number stays as it is, and no sentence is still said so
    assert await api.start_activity(2) == (False, "no reason given (code 0)")
    refusing(api, monkeypatch)
    assert await api.start_activity(2) == (False, "no reason given (code ?)")


async def test_a_refused_press_carries_the_hubs_sentence_cleaned(monkeypatch):
    api = ng()
    press = SendCommandDevice(device=7, command="VolumeUp", delay=0)
    refusing(api, monkeypatch, code="5\n00\x1b", error=DIRTY)
    assert [(e.command, e.code, e.msg) for e in await api.send_commands([press])] == [(press, "5 00", CLEAN)]
    refusing(api, monkeypatch, code=500)
    assert [(e.code, e.msg) for e in await api.send_commands([press])] == [("500", "no reason given")]
    refusing(api, monkeypatch)
    assert [(e.code, e.msg) for e in await api.send_commands([press])] == [("?", "no reason given")]


# --- a stock hub, through aioharmony (client.py) --------------------------------------------------------
@pytest.fixture
async def hub(fake):
    c = HubClient(HubSettings(LIVING), api_factory=fake.build)
    await c.start()
    await wait_until(lambda: c.available)
    yield c
    await c.stop()


async def test_a_stock_hubs_refusal_of_a_start_is_cleaned(hub, fake):
    fake.start_result = (False, DIRTY)
    with pytest.raises(HarmonyError) as caught:
        await hub.start_activity(hub.catalog.activity("Watch Shield"))
    assert str(caught.value) == f"Living Room refused 'Watch Shield': {CLEAN}"
    fake.start_result = (False, None)
    with pytest.raises(HarmonyError, match="refused 'Watch Shield': no reason given$"):
        await hub.start_activity(hub.catalog.activity("Watch Shield"))


async def test_a_stock_hubs_refusal_of_a_press_is_cleaned(hub, fake, monkeypatch):
    async def refuse(commands: list[Any]) -> list[SendCommandResponse]:
        first = next(c for c in commands if isinstance(c, SendCommandDevice))
        return [SendCommandResponse(command=first, code="4\n17\x00", msg=DIRTY)]

    monkeypatch.setattr(fake, "send_commands", refuse)
    receiver = hub.catalog.device("Onkyo AV Receiver")
    up = hub.catalog.find_command(receiver.commands, "VolumeUp")
    net = hub.catalog.find_command(receiver.commands, "InputNet")
    with pytest.raises(HarmonyError) as caught:
        await hub.send(net)
    assert str(caught.value) == f"Living Room rejected InputNet for Onkyo AV Receiver: {CLEAN} (code 4 17)"
    with pytest.raises(HarmonyError) as caught:
        await hub.send_sequence([net, up], "a test")
    assert f"while a test: {CLEAN} (code 4 17). The presses before it were sent." in str(caught.value)
    assert is_clean(str(caught.value).replace(CLEAN, ""))
