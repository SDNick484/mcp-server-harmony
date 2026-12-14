"""Stock or Harmony-NG: the firmware probe, the per-hub backend setting, and what a Harmony-NG hub gets.

A hub found running Harmony-NG (or set to it) is never connected over 8088, where Harmony-NG's Logitech
shim, if on, has no authentication: it is driven through its own API with its token (ng_client.py), and
without a usable token it shows as unavailable, with a problem that says why and how to fix it. These
tests pin that, the probe's verdict for every answer it can get (ASSUMPTION H-NG-HEALTH), and that the
token never leaves config.json. The native backend itself is test_ng_client.py and test_ng_contract.py.

Every server here listens on 127.0.0.1 with its own port, so all of it runs without extra loopback
addresses, apart from the `simulate --ng` test at the end (127.0.0.3).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aioharmony.hubconnector_websocket as ws_connector
import pytest
from aiohttp import web

from harmony_mcp import cli, firmware, logsafe, server
from harmony_mcp.client import HarmonyError, HubClient
from harmony_mcp.config import HubSettings, load_settings, save_hub
from harmony_mcp.doctor import render, run_doctor, to_json
from harmony_mcp.firmware import MAX_BODY, Firmware
from harmony_mcp.hubs import HubRegistry
from harmony_mcp.ng_client import NgApi
from harmony_mcp.sim.fake_hub import FakeHub, load_fixture
from harmony_mcp.sim.fake_ng_hub import FakeHarmonyNg

from .conftest import DEN, LIVING, WATCH_SHIELD, wait_until
from .test_contract import eventually, free_port_on

pytestmark = pytest.mark.anyio

# conftest's autouse fixture replaces firmware.probe for every test; this module was imported first.
REAL_PROBE = firmware.probe

# Made up, shaped like a Harmony-NG personal access token (docs/API.md 11.3): "pat_" and 32 hex digits.
TOKEN = "pat_0123456789abcdef0123456789abcdef"

NG = Firmware("harmony-ng", "4.0.0", "hub_daemon answered /health on port 8089")
STOCK = Firmware("stock", detail="nothing answered on port 8089 (connection refused)")


# --- the probe, against real sockets ------------------------------------------------------------
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


@contextlib.asynccontextmanager
async def serving(handler: Handler) -> AsyncIterator[int]:
    """An HTTP server on 127.0.0.1 answering every GET with `handler`; yields its port."""
    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port: int = site._server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
    try:
        yield port
    finally:
        await runner.cleanup()


def answer(body: Any, status: int = 200) -> Handler:
    async def handle(request: web.Request) -> web.StreamResponse:
        if isinstance(body, (dict, list)):
            return web.json_response(body, status=status)
        return web.Response(body=body, status=status, content_type="text/plain")

    return handle


async def test_harmony_ng_answer_is_harmony_ng():
    ng = FakeHarmonyNg(version="4.0.0")
    await ng.start()
    try:
        fw = await REAL_PROBE("127.0.0.1", port=ng.port)
    finally:
        await ng.stop()
    assert fw == Firmware("harmony-ng", "4.0.0", f"hub_daemon answered /health on port {ng.port}")
    assert ng.requests == ["/health"]


async def test_a_stock_hub_refuses_the_connection():
    port = free_port_on("127.0.0.1")  # nothing listens there: what a stock hub's 8089 does
    fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "stock" and fw.version is None
    assert fw.detail == f"nothing answered on port {port} (connection refused)"


# What Melodious (schlambos/harmony-hub-control) has to say. On the hub itself nothing listens on 8089, so
# the probe gets what a stock hub gives it (the test above). Its only 8089 is tools/hub-emu, an emulator
# for a PC whose control plane answers unknown paths, /health included, with this 404. Its Docker
# container's health check (docker/manager.py) is JSON with a "service" too, just not hub_daemon. Even
# pointed at either by mistake, the answer is "stock".
@pytest.mark.parametrize(
    "body,status",
    [
        ({"ok": False, "error": "not found"}, 404),  # tools/hub-emu/engine-emu.py, ControlHandler.do_GET
        ({"ok": True, "service": "harmony-hub-control"}, 200),  # docker/manager.py, /container-health
        (b"not found\n", 404),  # payload/source/webui/main.c on the hub's 8080, text/plain
    ],
)
async def test_melodious_is_never_taken_for_harmony_ng(body, status):
    async with serving(answer(body, status)) as port:
        fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "stock" and fw.version is None


@pytest.mark.parametrize(
    "body,why",
    [
        (b"<html>it works</html>", "isn't JSON"),
        (b'{"service": "hub_daemon"', "isn't JSON"),  # cut short
        (b"\xff\xfe\x00", "isn't JSON"),
        ({"status": "ok", "service": "home-assistant", "version": "4.0.0"}, "not as Harmony-NG"),
        ({"status": "ok", "version": "4.0.0"}, "not as Harmony-NG"),
        ({"status": "ok", "service": "Hub_Daemon"}, "not as Harmony-NG"),  # exact match only
        (["hub_daemon"], "not as Harmony-NG"),
    ],
)
async def test_anything_but_hub_daemon_is_stock(body, why):
    async with serving(answer(body)) as port:
        fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "stock" and why in fw.detail


async def test_another_status_is_stock_even_with_the_right_body():
    async with serving(answer({"status": "ok", "service": "hub_daemon"}, status=503)) as port:
        fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "stock" and "HTTP 503" in fw.detail


async def test_a_redirect_is_not_followed():
    ng = FakeHarmonyNg()
    await ng.start()

    async def redirect(request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound(f"http://127.0.0.1:{ng.port}/health")

    try:
        async with serving(redirect) as port:
            fw = await REAL_PROBE("127.0.0.1", port=port)
    finally:
        await ng.stop()
    assert fw.kind == "stock" and "HTTP 302" in fw.detail
    assert ng.requests == []  # the Harmony-NG answer it pointed at was never fetched


def oversized() -> bytes:
    # The right answer, padded past the cap: a hub's real answer is about 100 bytes.
    return json.dumps({"status": "ok", "service": "hub_daemon", "version": "4.0.0", "pad": "x" * MAX_BODY}).encode()


async def test_an_oversized_body_is_stock():
    async def big(request: web.Request) -> web.StreamResponse:
        return web.Response(body=oversized(), content_type="application/json")

    async with serving(big) as port:
        fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "stock" and f"more than {MAX_BODY} bytes" in fw.detail


async def test_an_oversized_body_without_a_length_is_stock_too():
    async def chunked(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        resp.enable_chunked_encoding()
        await resp.prepare(request)
        body = oversized()
        for i in range(0, len(body), 512):
            await resp.write(body[i : i + 512])
        await resp.write_eof()
        return resp

    async with serving(chunked) as port:
        fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "stock" and f"more than {MAX_BODY} bytes" in fw.detail


async def test_a_host_that_never_answers_times_out():
    writers: list[asyncio.StreamWriter] = []
    srv = await asyncio.start_server(lambda _r, w: writers.append(w), "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        fw = await REAL_PROBE("127.0.0.1", port=port, timeout=0.2)
        assert loop.time() - t0 < 2
    finally:
        for w in writers:
            w.close()
        srv.close()
    assert fw.kind == "stock" and fw.detail == f"no answer on port {port} within 0.2 s"


@pytest.mark.parametrize(
    "version,shown",
    [("4.0.0", "4.0.0"), ("4.1.0-rc.1+abc", "4.1.0-rc.1+abc"), ("<script>", None), ("x" * 40, None), (4, None)],
)
async def test_only_a_version_shaped_version_is_kept(version, shown):
    async with serving(answer({"status": "ok", "service": "hub_daemon", "version": version})) as port:
        fw = await REAL_PROBE("127.0.0.1", port=port)
    assert fw.kind == "harmony-ng" and fw.version == shown


# --- the per-hub setting ------------------------------------------------------------------------
def write(config_dir, doc: dict[str, Any]) -> None:
    (config_dir / "config.json").write_text(json.dumps(doc))
    os.chmod(config_dir / "config.json", 0o600)


def test_backend_and_token_per_hub(config_dir):
    write(
        config_dir,
        {
            "hubs": [
                {"host": LIVING},
                {"host": DEN, "name": "Office", "backend": "harmony-ng", "token": TOKEN},
                {"host": "192.0.2.22", "backend": "stock"},
            ]
        },
    )
    s = load_settings()
    assert [(h.backend, h.token) for h in s.hubs] == [("auto", None), ("harmony-ng", TOKEN), ("stock", None)]
    assert s.problems == ()
    assert TOKEN not in repr(s)  # a settings object in a log line or a traceback can't carry it


def test_bad_backend_and_token_are_reported_without_the_value(config_dir):
    bad = "pat_ with a space in it"
    write(
        config_dir,
        {
            "hubs": [
                {"host": LIVING, "backend": "native"},
                {"host": DEN, "token": bad},
                {"host": "192.0.2.22", "token": 12345},
            ]
        },
    )
    s = load_settings()
    assert [(h.backend, h.token) for h in s.hubs] == [("auto", None), ("auto", None), ("auto", None)]
    text = "\n".join(s.problems)
    assert "ignoring backend 'native' for hub 192.0.2.20" in text
    assert "ignoring token for hub 192.0.2.21" in text and "ignoring token for hub 192.0.2.22" in text
    assert bad not in text and "12345" not in text


def test_harmony_hosts_keeps_what_the_file_says_about_a_hub(config_dir, monkeypatch):
    write(config_dir, {"hubs": [{"host": DEN, "name": "Office", "backend": "harmony-ng", "token": TOKEN}]})
    monkeypatch.setenv("HARMONY_HOSTS", f"{DEN},{LIVING}")
    hubs = load_settings().hubs
    assert [(h.host, h.name, h.backend, h.token) for h in hubs] == [
        (DEN, "Office", "harmony-ng", TOKEN),
        (LIVING, None, "auto", None),
    ]


def test_ng_port_is_validated_like_port(config_dir):
    write(config_dir, {"hubs": [LIVING], "ng_port": 18089})
    assert load_settings().ng_port == 18089
    write(config_dir, {"hubs": [LIVING], "ng_port": "8089"})
    s = load_settings()
    assert s.ng_port is None and "ignoring ng_port '8089'" in s.problems[0]


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_a_token_in_a_file_others_can_read_is_a_problem(config_dir):
    write(config_dir, {"hubs": [{"host": DEN, "backend": "harmony-ng", "token": TOKEN}]})
    assert load_settings().problems == ()
    os.chmod(config_dir / "config.json", 0o644)
    (problem,) = load_settings().problems
    assert "holds a Harmony-NG token but other users can read it" in problem and TOKEN not in problem


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_check_keeps_backend_and_token_and_writes_owner_only(config_dir):
    write(config_dir, {"hubs": [{"host": DEN, "backend": "harmony-ng", "token": TOKEN, "channels": {"A": "2"}}]})
    os.chmod(config_dir / "config.json", 0o644)
    save_hub(DEN, "Office")
    save_hub(LIVING, "Living Room")
    path = config_dir / "config.json"
    assert json.loads(path.read_text())["hubs"] == [
        {"host": DEN, "name": "Office", "backend": "harmony-ng", "token": TOKEN, "channels": {"A": "2"}},
        {"host": LIVING, "name": "Living Room"},
    ]
    assert path.stat().st_mode & 0o777 == 0o600


# --- the client: which backend, and what a Harmony-NG hub gets ----------------------------------
class Probe:
    """A scripted firmware.probe: answers from `answers` in turn, then the last one forever."""

    def __init__(self, *answers: Firmware) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, *, port: int) -> Firmware:
        self.calls.append((host, port))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def now(self, fw: Firmware) -> None:
        self.answers = [fw]


async def test_an_auto_hub_running_harmony_ng_is_never_connected(fake):
    probe = Probe(NG)
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=probe)
    await c.start()
    await wait_until(c.tried.is_set)
    try:
        assert fake.connect_calls == 0 and fake.callbacks is None  # 8088 was never touched
        assert probe.calls == [(LIVING, 8089)]
        s = c.snapshot()
        assert (s["reachable"], s["backend"], s["firmware"]) == (False, "harmony-ng", "4.0.0")
        assert s["problem"] is not None
        assert s["problem"].startswith(f"{LIVING} runs Harmony-NG 4.0.0.")
        assert "config.json has none for this hub" in s["problem"] and "/api/auth/tokens" in s["problem"]
        with pytest.raises(HarmonyError) as err:
            c.require_idle("press")
        assert str(err.value) == s["problem"]
    finally:
        await c.stop()


async def test_backend_stock_never_asks(fake):
    probe = Probe(NG)  # even a hub that would answer as Harmony-NG: "stock" is the owner's choice of its shim
    c = HubClient(HubSettings(LIVING, backend="stock"), api_factory=fake.build, probe=probe)
    await c.start()
    await wait_until(lambda: c.available)
    s = c.snapshot()
    assert probe.calls == [] and (s["backend"], s["problem"], s["firmware"]) == ("stock", None, "4.15.600")
    fake.push_disconnect()  # a drop doesn't ask either
    await asyncio.sleep(0)
    assert probe.calls == []
    await c.stop()


async def test_backend_harmony_ng_is_never_connected_even_when_it_doesnt_answer(fake):
    c = HubClient(HubSettings(LIVING, "Office", backend="harmony-ng"), api_factory=fake.build, probe=Probe(STOCK))
    await c.start()
    await wait_until(c.tried.is_set)
    try:
        s = c.snapshot()
        assert fake.connect_calls == 0 and (s["backend"], s["firmware"]) == ("harmony-ng", None)
        assert s["problem"] is not None
        assert s["problem"].startswith('Office is set to "backend": "harmony-ng" in config.json')
        assert "didn't answer just now: nothing answered on port 8089 (connection refused)" in s["problem"]
    finally:
        await c.stop()


async def test_an_auto_hub_that_is_stock_works_as_before(fake):
    probe = Probe(STOCK)
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=probe)
    await c.start()
    await wait_until(lambda: c.available)
    s = c.snapshot()
    assert (s["backend"], s["problem"], s["firmware"]) == ("stock", None, "4.15.600")
    assert len(probe.calls) == 1  # once, before the first connection
    await c.stop()


async def test_a_hub_converted_while_retrying_is_picked_up(fake):
    """Unreachable on 8088 at startup; before the next retry it answers as Harmony-NG."""
    fake.connect_results = [False] * 5
    probe = Probe(STOCK, STOCK, NG)
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=probe)
    await c.start()
    await wait_until(lambda: c.backend == "harmony-ng")
    try:
        assert fake.connect_calls == 2 and fake.closed  # stopped retrying 8088, and closed what it had
        assert not c.available and c.snapshot()["problem"] is not None
    finally:
        await c.stop()


async def test_a_hub_converted_after_a_drop_is_picked_up(fake):
    """The shim off, Harmony-NG's default: aioharmony would retry 8088 forever. The probe after the drop sees it."""
    probe = Probe(STOCK)
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=probe)
    await c.start()
    await wait_until(lambda: c.available)
    probe.now(NG)
    fake.push_disconnect()
    await wait_until(lambda: c.backend == "harmony-ng")
    try:
        assert fake.closed and c._api is None and not c.available  # aioharmony's own retries end with it
        assert c.snapshot()["firmware"] == "4.0.0"
        with pytest.raises(HarmonyError, match="runs Harmony-NG 4.0.0"):
            c.require_idle("press")
    finally:
        await c.stop()


async def test_a_reconnect_is_trusted_only_after_the_firmware_check(fake):
    """The shim on: aioharmony reconnects to 8088 by itself. Nothing is sent until the probe has answered."""
    probe = Probe(STOCK)
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=probe)
    await c.start()
    await wait_until(lambda: c.available)
    gate = asyncio.Event()

    async def slow_ng(host: str, *, port: int) -> Firmware:
        await gate.wait()
        return NG

    c._probe = slow_ng
    fake.push_disconnect()
    assert fake.callbacks is not None
    fake.callbacks.connect(LIVING)  # back before the probe after the drop has run
    with pytest.raises(HarmonyError, match="firmware is being checked"):
        c.require_idle("press")
    assert fake.sent == []
    gate.set()
    await wait_until(lambda: c.backend == "harmony-ng")
    try:
        assert fake.closed and not c.available and fake.sent == []
    finally:
        await c.stop()


async def test_a_stock_reconnect_is_released_after_the_check(fake):
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=Probe(STOCK))
    await c.start()
    await wait_until(lambda: c.available)
    fake.push_disconnect()
    assert fake.callbacks is not None
    fake.callbacks.connect(LIVING)
    await wait_until(lambda: not c._confirming)
    c.require_idle("press")  # no refusal: the same hub as before
    assert c.backend == "stock" and not fake.closed
    await c.stop()


async def test_harmony_ng_once_seen_never_goes_back_to_8088(fake, monkeypatch):
    """A later probe that fails (a reboot, a timeout) must not send an `auto` hub to 8088 and its shim."""
    monkeypatch.setattr(HubClient, "probe_retry", 0.001)
    monkeypatch.setattr(HubClient, "ng_recheck", 0.001)
    probe = Probe(NG, Firmware("harmony-ng", "4.0.1", "updated"), STOCK)
    c = HubClient(HubSettings(LIVING), api_factory=fake.build, probe=probe)
    await c.start()
    await eventually(lambda: len(probe.calls) >= 6)
    try:
        assert fake.connect_calls == 0 and c.backend == "harmony-ng"
        s = c.snapshot()
        assert s["firmware"] == "4.0.1"  # the version is refreshed while it answers, and kept after
        assert s["problem"] is not None and "runs Harmony-NG 4.0.1" in s["problem"]
    finally:
        await c.stop()


# --- several hubs, one of them Harmony-NG ------------------------------------------------------
def by_host(**answers: Firmware) -> Callable[..., Awaitable[Firmware]]:
    async def probe(host: str, *, port: int) -> Firmware:
        return answers.get(host, STOCK)

    return probe


@pytest.fixture
async def mixed(two_hubs, factory, monkeypatch):
    """Living Room is stock; the Den runs Harmony-NG. The whole server, through an in-process MCP client."""
    from mcp import Client

    monkeypatch.setattr(firmware, "probe", by_host(**{DEN: NG}))
    monkeypatch.setattr(server, "HubRegistry", lambda s: HubRegistry(s, api_factory=factory))
    c = Client(server.mcp)
    await c.__aenter__()
    await wait_until(lambda: server.hubs().hubs[0].available and server.hubs().hubs[1].tried.is_set())
    yield c
    await c.__aexit__(None, None, None)


async def test_mixed_hubs_status(mixed, fakes):
    hubs = (await mixed.call_tool("harmony_get_status", {})).structured_content["hubs"]
    assert [(h["hub"], h["reachable"], h["backend"], h["firmware"]) for h in hubs] == [
        ("Living Room", True, "stock", "4.15.600"),
        ("Den", False, "harmony-ng", "4.0.0"),
    ]
    assert hubs[0]["problem"] is None and hubs[1]["problem"].startswith("Den runs Harmony-NG 4.0.0.")
    assert fakes[DEN].connect_calls == 0


async def test_mixed_hubs_the_stock_one_works_and_the_other_says_why_not(mixed, fakes):
    r = await mixed.call_tool("harmony_start_activity", {"activity": "Watch Shield"})
    assert not r.is_error and r.structured_content["outcome"] == "done"
    assert fakes[LIVING].started == [WATCH_SHIELD]
    r = await mixed.call_tool("harmony_start_activity", {"activity": "Watch TV"})  # only the Den has it
    assert r.is_error and "Den can't be used right now; harmony_get_status says why" in r.content[0].text
    r = await mixed.call_tool("harmony_power_off", {"hub": "Den"})
    text = r.content[0].text if r.is_error else json.dumps(r.structured_content)
    assert "Den runs Harmony-NG 4.0.0" in text
    assert fakes[DEN].connect_calls == 0 and fakes[DEN].started == []


# --- doctor and check ---------------------------------------------------------------------------
async def test_doctor_stops_at_the_token_for_a_harmony_ng_hub_without_one(config_dir, monkeypatch):
    monkeypatch.setattr(firmware, "probe", by_host(**{LIVING: NG}))
    write(config_dir, {"hubs": [{"host": LIVING, "name": "Office"}]})
    report = await run_doctor(load_settings(), timeout=1)
    (hub,) = report.hubs
    assert [(c.step, c.ok) for c in hub.checks] == [("firmware", True), ("token", False)]  # no tcp: 8088 untouched
    assert (hub.backend, hub.firmware_version) == ("harmony-ng", "4.0.0") and not report.ok
    text = render(report)
    assert "OK   firmware  Harmony-NG 4.0.0: hub_daemon answered /health on port 8089" in text
    assert "FAIL token     no token for this hub in config.json" in text and "/api/auth/tokens" in text
    doc = json.loads(to_json(report))
    assert doc["hubs"][0]["backend"] == "harmony-ng" and doc["hubs"][0]["firmware_version"] == "4.0.0"


async def test_doctor_fails_firmware_for_a_hub_set_to_harmony_ng_that_doesnt_answer(config_dir):
    write(config_dir, {"hubs": [{"host": LIVING, "backend": "harmony-ng", "token": TOKEN}]})
    report = await run_doctor(load_settings(), timeout=1)
    (hub,) = report.hubs
    assert [(c.step, c.ok) for c in hub.checks] == [("firmware", False)]
    assert "H-NG-HEALTH" in render(report) and TOKEN not in render(report) + to_json(report)


async def test_doctor_shows_the_backend_of_a_stock_hub(config_dir):
    port = free_port_on("127.0.0.1")
    write(config_dir, {"hubs": [{"host": "127.0.0.1", "backend": "stock"}, "127.0.0.2"], "port": port})
    report = await run_doctor(load_settings(), timeout=0.2)
    text = render(report)
    assert '       backend   stock: "backend": "stock" in config.json, so Harmony-NG is not asked for' in text
    assert "       backend   stock: Logitech protocol on 8088; no Harmony-NG: nothing answered" in text
    assert [h.checks[0].step for h in report.hubs] == ["tcp", "tcp"]


async def test_check_leaves_a_harmony_ng_hub_alone(config_dir, monkeypatch, capsys):
    monkeypatch.setattr(firmware, "probe", by_host(**{DEN: NG}))

    def no_8088(**_: Any) -> None:
        raise AssertionError("check connected to a Harmony-NG hub's 8088")

    monkeypatch.setattr(cli, "HarmonyAPI", no_8088)
    before = (config_dir / "config.json").read_text()
    assert await cli._cmd_check(DEN) == 1
    assert f"{DEN} runs Harmony-NG 4.0.0" in capsys.readouterr().err
    assert (config_dir / "config.json").read_text() == before  # not saved: it needs a token, added by hand


async def test_export_leaves_a_harmony_ng_hub_alone(config_dir, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(firmware, "probe", by_host(**{LIVING: NG}))
    write(config_dir, {"hubs": [{"host": LIVING, "name": "Office", "backend": "auto", "token": TOKEN}]})
    args = cli.build_parser().parse_args(["export", "--dir", str(tmp_path / "out")])
    assert await cli._cmd_export(args) == 1
    err = capsys.readouterr().err
    assert "Office runs Harmony-NG 4.0.0" in err and TOKEN not in err
    assert not (tmp_path / "out").exists()


# --- the token is a secret ----------------------------------------------------------------------
async def test_the_token_never_shows(config_dir, factory, monkeypatch, caplog, capsys):
    """Not in a log line (even at DEBUG), an error, get_status, or doctor's output, whichever backend the hub has.

    The Den runs Harmony-NG and refuses the token: the real NgApi against the fake hub (on 127.0.0.1), whose
    own token differs, so the refusal is the real 401 path.
    """
    from mcp import Client

    caplog.set_level(logging.DEBUG)
    ng = FakeHarmonyNg(name="Den", token="pat_" + "9" * 32)
    await ng.start()

    def ng_factory(host: str, **kw: Any) -> NgApi:
        return NgApi("127.0.0.1", **{**kw, "port": ng.port})

    write(
        config_dir,
        {
            "hubs": [
                {"host": LIVING, "token": TOKEN},
                {"host": DEN, "name": "Den", "backend": "harmony-ng", "token": TOKEN},
            ]
        },
    )
    monkeypatch.setattr(firmware, "probe", by_host(**{DEN: NG}))
    monkeypatch.setattr(server, "HubRegistry", lambda s: HubRegistry(s, api_factory=factory, ng_factory=ng_factory))
    seen: list[str] = []
    async with Client(server.mcp) as c:
        await eventually(lambda: server.hubs().hubs[0].available and server.hubs().hubs[1].problem is not None)
        for name, args in [
            ("harmony_get_status", {}),
            ("harmony_start_activity", {"activity": "Watch TV", "hub": "Den"}),
            ("harmony_power_off", {"hub": "all"}),
            ("harmony_list_activities", {}),
        ]:
            r = await c.call_tool(name, args)
            seen.append(json.dumps(r.structured_content) + " ".join(getattr(p, "text", "") for p in r.content))
    await ng.stop()
    report = await run_doctor(load_settings(), timeout=0.2)
    seen += [render(report), to_json(report), caplog.text, capsys.readouterr().err]
    assert all(TOKEN not in s for s in seen)
    assert "Den runs Harmony-NG and refused this server's token (HTTP 401)" in seen[0]  # the refusal showed
    assert "Den can't be used right now" in seen[1]
    assert ng.auth == ["wrong"]  # the token went to the hub once, in the header, and was not retried
    # And should anything ever log it, the redacting formatter takes out the configured value and the shape.
    assert TOKEN not in logsafe.redact(f"token {TOKEN} and pat_{'f' * 32}")


# --- end to end: real aioharmony, real sockets -------------------------------------------------
async def test_a_converted_hub_is_picked_up_after_a_reconnect(monkeypatch):
    """Stock on 8088; then it reboots into Harmony-NG. The server notices without a restart, closes 8088 for good."""
    monkeypatch.setattr(HubClient, "retry_delay", 0.05)
    monkeypatch.setattr(HubClient, "probe_retry", 0.05)
    port, ng_port = free_port_on("127.0.0.1"), free_port_on("127.0.0.1")
    monkeypatch.setattr(ws_connector, "DEFAULT_HUB_PORT", port)
    stock = FakeHub(load_fixture("living_room"), name="Living Room", port=port)
    ng = FakeHarmonyNg(port=ng_port, version="4.0.0", token=TOKEN)
    await stock.start()
    c = HubClient(HubSettings("127.0.0.1", token=TOKEN), protocol="WEBSOCKETS", probe=REAL_PROBE, ng_port=ng_port)
    await c.start()
    try:
        await eventually(lambda: c.available)
        assert c.backend == "stock" and c.snapshot()["firmware"] == "4.15.600"
        await stock.stop()  # the hub reboots ...
        await ng.start()  # ... into Harmony-NG
        await eventually(lambda: c.backend == "harmony-ng" and c.available)  # now through its own API
        s = c.snapshot()
        assert (s["firmware"], s["problem"]) == ("4.0.0", None) and c.catalog.origin == "harmony-ng"
        # Even with the shim on (a Logitech hub on 8088 again), nothing reconnects to it.
        shim = FakeHub(load_fixture("living_room"), name="Living Room", port=port)
        await shim.start()
        try:
            await asyncio.sleep(1.5)  # longer than aioharmony's own reconnect wait
            assert shim.handshakes == 0 and c.available and c.backend == "harmony-ng"
        finally:
            await shim.stop()
    finally:
        await c.stop()
        await ng.stop()


async def test_the_server_end_to_end_with_a_harmony_ng_hub(tmp_path, monkeypatch):
    """The real server, real aioharmony: a stock fake hub, and a Harmony-NG one reached by name ("localhost")."""
    from mcp import Client

    monkeypatch.setattr(firmware, "probe", REAL_PROBE)
    port, ng_port = free_port_on("127.0.0.1"), free_port_on("127.0.0.1")
    stock = FakeHub(load_fixture("living_room"), name="Living Room", port=port)
    ng = FakeHarmonyNg(name="Office", host="127.0.0.1", port=ng_port, token=TOKEN)
    await stock.start()
    await ng.start()
    monkeypatch.setattr(ws_connector, "DEFAULT_HUB_PORT", ws_connector.DEFAULT_HUB_PORT)
    monkeypatch.setenv("HARMONY_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("HARMONY_HOSTS", raising=False)
    monkeypatch.delenv("HARMONY_HOST", raising=False)
    # The stock hub is "stock" so it isn't asked: on one loopback address, its 8089 would be the NG fake's.
    write(
        tmp_path,
        {
            "protocol": "WEBSOCKETS",
            "port": port,
            "ng_port": ng_port,
            "hubs": [
                {"host": "127.0.0.1", "backend": "stock"},
                {"host": "localhost", "name": "Office", "token": TOKEN},
            ],
        },
    )
    try:
        async with Client(server.mcp) as c:
            await eventually(lambda: server.hubs().hubs[0].available and server.hubs().hubs[1].available)
            hubs = (await c.call_tool("harmony_get_status", {})).structured_content["hubs"]
            assert [(h["hub"], h["reachable"], h["backend"]) for h in hubs] == [
                ("Living Room", True, "stock"),
                ("Office", True, "harmony-ng"),
            ]
            r = await c.call_tool("harmony_start_activity", {"activity": "Watch Shield"})  # on both: ambiguous
            assert r.is_error and "exists on Living Room, Office; pass hub" in r.content[0].text
            r = await c.call_tool("harmony_start_activity", {"activity": "Living Room/Watch Shield"})
            assert r.structured_content["outcome"] == "done"
            r = await c.call_tool("harmony_start_activity", {"activity": "Office/Watch TV"})
            assert r.structured_content["outcome"] == "done" and ng.started == ["1"]
        assert ng.requests[0] == "/health" and "/ws" in ng.requests and stock.handshakes == 1
    finally:
        await stock.stop()
        await ng.stop()


async def test_simulate_ng_adds_a_harmony_ng_hub(tmp_path, capsys):
    """`simulate --ng`: a Harmony-NG hub on 127.0.0.3 next to the stock one. Needs that loopback address
    (Linux has it; macOS needs an alias; this repo's WSL2 setup can't reach it, so CI verifies this one)."""
    port, ng_port = free_port_on("127.0.0.1"), free_port_on("127.0.0.1")
    args = argparse.Namespace(
        hubs=1, port=port, step_delay=0.0, write_config=str(tmp_path), flaky=None, ng=True, ng_port=ng_port
    )
    ready = asyncio.Event()
    sim = asyncio.ensure_future(cli._cmd_simulate(args, ready))
    await asyncio.wait_for(ready.wait(), 5)
    try:
        out = capsys.readouterr().out
        assert "Office       127.0.0.3" in out
        path = tmp_path / "config.json"
        doc = json.loads(path.read_text())
        token = doc["hubs"][1].pop("token")
        assert doc["hubs"] == [{"host": "127.0.0.1"}, {"host": "127.0.0.3", "name": "Office"}]
        assert doc["ng_port"] == ng_port and token.startswith("pat_") and len(token) == 36
        assert path.stat().st_mode & 0o777 == 0o600 and token not in out
        assert (await REAL_PROBE("127.0.0.3", port=ng_port)).is_harmony_ng
        assert not (await REAL_PROBE("127.0.0.1", port=ng_port)).is_harmony_ng
    finally:
        sim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sim
