"""A fake Harmony-NG hub: the part of its port-8089 API this server uses, over real HTTP and a real WebSocket.

Harmony-NG's own API is HTTP and WebSocket on port 8089 (its docs/API.md, tag v4.0.0). This fake serves
what firmware.probe and ng_client.NgApi talk to, shaped the way those docs say, so the real client is
tested against sockets rather than against a mock of itself:

  GET /health                                   1.1, without credentials (ASSUMPTION H-NG-HEALTH)
  GET /api/status, /api/inventory, /api/activities, /api/activity (and /api/current_activity)
                                                1.2, 3.1, 4.1, 4.2
  GET /api/activity-keys, POST /api/activity-key
                                                4.12 at tag v4.0.1, with the capability flag activity_keys (1.2)
  GET /ws, the WebSocket                        10: a snapshot first (10.14); ping, get_state, get_snapshot,
                                                send_command, start_activity, stop_activity (power_off),
                                                cancel_activity, activity_key (10.7f); pushes activity_state,
                                                activity_progress, config_changed, button (10.13)

Activity keys (4.12, 7.6): ``remote_maps`` holds each slot's key map (the fixture has slot 1's). A key is looked
up as 4.12 says a physical key is: the slot's layer while one is on, the running activity's entry, then ``"-1"``,
``"default"``, the map's only activity; the number keys without a binding go to the entry's ``numpadDevice``
through the aliases of 7.6; ``PowerOffActivity`` without a binding of its own stops the running activity. What a
binding runs is answered with its ``kind``. ``capabilities`` is the status's list: take ``activity_keys`` out to
play firmware without the routes (they answer 404 then, and the action "unknown action"). ``rf_running`` False
plays ``hub_rf`` down (503 ``rf_unavailable``); a slot missing from ``remote_maps`` has no map (404 ``no_map``);
``list_extra`` adds names to the key list that the map does not bind (a map saved between a read and a press).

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
import re
import time
from importlib import resources
from typing import Any

from aiohttp import WSCloseCode, web

log = logging.getLogger(__name__)

IDLE, STARTING, RUNNING, STOPPING = 0, 1, 2, 3
STATE_NAMES = {IDLE: "idle", STARTING: "starting", RUNNING: "running", STOPPING: "stopping"}

# docs/API.md 1.2's example list at tag v4.0.1, which has activity_keys.
CAPABILITIES = [
    "events",
    "snapshot",
    "ws_auth",
    "ws_keepalive",
    "ir_raw",
    "ir_capture",
    "mdns",
    "legacy",
    "mqtt_v2",
    "rf_wake",
    "update_state",
    "sleep_timer",
    "device_state",
    "device_state_reports",
    "plugin_reply",
    "plugin_state",
    "bt_ack",
    "device_inputs",
    "device_power",
    "activity_keys",
    "favorites",
    "ha_bridge",
]
# 4.12: a key name is letters, digits, _ and -, under 64 bytes.
KEY_NAME = re.compile(r"[A-Za-z0-9_-]{1,63}")
# 4.12: the action and its aliases.
KEY_ACTIONS = {"tap": "tap", "press": "press", "down": "press", "hold": "hold", "repeat": "hold"}
KEY_ACTIONS |= {"release": "release", "up": "release"}
# 7.6: a number key's aliases on the numpadDevice, after the key's own name (case not significant).
NUMPAD_ALIASES = {f"Number{d}": [str(d)] for d in range(10)} | {
    "NumberPlus": ["-", ".", "Dash"],
    "NumberEnter": ["Enter", "Ent", "#"],
}
# The options an activity entry of a map carries beside its keys (7.6): never keys themselves.
ENTRY_OPTIONS = {"numpadDevice", "numpadDisabled", "favoritesEnabled", "favorites", "favoritesIconOnly"}
ENTRY_OPTIONS |= {"screen_buttons", "icon"}
POWER_OFF_KEY = "PowerOffActivity"


class KeyRefusal(Exception):
    """A 4.12 error: the status, ``reason`` for programs and ``error`` for people."""

    def __init__(self, status: int, reason: str, error: str) -> None:
        super().__init__(error)
        self.status, self.reason, self.error = status, reason, error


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
        # Activity keys (4.12). Slot -> its key map; the status's capabilities; whether hub_rf runs; each slot's
        # layer (None: off, else the layer's name in the map's "layers"); names listed though unbound.
        self.remote_maps: dict[int, dict[str, Any]] = {int(k): v for k, v in data.get("remote_maps", {}).items()}
        self.capabilities: list[str] = list(CAPABILITIES)
        self.rf_running = True
        self.layers: dict[int, str | None] = {}
        self.list_extra: list[str] = []
        # Every activity_key request as received (REST or WebSocket), and what each key that ran resolved to.
        self.key_requests: list[dict[str, Any]] = []
        self.key_presses: list[dict[str, Any]] = []
        self.sleep_timer: int | None = None  # minutes of the hub's own timer (4.4a), set by a key here
        self.helps = 0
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
        app.router.add_get("/api/activity-keys", self._activity_keys)
        app.router.add_post("/api/activity-key", self._activity_key)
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
                "capabilities": list(self.capabilities),
                "auth_enabled": self.token is not None,
                "role": "user",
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

    # --- activity keys (docs/API.md 4.12 at tag v4.0.1) ----------------------------------------
    def _has_keys(self) -> bool:
        return "activity_keys" in self.capabilities

    @staticmethod
    def _refused(exc: KeyRefusal) -> web.StreamResponse:
        return web.json_response({"ok": False, "reason": exc.reason, "error": exc.error}, status=exc.status)

    async def _activity_keys(self, request: web.Request) -> web.StreamResponse:
        if (refused := self._api(request)) is not None:
            return refused
        if not self._has_keys():
            return web.json_response({"ok": False, "error": "Not found"}, status=404)
        raw = request.query.get("slot", "1")
        try:
            slot = int(raw) if raw.isdigit() else 0
            if slot not in range(1, 7):
                raise KeyRefusal(400, "invalid_slot", "slot must be 1 to 6")
            return web.json_response(self._key_list(slot))
        except KeyRefusal as exc:
            return self._refused(exc)

    async def _activity_key(self, request: web.Request) -> web.StreamResponse:
        if (refused := self._api(request)) is not None:
            return refused
        if not self._has_keys():
            return web.json_response({"ok": False, "error": "Not found"}, status=404)
        try:
            body = await request.json()
        except ValueError:
            body = None
        try:
            if not isinstance(body, dict):
                raise KeyRefusal(400, "bad_request", "the body must be a JSON object")
            answer = await self._press(body.get("slot", 1), body.get("button"), body.get("action", "tap"))
        except KeyRefusal as exc:
            return self._refused(exc)
        return web.json_response(answer)

    def _fallback(self, acts: dict[str, Any]) -> Any:
        """7.6: the "-1" entry, then "default", then the map's only (non-empty) activity. None: there is none."""
        for name in ("-1", "default"):
            if name in acts:
                return acts[name]  # one that is not an object binds nothing and ends the search
        own = [v for k, v in acts.items() if v]
        return own[0] if len(own) == 1 else None

    def _numpad(self, entry: dict[str, Any], button: str) -> dict[str, Any] | None:
        """7.6: a number key without a binding of its own goes to the entry's numpadDevice, by name or alias."""
        if button not in NUMPAD_ALIASES or entry.get("numpadDisabled") or not entry.get("numpadDevice"):
            return None
        device = next((d for d in self.devices if d["id"] == str(entry["numpadDevice"])), None)
        if device is None:
            return None
        have = {c["name"].lower(): c["name"] for c in device["commands"]}
        for name in [button, *NUMPAD_ALIASES[button]]:
            if name.lower() in have:
                return {"action": "device_cmd", "deviceId": device["id"], "command": have[name.lower()]}
        return {}  # the device has none of them: nothing is sent

    def _binding(self, slot: int, button: str) -> Any:
        """What a key of the slot's map runs now (4.12 "Lookup"); None or {} when nothing."""
        m = self.remote_maps[slot]
        acts: dict[str, Any] = m["activities"] if isinstance(m.get("activities"), dict) else {}
        running = self.activity if self.activity != "-1" else None
        layer = self.layers.get(slot)
        if running is not None and layer is not None:
            bound = (m.get("layers") or {}).get(layer) or {}
            if button in bound:
                return bound[button]
        own = acts.get(running) if running is not None else None
        entries = [e for e in (own, self._fallback(acts)) if e is not None]
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                return None
            if button in entry and button not in ENTRY_OPTIONS:
                return entry[button]
            # The activity's numpadDevice; with no activity entry (or nothing running), the fallback entry's.
            if (i == 0 or own is None) and (numpad := self._numpad(entry, button)) is not None:
                return numpad
        return None

    def _key_list(self, slot: int) -> dict[str, Any]:
        if not self.rf_running:
            raise KeyRefusal(503, "rf_unavailable", "hub_rf is not running")
        if slot not in self.remote_maps:
            raise KeyRefusal(404, "no_map", "no remote paired and no map saved for this slot")
        m = self.remote_maps[slot]
        running = self.activity != "-1"
        names: set[str] = set(NUMPAD_ALIASES)
        for entry in [*(m.get("activities") or {}).values(), *(m.get("layers") or {}).values()]:
            if isinstance(entry, dict):
                names |= {k for k in entry if k not in ENTRY_OPTIONS}
        listed = []
        for name in sorted(names):
            b = self._binding(slot, name)
            if isinstance(b, dict) and b and (b.get("action") != "layer_toggle" or running):
                listed.append(name)
        if running and POWER_OFF_KEY not in listed and self._binding(slot, POWER_OFF_KEY) is None:
            listed.append(POWER_OFF_KEY)
        layer = self.layers.get(slot) if running else None
        keys = sorted(set(listed) | set(self.list_extra))
        return {"ok": True, "activity": self.activity, "layer": layer, "keys": keys}

    async def _press(self, slot: Any, button: Any, action: Any) -> dict[str, Any]:
        """One key of a slot, as its remote would press it (4.12). The 200 answer, or a KeyRefusal."""
        self.key_requests.append({"slot": slot, "button": button, "action": action})
        if not (isinstance(slot, int) and not isinstance(slot, bool) and slot in range(1, 7)):
            raise KeyRefusal(400, "invalid_slot", "slot must be 1 to 6")
        if not isinstance(button, str) or not KEY_NAME.fullmatch(button):
            raise KeyRefusal(400, "bad_request", "button must be letters, digits, _ and -")
        if not isinstance(action, str) or action not in KEY_ACTIONS:
            raise KeyRefusal(400, "bad_request", "action must be tap, press, hold or release")
        if not self.rf_running:
            raise KeyRefusal(503, "rf_unavailable", "hub_rf is not running")
        if slot not in self.remote_maps:
            raise KeyRefusal(404, "no_map", "no remote paired and no map saved for this slot")
        base: dict[str, Any] = {"ok": True, "slot": slot, "button": button}
        if KEY_ACTIONS[action] in ("hold", "release"):
            return {**base, "kind": "none"}  # this fake holds no key: a hold or release with none held
        running = self.activity != "-1"
        binding = self._binding(slot, button)
        if button == POWER_OFF_KEY and binding is None and running:
            binding = {"action": "activity_stop"}  # Off stops the activity unless it is bound to something else
        if not isinstance(binding, dict) or not binding:
            if not running:
                raise KeyRefusal(409, "no_activity", "no activity is running and nothing binds the key")
            raise KeyRefusal(409, "unbound", "nothing is bound to it in the running activity: nothing was sent")
        kind = binding.get("action", "device_cmd")
        if kind == "device_cmd":
            return {**base, **await self._key_command(slot, button, binding)}
        if kind == "layer_toggle":
            if not running:
                raise KeyRefusal(409, "no_activity", "no activity is running")
            if self.busy():
                return {**base, "kind": "none"}  # bound, but turns nothing during a switch
            on = self.layers.get(slot) is None
            self.layers[slot] = self.activity if on else None
            sent = binding.get("on" if on else "off")
            if isinstance(sent, dict) and sent.get("command"):
                await self._key_command(slot, button, sent)
            self.key_presses.append({"slot": slot, "button": button, "kind": "layer", "on": on})
            return {**base, "kind": "layer", "on": on}
        if kind == "activity_start":
            target = str(binding.get("activity", ""))
            if not any(a["id"] == target for a in self.activities):
                raise KeyRefusal(500, "failed", "could not build the transition")
            state = await self._request(target)
            self.key_presses.append({"slot": slot, "button": button, "kind": "activity_start", "activity": target})
            return {**base, "kind": "activity_start", "activity": target, "state": state}
        if kind == "activity_stop":
            state = await self._request("-1")
            self.key_presses.append({"slot": slot, "button": button, "kind": "activity_stop"})
            return {**base, "kind": "activity_stop", "state": state}
        if not running:  # Help and a sleep timer need an activity (4.12, 4.4a)
            raise KeyRefusal(409, "no_activity", "no activity is running")
        if kind == "help":
            self.helps += 1
            act = next((a for a in self.activities if a["id"] == self.activity), {})
            toggles = [
                {"id": d["id"], "name": d["name"], "command": "PowerToggle"}
                for d in self.devices
                if d["id"] in act.get("deviceIds", []) and any(c["name"] == "PowerToggle" for c in d["commands"])
            ]
            self.key_presses.append({"slot": slot, "button": button, "kind": "help"})
            return {**base, "kind": "help", "activity": self.activity, "toggleDevices": toggles}
        if kind == "sleep_timer":
            minutes = binding.get("minutes")
            self.sleep_timer = minutes if isinstance(minutes, int) and minutes > 0 else None
            self.key_presses.append({"slot": slot, "button": button, "kind": "sleep_timer", "minutes": minutes})
            return {**base, "kind": "sleep_timer", "minutes": minutes}
        raise KeyRefusal(409, "unbound", "nothing this hub knows is bound to it: nothing was sent")

    async def _key_command(self, slot: int, button: str, binding: dict[str, Any]) -> dict[str, Any]:
        """A key's device command, sent as send_command sends it (10.3), with its button event (10.13)."""
        device_id, command = str(binding.get("deviceId")), binding.get("command")
        device = next((d for d in self.devices if d["id"] == device_id), None)
        if device is None or not any(c["name"] == command for c in device["commands"]):
            raise KeyRefusal(404, "failed", "unknown device or command")
        if command in self.failing_commands:
            raise KeyRefusal(500, "failed", "IR transmit failed")
        self.key_presses.append(
            {"slot": slot, "button": button, "kind": "command", "deviceId": device_id, "command": command}
        )
        event = {"type": "button", "slot": slot, "button": button, "action": "tap", "source": "activity_key"}
        await self._push({**event, "deviceId": device_id, "command": command})
        return {"kind": "command", "deviceId": device_id, "command": command}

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
                    "capabilities": list(self.capabilities),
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
        elif action == "activity_key" and self._has_keys():  # 10.7f: the ack carries 4.12's answer
            try:
                answer = await self._press(doc.get("slot", 1), doc.get("button"), doc.get("cmdAction", "tap"))
            except KeyRefusal as exc:
                await ack(False, code=exc.status, error=exc.error, reason=exc.reason)
                return
            answer.pop("ok")
            await ack(**answer)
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
        self.layers.clear()  # 7.6: every slot's layer goes off when a switch begins
        self.sleep_timer = None  # 4.4a: the hub's timer ends when its activity is stopped or another started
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
