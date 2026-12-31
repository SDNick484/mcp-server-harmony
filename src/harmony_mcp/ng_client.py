"""Harmony-NG's own API: port 8089, HTTP and a WebSocket, with a personal access token.

The native backend. A hub that firmware.py finds running Harmony-NG (or that config.json sets to
``"backend": "harmony-ng"``) is driven through this instead of aioharmony and 8088, whose shim on a
Harmony-NG hub has no authentication. Everything that decides *whether* to send something (the busy
guard, rate limits, dry run, the sleep timer, history, the multi-hub rules) stays in ``HubClient``:
``NgApi`` takes the place of aioharmony's ``HarmonyAPI`` behind it, and offers the same small surface
HubClient uses of that, so there is one code path for every safety rule and only the wire differs:

    connect() -> bool        close()               name, fw_version, current_activity (id, name)
    start_activity(id) -> (ok, message), once the hub reports the transition over
    send_commands([SendCommandDevice | pause, ...]) -> the presses the hub refused
    callbacks (aioharmony's ClientCallbackType): connect, disconnect, new_activity_starting,
    new_activity, config_updated

plus what aioharmony keeps private or doesn't have: ``catalog`` (the allow-list, read from the hub's
inventory: ``catalog_from_ng``), ``transition`` (the activity a running transition is heading for),
``refresh()`` and ``ping()`` (re-read state; one round trip), and ``auth_failed``.

The wire, from Harmony-NG's docs/API.md at tag v4.0.0 (none of it tried on a hub yet; each claim is a
Harmony-NG assumption in assumptions.py):
  - REST reads with ``Authorization: Bearer <token>``: /api/status (1.2), /api/inventory (3.1),
    /api/activities (4.1), /api/activity (4.2). ASSUMPTION H-NG-AUTH, H-NG-INVENTORY
  - one WebSocket, /ws, opened with the same header (11.4). Its first frame is a snapshot (10.14);
    then the hub pushes activity_state (10.8), activity_progress (10.9) and config_changed (10.10).
    ASSUMPTION H-NG-STATE, H-NG-PROGRESS, H-NG-CONFIG-PUSH
  - actions on that WebSocket, each answered by an ack with our msgId: start_activity and
    stop_activity (10.4, 10.5), send_command (10.3), get_state (10.2), ping (10.1).
    ASSUMPTION H-NG-START, H-NG-SEND
  - activity keys, from docs/API.md at tag v4.0.1, only when /api/status lists the capability ``activity_keys``
    (1.2): GET /api/activity-keys?slot=N (4.12), the keys a remote slot's key map runs now in the running
    activity, and the WebSocket action activity_key (10.7f), one tap of one of them, which the hub looks up as
    the remote's key and answers with what it ran (``kind``). Both are open to a ``user`` token (11.5). The
    per-remote maps themselves (/api/rf-mapping) are admin-only and never read. ASSUMPTION H-NG-ACTIVITY-KEYS

What it never does: follow a redirect (the token would go wherever it points), retry after a 401 or
403 (the same token is refused again, and a loop would hammer the hub's failed-login limit), put the
token anywhere but that header (not in a URL, a log line, an error or ``repr``), or send anything a
caller didn't resolve through the Catalog first.

Reconnects work like aioharmony's: after the first success a dropped WebSocket is reopened in the
background with backoff, and the connect callback tells HubClient, which re-reads state (``refresh``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import aiohttp
from aioharmony.const import ClientCallbackType, SendCommandDevice

from .catalog import POWER_OFF_ID, Activity, Catalog, Command, Device
from .firmware import NG_PORT, read_capped, url_host
from .tasks import spawn_task, stop_task

log = logging.getLogger(__name__)

# The target of a start someone else began, until the hub says which activity it is (activity_progress).
# Never a real id: Harmony-NG's are 1 and up, and -1 is PowerOff.
UNKNOWN_TARGET = -2

# devices.json must stay under configMaxBytes, 1,000,000 bytes (docs/API.md 1.2, 3.6); twice that is no answer.
MAX_REST_BODY = 2_000_000
# Our frames are tiny; the hub's can exceed 4 KB (the snapshot) but carry no inventory.
MAX_WS_FRAME = 1_000_000

# Activity keys (docs/API.md 4.12 at tag v4.0.1). ASSUMPTION H-NG-ACTIVITY-KEYS
ACTIVITY_KEYS = "activity_keys"  # the capability flag in GET /api/status (1.2)
# The first Harmony-NG release whose docs/API.md documents it (the final 4.0.0; the flag, not the version, decides).
ACTIVITY_KEYS_SINCE = "4.0.0"
# A key name: "letters, digits, _ and -, under 64 bytes". Anything else is never sent, and never listed.
KEY_NAME = re.compile(r"[A-Za-z0-9_-]{1,63}")
# The remote's Off key: it powers the activity off. Never pressed through this path (harmony_power_off is that).
POWER_OFF_KEY = "PowerOffActivity"
# What a key resolved to. Anything else the hub answers is "unknown" here.
KEY_KINDS = frozenset({"command", "activity_start", "activity_stop", "help", "sleep_timer", "layer", "none"})
# The refusals 4.12 lists. Anything else is "unknown".
KEY_REASONS = frozenset({"invalid_slot", "bad_request", "no_map", "no_activity", "unbound", "rf_unavailable", "failed"})
# The hub's own text is passed on only for "failed" (what ran was refused): at most this much, printable only.
MAX_HUB_TEXT = 160


class NgAuthError(Exception):
    """The hub refused the token (401) or its rights (403). Never retried."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class NgError(Exception):
    """The hub couldn't be reached, or answered something this client can't use. Never carries the token."""


class _Redirected(Exception):
    """Raised from the session's redirect hook, so no request (the WebSocket's included) follows one."""


class NgKeyRefused(Exception):
    """The hub refused an activity keys read or press with one of docs/API.md 4.12's reasons.

    ``status`` is the HTTP status (the ack's ``code`` on the WebSocket), ``reason`` one of KEY_REASONS or
    "unknown", ``error`` the hub's own sentence, cut and made printable (hub data: shown only for ``failed``).
    Every reason but ``failed`` means nothing ran (4.12: ``unbound`` "comes only when nothing ran").
    """

    def __init__(self, status: int, reason: str, error: str) -> None:
        super().__init__(f"{reason} (HTTP {status})")
        self.status = status
        self.reason = reason
        self.error = error


@dataclass(frozen=True)
class KeyAnswer:
    """What one key press resolved to, as the hub answered it (docs/API.md 4.12, 10.7f).

    kind: one of KEY_KINDS, or "unknown". For ``command``: ``device_id`` and ``command``. For ``activity_start``:
    ``activity`` (the target) and ``state`` (``starting`` or ``queued``, the start's own ack, 10.4); for
    ``activity_stop``: ``state``. For ``sleep_timer``: ``minutes``. For ``help``: ``activity`` and ``devices``, the
    names of the devices with a power toggle the hub now asks about (10.6b). For ``layer``: ``layer_on``.
    """

    button: str
    kind: str
    device_id: int | None = None
    command: str | None = None
    activity: int | None = None
    state: str | None = None
    minutes: int | None = None
    devices: tuple[str, ...] = ()
    layer_on: bool | None = None


def hub_text(raw: Any, empty: str = "no reason given") -> str:
    """Hub-supplied text, made safe to show: printable, one line, cut short. ``empty`` stands in for nothing.

    For what is shown or logged only (a name, a label, a refusal's sentence). Never for what goes back to the hub
    as it came: an id (``_ng_id``), or a command's ``name``, which is the key a press is sent with.
    """
    text = "".join(ch if ch.isprintable() else " " for ch in str(raw or "")).strip()
    return text[:MAX_HUB_TEXT] or empty


def _key_refusal(status: int, doc: Any) -> NgKeyRefused:
    reason = doc.get("reason") if isinstance(doc, dict) else None
    error = doc.get("error") if isinstance(doc, dict) else None
    return NgKeyRefused(status, reason if reason in KEY_REASONS else "unknown", hub_text(error))


def _key_answer(button: str, doc: dict[str, Any]) -> KeyAnswer:
    kind = doc.get("kind")
    command = doc.get("command")
    minutes = doc.get("minutes")
    state = doc.get("state")
    toggles = doc.get("toggleDevices")
    return KeyAnswer(
        button=button,
        kind=kind if kind in KEY_KINDS else "unknown",
        device_id=_ng_id(doc.get("deviceId")),
        command=hub_text(command) if isinstance(command, str) and command else None,
        activity=_ng_id(doc.get("activity")),
        state=state if state in ("starting", "stopping", "queued") else None,
        minutes=minutes if isinstance(minutes, int) and not isinstance(minutes, bool) else None,
        devices=tuple(
            hub_text(t["name"])
            for t in (toggles if isinstance(toggles, list) else [])
            if isinstance(t, dict) and t.get("name")
        ),
        layer_on=doc["on"] if isinstance(doc.get("on"), bool) else None,
    )


@dataclass(frozen=True)
class NgSendError:
    """A press the hub refused: the fields HubClient reads from aioharmony's SendCommandResponse."""

    command: SendCommandDevice
    code: str
    msg: str


def _ng_id(raw: Any) -> int | None:
    """A Harmony-NG id ("123456", "-1") as an int, or None.

    ASSUMPTION H-NG-INVENTORY: ids are plain decimal strings. Only one that turns back into the same
    string is taken, so the id sent to the hub is exactly the one it gave (never "007" sent as "7").
    """
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if str(value) == raw else None


def _items(doc: Any, key: str) -> list[dict[str, Any]]:
    items = doc.get(key) if isinstance(doc, dict) else None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def catalog_from_ng(inventory: Any, activities: Any) -> Catalog:
    """The allow-list from Harmony-NG's GET /api/inventory and GET /api/activities (docs/API.md 3.1, 4.1).

    Names only: each command's keyCode and raw code are never read. A device's commands are one flat list
    (Harmony-NG has no control groups), and an activity names its devices (``deviceIds``) but routes no
    buttons and has no fixit, so its ``commands`` are empty and its ``expected`` unknown: the tools that
    need those say so on a Harmony-NG hub instead of guessing. ASSUMPTION H-NG-INVENTORY
    """
    devices: list[Device] = []
    for d in _items(inventory, "devices"):
        did = _ng_id(d.get("id"))
        if did is None:
            log.debug("Skipping a Harmony-NG device without a usable id")
            continue
        names = [c["name"] for c in _items(d, "commands") if isinstance(c.get("name"), str) and c["name"]]
        # A command's name is sent back to the hub as it came, so it is never cleaned; its label is only shown
        # (and accepted as input, then resolved to the name), so it is.
        commands = tuple(Command(name=n, label=hub_text(n, ""), device_id=did, group="") for n in dict.fromkeys(names))
        devices.append(
            Device(
                did,
                hub_text(d.get("name"), str(did)),
                hub_text(d.get("manufacturer"), ""),
                hub_text(d.get("model"), ""),
                commands,
            )
        )
    acts: list[Activity] = []
    for a in _items(activities, "activities"):
        aid = _ng_id(a.get("id"))
        if aid is None or aid == POWER_OFF_ID:
            continue
        raw_ids = a.get("deviceIds")
        ids = tuple(i for r in (raw_ids if isinstance(raw_ids, list) else []) if (i := _ng_id(r)) is not None)
        acts.append(Activity(aid, hub_text(a.get("name"), str(aid)), device_ids=tuple(dict.fromkeys(ids))))
    return Catalog(tuple(acts), tuple(devices), origin="harmony-ng")


@dataclass
class _Waiter:
    """One start or power off of ours, waiting for the hub to report its transition over."""

    target: int
    future: asyncio.Future[tuple[bool, str | None]]
    acked: bool = False
    queued: bool = False  # the hub queued it behind another transition (docs/API.md 4.3)
    seen_transition: bool = False  # a transition ran since the ack, so a settle elsewhere is a real outcome

    def settle(self, activity: int, name: str) -> None:
        if self.future.done():
            return
        if activity == self.target:
            self.future.set_result((True, None))
        elif self.acked and not self.queued and self.seen_transition:
            # Cancelled (docs/API.md 4.5: a cancelled start goes back to the activity before it), or replaced.
            self.future.set_result((False, f"the hub ended on {name} instead"))

    def fail(self, why: str) -> None:
        if not self.future.done():
            self.future.set_result((False, why))


def _call(callback: Any, arg: Any) -> None:
    if callable(callback):
        callback(arg)


class NgApi:
    """One Harmony-NG hub's REST reads, WebSocket and pushed state. Built by HubClient (its ng_factory)."""

    # First wait before reopening a dropped WebSocket; doubles up to 60 s. Class attributes so tests can shrink them.
    reconnect_delay = 1.0
    request_timeout = 10.0
    # aiohttp pings the hub this often and drops a connection that doesn't answer, so an unplugged hub is noticed.
    heartbeat = 30.0

    def __init__(
        self,
        host: str,
        *,
        token: str,
        port: int = NG_PORT,
        callbacks: ClientCallbackType | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self._token = token
        self.callbacks = callbacks
        self.name: str | None = None
        self.fw_version: str | None = None
        # The features this firmware has (GET /api/status's capabilities, docs/API.md 1.2). Empty when it lists
        # none, as an older Harmony-NG does: then nothing that needs a flag is asked for.
        self.capabilities: frozenset[str] = frozenset()
        self.catalog = Catalog(origin="harmony-ng")
        # The status of the hub's refusal (401 or 403), once it refused. HubClient turns it into the problem.
        self.auth_failed: int | None = None
        # Why the last connect() returned False, for doctor (no address in it).
        self.last_error: str | None = None
        self.connected = False
        self._activity = POWER_OFF_ID
        # The activity a running transition is heading for (UNKNOWN_TARGET until the hub says, -1 for a power
        # off); None while the hub is settled. HubClient's starting_id mirrors it.
        self.transition: int | None = None
        self._own: int | None = None  # the target of a start or power off of ours, while it runs
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self._reconnect: asyncio.Task[None] | None = None
        self._reload: asyncio.Task[None] | None = None
        self._closing = False
        self._msg_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._waiters: list[_Waiter] = []

    def __repr__(self) -> str:  # never the token
        return f"NgApi(name={self.name!r}, connected={self.connected})"

    # --- what HubClient reads ---------------------------------------------------------
    @property
    def current_activity(self) -> tuple[int, str | None]:
        return self._activity, self._activity_name(self._activity)

    def _activity_name(self, activity_id: int) -> str:
        if activity_id == POWER_OFF_ID:
            return "PowerOff"
        if activity_id == UNKNOWN_TARGET:
            return "an activity"
        a = self.catalog.activity_by_id(activity_id)
        return a.name if a else str(activity_id)

    # --- REST ---------------------------------------------------------------------------
    def _url(self, path: str, scheme: str = "http") -> str:
        return f"{scheme}://{url_host(self.host)}:{self.port}{path}"

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:

            async def no_redirects(*_: Any) -> None:
                raise _Redirected

            trace = aiohttp.TraceConfig()
            trace.on_request_redirect.append(no_redirects)
            # The token goes in this header only (docs/API.md 11.3, 11.4): never in a URL, where a log could keep
            # it. No proxy from the environment (trust_env is off): this is a LAN address. ASSUMPTION H-NG-AUTH
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
                trace_configs=[trace],
            )
        return self._session

    async def _get(self, path: str) -> Any:
        """GET a JSON route. 401/403 raises NgAuthError (and is remembered); anything else wrong, NgError."""
        status, doc = await self._fetch(path)
        if status != 200:
            raise NgError(f"{path} answered HTTP {status}")
        return doc

    async def _fetch(self, path: str) -> tuple[int, Any]:
        """GET a JSON route: (status, its JSON). For a route whose errors carry a JSON reason (4.12).

        401/403 raises NgAuthError (and is remembered), a redirect or a 200 that isn't JSON NgError; another
        status comes back with its body, or None when that isn't JSON.
        """
        session = self._ensure_session()
        try:
            async with (
                asyncio.timeout(self.request_timeout),
                session.get(self._url(path), allow_redirects=False) as resp,
            ):
                if resp.status in (401, 403):
                    self.auth_failed = resp.status
                    raise NgAuthError(resp.status)
                if 300 <= resp.status < 400:
                    raise NgError(f"{path} answered with a redirect (HTTP {resp.status}), which is never followed")
                status = resp.status
                body = await read_capped(resp, MAX_REST_BODY)
        except TimeoutError:
            raise NgError(f"{path}: no answer within {self.request_timeout:g} s") from None
        except (aiohttp.ClientError, OSError, _Redirected) as exc:
            # Only the type: an exception's text can carry the URL, and so the address.
            raise NgError(f"{path}: can't reach the hub ({type(exc).__name__})") from None
        if body is None:
            raise NgError(f"{path} answered more than {MAX_REST_BODY} bytes")
        try:
            return status, json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            if status == 200:
                raise NgError(f"{path} answered something that isn't JSON") from None
            return status, None

    async def refresh(self) -> None:
        """Read everything again over REST: the hub's name and version, its inventory, the current state.

        HubClient calls it after a reconnect (``_resync``): nothing pushed while the socket was down is replayed
        (docs/API.md 10, pushed events). It changes the state quietly, without callbacks; HubClient reads
        ``current_activity`` and ``catalog`` afterwards and records what changed as noticed late.
        """
        status = await self._get("/api/status")
        inventory = await self._get("/api/inventory")
        activities = await self._get("/api/activities")
        state = await self._get("/api/activity")
        if isinstance(status, dict):
            name, version = status.get("hub_name"), status.get("version")
            # Both are shown (get_status, doctor, every message that names the hub) and logged: hub data, cleaned.
            self.name = (hub_text(name, "") if isinstance(name, str) else "") or self.name
            self.fw_version = (hub_text(version, "") if isinstance(version, str) else "") or self.fw_version
            self._take_capabilities(status)
        self.catalog = catalog_from_ng(inventory, activities)
        if isinstance(state, dict):
            self._apply_state(state, notify=False)

    def _take_capabilities(self, hub: dict[str, Any]) -> None:
        """docs/API.md 1.2 (and the snapshot's hub object, 10.14): a list of flags; none listed is none at all."""
        caps = hub.get("capabilities")
        self.capabilities = frozenset(c for c in caps if isinstance(c, str)) if isinstance(caps, list) else frozenset()

    @property
    def activity_keys_supported(self) -> bool:
        """The hub can press a remote slot's keys for a client (docs/API.md 1.2, 4.12). ASSUMPTION H-NG-ACTIVITY-KEYS"""
        return ACTIVITY_KEYS in self.capabilities

    async def _reload_catalog(self) -> None:
        try:
            inventory = await self._get("/api/inventory")
            activities = await self._get("/api/activities")
        except (NgError, NgAuthError) as exc:
            log.warning("%s: couldn't reload the Harmony-NG inventory: %s", self.name or "hub", exc)
            return
        self.catalog = catalog_from_ng(inventory, activities)
        _call(getattr(self.callbacks, "config_updated", None), self.catalog)

    # --- the WebSocket --------------------------------------------------------------------
    async def connect(self) -> bool:
        """Read the hub over REST and open the WebSocket. False: unreachable (retry later); NgAuthError: refused."""
        self._closing = False
        try:
            await self.refresh()
            await self._open_ws()
        except NgAuthError:
            await self._shut()
            raise
        except NgError as exc:
            self.last_error = str(exc)
            log.info("%s: Harmony-NG not reachable: %s", self.name or "hub", exc)
            await self._shut()
            return False
        self.last_error = None
        _call(getattr(self.callbacks, "connect", None), self.host)
        return True

    async def _open_ws(self) -> None:
        session = self._ensure_session()
        try:
            async with asyncio.timeout(self.request_timeout):
                ws = await session.ws_connect(
                    self._url("/ws", "ws"), heartbeat=self.heartbeat, max_msg_size=MAX_WS_FRAME
                )
                first = await ws.receive()
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status in (401, 403):  # ASSUMPTION H-NG-AUTH: the upgrade is refused, never half-open
                self.auth_failed = exc.status
                raise NgAuthError(exc.status) from None
            raise NgError(f"the WebSocket upgrade was answered HTTP {exc.status}") from None
        except TimeoutError:
            raise NgError(f"the WebSocket didn't open within {self.request_timeout:g} s") from None
        except (aiohttp.ClientError, OSError, _Redirected) as exc:
            raise NgError(f"can't open the WebSocket ({type(exc).__name__})") from None
        self._ws = ws
        self.connected = True
        if first.type == aiohttp.WSMsgType.TEXT:
            # The snapshot (docs/API.md 10.14), taken quietly: after a reconnect, a change in it happened while
            # nobody listened, and HubClient's re-read (refresh) records it as noticed late, not as a push.
            self._dispatch(first.data, quiet=True)
        self._reader = asyncio.create_task(self._read(ws), name="harmony-ng-read")

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._dispatch(msg.data)
        finally:
            if self._ws is ws:
                self._lost(ws.close_code)

    def _lost(self, code: int | None) -> None:
        self._ws = None
        self.connected = False
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(NgError("the connection to the hub was lost"))
        for w in self._waiters:
            w.fail("the connection to the hub was lost before it finished; check get_status")
        log.info("%s: Harmony-NG WebSocket closed (code %s)", self.name or "hub", code)
        _call(getattr(self.callbacks, "disconnect", None), self.host)
        if not self._closing and (self._reconnect is None or self._reconnect.done()):
            self._reconnect = spawn_task(self._reconnect_forever(), name="harmony-ng-reconnect")

    async def _reconnect_forever(self) -> None:
        delay = self.reconnect_delay
        while not self._closing:
            await asyncio.sleep(delay)
            try:
                await self._open_ws()
            except NgAuthError as exc:
                # Revoked, or its account gone (the hub closes the socket then, docs/API.md 11.4 after v4.0.0).
                log.warning("%s: Harmony-NG refused the token (HTTP %d); not retrying", self.name or "hub", exc.status)
                return
            except NgError as exc:
                log.info("%s: Harmony-NG still unreachable (%s); retrying in %.0fs", self.name or "hub", exc, delay)
                delay = min(delay * 2, 60.0)
                continue
            _call(getattr(self.callbacks, "connect", None), self.host)
            return

    def _dispatch(self, data: str, *, quiet: bool = False) -> None:
        try:
            doc = json.loads(data)
        except ValueError:
            log.debug("%s: ignoring a frame that isn't JSON", self.name or "hub")
            return
        if not isinstance(doc, dict):
            return
        kind = doc.get("type")
        if kind == "activity_state":
            self._apply_state(doc, notify=True)
        elif kind == "snapshot":
            hub = doc.get("hub")
            if isinstance(hub, dict) and isinstance(hub.get("hub_name"), str):
                self.name = hub_text(hub["hub_name"], "") or self.name
            if isinstance(hub, dict) and "capabilities" in hub:
                self._take_capabilities(hub)
            if isinstance(doc.get("activity_state"), dict):
                self._apply_state(doc["activity_state"], notify=not quiet)
        elif kind == "activity_progress":
            self._on_progress(doc)
        elif kind == "config_changed":
            # ASSUMPTION H-NG-CONFIG-PUSH: an edit in the web UI or app names the file it wrote.
            files = doc.get("files")
            wanted = isinstance(files, list) and bool({"devices", "activities"} & set(files))
            if wanted and (self._reload is None or self._reload.done()):
                self._reload = spawn_task(self._reload_catalog(), name="harmony-ng-reload")
        msg_id = doc.get("msgId")
        if isinstance(msg_id, int) and (fut := self._pending.get(msg_id)) is not None and not fut.done():
            fut.set_result(doc)

    def _apply_state(self, doc: dict[str, Any], *, notify: bool) -> None:
        """An activity_state (pushed, a get_state reply, the snapshot's, or GET /api/activity).

        ASSUMPTION H-NG-STATE: state 0 idle, 1 starting, 2 running, 3 stopping; while starting, ``activity`` is
        still the previous one, so a start's target comes from our own request or the progress frames.
        """
        state = doc.get("state")
        activity = _ng_id(doc.get("activity"))
        if state not in (0, 1, 2, 3) or activity is None:
            log.debug("%s: ignoring an activity state it can't read", self.name or "hub")
            return
        callbacks = self.callbacks if notify else None
        if state in (1, 3):
            if state == 3:
                target = POWER_OFF_ID
            elif self._own is not None and self._own != POWER_OFF_ID:
                target = self._own  # our own start: we know where it is heading
            elif self.transition is not None and self.transition != POWER_OFF_ID:
                target = self.transition  # already named (a progress frame, or an earlier push of this start)
            else:
                target = UNKNOWN_TARGET  # someone else's start, not named yet
            for w in self._waiters:
                if w.acked:
                    w.seen_transition = True
            if self.transition != target:
                self.transition = target
                _call(getattr(callbacks, "new_activity_starting", None), (target, self._activity_name(target)))
            return
        now = POWER_OFF_ID if state == 0 else activity
        changed = now != self._activity or self.transition is not None
        self._activity = now
        self.transition = None
        name = self._activity_name(now)
        if changed:
            _call(getattr(callbacks, "new_activity", None), (now, name))
        for w in list(self._waiters):
            w.settle(now, name)

    def _on_progress(self, doc: dict[str, Any]) -> None:
        # ASSUMPTION H-NG-PROGRESS: a start's progress frames name its target (activityId), which activity_state
        # doesn't while it starts. Only used to name a start someone else began.
        if self.transition != UNKNOWN_TARGET or doc.get("stateCode") != 1:
            return
        target = _ng_id(doc.get("activityId", doc.get("activity")))
        if target is None or target in (POWER_OFF_ID, self._activity):
            return
        self.transition = target
        _call(getattr(self.callbacks, "new_activity_starting", None), (target, self._activity_name(target)))

    async def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send one action and wait for the frame that carries its msgId (an ack, a pong, a state)."""
        ws = self._ws
        if ws is None or ws.closed:
            raise NgError("not connected to the hub")
        self._msg_id += 1
        msg_id = self._msg_id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        try:
            await ws.send_json({**payload, "msgId": msg_id})
            async with asyncio.timeout(self.request_timeout):
                return await fut
        except TimeoutError:
            raise NgError(f"no answer to {payload.get('action')} within {self.request_timeout:g} s") from None
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as exc:
            raise NgError(f"couldn't send {payload.get('action')} ({type(exc).__name__})") from None
        finally:
            self._pending.pop(msg_id, None)

    async def ping(self) -> bool:
        """One round trip on the WebSocket (docs/API.md 10.1): True when the hub answered."""
        try:
            return (await self._request({"action": "ping"})).get("type") == "pong"
        except NgError:
            return False

    # --- actions ----------------------------------------------------------------------------
    async def start_activity(self, activity_id: int) -> tuple[bool, str | None]:
        """Start an activity (or, for -1, power off) and return once the hub reports the transition over.

        Like aioharmony's: (ok, message), resolved when the sequence is done, so HubClient's timeout and
        bookkeeping work unchanged. ASSUMPTION H-NG-START: the ack's ``state`` is ``starting``/``stopping`` once
        the transition has begun, or ``queued`` behind another one; its end is an activity_state of 2 (running)
        or 0 (idle).
        """
        off = activity_id == POWER_OFF_ID
        payload: dict[str, Any] = {"action": "stop_activity"} if off else {"action": "start_activity"}
        if not off:
            payload["activity"] = str(activity_id)
        waiter = _Waiter(activity_id, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        self._own = activity_id
        try:
            try:
                ack = await self._request(payload)
            except NgError as exc:
                return False, str(exc)
            if ack.get("ok") is not True:
                return False, _ack_error(ack)
            waiter.acked = True
            if ack.get("state") == "queued":
                waiter.queued = True
            else:
                waiter.seen_transition = self.transition is not None
                # A transition with nothing to send (power off while off) may be over before anything is pushed:
                # ask once, and the answer settles it the same way a push would.
                with contextlib.suppress(NgError):
                    await self._request({"action": "get_state"})
            return await waiter.future
        finally:
            self._waiters.remove(waiter)
            if self._own == activity_id:
                self._own = None

    async def send_commands(self, commands: Sequence[Any]) -> list[NgSendError]:
        """Send presses given the way aioharmony takes them; return the one the hub refused, if any.

        ASSUMPTION H-NG-SEND: presses of one device with one hold and one gap go out as a single send_command
        (``num_repeats`` for one command, a list of names for several, ``delay_secs`` between them, ``hold_secs``
        each), acknowledged when the hub has taken the job. Anything else goes out one press at a time. The
        first refusal stops what is left: the rest of a channel number must not follow a digit that failed.
        """
        errors: list[NgSendError] = []
        for gap, payload, first in _frames(commands):
            if gap > 0:
                await asyncio.sleep(gap)
            try:
                ack = await self._request(payload)
            except NgError as exc:
                errors.append(NgSendError(first, "connection", str(exc)))
                break
            if ack.get("ok") is not True:
                errors.append(NgSendError(first, _ack_code(ack), hub_text(ack.get("error"))))
                break
        return errors

    # --- activity keys (docs/API.md 4.12, 10.7f at tag v4.0.1) ----------------------------------
    async def activity_keys(self, slot: int) -> list[str]:
        """The keys remote slot ``slot``'s map runs now in the running activity, sorted (GET /api/activity-keys).

        Only names that are key names (4.12) are kept. Raises NgKeyRefused with the hub's reason (``no_map``,
        ``rf_unavailable``, ``invalid_slot``), NgAuthError on 401/403, NgError otherwise.
        ASSUMPTION H-NG-ACTIVITY-KEYS
        """
        if slot not in range(1, 7):
            raise ValueError(f"slot {slot} is not 1 to 6")
        status, doc = await self._fetch(f"/api/activity-keys?slot={slot}")
        if status != 200:
            if isinstance(doc, dict) and doc.get("reason") is not None:
                raise _key_refusal(status, doc)
            raise NgError(f"/api/activity-keys answered HTTP {status}")
        keys = doc.get("keys") if isinstance(doc, dict) else None
        if not isinstance(keys, list):
            raise NgError("/api/activity-keys answered without a list of keys")
        return sorted({k for k in keys if isinstance(k, str) and KEY_NAME.fullmatch(k)})

    async def press_activity_key(self, slot: int, button: str) -> KeyAnswer:
        """One tap of ``button`` in remote slot ``slot``, looked up by the hub as the remote's key (10.7f).

        Returns what the hub says it ran. Raises NgKeyRefused (4.12's reasons: every one but ``failed`` means
        nothing ran), NgAuthError for a 401/403 ack, NgError when the hub didn't answer (then whether it ran is not
        known). Taps only: a held key is never sent from here. ASSUMPTION H-NG-ACTIVITY-KEYS
        """
        if slot not in range(1, 7) or not KEY_NAME.fullmatch(button):
            raise ValueError("not a slot and key name the hub takes")
        ack = await self._request({"action": "activity_key", "slot": slot, "button": button, "cmdAction": "tap"})
        if ack.get("ok") is not True:
            code = ack.get("code")
            if code in (401, 403):
                self.auth_failed = code
                raise NgAuthError(code)
            raise _key_refusal(code if isinstance(code, int) else 0, ack)
        return _key_answer(button, ack)

    async def settle_key_transition(self, target: int, *, queued: bool = False) -> tuple[bool, str | None]:
        """After a key started (``target``) or stopped (-1) an activity: wait for the hub to report it over.

        The key's answer (4.12) is the start's own ack (10.4, 10.5), so from here it is start_activity's wait
        without the request: (ok, message) once an activity_state settles. The transition may already be over, or
        its first push may have come before the answer, unnamed (UNKNOWN_TARGET): then it is named now.
        ASSUMPTION H-NG-ACTIVITY-KEYS, H-NG-START
        """
        if self.transition is None and self._activity == target:
            return True, None
        waiter = _Waiter(target, asyncio.get_running_loop().create_future(), acked=True, queued=queued)
        waiter.seen_transition = self.transition is not None
        self._waiters.append(waiter)
        self._own = target
        if self.transition == UNKNOWN_TARGET and target != POWER_OFF_ID:
            self.transition = target
            _call(getattr(self.callbacks, "new_activity_starting", None), (target, self._activity_name(target)))
        try:
            if not waiter.seen_transition and not queued:
                with contextlib.suppress(NgError):  # nothing pushed yet: ask once, as start_activity does
                    await self._request({"action": "get_state"})
            return await waiter.future
        finally:
            self._waiters.remove(waiter)
            if self._own == target:
                self._own = None

    # --- shutdown ---------------------------------------------------------------------------
    async def _shut(self) -> None:
        ws, self._ws = self._ws, None
        self.connected = False
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        await stop_task(self._reader, 2.0, "the Harmony-NG reader")
        self._reader = None
        if self._session is not None:
            with contextlib.suppress(Exception):
                await self._session.close()
            self._session = None

    async def close(self) -> None:
        self._closing = True
        await stop_task(self._reconnect, 2.0, "the Harmony-NG reconnect")
        await stop_task(self._reload, 2.0, "the Harmony-NG inventory reload")
        for w in self._waiters:
            w.fail("the connection was closed")
        await self._shut()


def _ack_code(ack: dict[str, Any]) -> str:
    """A refusal's code as text. A number as it is (0 too); anything else is hub text like its sentence."""
    return hub_text(str(ack.get("code", "?")), "?")


def _ack_error(ack: dict[str, Any]) -> str:
    return f"{hub_text(ack.get('error'))} (code {_ack_code(ack)})"


def _frames(commands: Sequence[Any]) -> list[tuple[float, dict[str, Any], SendCommandDevice]]:
    """aioharmony's list (presses, bare numbers as pauses) as send_command frames: (pause, frame, first press)."""
    presses: list[tuple[float, SendCommandDevice]] = []
    gap = 0.0
    for c in commands:
        if isinstance(c, SendCommandDevice):
            presses.append((gap, c))
            gap = 0.0
        elif isinstance(c, (int, float)):
            gap += float(c)
    if not presses:
        return []
    devices = {p.device for _, p in presses}
    holds = {p.delay for _, p in presses}
    gaps = {g for g, _ in presses[1:]}
    if len(devices) == 1 and len(holds) == 1 and len(gaps) <= 1:
        first = presses[0][1]
        names = [p.command for _, p in presses]
        frame: dict[str, Any] = {"action": "send_command", "deviceId": str(first.device)}
        if len(set(names)) == 1:
            frame["command"] = names[0]
            if len(names) > 1:
                frame["num_repeats"] = len(names)
        else:
            frame["command"] = names
        if len(names) > 1:
            frame["delay_secs"] = next(iter(gaps))
        if first.delay:
            frame["hold_secs"] = first.delay
        return [(presses[0][0], frame, first)]
    out: list[tuple[float, dict[str, Any], SendCommandDevice]] = []
    for g, p in presses:
        frame = {"action": "send_command", "deviceId": str(p.device), "command": p.command}
        if p.delay:
            frame["hold_secs"] = p.delay
        out.append((g, frame, p))
    return out
