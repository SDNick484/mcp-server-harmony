"""A fake Harmony-NG hub: the part of its port-8089 API this server uses, over real HTTP and a real WebSocket.

Harmony-NG's own API is HTTP and WebSocket on port 8089 (its docs/API.md, tag v4.0.0). This fake serves
what firmware.probe and ng_client.NgApi talk to, shaped the way those docs say, so the real client is
tested against sockets rather than against a mock of itself:

  GET /health                                   1.1, without credentials (ASSUMPTION H-NG-HEALTH)
  GET /api/status, /api/inventory, /api/activities, /api/activity (and /api/current_activity)
                                                1.2, 3.1, 4.1, 4.2
  GET /ws, the WebSocket                        10: a snapshot first (10.14); ping, get_state, get_snapshot,
                                                send_command, start_activity, stop_activity (power_off),
                                                cancel_activity; pushes activity_state, activity_progress,
                                                config_changed

Authentication (11): with ``token`` set, every route but /health wants ``Authorization: Bearer <token>``
(or ``?token=`` on the WebSocket, 11.4) and answers 401 otherwise; with ``token=None`` authentication is
off, as after install. Nothing listens on 8088: that is Harmony-NG with its Logitech shim off, its default.
Everything else answers 404.

What it is not: a record of a real hub. Where the docs leave something open it picks one behaviour and the
client must cope with it (the ack of a start goes out before the first push; a power off while already off
pushes nothing). The test helpers below (``remote_start``, ``drop``, ``revoke``, ``push_config_changed``,
``gate``) play the physical remote, a network blip, a revoked token, an edit in the web UI and a slow device.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import time
from importlib import resources
from typing import Any

from aiohttp import WSCloseCode, web

log = logging.getLogger(__name__)

IDLE, STARTING, RUNNING, STOPPING = 0, 1, 2, 3
STATE_NAMES = {IDLE: "idle", STARTING: "starting", RUNNING: "running", STOPPING: "stopping"}


def load_ng_fixture(name: str = "office_ng") -> dict[str, Any]:
    """A bundled Harmony-NG hub (sim/fixtures/<name>.json): its devices and activities, without the _comment."""
    text = resources.files(__package__).joinpath("fixtures", f"{name}.json").read_text()
    data: dict[str, Any] = json.loads(text)
    data.pop("_comment", None)
    return data


class FakeHarmonyNg:
    """``await start()``, talk to host:port, ``await stop()``.

    State a test reads: ``activity`` ("-1" when off), ``state``, ``started`` (every transition's target in
    order, "-1" for a power off), ``presses`` (each send_command as received), ``requests`` (paths, in
    order), ``auth`` (how each request authenticated: "bearer", "query", "none" or "wrong", never the
    value), ``ws_upgrades``.
    """

    def __init__(
        self,
        *,
        name: str = "Office",
        version: str = "4.0.0",
        host: str = "127.0.0.1",
        port: int = 0,
        fixture: dict[str, Any] | None = None,
        token: str | None = None,
        step_delay: float = 0.0,
    ) -> None:
        data = copy.deepcopy(fixture if fixture is not None else load_ng_fixture())
        self.name = name
        self.version = version
        self.host = host
        self.port = port
        self.token = token
        self.step_delay = step_delay
        self.devices: list[dict[str, Any]] = data["devices"]
        self.activities: list[dict[str, Any]] = data["activities"]
        self.health: dict[str, Any] = {
            "status": "ok",
            "service": "hub_daemon",
            "version": version,
            "min_app_version": "1.3.0",
        }
        self.activity = "-1"
        self.state = IDLE
        self.queued: str | None = None
        self.started: list[str] = []
        self.presses: list[dict[str, Any]] = []
        self.requests: list[str] = []
        self.auth: list[str] = []
        self.ws_upgrades = 0
        self.failing_commands: set[str] = set()  # their send answers 500 "IR transmit failed"
        self.redirect = False  # every /api route answers 302 (a client must not follow it)
        # While not None, a transition waits on it before it counts as switched: a slow device.
        self.gate: asyncio.Event | None = None
        self._seq = 0
        self._clients: set[web.WebSocketResponse] = set()
        self._transition: asyncio.Task[None] | None = None
        self._runner: web.AppRunner | None = None

    # --- lifecycle --------------------------------------------------------------------------
    async def start(self) -> tuple[str, int]:
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/api/status", self._status)
        app.router.add_get("/api/inventory", self._inventory)
        app.router.add_get("/api/activities", self._activities)
        app.router.add_get("/api/activity", self._current)
        app.router.add_get("/api/current_activity", self._current)
        app.router.add_get("/ws", self._ws)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port, reuse_port=True)
        await site.start()
        if self.port == 0:
            server = site._server
            assert server is not None
            self.port = server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
        log.info("Fake Harmony-NG hub %r on %s:%s", self.name, self.host, self.port)
        return self.host, self.port

    async def stop(self) -> None:
        """Pull the plug: transitions end where they are, every connection goes."""
        if self._transition is not None:
            self._transition.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._transition
            self._transition = None
        await self.drop()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # --- test helpers -------------------------------------------------------------------------
    async def drop(self, code: int = WSCloseCode.GOING_AWAY) -> None:
        """Close every WebSocket (a network blip, a daemon restart)."""
        for ws in list(self._clients):
            with contextlib.suppress(Exception):
                await ws.close(code=code)

    async def revoke(self) -> None:
        """The token is deleted on the hub: requests with it get 401, and its connections close (1008)."""
        self.token = "pat_" + "0" * 32 if self.token != "pat_" + "0" * 32 else "pat_" + "1" * 32
        await self.drop(WSCloseCode.POLICY_VIOLATION)

    async def remote_start(self, activity_id: str) -> None:
        """Someone presses an activity on the physical remote ("-1": its Off button). Returns once it is switched."""
        await (await self._begin(activity_id))

    async def push_config_changed(self, *files: str) -> None:
        """Someone edited the hub's configuration (docs/API.md 10.10)."""
        await self._push({"type": "config_changed", "files": list(files)})

    def busy(self) -> bool:
        return self._transition is not None and not self._transition.done()

    # --- HTTP ---------------------------------------------------------------------------------
    def _authorized(self, request: web.Request, *, query_ok: bool = False) -> bool:
        header = request.headers.get("Authorization")
        query = request.query.get("token") if query_ok else None
        if header is None and query is None:
            how = "none"
        elif header is not None and header == f"Bearer {self.token}":
            how = "bearer"
        elif query is not None and query == self.token:
            how = "query"
        else:
            how = "wrong"
        self.auth.append(how)
        return self.token is None or how in ("bearer", "query")

    def _api(self, request: web.Request) -> web.StreamResponse | None:
        """The answer a protected route gives instead of its own, or None to go on."""
        self.requests.append(request.path)
        if not self._authorized(request):
            return web.json_response(
                {"ok": False, "error": "Unauthorized"}, status=401, headers={"WWW-Authenticate": 'Bearer realm="Hub"'}
            )
        if self.redirect:
            raise web.HTTPFound("/elsewhere")
        return None

    async def _health(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        return web.json_response(self.health)

    async def _status(self, request: web.Request) -> web.StreamResponse:
        if (refused := self._api(request)) is not None:
            return refused
        return web.json_response(
            {
                "ok": True,
                "hub_name": self.name,
                "firmware": "4.15.600",
                "version": self.version,
                "api_version": 2,
                "activity": self.activity,
                "state": self.state,
                "busy": self.busy(),
                "auth_enabled": self.token is not None,
            }
        )

    async def _inventory(self, request: web.Request) -> web.StreamResponse:
        if (refused := self._api(request)) is not None:
            return refused
        return web.json_response({"devices": self.devices})

    async def _activities(self, request: web.Request) -> web.StreamResponse:
        if (refused := self._api(request)) is not None:
            return refused
        return web.json_response({"activities": self.activities, "currentId": self.activity, "state": self.state})

    async def _current(self, request: web.Request) -> web.StreamResponse:
        if (refused := self._api(request)) is not None:
            return refused
        doc = self._state_doc()
        doc.pop("type")
        return web.json_response(doc)

    # --- the WebSocket ------------------------------------------------------------------------
    def _state_doc(self) -> dict[str, Any]:
        return {
            "type": "activity_state",
            "activity": self.activity,
            "state": self.state,
            "stateName": STATE_NAMES[self.state],
            "busy": self.busy(),
            "sending": self.busy(),
            "queued": self.queued,
        }

    def _stamp(self, doc: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        return {**doc, "seq": self._seq, "ts": int(time.time())}

    def _snapshot(self) -> dict[str, Any]:
        return self._stamp(
            {
                "type": "snapshot",
                "hub": {
                    "hub_name": self.name,
                    "version": self.version,
                    "api_version": 2,
                    "capabilities": ["events", "snapshot", "ws_auth", "ws_keepalive"],
                    "auth_enabled": self.token is not None,
                },
                "activity_state": self._stamp(self._state_doc()),
                "config": {"files": {}},
            }
        )

    async def _push(self, doc: dict[str, Any]) -> None:
        frame = self._stamp(doc)
        for ws in list(self._clients):
            with contextlib.suppress(Exception):
                await ws.send_json(frame)

    async def _ws(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        if not self._authorized(request, query_ok=True):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws_upgrades += 1
        self._clients.add(ws)
        try:
            await ws.send_json(self._snapshot())
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    continue
                try:
                    doc = json.loads(msg.data)
                except ValueError:
                    continue
                if isinstance(doc, dict):
                    await self._action(ws, doc)
        finally:
            self._clients.discard(ws)
        return ws

    async def _action(self, ws: web.WebSocketResponse, doc: dict[str, Any]) -> None:
        action = doc.get("action")
        reply: dict[str, Any] = {"msgId": doc["msgId"]} if isinstance(doc.get("msgId"), int) else {}

        async def ack(ok: bool = True, **extra: Any) -> None:
            await ws.send_json({"type": "ack", "action": action, "ok": ok, **reply, **extra})

        if action == "ping":
            await ws.send_json({"type": "pong", **reply, "activity": self.activity, "state": self.state})
        elif action == "get_state":
            await ws.send_json({**self._stamp(self._state_doc()), **reply})
        elif action == "get_snapshot":
            await ws.send_json({**self._snapshot(), **reply})
        elif action in ("send_command", "ir_send"):
            await self._send_command(doc, ack)
        elif action == "start_activity":
            target = str(doc.get("activity", ""))
            if not any(a["id"] == target for a in self.activities):
                await ack(False, code=500, error="could not build the transition")
                return
            await ack(state=await self._request(target))
        elif action in ("stop_activity", "power_off"):
            if self.activity == "-1" and not self.busy():
                await ack(state="stopping")  # nothing to stop: nothing is pushed either
                return
            await ack(state=await self._request("-1"))
        elif action in ("cancel_activity", "reset_interlock"):
            cancelled = self.busy()
            if self._transition is not None and cancelled:
                self._transition.cancel()
            self.queued = None
            await ack(commandsCancelled=0)
            if cancelled:
                self.state = IDLE if self.activity == "-1" else RUNNING
                await self._push(self._state_doc())
        else:
            await ack(False, code=400, error="unknown action")

    async def _send_command(self, doc: dict[str, Any], ack: Any) -> None:
        raw = doc.get("command", doc.get("commands"))
        names = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
        device = next((d for d in self.devices if doc.get("deviceId") in (d["id"], d["name"])), None)
        if device is None or not names:
            await ack(False, code=404 if names else 400, error="unknown device or command")
            return
        known = {c["name"] for c in device["commands"]}
        if any(n not in known for n in names):
            await ack(False, code=404, error="unknown device or command")
            return
        if self.failing_commands & set(names):
            await ack(False, code=500, error="IR transmit failed")
            return
        self.presses.append({k: v for k, v in doc.items() if k != "msgId"})
        job = len(names) > 1 or int(doc.get("num_repeats", 1)) > 1 or float(doc.get("hold_secs", 0)) > 0
        if job:
            await ack(state="started")
        else:
            await ack()

    # --- transitions --------------------------------------------------------------------------
    async def _request(self, target: str) -> str:
        """Start a transition, or queue it behind the running one (docs/API.md 4.3). The ack's state."""
        if self.busy():
            self.queued = target
            await self._push(self._state_doc())
            return "queued"
        await self._begin(target)
        return "stopping" if target == "-1" else "starting"

    async def _begin(self, target: str) -> asyncio.Task[None]:
        self.started.append(target)
        task = self._transition = asyncio.ensure_future(self._run(target))
        await asyncio.sleep(0)  # let it push its first state before the caller answers
        return task

    async def _run(self, target: str) -> None:
        off = target == "-1"
        self.state = STOPPING if off else STARTING
        await self._push(self._state_doc())
        source = self.activity if off else target
        act = next((a for a in self.activities if a["id"] == source), None)
        steps = (act or {}).get("stopSequence" if off else "startSequence", [])
        for i, step in enumerate(s for s in steps if s.get("type") == "Command"):
            await self._push(
                {
                    "type": "activity_progress",
                    "activity": target,
                    "activityId": target,
                    "state": STATE_NAMES[self.state],
                    "stateCode": self.state,
                    "step": i + 1,
                    "total": len(steps),
                    "desc": f"{step.get('deviceId')} {step.get('command')}",
                }
            )
            await asyncio.sleep(self.step_delay)
        if self.gate is not None:
            await self.gate.wait()
        self.activity = target
        self.state = IDLE if off else RUNNING
        self._transition = None
        await self._push(self._state_doc())
        if self.queued is not None:
            queued, self.queued = self.queued, None
            await self._begin(queued)
