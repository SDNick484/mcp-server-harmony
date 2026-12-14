"""Entry point: `mcp-server-harmony [serve|check|call|discover|doctor|simulate|export]`.

serve      speak MCP: stdio by default (the client launches it), or --http for
           a long-lived service behind Cloudflare Access (remote.py). --dry-run
           reads the hubs but sends nothing that changes anything.
check      first contact with one hub (--host) or every configured one: list
           what it has and save it, with its own name, to config.json.
call       call one tool exactly as the model would (through an in-process MCP
           client, so arguments are validated the same way) and print the
           result: `call start_activity activity="Den/Watch TV"`; `call tools`.
discover   look for hubs with SSDP (discovery.py); `check --discover` adds them.
doctor     check each hub layer by layer and say what failed (doctor.py);
           --dump writes redacted fixtures from your real hubs.
simulate   run wire-level fake hubs (sim/fake_hub.py) on 127.0.0.1 and
           127.0.0.2, so everything above works without hardware; --ng adds a
           Harmony-NG hub (sim/fake_ng_hub.py, its 8089 API) on 127.0.0.3.
export     write each hub's setup to files you keep (export.py): its raw
           config as JSON and a worksheet for rebuilding it on another remote.

There is no pairing step: a Harmony hub answers anyone on the LAN. `check` and
`export` first ask each hub whether it runs Harmony-NG (firmware.py), and leave
one that does alone, as the server does: its 8088 is a shim nobody chose.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import secrets
import sys
from pathlib import Path

from aioharmony.exceptions import HarmonyException
from aioharmony.harmonyapi import HarmonyAPI

from . import __version__, firmware, remote
from .catalog import Catalog
from .config import HubSettings, Settings, config_dir, load_settings, save_hub
from .firmware import NG_PORT
from .logsafe import setup_logging


def _setup_logging(args: argparse.Namespace, default: int = logging.INFO) -> None:
    verbose = getattr(args, "verbose", 0)
    level = logging.DEBUG if verbose else default
    unredacted = getattr(args, "no_redact", False) or os.environ.get("HARMONY_LOG_UNREDACTED") in ("1", "true")
    setup_logging(level, redacted=not unredacted)


# --- check ------------------------------------------------------------------------------
async def harmony_ng_refusal(hub: HubSettings, settings: Settings) -> str | None:
    """Why a CLI command leaves this hub alone (it runs, or is set to, Harmony-NG), or None to go on over 8088."""
    if hub.backend == "stock":
        return None
    fw = await firmware.probe(hub.host, port=settings.ng_port or NG_PORT)
    if not fw.is_harmony_ng and hub.backend == "auto":
        return None
    return firmware.cli_refusal(hub.name or hub.host, fw.version, last=fw, configured=hub.backend == "harmony-ng")


async def _check_one(hub: HubSettings, settings: Settings) -> bool:
    host = hub.host
    if (why := await harmony_ng_refusal(hub, settings)) is not None:
        print(why, file=sys.stderr)
        return False
    api = HarmonyAPI(ip_address=host, protocol=settings.protocol)
    try:
        if not await api.connect():
            print(f"Couldn't connect to a Harmony hub at {host} (TCP 8088). Try `doctor`.", file=sys.stderr)
            return False
    except (HarmonyException, OSError) as exc:
        print(f"Couldn't connect to {host}: {exc}. Try `doctor`.", file=sys.stderr)
        return False
    try:
        # aioharmony reports the IP as the name when the hub didn't send one.
        name = api.name if api.name and api.name != host else None
        catalog = Catalog.from_config(api.config)
        current = catalog.activity_by_id(api.current_activity[0])
        print(f"{name or host} (firmware {api.fw_version}, {api.protocol}, backend stock) at {host}")
        print(f"  Running: {current.name if current else 'nothing (off)'}")
        print("  Activities:")
        for a in catalog.activities:
            print(f"    {a.name}  ({len(a.commands)} commands)")
        print("  Devices:")
        for d in catalog.devices:
            print(f"    {d.name}  [{d.manufacturer} {d.model}]  ({len(d.commands)} commands)")
    finally:
        await api.close()
    path = save_hub(host, name)
    print(f"  Saved to {path}")
    return True


async def _cmd_check(host: str | None, discover_first: bool = False) -> int:
    settings = load_settings()
    for p in settings.problems:
        print(f"Config: {p}", file=sys.stderr)
    if discover_first:
        from .discovery import discover

        hosts = [h.host for h in await discover()]
        if not hosts:
            print("SSDP found no hubs; use --host <ip> (see `discover --help`).", file=sys.stderr)
            return 1
    else:
        hosts = [host] if host else [h.host for h in settings.hubs]
    if not hosts:
        print("No hubs configured. Run: mcp-server-harmony check --host <ip>  (once per hub)", file=sys.stderr)
        return 2
    if settings.port is not None:
        import aioharmony.hubconnector_websocket as ws_connector

        ws_connector.DEFAULT_HUB_PORT = settings.port
    known = {h.host: h for h in settings.hubs}
    results = [await _check_one(known.get(h, HubSettings(h)), settings) for h in hosts]
    return 0 if all(results) else 1


# --- discover -----------------------------------------------------------------------------
async def _cmd_discover(timeout: float, st: str, raw: bool) -> int:
    from .discovery import discover

    print(f"Searching for {st} ({timeout:.0f}s)...")
    hits = await discover(timeout=timeout, st=st)
    for hit in hits:
        print(f"  {hit.host:<16} {hit.server or ''}  {hit.location or ''}")
        if raw:
            print("    " + hit.raw.strip().replace("\n", "\n    "))
    if not hits:
        print(
            "Nothing answered. SSDP is multicast: it doesn't cross VLANs or guest networks, and on WSL2 needs "
            "mirrored networking. `check --host <ip>` always works. (Unverified on a real hub: ASSUMPTION H-SSDP.)"
        )
        return 1
    print("Add them with: mcp-server-harmony check --discover")
    return 0


# --- doctor -------------------------------------------------------------------------------
async def _cmd_doctor(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from .doctor import render, run_doctor, to_json

    settings = load_settings()
    if args.host:
        known = {h.host: h for h in settings.hubs}
        settings = replace(settings, hubs=(known.get(args.host, HubSettings(args.host)),))
    report = await run_doctor(settings, timeout=args.timeout, dump_dir=Path(args.dump) if args.dump else None)
    print(to_json(report) if args.json else render(report))
    return 0 if report.ok else 1


# --- export -------------------------------------------------------------------------------
async def _cmd_export(args: argparse.Namespace) -> int:
    from .export import export_hub

    settings = load_settings()
    for p in settings.problems:
        print(f"Config: {p}", file=sys.stderr)
    known = {h.host: h for h in settings.hubs}
    hubs = [known.get(args.host, HubSettings(args.host))] if args.host else list(settings.hubs)
    if not hubs:
        print("No hubs configured. Run: mcp-server-harmony check --host <ip>  (or pass --host)", file=sys.stderr)
        return 2
    if settings.port is not None:
        import aioharmony.hubconnector_websocket as ws_connector

        ws_connector.DEFAULT_HUB_PORT = settings.port
    out_dir = Path(args.dir).expanduser() if args.dir else config_dir() / "export"
    taken: set[str] = set()
    failed = 0
    for h in hubs:
        if (why := await harmony_ng_refusal(h, settings)) is not None:
            failed += 1
            print(why, file=sys.stderr)
            continue
        r = await export_hub(
            h.host,
            h.name,
            settings,
            out_dir,
            redacted=args.redact,
            # Looked up at call time, so a test can swap cli.HarmonyAPI for a fake as test_cli does.
            build=lambda host, protocol: HarmonyAPI(ip_address=host, protocol=protocol),
            timeout=args.timeout,
            taken=taken,
        )
        if r.error:
            failed += 1
            print(f"{r.name or h.host}: {r.error}", file=sys.stderr)
            continue
        print(f"{r.name}:")
        for f in r.files:
            print(f"  {f}")
    if failed < len(hubs):
        print(
            "These are records to rebuild from, not backups: command names, not IR codes, and nothing can be "
            "written back to a hub." + ("" if args.redact else " Addresses are included; use --redact to share.")
        )
    return 0 if failed == 0 else 1


# --- simulate -----------------------------------------------------------------------------
SIM_HUBS = (("living_room", "Living Room", "127.0.0.1", 12345678), ("den", "Den", "127.0.0.2", 87654321))
# simulate --ng: a hub that runs Harmony-NG. Its own address, since the probe asks a host, not a port.
SIM_NG = ("Office", "127.0.0.3")


async def _cmd_simulate(args: argparse.Namespace, ready: asyncio.Event | None = None) -> int:
    from .sim.fake_hub import FakeHub, load_fixture
    from .sim.fake_ng_hub import FakeHarmonyNg

    fakes = [
        FakeHub(load_fixture(fixture), name=name, host=host, port=args.port, remote_id=rid, step_delay=args.step_delay)
        for fixture, name, host, rid in SIM_HUBS[: args.hubs]
    ]
    # getattr: a Namespace built by hand (the tests) may predate --ng.
    ng_port: int = getattr(args, "ng_port", NG_PORT)
    # A made-up token for this run only: the fake hub has authentication on, as a real one should.
    ng = (
        FakeHarmonyNg(
            name=SIM_NG[0],
            host=SIM_NG[1],
            port=ng_port,
            token="pat_" + secrets.token_hex(16),
            step_delay=args.step_delay,
        )
        if getattr(args, "ng", False)
        else None
    )
    try:
        for f in fakes:
            await f.start()
        if ng is not None:
            await ng.start()
    except OSError as exc:
        print(
            f"Couldn't start a fake hub: {exc}. Is port {args.port} (or {ng_port}) free? (On macOS add the other "
            "loopback addresses first: sudo ifconfig lo0 alias 127.0.0.2, and 127.0.0.3 for --ng.)",
            file=sys.stderr,
        )
        for f in fakes:
            await f.stop()
        if ng is not None:
            await ng.stop()
        return 1
    cfg_dir = Path(args.write_config) if args.write_config else None
    if cfg_dir is not None:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        hubs: list[dict[str, str]] = [{"host": f.host} for f in fakes]
        if ng is not None and ng.token is not None:
            hubs.append({"host": ng.host, "name": ng.name, "token": ng.token})
        doc: dict[str, object] = {"protocol": "WEBSOCKETS", "hubs": hubs}
        if args.port != 8088:
            doc["port"] = args.port
        if ng is not None and ng.port != NG_PORT:
            doc["ng_port"] = ng.port
        path = cfg_dir / "config.json"
        # Owner-only from the start, as save_hub writes it: with --ng it holds a token.
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        path.write_text(json.dumps(doc, indent=2) + "\n")
    print("Fake Harmony hubs (verified-against-nothing: they implement the protocol as aioharmony expects it):")
    for f in fakes:
        print(
            f"  {f.name:<12} {f.host}:{f.port}  activities: {', '.join(a['label'] for a in f.config['activity'][1:])}"
        )
    if ng is not None:
        acts = ", ".join(a["name"] for a in ng.activities)
        where = "its token is in config.json" if cfg_dir is not None else "pass --write-config to get its token"
        print(f"  {ng.name:<12} {ng.host}:{ng.port}  Harmony-NG {ng.version}, activities: {acts} ({where})")
    target = cfg_dir or config_dir()
    print(f"\nIn another terminal:\n  HARMONY_CONFIG_DIR={target} mcp-server-harmony doctor")
    print(f"  HARMONY_CONFIG_DIR={target} mcp-server-harmony serve      # or add it to Claude Code/Desktop")
    if cfg_dir is None:
        print("(Pass --write-config DIR to have a config.json for these written for you.)")
    print("Ctrl+C to stop.")
    sys.stdout.flush()
    if ready is not None:
        ready.set()
    try:
        while True:
            await asyncio.sleep(args.flaky or 3600)
            if args.flaky:
                print("Dropping all connections (--flaky)")
                for f in fakes:
                    await f.drop_connections()
                if ng is not None:
                    await ng.drop()
    finally:
        for f in fakes:
            await f.stop()
        if ng is not None:
            await ng.stop()


async def _cmd_call(args: argparse.Namespace) -> int:
    from . import server

    # One-shot: read the activity history but never add to it, or every `call` appends a recording_started
    # per hub and buries real changes (history.py). Restored afterwards so an in-process caller (the tests)
    # isn't left read-only.
    prior = server.record_history
    server.record_history = False
    try:
        return await _run_call(args)
    finally:
        server.record_history = prior


async def _run_call(args: argparse.Namespace) -> int:
    from mcp import Client

    from .server import mcp

    tool_args: dict[str, object] = {}
    for pair in args.args:
        key, sep, raw = pair.partition("=")
        if not sep:
            print(f"arguments are key=value, got {pair!r}", file=sys.stderr)
            return 2
        try:
            tool_args[key] = json.loads(raw)  # repeat=3 -> 3, hub=null -> None
        except json.JSONDecodeError:
            tool_args[key] = raw  # activity=Watch TV -> a string
    async with Client(mcp) as c:
        if args.tool == "tools":
            for t in (await c.list_tools()).tools:
                print(f"{t.name:<24} {(t.description or '').splitlines()[0]}")
            return 0
        tool_name = args.tool
        available_tools = {t.name for t in (await c.list_tools()).tools}
        if tool_name not in available_tools:
            if f"harmony_{tool_name}" in available_tools:
                tool_name = f"harmony_{tool_name}"
            elif tool_name == "status" and "harmony_get_status" in available_tools:
                tool_name = "harmony_get_status"
        result = await c.call_tool(tool_name, tool_args)
    if result.is_error:
        print(" ".join(getattr(part, "text", "") for part in result.content) or "error", file=sys.stderr)
        return 1
    body = result.structured_content
    if isinstance(body, dict) and set(body) == {"result"}:
        body = body["result"]
    print(json.dumps(body, indent=2))
    return 0


# --- serve --http ---------------------------------------------------------------------------
async def check_health() -> bool:
    """/healthz for `serve --http`: healthy while at least one hub is connected.

    The server's lifespan creates the hubs, so before it has run (or after shutdown) there are none and
    the answer is unhealthy. ready() lets a probe that arrives during startup wait out the same short
    grace the first tool call gets, instead of failing because the hubs are still connecting.

    It reads `available` and sends nothing to the hubs, so a load balancer can poll it often. It returns
    a bare bool on purpose: /healthz is answered before the Cloudflare Access check, so anything in its
    body (hub names, say) would be public.
    """
    from . import server

    hubs = server._hubs
    if hubs is None or not hubs.hubs:
        return False
    await hubs.ready()
    return any(h.available for h in hubs.hubs)


# --- main ---------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp-server-harmony", description="MCP server for Logitech Harmony Hubs")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="count", default=0, help="debug logging (aioharmony frames too)")
    common.add_argument(
        "--no-redact",
        action="store_true",
        help="don't mask IPs and MACs in logs; secrets stay masked (HARMONY_LOG_UNREDACTED=1)",
    )
    sub = parser.add_subparsers(dest="cmd")
    serve = sub.add_parser("serve", parents=[common], help="Run the MCP server (stdio by default, or --http)")
    serve.add_argument(
        "--dry-run",
        action="store_true",
        help="read the hubs but send nothing that changes anything (HARMONY_DRY_RUN=1)",
    )
    remote.add_http_arguments(serve, default_port=8713, default_path="/harmony/mcp")
    check = sub.add_parser(
        "check", parents=[common], help="Connect to a hub (or every configured hub), list it, and save it"
    )
    where = check.add_mutually_exclusive_group()
    where.add_argument("--host", help="A hub's IP address or hostname, to add it")
    where.add_argument("--discover", action="store_true", help="find hubs with SSDP first, then check and save each")
    call = sub.add_parser("call", parents=[common], help="Call one tool as the model would and print the result")
    call.add_argument("tool", help="tool name, or 'tools' to list them")
    call.add_argument("args", nargs="*", metavar="key=value", help="tool arguments (values are JSON if they parse)")
    call.add_argument("--dry-run", action="store_true", help="send nothing that changes anything")
    disc = sub.add_parser("discover", parents=[common], help="Look for hubs on the LAN with SSDP")
    disc.add_argument("--timeout", type=float, default=3.0)
    disc.add_argument("--st", default="urn:myharmony-com:device:harmony:1", help="search target (try ssdp:all)")
    disc.add_argument("--raw", action="store_true", help="print each reply in full")
    doc = sub.add_parser("doctor", parents=[common], help="Check config and every hub, layer by layer")
    doc.add_argument("--json", action="store_true", help="machine-readable output")
    doc.add_argument("--dump", metavar="DIR", help="also write each hub's redacted raw data to DIR")
    doc.add_argument("--timeout", type=float, default=10.0, help="seconds per step (default 10)")
    doc.add_argument("--host", help="check this address instead of the configured hubs")
    exp = sub.add_parser(
        "export", parents=[common], help="Write each hub's setup (raw config and a rebuild worksheet) to files"
    )
    exp.add_argument("--dir", help="where to write <hub>.json and <hub>.md (default: export/ in the config folder)")
    exp.add_argument("--host", help="export this address instead of the configured hubs")
    exp.add_argument("--redact", action="store_true", help="mask IP and MAC addresses, for sharing the files")
    exp.add_argument("--timeout", type=float, default=15.0, help="seconds to connect to each hub (default 15)")
    sim = sub.add_parser("simulate", parents=[common], help="Run fake hubs locally, for testing without hardware")
    sim.add_argument("--hubs", type=int, choices=[1, 2], default=2)
    sim.add_argument("--port", type=int, default=8088, help="port for every fake hub (aioharmony uses 8088)")
    sim.add_argument("--step-delay", type=float, default=0.4, help="seconds per device while an activity starts")
    sim.add_argument("--write-config", metavar="DIR", help="write a config.json pointing at the fake hubs to DIR")
    sim.add_argument("--flaky", type=float, metavar="SECONDS", help="drop every connection every SECONDS")
    sim.add_argument("--ng", action="store_true", help="also run a Harmony-NG hub (its 8089 API) on 127.0.0.3")
    sim.add_argument("--ng-port", type=int, default=NG_PORT, help="port for the Harmony-NG hub's API (8089)")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd in ("check", "call", "discover", "doctor", "simulate", "export"):
        _setup_logging(args, default=logging.WARNING)
        if getattr(args, "dry_run", False):
            os.environ["HARMONY_DRY_RUN"] = "1"
        with contextlib.suppress(KeyboardInterrupt):
            if args.cmd == "check":
                sys.exit(asyncio.run(_cmd_check(args.host, args.discover)))
            if args.cmd == "call":
                sys.exit(asyncio.run(_cmd_call(args)))
            if args.cmd == "discover":
                sys.exit(asyncio.run(_cmd_discover(args.timeout, args.st, args.raw)))
            if args.cmd == "doctor":
                sys.exit(asyncio.run(_cmd_doctor(args)))
            if args.cmd == "export":
                sys.exit(asyncio.run(_cmd_export(args)))
            sys.exit(asyncio.run(_cmd_simulate(args)))
        sys.exit(130)

    _setup_logging(args)
    if getattr(args, "dry_run", False):
        os.environ["HARMONY_DRY_RUN"] = "1"  # read by load_settings in the server's lifespan
    # Imported here so the other commands don't pay for the MCP server's imports.
    from .server import mcp

    if getattr(args, "http", False):
        try:
            remote.serve_http(mcp, remote.http_config(args), health_check=check_health)
        except remote.ConfigError as exc:
            parser.exit(2, f"mcp-server-harmony: {exc}\n")
    else:
        mcp.run()  # stdio: JSON-RPC over stdin/stdout
