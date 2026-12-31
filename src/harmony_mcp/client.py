"""A long-lived connection to the hub plus a cache of what it pushes.

The hub keeps one websocket open and pushes activity changes over it ("Watch
Shield is starting", "Watch Shield is now on"), the same pattern as the Shield's
remote protocol. So this class owns that connection for the life of the server,
keeps the latest state for ``get_status``, and holds the parsed config
(``Catalog``) that every tool validates against.

The first connect runs in a background task with backoff, so the server starts
(and answers ``get_status``) even when the hub is unreachable. That task is
supervised: if the connection cycle itself crashes (a bug, or something the
library raises that we don't expect), it's logged and restarted with backoff
rather than leaving the hub offline until the server restarts. After the first
connect, aioharmony reconnects on its own and tells us through the
connect/disconnect callbacks.

Before any of that, the hub's firmware decides whether 8088 is used at all
(firmware.py). A hub set to (or found running) Harmony-NG is never connected
over 8088: it is connected through its own API instead (ng_client.py, port 8089,
with the hub's token), or, without a usable token, held unavailable with a
``problem`` that says why. An ``auto`` hub is asked at startup, before every
connection retry, after a drop and before a reconnect is trusted, so a hub
converted while the server runs is noticed without a restart.

Either way this class is the one that decides: the busy guard, rate limits, dry
run, the sleep timer and history are written once, here. Only the connection
object behind ``_api`` differs: aioharmony's HarmonyAPI, or ng_client.NgApi, which
offers the same small surface (connect, close, start_activity, send_commands,
current_activity, name, fw_version, the same callbacks). The few places that
differ (where the catalog comes from, how state is re-read) say so.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from aioharmony.const import ClientCallbackType, SendCommandDevice
from aioharmony.exceptions import HarmonyException
from aioharmony.harmonyapi import HarmonyAPI
from mcp.server.mcpserver.exceptions import ToolError
from typing_extensions import TypedDict

from . import firmware
from .catalog import HUB_RESOLVED, POWER_OFF_ID, Activity, Catalog, Command, norm
from .config import HubSettings, Protocol
from .firmware import NG_PORT, Firmware
from .history import History, Source
from .limits import (
    ACTIVITY_CAPACITY,
    ACTIVITY_RATE,
    DIGIT_GAP_MS,
    MAX_CALL_SECONDS,
    MAX_DELAY_MS,
    MAX_HOLD_MS,
    MAX_REPEAT,
    MAX_SEQUENCE,
    MIN_DELAY_MS,
    PRESS_CAPACITY,
    PRESS_RATE,
    VOLUME_UP_LIMIT,
    VOLUME_UP_NAMES,
    VOLUME_UP_WINDOW,
)
from .logsafe import mask_ip
from .ng_client import POWER_OFF_KEY, UNKNOWN_TARGET, KeyAnswer, NgApi, NgAuthError, NgError, NgKeyRefused, hub_text
from .ratelimit import TokenBucket, WindowLimit, refusal
from .tasks import spawn_task, stop_task

log = logging.getLogger(__name__)


class HarmonyError(ToolError):
    """A problem the model (and user) can act on.

    Only ToolError messages reach the model; any other exception shows up as
    a bare "Error executing tool", which would hide advice like "run check --host".
    """


# --- get_status's shape -----------------------------------------------------
# TypedDicts (from typing_extensions: Pydantic rejects typing.TypedDict on 3.11)
# make the SDK publish an outputSchema, so clients know the fields up front.
class ActivityRef(TypedDict):
    id: int
    name: str


class SleepTimerInfo(TypedDict):
    """A pending sleep timer. Lives in this server's memory only (see HubClient.set_sleep_timer)."""

    fires_at: str  # UTC, ISO 8601
    minutes_left: int  # rounded up, so "1" means under a minute; 0 while it is retrying past its time
    # Null while it is waiting. Non-null once it fired but the hub couldn't take the power off yet
    # (busy, unreachable, rate limited): why, and that it keeps trying for a bounded time.
    retrying: str | None


class SleepTimerEnd(TypedDict):
    """How the last sleep timer ended. Nothing can tell the model when a timer fires, so this is where it looks."""

    outcome: Literal["fired", "cancelled", "failed"]
    detail: str
    at: str  # UTC, ISO 8601


class Status(TypedDict):
    hub: str
    host: str
    reachable: bool
    # "stock": Logitech's protocol on 8088 (stock firmware, Melodious, or Harmony-NG's shim by choice);
    # "harmony-ng": Harmony-NG's own API on 8089, with the hub's token. Null until known.
    backend: Literal["stock", "harmony-ng"] | None
    # Null when nothing is wrong that this server knows of beyond reachable; otherwise why the hub can't be
    # used, in a sentence for the user (a Harmony-NG hub without a token, or whose token was refused).
    problem: str | None
    firmware: str | None
    power: Literal["on", "off"] | None
    current_activity: ActivityRef | None
    # Non-null while the hub runs an activity's start or power-off sequence;
    # commands are refused until it clears.
    transition: str | None
    sleep_timer: SleepTimerInfo | None
    last_sleep_timer: SleepTimerEnd | None


@dataclass
class _SleepTimer:
    """One hub's pending timer. ``due`` is on the event loop's monotonic clock; ``fires_at`` is only for display."""

    due: float
    fires_at: datetime
    task: asyncio.Task[None] | None = None
    # True from the moment it is due. The timer's own power off makes the hub report "off", and that must not
    # read as "someone else turned it off" (which drops the timer), so the activity callbacks ignore it then.
    firing: bool = False
    retry_reason: str | None = None


@dataclass(frozen=True)
class Outcome:
    """What a write did. ``sent`` describes each protocol frame (sent, or that would be in dry-run).

    ``note``: a sentence the tool adds to its result, for what only the hub could say: on a Harmony-NG hub, what a
    key pressed through its key map turned out to do (a device command, or an activity start, Help, ...).
    """

    changed: bool
    dry_run: bool = False
    sent: list[str] = field(default_factory=list)
    note: str = ""


# Harmony-NG activity keys (HubClient.activity_keys): the group a key is listed under, and what a press of the Off
# key, a dry run, and the presses before a failure say.
KEY_GROUP = "activity key"
POWER_OFF_KEY_REFUSAL = (
    f"{POWER_OFF_KEY} is the remote's Off key: it powers the activity off, which is harmony_power_off's job, with its "
    "own rules. Nothing was sent; use harmony_power_off."
)
KEY_DRY_RUN_NOTE = (
    "The hub's key map picks the device when a key is pressed; a key bound to an activity start or stop, Help, or a "
    "sleep timer would do that instead."
)


def _refusal(e: Any) -> str:
    """Why the hub refused a press (aioharmony's SendCommandResponse, or ng_client's NgSendError): its sentence
    and its code are hub data, so both are cleaned before a tool result carries them."""
    return f"{hub_text(e.msg)} (code {hub_text(str(e.code), '?')})"


def _sent_before(done: list[str]) -> str:
    return f" The presses before it were sent ({len(done)})." if done else ""


# Builds the library's API object. Normally HarmonyAPI itself; tests pass a fake.
ApiFactory = Callable[..., Any]
# Asks a hub which firmware it runs: firmware.probe's signature, (host, *, port) -> Firmware.
Prober = Callable[..., Awaitable[Firmware]]
# Builds a Harmony-NG connection: NgApi(host, token=, port=, callbacks=). Tests may pass their own.
NgFactory = Callable[..., NgApi]


class HubClient:
    """Owns the connection to one hub and the latest state it pushed.

    One per hub; HubRegistry (hubs.py) holds them all and decides which one a
    tool call is about.

    State (written by aioharmony's callbacks, read by tools):
      available         - connected right now.
      activity_id       - the running activity; -1 is "everything off"; None
                          until the hub has told us.
      starting_id       - set while an activity's start (or power-off) sequence
                          runs, cleared when the hub reports it finished.
      catalog           - the parsed config. Replaced when the hub reports a
                          config change (e.g. you edited an activity in the app).

    Everything runs on one asyncio loop, so callbacks and tools never overlap.
    """

    # An activity start walks every device in it (power on, set inputs, wait
    # for warm-up delays you configured in the app), so it can take a while.
    activity_timeout = 60.0
    # Gap between repeated presses. Without one, IR receivers often merge two
    # quick presses into one long press.
    repeat_gap = 0.4
    # Gap between the different buttons of one send_sequence (the digits of a channel).
    sequence_gap = DIGIT_GAP_MS / 1000
    # First reconnect wait; doubles up to 60s. (Class attributes so tests can shrink them.)
    retry_delay = 1.0
    # How long stop() gives each background task. Under HubRegistry's per-hub STOP_TIMEOUT (5s), so a
    # task that won't stop is abandoned here, with a warning naming it, and there's still time to close
    # the connection. The registry's timeout stays as the backstop.
    stop_timeout = 3.0
    # Sleep timer: seconds per "minute" (tests shrink it so a 1-minute timer takes milliseconds), how long
    # after it is due it keeps trying while the hub is busy or unreachable, and the gap between tries.
    sleep_unit = 60.0
    sleep_retry_window = 300.0
    sleep_retry_delay = 15.0
    # Firmware probes (firmware.py) while an `auto` hub is down: the first wait, doubled up to 60 s. And how
    # often a Harmony-NG hub is asked again, for its version, once it answered.
    probe_retry = 1.0
    ng_recheck = 300.0

    def __init__(
        self,
        hub: HubSettings,
        protocol: Protocol | None = None,
        api_factory: ApiFactory = HarmonyAPI,
        *,
        dry_run: bool = False,
        history: History | None = None,
        volume_up_limit: int = VOLUME_UP_LIMIT,
        probe: Prober | None = None,
        ng_port: int | None = None,
        ng_factory: NgFactory = NgApi,
    ) -> None:
        self.hub = hub
        self.protocol = protocol
        self.dry_run = dry_run
        self.press_bucket = TokenBucket(PRESS_CAPACITY, PRESS_RATE)
        self.activity_bucket = TokenBucket(ACTIVITY_CAPACITY, ACTIVITY_RATE)
        self.volume_up_window = WindowLimit(volume_up_limit, VOLUME_UP_WINDOW)
        self._api_factory = api_factory
        self._api: Any = None
        self._task: asyncio.Task[None] | None = None
        self._resync_task: asyncio.Task[None] | None = None
        self.available = False
        # Set once the first connection attempt has finished, either way (HubRegistry.ready waits on it).
        self.tried = asyncio.Event()
        self.activity_id: int | None = None
        self.starting_id: int | None = None
        self.catalog = Catalog()
        # Connection health, for diagnostics; deliberately not in Status/snapshot() (the model doesn't need
        # them, and get_status's outputSchema would change). Monotonic, so a wall-clock jump can't skew it.
        self.last_connected_at: float | None = None
        # Reconnects aioharmony reported, plus restarts after the connection task crashed.
        self.reconnect_count = 0
        # Bumped by each _run_activity. A forced power off can overtake a start that is still waiting for its
        # sequence; when that start returns, the counter tells it a later run owns the state now.
        self._runs = 0
        # The pending sleep timer and how the previous one ended. In memory on purpose: a TV that turns itself
        # off after a restart, long after anyone remembers asking, is worse than a timer that is lost.
        self._timer: _SleepTimer | None = None
        self.sleep_last: SleepTimerEnd | None = None
        # Activity history (history.py). Every change of activity_id goes through _set_activity, so the
        # pushed callback and our own bookkeeping after a start can't record the same change twice.
        self.history = history
        self._baselined = False  # the first state read since startup is a baseline, not a change
        # The activity a start or power off *we* sent is heading for, while it waits for the hub. A pushed
        # change to that activity during the wait is ours; any other push is from elsewhere. Set rather
        # than compared afterwards, so it doesn't matter whether the push or the reply arrives first.
        self._own_target: int | None = None
        # >0 while a key press of ours (Harmony-NG activity keys) waits for its answer. A key can start or stop an
        # activity, and which one is known only from the answer, so an activity change pushed before the answer
        # arrives is taken as ours too (a transition that both began and ended within one round trip).
        self._key_in_flight = 0
        # >0 while state is being re-read (after a reconnect, or by ping): a change found then happened
        # at an unknown time, so its record says it was noticed late.
        self._noticing = 0
        # Firmware (firmware.py). None: firmware.probe, looked up at call time. The latest probe; the last
        # Harmony-NG version the hub reported; and whether it was ever seen running Harmony-NG. That last one
        # never goes back for an `auto` hub: a probe that fails later (a reboot, a timeout) must not send us
        # to 8088, where Harmony-NG may have its unauthenticated shim on. Reverting a hub takes a restart.
        self._probe = probe
        self.ng_port = ng_port or NG_PORT
        self.firmware: Firmware | None = None
        self.ng_version: str | None = None
        self._seen_ng = False
        # True from an `auto` hub's reconnect until its firmware is checked: commands wait (see _require).
        self._confirming = False
        self._watch_task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        # The hub's own name from its last connection, kept for when the connection is gone.
        self._live_name: str | None = None
        # Harmony-NG (ng_client.py): how to build its connection, and the status (401/403) it refused our token
        # with. Once refused it is never asked again with that token: only a restart (with a new one) retries.
        self._ng_factory = ng_factory
        self._ng_refused: int | None = None

    # --- lifecycle -----------------------------------------------------------
    @property
    def host(self) -> str:
        return self.hub.host

    @property
    def name(self) -> str:
        """What to call this hub: the configured name, else the hub's own, else its address.

        aioharmony's ``name`` falls back to the IP when the hub hasn't said its
        friendlyName, so that case lands on the host too.
        """
        if self.hub.name:
            return self.hub.name
        live = self._api.name if self._api is not None else self._live_name
        return live if isinstance(live, str) and live else self.host

    def answers_to(self, wanted: str) -> bool:
        """True if `wanted` names this hub: configured name, the hub's own name, or its address."""
        key = norm(wanted)
        live = self._api.name if self._api is not None else self._live_name
        candidates = [self.hub.name, live if isinstance(live, str) else None, self.host]
        return any(c and norm(c) == key for c in candidates) or wanted.strip() == self.host

    async def start(self) -> None:
        self._task = asyncio.create_task(self._connect_forever(), name="harmony-connect")

    async def stop(self) -> None:
        # stop_task, not cancel-and-await. A task can lose a cancel (anything it awaits can, on Python
        # 3.11), and awaiting it then never returns. Cancelling the await doesn't help: it only passes
        # another cancel to the task and goes on waiting, so HubRegistry's timeout couldn't bound it
        # either. And suppressing CancelledError around the await also swallowed the cancel that
        # timeout relies on. Both tasks at once, so two wedged ones cost one stop_timeout, not two.
        timer, self._timer = self._timer, None  # shutdown ends it without a record: nobody can read one
        await asyncio.gather(
            stop_task(timer.task if timer else None, self.stop_timeout, f"{self.name}'s sleep timer"),
            stop_task(self._resync_task, self.stop_timeout, f"{self.name}'s state refresh"),
            stop_task(self._watch_task, self.stop_timeout, f"{self.name}'s firmware check"),
            stop_task(self._task, self.stop_timeout, f"{self.name}'s connection"),
        )
        if self._api is not None:
            with contextlib.suppress(Exception):
                await self._api.close()
        self.available = False

    async def _connect_forever(self) -> None:
        """Run the connection cycle, restarting it if it crashes.

        Nothing awaits this task until shutdown, so an exception escaping _connect() used to end it
        silently: one log line, then the hub stayed offline until the server restarted. Now an
        unexpected exception is logged and the whole cycle (build the API, connect with backoff) starts
        over, with its own backoff so a bug that crashes every time can't spin. Expected failures
        (hub unreachable) never get here; _connect() retries those itself. CancelledError is shutdown
        (stop()), so it always propagates.
        """
        delay = self.retry_delay
        while True:
            try:
                await self._connect()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s: connection task crashed; restarting in %.0fs", self.name, delay)
                # Don't make HubRegistry.ready() wait out its grace for a hub whose first try blew up.
                self.tried.set()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
                self.reconnect_count += 1

    # --- firmware (firmware.py) ------------------------------------------------
    @property
    def backend(self) -> Literal["stock", "harmony-ng"] | None:
        """The backend in use: set in config.json, else found by probing. None while an `auto` hub is unasked."""
        if self.hub.backend != "auto":
            return self.hub.backend
        if self._seen_ng:
            return "harmony-ng"
        return "stock" if self.firmware is not None else None

    @property
    def problem(self) -> str | None:
        """Why this hub can't be used, when the reason is ours to know (not "unreachable"), and what fixes it.

        Only a Harmony-NG hub has one: no token in config.json, or a token the hub refused.
        """
        if self.backend != "harmony-ng":
            return None
        if not self.hub.token:
            return firmware.needs_token(
                self.name, self.ng_version, last=self.firmware, configured=self.hub.backend == "harmony-ng"
            )
        refused = self._ng_refused
        if refused is None and isinstance(self._api, NgApi):
            refused = self._api.auth_failed  # refused while running: a reconnect or a re-read got a 401
        return firmware.token_refused(self.name, refused) if refused is not None else None

    async def _probe_firmware(self) -> Firmware:
        """Ask the hub once (ASSUMPTION H-NG-HEALTH) and remember the answer."""
        fw = await (self._probe or firmware.probe)(self.host, port=self.ng_port)
        first = self.firmware is None
        self.firmware = fw
        if fw.is_harmony_ng:
            self.ng_version = fw.version
            if self.hub.backend == "auto" and not self._seen_ng:
                self._seen_ng = True
                log.warning("%s runs Harmony-NG %s: using its own API on port %d", self.name, fw.version, self.ng_port)
        elif first and self.hub.backend == "auto":
            log.info("%s: Logitech protocol on 8088 (no Harmony-NG: %s)", self.name, fw.detail)
        return fw

    async def _detect(self) -> Literal["stock", "harmony-ng"]:
        """The backend to use now. Probes only an `auto` hub not yet seen running Harmony-NG."""
        if self.hub.backend == "auto" and not self._seen_ng:
            await self._probe_firmware()
        elif self.hub.backend == "harmony-ng" and self.firmware is None:
            await self._probe_firmware()  # only for the version and the problem's wording; it decides nothing
        return self.backend or "stock"

    async def _hold_harmony_ng(self) -> None:
        """A Harmony-NG hub that can't be used (no token, or the token was refused): asked now and then for its version.

        Never connected, on 8089 or 8088, until a restart: ``problem`` says why and what to do.
        """
        self.available = False
        self.tried.set()
        log.warning("%s: %s", self.name, self.problem)
        delay = self.probe_retry
        while True:
            await asyncio.sleep(delay)
            fw = await self._probe_firmware()
            delay = self.ng_recheck if fw.is_harmony_ng else min(delay * 2, 60.0)

    async def _run_harmony_ng(self) -> None:
        """Connect a Harmony-NG hub through its own API (ng_client.py), retrying with backoff while it's unreachable.

        Without a token, or once the hub refuses it (401/403), it is held instead (``_hold_harmony_ng``) and never
        retried in a loop: the same token would be refused again. After the first success NgApi reopens a dropped
        WebSocket by itself and tells us through the callbacks, as aioharmony does.
        """
        if not self.hub.token:
            await self._hold_harmony_ng()
            return
        callbacks = ClientCallbackType(
            connect=self._on_connect,
            disconnect=self._on_disconnect,
            new_activity_starting=self._on_activity_starting,
            new_activity=self._on_activity,
            config_updated=self._on_config,
        )
        api = self._ng_factory(self.host, token=self.hub.token, port=self.ng_port, callbacks=callbacks)
        delay = self.retry_delay
        while True:
            try:
                if await api.connect():
                    break
                reason = "not reachable"
            except NgAuthError as exc:
                self._ng_refused = exc.status
                await self._discard(api)
                await self._hold_harmony_ng()
                return
            except (NgError, OSError, TimeoutError) as exc:
                reason = str(exc) or type(exc).__name__
            except Exception:
                await self._discard(api)
                raise
            log.info("Harmony-NG hub %s unreachable (%s); retrying in %.0fs", self.name, reason, delay)
            self.tried.set()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
        if api.fw_version:
            self.ng_version = api.fw_version
        self._connected(api)

    async def _switch_to_harmony_ng(self) -> None:
        """An `auto` hub that was on 8088 now runs Harmony-NG: close the 8088 connection and use its own API."""
        api, self._api = self._api, None
        self.available = False
        self._confirming = False
        self.starting_id = None
        if api is not None:
            # aioharmony would otherwise keep reconnecting to 8088 on its own, and find the shim if it is on.
            with contextlib.suppress(Exception):
                await api.close()
        self._task = asyncio.create_task(self._run_harmony_ng(), name="harmony-ng-connect")

    async def _watch_while_down(self) -> None:
        """After a drop: while aioharmony retries 8088 on its own, ask whether the hub now runs Harmony-NG.

        A drop is when a hub gets converted (it reboots into the new firmware), and with the shim off
        aioharmony would retry 8088 forever, showing it as merely unreachable.
        """
        delay = self.probe_retry
        while not self.available and self._api is not None:
            if await self._detect() == "harmony-ng":
                await self._switch_to_harmony_ng()
                return
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._wake.wait()  # _on_connect wakes it: aioharmony is back
            delay = min(delay * 2, 60.0)

    async def _connect(self) -> None:
        if await self._detect() == "harmony-ng":
            await self._run_harmony_ng()
            return
        callbacks = ClientCallbackType(
            connect=self._on_connect,
            disconnect=self._on_disconnect,
            new_activity_starting=self._on_activity_starting,
            new_activity=self._on_activity,
            config_updated=self._on_config,
        )
        api = self._api_factory(ip_address=self.host, protocol=self.protocol, callbacks=callbacks)
        try:
            connected = await self._establish(api)
        except Exception:
            # The supervisor will build a fresh API. Close this one first, or a half-set-up connection
            # (aioharmony's own reconnect loop included) would live on beside the new one, and both would
            # fire our callbacks.
            await self._discard(api)
            raise
        if not connected:  # the hub turned out to run Harmony-NG while we were retrying
            await self._discard(api)
            await self._run_harmony_ng()

    async def _establish(self, api: Any) -> bool:
        """Connect over 8088, retrying with backoff. False: an `auto` hub was found running Harmony-NG instead."""
        delay = self.retry_delay
        while True:
            try:
                if await api.connect():
                    break
                reason = "connect returned False"
            except (HarmonyException, OSError, TimeoutError) as exc:
                reason = str(exc) or type(exc).__name__
            log.info("Harmony hub %s unreachable (%s); retrying in %.0fs", self.name, reason, delay)
            self.tried.set()
            # Unreachable on 8088 may mean converted: ask before every retry (a stock hub refuses at once).
            if await self._detect() == "harmony-ng":
                return False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
        self._connected(api)
        return True

    def _catalog_of(self, api: Any) -> Catalog:
        """The allow-list: from aioharmony's raw config, or the Catalog NgApi built from Harmony-NG's inventory."""
        return api.catalog if isinstance(api, NgApi) else Catalog.from_config(api.config)

    def _connected(self, api: Any) -> None:
        """The first connection is up (either backend): take its state."""
        self._api = api
        self.catalog = self._catalog_of(api)
        # Normally the baseline. If the connection task crashed and restarted after that, whatever the
        # hub is running now was found by re-reading, not seen happening.
        self._set_activity(api.current_activity[0], late=True)
        if isinstance(api, NgApi):  # Harmony-NG says whether it is mid-transition; aioharmony's first read doesn't
            self.starting_id = api.transition
        self.available = True
        self.last_connected_at = time.monotonic()
        self._live_name = api.name if isinstance(api.name, str) else None
        self.tried.set()
        log.info(
            "Connected to %s at %s: %d activities, %d devices",
            self.name,
            self.host,
            len(self.catalog.activities),
            len(self.catalog.devices),
        )

    async def _discard(self, api: Any) -> None:
        if self._api is api:
            self._api = None
            self._confirming = False
        # _on_connect may already have marked us available during connect().
        self.available = False
        with contextlib.suppress(Exception):
            await api.close()

    async def ping(self, timeout: float = 3.0) -> bool:
        """Ask the hub for its state and say whether it answered within `timeout` seconds.

        `available` only says the socket hasn't reported a drop; a half-open TCP connection (the hub
        lost power, a switch rebooted) can look fine until something is sent. This sends something.
        The round trip is aioharmony's refresh_info_from_hub (config, hub info, current activity), the
        same private call _resync uses, so it costs a full config read: fine for an occasional probe,
        too heavy to run on every request. It also fires config_updated, which reloads the catalog.
        """
        if self._api is None or not self.available:
            return False
        try:
            async with asyncio.timeout(timeout):
                if isinstance(self._api, NgApi):  # one round trip on its WebSocket (docs/API.md 10.1)
                    return await self._api.ping() and self.available
                if (inner := getattr(self._api, "_harmony_client", None)) is not None:
                    with self._noticing_late():
                        await inner.refresh_info_from_hub()
                if self._api is None or self._api.current_activity is None:
                    return False
                return bool(self.available)
        except Exception:  # TimeoutError included; CancelledError isn't an Exception, so it propagates
            return False

    # --- callbacks (called by aioharmony with one argument) -------------------
    def _on_connect(self, _ip: object) -> None:
        # aioharmony calls this on the first connect (before _connect has set
        # self._api) and again after each automatic reconnect.
        reconnected = self._api is not None and not self.available
        self.available = True
        self.last_connected_at = time.monotonic()
        self._wake.set()
        if reconnected:
            self.reconnect_count += 1
            # The hub came back on 8088, but it may have come back as Harmony-NG with its shim on. Until
            # _resync has asked, commands wait (_require), so nothing is sent through a shim nobody chose.
            # (Not for a hub already on Harmony-NG's own API: that one is never asked again.)
            self._confirming = self.hub.backend == "auto" and not self._seen_ng
        if reconnected and (self._resync_task is None or self._resync_task.done()):
            self._resync_task = asyncio.ensure_future(self._resync())

    async def _resync(self) -> None:
        """Re-read config and current activity after a reconnect.

        While the socket was down the hub may have changed activity (someone
        used the remote), and a start that was in flight lost its replies, so
        the hub can be on an activity we reported as failed. aioharmony only
        reads state in connect(), not when its connector reconnects on its
        own, so we do it here.

        There's no public HarmonyAPI call for this; refresh_info_from_hub
        lives on the HarmonyClient behind HarmonyAPI._harmony_client.
        test_contract.py::test_recovers_from_a_malformed_frame pins it, so an
        aioharmony upgrade that moves it fails loudly instead of silently.
        """
        if self._confirming:
            try:
                if await self._detect() == "harmony-ng":
                    await self._switch_to_harmony_ng()
                    return
            finally:
                self._confirming = False
        api = self._api
        if isinstance(api, NgApi):
            refresh = api.refresh  # REST: nothing pushed while the socket was down is replayed (docs/API.md 10)
        elif (inner := getattr(api, "_harmony_client", None)) is not None:
            refresh = inner.refresh_info_from_hub
        else:
            return
        try:
            with self._noticing_late():
                await refresh()
        except Exception as exc:  # the next reconnect or notification will try again
            log.warning("%s: couldn't refresh state after reconnecting: %s", self.name, exc)
            return
        self.catalog = self._catalog_of(api)
        self._set_activity(api.current_activity[0], late=True)
        self.starting_id = api.transition if isinstance(api, NgApi) else None
        self._drop_timer_if_off()
        log.info("%s: state refreshed after reconnect", self.name)

    def _on_disconnect(self, _ip: object) -> None:
        self.available = False
        if (
            self.hub.backend == "auto"
            and not self._seen_ng
            and self._api is not None
            and (self._watch_task is None or self._watch_task.done())
        ):
            self._watch_task = spawn_task(self._watch_while_down(), name="harmony-firmware-watch")

    def _on_activity_starting(self, activity: tuple[int | None, str | None]) -> None:
        self.starting_id = activity[0]

    def _on_activity(self, activity: tuple[int | None, str | None]) -> None:
        # ASSUMPTION H-ACTIVITY-PUSH: a change made elsewhere arrives here unasked. ASSUMPTION H-OFF-PUSH: so does
        # a power off, as activity -1.
        # Ours if it is the activity a start/power off of ours is waiting on; otherwise someone else's
        # (the remote, the Harmony app, Home Assistant): the push doesn't say who asked.
        ours = activity[0] == self._own_target or self._key_in_flight > 0
        source: Source = "this_server" if ours else "elsewhere"
        self._set_activity(activity[0], source=source)
        self.starting_id = None
        self._drop_timer_if_off()

    def _on_config(self, config: dict[str, Any] | Catalog) -> None:
        # aioharmony passes its raw config; NgApi the Catalog it already built from the new inventory.
        self.catalog = config if isinstance(config, Catalog) else Catalog.from_config(config)
        log.info("%s: config changed; reloaded %d activities", self.name, len(self.catalog.activities))

    # --- history -------------------------------------------------------------
    @contextlib.contextmanager
    def _noticing_late(self) -> Iterator[None]:
        self._noticing += 1
        try:
            yield
        finally:
            self._noticing -= 1

    def _set_activity(self, activity_id: int | None, *, source: Source = "elsewhere", late: bool = False) -> None:
        """The one place activity_id changes, so each change is recorded once.

        ``late``: this state came from re-reading, not from a push, so the change happened at an unknown time.
        """
        self.activity_id = activity_id
        if self.history is None or activity_id is None:
            return
        state = None if activity_id == POWER_OFF_ID else self._name(activity_id)
        if not self._baselined:
            self._baselined = True
            self.history.baseline(self.name, state)
        else:
            self.history.change(self.name, state, source, noticed_late=late or self._noticing > 0)

    # --- commands ------------------------------------------------------------
    def _require(self) -> Any:
        if (problem := self.problem) is not None:
            raise HarmonyError(problem)
        if self._confirming:
            raise HarmonyError(
                f"{self.name} just reconnected and its firmware is being checked; try again in a moment."
            )
        if self._api is None or not self.available:
            raise HarmonyError(
                f"Can't reach the Harmony hub {self.name!r} at {self.host}. It may be offline or its IP may have "
                "changed; the server keeps retrying in the background."
            )
        return self._api

    def _require_idle(self, doing: str) -> Any:
        """Refuse to interleave with an activity sequence.

        While the hub walks through a start or power-off it is sending its own
        IR commands with delays between them; a command dropped into the middle
        can land on a device that is still warming up, or switch an input the
        sequence then switches back. Better to say "wait" than to half-work.
        """
        api = self._require()
        if self.starting_id is not None:
            what = "powering off" if self.starting_id == POWER_OFF_ID else f"starting {self._name(self.starting_id)}"
            raise HarmonyError(f"{self.name} is busy {what}; {doing} once it finishes (check get_status).")
        return api

    def require_idle(self, doing: str) -> None:
        """Refuse now, as a press would, if the hub is unreachable or mid-sequence.

        For a tool that reads the running activity before it decides what to send (harmony_fix_device):
        mid-start, ``activity_id`` is still the *previous* activity, so its expectations are the wrong ones.
        The press itself checks again.
        """
        self._require_idle(doing)

    def _limit(self, bucket: TokenBucket, n: int, what: str) -> None:
        wait = bucket.take(n)
        if wait:
            raise HarmonyError(refusal(what, wait, device=self.name))

    def _limit_volume_up(self, name: str, repeat: int, hold_ms: int) -> None:
        """Count `repeat` volume-up presses against this hub's window, or refuse them all (limits.py says why)."""
        if hold_ms:
            raise HarmonyError(
                f"{name} can't be held: most receivers keep turning up for as long as it is held. "
                "Use repeat for more steps."
            )
        wait = self.volume_up_window.take(repeat)
        if not wait:
            return
        window = self.volume_up_window
        when = "more than that at once" if wait == float("inf") else f"try again in {max(wait, 1):.0f}s"
        raise HarmonyError(
            f"Volume-up limit on {self.name}: refusing to press {name} x{repeat}: at most {window.limit} volume-up "
            f"presses in any {window.window / 60:.0f} minutes ({when}). A hub can't read the volume, so this caps "
            "how much louder it can make things. To set a level directly, use the receiver's or TV's own volume "
            "tool (onkyo_set_volume, webos_set_volume), which is capped at its max_volume."
        )

    async def start_activity(self, activity: Activity) -> Outcome:
        """Start an activity and wait until the hub says it's done.

        Unchanged (nothing sent) when it was already running: Harmony
        activities are states, so starting the current one is a no-op, which is
        what makes the tool idempotent.
        """
        api = self._require_idle(f"start {activity.name}")
        if self.activity_id == activity.activity_id:
            return Outcome(changed=False)
        self._limit(self.activity_bucket, 1, f"start {activity.name}")
        return await self._run_activity(api, activity.activity_id, activity.name)

    async def power_off(self, force: bool = False) -> Outcome:
        """Run the hub's power-off sequence. Unchanged when everything is already off.

        force: send it regardless, the way you'd hold the remote's Off button when a start hangs. It skips
            the busy guard (an activity sequence still running, perhaps stuck waiting on a device) and the
            already-off shortcut (our state can be wrong after a hub hiccup), and sends runactivity -1
            straight away. The rate limit still applies. What the hub does with a power off in the middle
            of a sequence is ASSUMPTION H-FORCE-OFF.
        """
        if force:  # ASSUMPTION H-FORCE-OFF
            api = self._require()
        else:
            api = self._require_idle("power off")
            if self.activity_id == POWER_OFF_ID:
                return Outcome(changed=False)
        self._limit(self.activity_bucket, 1, "power off")
        return await self._run_activity(api, POWER_OFF_ID, "power off")

    async def _run_activity(self, api: Any, activity_id: int, what: str) -> Outcome:
        # The frame sent for this: aioharmony's (harmonyclient.start_activity), or Harmony-NG's (API.md 10.4, 10.5).
        if isinstance(api, NgApi):
            frame = "stop_activity" if activity_id == POWER_OFF_ID else f"start_activity activity={activity_id}"
            sent = [f"{frame} ({what})"]
        else:
            sent = [f"runactivity activityId={activity_id} ({what})"]
        if self.dry_run:
            log.info("[dry-run] %s: would send %s", self.name, sent[0])
            return Outcome(changed=False, dry_run=True, sent=sent)
        self._runs += 1
        run = self._runs
        self._own_target = activity_id
        try:
            async with asyncio.timeout(self.activity_timeout):
                ok, msg = await api.start_activity(activity_id)
        except TimeoutError as exc:
            raise HarmonyError(
                f"{self.name} didn't finish '{what}' within {self.activity_timeout:.0f}s. It may still be running; "
                "check get_status before retrying."
            ) from exc
        finally:
            # Only if no later run has taken the marker over (a forced power off overtaking this start).
            if run == self._runs:
                self._own_target = None
        if run != self._runs:
            # A later run (a forced power off) was sent while this one waited. Its state is the truth; ours
            # would put back an activity the hub has since turned off.
            raise HarmonyError(f"{self.name}: '{what}' was interrupted by a later power off; check get_status.")
        if not ok:
            # The hub's own sentence is hub data. ng_client cleaned its own (and may have added to it); aioharmony
            # passes a stock hub's on as it came, so that one is cleaned here.
            why = (msg or "no reason given") if isinstance(api, NgApi) else hub_text(msg)
            raise HarmonyError(f"{self.name} refused '{what}': {why}")
        # The pushed "new activity" normally arrives before start_activity
        # returns, but don't depend on callback ordering for our own state.
        self._set_activity(activity_id, source="this_server")
        self.starting_id = None
        self._drop_timer_if_off()
        return Outcome(changed=True, sent=sent)

    async def send(self, command: Command, repeat: int = 1, hold_ms: int = 0, delay_ms: int | None = None) -> Outcome:
        """Press a command `repeat` times. The hub only replies when a press fails (ASSUMPTION H-PRESS-SILENT).

        hold_ms: how long each press is held before release. aioharmony's
            SendCommandDevice.delay is exactly that: it sends press, sleeps,
            sends release (ASSUMPTION H-HOLD for what the hub does meanwhile).
        delay_ms: pause between repeats (default repeat_gap). A bare float in
            aioharmony's command list is a pause.
        """
        api = self._require_idle(f"send {command.name}")
        gap_ms = round(self.repeat_gap * 1000) if delay_ms is None else delay_ms
        if not 0 <= hold_ms <= MAX_HOLD_MS:
            raise HarmonyError(f"hold_ms must be 0-{MAX_HOLD_MS}.")
        # Only a caller's delay_ms is range-checked; the default is ours to choose.
        if delay_ms is not None and not MIN_DELAY_MS <= delay_ms <= MAX_DELAY_MS:
            raise HarmonyError(f"delay_ms must be {MIN_DELAY_MS}-{MAX_DELAY_MS}.")
        if not 1 <= repeat <= MAX_REPEAT:
            raise HarmonyError(f"repeat must be 1-{MAX_REPEAT}.")
        total = (repeat * hold_ms + (repeat - 1) * gap_ms) / 1000
        if total > MAX_CALL_SECONDS:
            raise HarmonyError(
                f"That would take {total:.1f}s ({repeat} x {hold_ms} ms held, {gap_ms} ms apart); the limit is "
                f"{MAX_CALL_SECONDS:.0f}s per call. Use fewer repeats or a shorter hold."
            )
        key = command.device_id == HUB_RESOLVED
        if key:
            self._key_checks([command], hold_ms)
        volume_up = norm(command.name) in VOLUME_UP_NAMES
        if volume_up:
            self._limit_volume_up(command.name, repeat, hold_ms)
        try:
            self._limit(self.press_bucket, repeat, f"press {command.name} x{repeat}")
        except HarmonyError:
            if volume_up:
                self.volume_up_window.refund(repeat)  # nothing was sent, so nothing got louder
            raise
        if key:
            return await self._press_keys(api, [command] * repeat, gap_ms / 1000)
        device = self.catalog.device_name(command.device_id)
        held = f", held {hold_ms} ms" if hold_ms else ""
        sent = [f"{self._press_frame(api)} {device}/{command.name}{held}"] * repeat
        if self.dry_run:
            log.info("[dry-run] %s: would send %s x%d", self.name, sent[0], repeat)
            return Outcome(changed=False, dry_run=True, sent=sent)
        press = SendCommandDevice(device=command.device_id, command=command.name, delay=hold_ms / 1000)
        sequence: list[Any] = []
        for i in range(repeat):
            if i:
                sequence.append(gap_ms / 1000)
            sequence.append(press)
        errors = await api.send_commands(sequence)
        if errors:
            e = errors[0]
            raise HarmonyError(f"{self.name} rejected {command.name} for {device}: {_refusal(e)}")
        return Outcome(changed=True, sent=sent)

    # --- sleep timer ---------------------------------------------------------
    # A model acts only when it is called, so "turn the TV off in 45 minutes" needs something that outlives the
    # call: this server, which is long-lived and holds the hub connection. The timer is an asyncio task that
    # sleeps, then runs the same power_off() as the tool, so the busy guard, the rate limit and dry run all
    # apply unchanged. Switching activities keeps it (the person is still watching); the hub going off, by
    # anyone, drops it.
    def _end_timer(self, timer: _SleepTimer, outcome: Literal["fired", "cancelled", "failed"], detail: str) -> None:
        if self._timer is timer:  # a replaced timer's task must not clear its successor
            self._timer = None
        self.sleep_last = {"outcome": outcome, "detail": detail, "at": datetime.now(UTC).isoformat(timespec="seconds")}
        log.info("%s: sleep timer %s: %s", self.name, outcome, detail)

    def _drop_timer_if_off(self) -> None:
        """The hub went off while a timer waited: nothing is left to turn off, so the timer goes too."""
        timer = self._timer
        if timer is None or timer.firing or self.activity_id != POWER_OFF_ID:
            return
        if timer.task is not None:
            timer.task.cancel()  # it is only sleeping here (firing is False), so a plain cancel is reliable
        self._end_timer(timer, "cancelled", "The hub was powered off before the timer fired, so it was dropped.")

    @property
    def is_on(self) -> bool:
        """On, or an activity is starting; powering off (or off) doesn't count."""
        if self.starting_id is not None:
            return self.starting_id != POWER_OFF_ID
        return self.activity_id is not None and self.activity_id != POWER_OFF_ID

    def has_sleep_timer(self) -> bool:
        return self._timer is not None

    async def set_sleep_timer(self, minutes: int) -> tuple[SleepTimerInfo, SleepTimerEnd | None]:
        """Schedule this hub's power off in `minutes`, replacing a pending timer.

        Returns the new timer and, when it replaced one, how that one was ended.
        """
        self._require()
        if not self.is_on:
            raise HarmonyError(f"{self.name} is off, so there is nothing to turn off later.")
        replaced = await self.cancel_sleep_timer("Replaced by a new timer.")
        loop = asyncio.get_running_loop()
        seconds = minutes * self.sleep_unit
        timer = _SleepTimer(due=loop.time() + seconds, fires_at=datetime.now(UTC) + timedelta(seconds=seconds))
        self._timer = timer
        timer.task = spawn_task(
            self._run_sleep_timer(timer),
            name=f"harmony-sleep-{self.name}",
            on_error=lambda exc: self._end_timer(timer, "failed", f"The timer crashed: {exc!r}"),
        )
        return self._timer_info(timer), replaced

    async def cancel_sleep_timer(self, why: str = "Cancelled.") -> SleepTimerEnd | None:
        """Stop a pending timer; None when there was none."""
        timer = self._timer
        if timer is None:
            return None
        await stop_task(timer.task, self.stop_timeout, f"{self.name}'s sleep timer")
        if self._timer is not timer:  # it finished (or was dropped) while we waited for it to stop
            return None
        self._end_timer(timer, "cancelled", why)
        return self.sleep_last

    async def _run_sleep_timer(self, timer: _SleepTimer) -> None:
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0.0, timer.due - loop.time()))
        timer.firing = True
        deadline = loop.time() + self.sleep_retry_window
        while True:
            try:
                outcome = await self.power_off()
            except HarmonyError as exc:
                # Busy mid-sequence, unreachable, rate limited, refused by the hub: all can clear in a
                # moment, so keep trying for a bounded time and keep the last reason either way.
                timer.retry_reason = str(exc)
                if loop.time() + self.sleep_retry_delay > deadline:
                    self._end_timer(
                        timer,
                        "failed",
                        f"The TV was not turned off. Gave up retrying {self.sleep_retry_window / self.sleep_unit:g} "
                        f"minutes after the timer was due; last reason: {exc}",
                    )
                    return
                await asyncio.sleep(self.sleep_retry_delay)
                continue
            if outcome.dry_run:
                self._end_timer(timer, "fired", "DRY RUN: the power off was reported, not sent.")
            elif outcome.changed:
                self._end_timer(timer, "fired", "The hub was powered off.")
            else:
                # Off already: someone turned it off while we were retrying (the callbacks ignore a firing timer).
                self._end_timer(timer, "cancelled", "The hub was already off when the timer fired.")
            return

    def _timer_info(self, timer: _SleepTimer) -> SleepTimerInfo:
        left = timer.due - asyncio.get_running_loop().time()
        return {
            "fires_at": timer.fires_at.isoformat(timespec="seconds"),
            "minutes_left": max(0, math.ceil(left / self.sleep_unit)),
            "retrying": timer.retry_reason if timer.firing else None,
        }

    async def send_sequence(self, commands: Sequence[Command], what: str) -> Outcome:
        """Press different commands one after another, as one call: a channel number's digits.

        send() repeats one command; this sends a list of them with sequence_gap between presses. It is
        one operation to the guards, so a half-typed number can't happen:
          - one busy check up front (no press lands mid activity-sequence),
          - one rate-limit charge for all the presses, refused whole when the bucket is short (three
            of five digits would tune to the wrong channel, which is worse than none),
          - one dry-run report listing every press.
        `what` names it in the refusal and the log ("tune 702"). The caller resolved every command
        through the Catalog already; nothing here takes a name.
        """
        api = self._require_idle(what)
        if not 1 <= len(commands) <= MAX_SEQUENCE:
            raise HarmonyError(f"A sequence is 1-{MAX_SEQUENCE} presses, not {len(commands)}.")
        keys = [c.device_id == HUB_RESOLVED for c in commands]
        if any(keys):
            if not all(keys):  # the tools never mix them: one call goes through the key map, or to devices
                raise HarmonyError(f"{what}: keys of the hub's key map can't be mixed with device commands.")
            self._key_checks(commands, 0)
        # Charge before the dry-run check, like send(): a dry run shows the limit a real call would hit.
        self._limit(self.press_bucket, len(commands), what)
        if any(keys):
            return await self._press_keys(api, list(commands), self.sequence_gap)
        frame = self._press_frame(api)
        sent = [f"{frame} {self.catalog.device_name(c.device_id)}/{c.name}" for c in commands]
        if self.dry_run:
            log.info("[dry-run] %s: would send %s", self.name, ", ".join(sent))
            return Outcome(changed=False, dry_run=True, sent=sent)
        sequence: list[Any] = []
        for i, c in enumerate(commands):
            if i:
                sequence.append(self.sequence_gap)
            sequence.append(SendCommandDevice(device=c.device_id, command=c.name, delay=0))
        errors = await api.send_commands(sequence)
        if errors:
            e = errors[0]
            # Presses before the failed one did go out; say so, so nobody assumes nothing happened.
            raise HarmonyError(
                f"{self.name} rejected {e.command.command} for {self.catalog.device_name(e.command.device)} while "
                f"{what}: {_refusal(e)}. The presses before it were sent."
            )
        return Outcome(changed=True, sent=sent)

    # --- Harmony-NG activity keys (ng_client.py; Harmony-NG's docs/API.md 4.12) -------------------------
    # "Through the running activity" on a Harmony-NG hub: its activities route no buttons, but its firmware can look a
    # key up in a remote slot's key map, as the remote does, and press it for us. The hub resolves the key, never this
    # server, so nothing is guessed. The catch: a key can be bound to more than a device command (an activity start
    # or stop, Help, a sleep timer, a layer toggle), and the key list carries names only, so what a key does is known
    # only from the hub's answer. Hence the rules below: such a key goes through every guard a press has, plus the
    # activity limit (it may change the activity); the first answer that is not a device command ends the call; an
    # activity change is waited for and recorded once, through _set_activity; and the result says what the hub did.
    @property
    def activity_keys_supported(self) -> bool:
        """A Harmony-NG hub whose firmware presses a remote slot's keys for a client (the ``activity_keys`` flag)."""
        return isinstance(self._api, NgApi) and self._api.activity_keys_supported

    async def activity_keys(self, doing: str | None = None) -> tuple[Command, ...]:
        """The keys this hub's remote slot runs now in the running activity: the allow-list of that path.

        Each is a Command whose device is HUB_RESOLVED (the hub picks the device when it is pressed), in the hub's
        order. The Off key, PowerOffActivity, is left out: powering off is harmony_power_off's, with its own tier.
        ``doing``: a press follows, so a busy hub is refused first, as the press would be. ASSUMPTION H-NG-ACTIVITY-KEYS
        """
        api = self._require_idle(doing) if doing else self._require()
        if not isinstance(api, NgApi):
            raise HarmonyError(f"{self.name} has no Harmony-NG key map to read.")
        try:
            names = await api.activity_keys(self.hub.remote_slot)
        except NgAuthError as exc:
            raise HarmonyError(self.problem or firmware.token_refused(self.name, exc.status)) from None
        except NgKeyRefused as exc:
            raise HarmonyError(self._key_refusal(exc, None, None)) from None
        except NgError as exc:
            raise HarmonyError(
                f"{self.name}: couldn't read the keys of remote slot {self.hub.remote_slot}: {exc}"
            ) from None
        return tuple(Command(n, n, HUB_RESOLVED, KEY_GROUP) for n in names if n != POWER_OFF_KEY)

    def _key_checks(self, keys: Sequence[Command], hold_ms: int) -> None:
        """What a press through the key map needs on top of every press's guards; checked before anything is charged."""
        first = keys[0].name
        if hold_ms:
            raise HarmonyError(
                f"{first} can't be held through {self.name}'s key map: this server only taps keys there. Name the "
                "device (device=...) to hold a press."
            )
        if any(k.name == POWER_OFF_KEY for k in keys):
            raise HarmonyError(POWER_OFF_KEY_REFUSAL)
        # A key may turn out to start or stop an activity, which the activity limit is for (a TV's power relay), so
        # it is refused while that limit has nothing left; a key that did change the activity takes its token.
        wait = self.activity_bucket.take(1)
        if wait:
            raise HarmonyError(
                refusal(
                    f"press {first} through the key map (a key there can start or stop an activity)",
                    wait,
                    device=self.name,
                )
            )
        self.activity_bucket.refund(1)

    def _key_refusal(self, exc: NgKeyRefused, key: str | None, bound: list[str] | None) -> str:
        """The hub's refusal (docs/API.md 4.12) as one sentence for the user, and what they can do."""
        slot = self.hub.remote_slot
        what = key or "a key"
        if exc.reason == "no_map":
            return (
                f"{self.name}'s remote slot {slot} has no key map (no remote is paired there and no map is saved for "
                f"it), so the hub can't say which device gets {what}: nothing was sent. Name the device (device=...), "
                'which still works, or set "remote_slot" for this hub in config.json to a slot that has a map.'
            )
        if exc.reason == "no_activity":
            return (
                f"No activity is running on {self.name}, and its key map binds {what} to nothing outside one: nothing "
                "was sent. Start an activity first, or name the device (device=...)."
            )
        if exc.reason == "unbound":
            keys = ", ".join(bound) if bound else "none that could be read"
            return (
                f"{what} runs nothing in {self._name(self.activity_id)} in {self.name}'s key map (remote slot {slot}): "
                f"nothing was sent. The keys bound now: {keys}."
            )
        if exc.reason == "rf_unavailable":
            return (
                f"{self.name}'s remote service (hub_rf) isn't running, so the hub can't look keys up: nothing was "
                "sent. Name the device (device=...), or try again once the hub has it running."
            )
        if exc.reason == "failed":
            return (
                f"{self.name} pressed {what}, but what its key map binds it to was refused or failed: {exc.error} "
                f"(code {exc.status}). Check harmony_get_status before trying again."
            )
        if exc.reason in ("invalid_slot", "bad_request"):
            return (
                f"{self.name} refused {what} for remote slot {slot} ({exc.reason}): nothing was sent. Name the device "
                "(device=...) instead."
            )
        return (
            f"{self.name} refused {what} through its key map with an answer this server doesn't know (HTTP "
            f"{exc.status}). Check harmony_get_status before trying again, or name the device (device=...)."
        )

    async def _press_keys(self, api: Any, keys: list[Command], gap: float) -> Outcome:
        """Tap each key in turn through the hub's key map (docs/API.md 10.7f), after send()'s or send_sequence()'s
        guards. The first key that isn't a device command ends the call: what follows was meant for the activity
        that was running, and the hub may now be switching."""
        slot = self.hub.remote_slot
        sent = [f"activity_key slot={slot} {k.name}" for k in keys]
        if self.dry_run:
            log.info("[dry-run] %s: would send %s", self.name, ", ".join(sent))
            return Outcome(changed=False, dry_run=True, sent=sent, note=KEY_DRY_RUN_NOTE)
        done: list[str] = []
        targets: list[str] = []
        for i, key in enumerate(keys):
            if i:
                await asyncio.sleep(gap)
            self._key_in_flight += 1
            try:
                answer = await api.press_activity_key(slot, key.name)
            except NgAuthError as exc:
                why = self.problem or firmware.token_refused(self.name, exc.status)
                raise HarmonyError(why + _sent_before(done)) from None
            except NgKeyRefused as exc:
                bound = await self._bound_keys(api, key.name) if exc.reason == "unbound" else None
                raise HarmonyError(self._key_refusal(exc, key.name, bound) + _sent_before(done)) from None
            except NgError as exc:
                raise HarmonyError(
                    f"{self.name}: no answer to {key.name} ({exc}), so whether the hub pressed it is not known; check "
                    "harmony_get_status." + _sent_before(done)
                ) from None
            finally:
                self._key_in_flight -= 1
            if answer.kind != "command":
                return await self._key_did(api, answer, done, len(keys) - i - 1)
            target = "a device"
            if answer.device_id is not None and answer.command:
                target = f"{self.catalog.device_name(answer.device_id)}/{answer.command}"
            done.append(f"activity_key slot={slot} {key.name}: {target}")
            if target not in targets:
                targets.append(target)
        return Outcome(changed=True, sent=done, note=f"The hub's key map sent it as {', '.join(targets)}.")

    async def _bound_keys(self, api: NgApi, refused: str) -> list[str] | None:
        """For an ``unbound`` refusal: the keys bound now, read again (the map or the layer changed since)."""
        try:
            names = await api.activity_keys(self.hub.remote_slot)
        except (NgError, NgAuthError, NgKeyRefused):
            return None
        return [n for n in names if n not in (refused, POWER_OFF_KEY)]

    async def _key_did(self, api: NgApi, answer: KeyAnswer, done: list[str], left: int) -> Outcome:
        """A key that was not a device command: say plainly what the hub did, and wait out an activity change."""
        slot, key = self.hub.remote_slot, answer.button
        rest = (
            f" The {left} press{'es' if left != 1 else ''} after it {'were' if left != 1 else 'was'} not sent."
            if left
            else ""
        )
        before = self._name(self.activity_id)
        bound = f"{key} is bound to {{}} in {self.name}'s key map (remote slot {slot}), not to a device command"
        if answer.kind in ("activity_start", "activity_stop"):
            stop = answer.kind == "activity_stop"
            target = POWER_OFF_ID if stop else answer.activity
            if target is None:
                done.append(f"activity_key slot={slot} {key}: activity_start")
                note = bound.format("an activity start") + ", and the hub didn't say which: check harmony_get_status."
                return Outcome(changed=True, sent=done, note=note + rest)
            what = "power off" if stop else f"start {self._name(target)}"
            done.append(
                f"activity_key slot={slot} {key}: {'activity_stop' if stop else f'activity_start {self._name(target)}'}"
            )
            self.activity_bucket.take(1)  # an activity change: it counts against that limit too (after the fact)
            await self._settle_key(api, key, target, what, queued=answer.state == "queued")
            if stop:
                note = bound.format("the activity's power off") + f": {self.name} turned {before} off."
            else:
                note = (
                    bound.format("an activity start") + f": {self.name} switched from {before} to {self._name(target)}."
                )
            return Outcome(changed=True, sent=done, note=note + rest)
        done.append(f"activity_key slot={slot} {key}: {answer.kind}")
        if answer.kind == "help":
            asks = ""
            if answer.devices:
                names = ", ".join(answer.devices)
                verb = "is" if len(answer.devices) == 1 else "are"
                asks = f", and asks whether {names} {verb} on: answer on the remote or in Harmony-NG's web UI"
            note = bound.format("Help") + f": the hub sent {before}'s commands again (power toggles aside){asks}."
        elif answer.kind == "sleep_timer":
            if answer.minutes:
                note = bound.format("the hub's own sleep timer") + (
                    f": {self.name} will power {before} off in {answer.minutes} minutes. That timer is the hub's, not "
                    "harmony_set_sleep_timer's: harmony_get_status doesn't show it, starting or stopping an activity "
                    "ends it, and Harmony-NG's web UI can cancel it."
                )
            elif answer.minutes == 0:
                note = (
                    bound.format("the hub's own sleep timer")
                    + ": it cancelled that timer (not one set with harmony_set_sleep_timer)."
                )
            else:
                note = (
                    bound.format("the hub's own sleep timer")
                    + ", and the hub didn't say for how long: see Harmony-NG's web UI."
                )
        elif answer.kind == "layer":
            state = "on or off" if answer.layer_on is None else "on" if answer.layer_on else "off"
            note = bound.format("a layer toggle") + (
                f": it turned remote slot {slot}'s key layer {state} and sent what that binds, so other keys may now "
                f"reach other devices. harmony_list_commands shows the keys now; {key} again turns it back."
            )
        elif answer.kind == "none":
            note = (
                f"The hub sent nothing for {key}: its key map binds it, but it does nothing during an activity "
                "switch. Press it again once the switch is done."
            )
        else:
            note = (
                f"The hub answered that {key} did something other than a device command, of a kind this server "
                "doesn't know. Check harmony_get_status."
            )
        return Outcome(changed=True, sent=done, note=note + rest)

    async def _settle_key(self, api: NgApi, key: str, target: int, what: str, *, queued: bool) -> None:
        """Wait for an activity change a key began, as _run_activity waits for its own; record it once."""
        self._runs += 1
        run = self._runs
        self._own_target = target
        try:
            async with asyncio.timeout(self.activity_timeout):
                ok, msg = await api.settle_key_transition(target, queued=queued)
        except TimeoutError as exc:
            raise HarmonyError(
                f"{key} on {self.name} began '{what}' (its key map binds it so), which didn't finish within "
                f"{self.activity_timeout:.0f}s. It may still be running; check get_status before trying again."
            ) from exc
        finally:
            if run == self._runs:
                self._own_target = None
        if run != self._runs:
            raise HarmonyError(
                f"{key} on {self.name} began '{what}', which a later power off interrupted; check get_status."
            )
        if not ok:
            raise HarmonyError(
                f"{key} on {self.name} began '{what}' (its key map binds it so), but {msg}; check get_status."
            )
        # The pushed state has normally recorded it already (as ours: _own_target, or _key_in_flight before the
        # answer); History drops the repeat, so this records it only if the push hasn't, and never twice.
        self._set_activity(target, source="this_server")
        self.starting_id = None
        self._drop_timer_if_off()

    @staticmethod
    def _press_frame(api: Any) -> str:
        """How a press goes out, for ``sent``: aioharmony's holdAction, or Harmony-NG's send_command (API.md 10.3)."""
        return "send_command" if isinstance(api, NgApi) else "holdAction press+release"

    # --- reporting -----------------------------------------------------------
    def _name(self, activity_id: int | None) -> str:
        if activity_id == UNKNOWN_TARGET:  # a Harmony-NG start begun elsewhere, before the hub named it
            return "an activity"
        a = self.catalog.activity_by_id(activity_id)
        return a.name if a else str(activity_id)

    def _ref(self, activity_id: int | None) -> ActivityRef | None:
        if activity_id is None or activity_id == POWER_OFF_ID:
            return None
        return {"id": activity_id, "name": self._name(activity_id)}

    def current_activity(self) -> Activity | None:
        return self.catalog.activity_by_id(self.activity_id)

    def snapshot(self) -> Status:
        api = self._api
        power: Literal["on", "off"] | None = None
        if self.activity_id is not None:
            power = "off" if self.activity_id == POWER_OFF_ID else "on"
        return {
            "hub": self.name,
            "host": mask_ip(self.host),
            "reachable": self.available,
            "backend": self.backend,
            "problem": self.problem,
            "firmware": self.ng_version
            if self.backend == "harmony-ng"
            else api.fw_version
            if api is not None
            else None,
            "power": power,
            "current_activity": self._ref(self.activity_id),
            "transition": (
                None
                if self.starting_id is None
                else "powering_off"
                if self.starting_id == POWER_OFF_ID
                else f"starting {self._name(self.starting_id)}"
            ),
            "sleep_timer": self._timer_info(self._timer) if self._timer is not None else None,
            "last_sleep_timer": self.sleep_last,
        }
