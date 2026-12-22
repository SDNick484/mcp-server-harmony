"""Several hubs behind one server: deciding which hub a tool call is about.

Every action tool takes an optional ``hub``. The rule is the same everywhere:
use it when given; otherwise look across all hubs, and act only if exactly one
hub matches. Two hubs both having a "Watch TV" activity, or activities running
on both TVs, is an *ambiguity*, and the answer is an error that names the hubs
so the model can ask or retry with ``hub``. Guessing would mean turning off the
wrong room's TV.

A hub that hasn't connected yet has an empty catalog, so its activities are
unknown. Errors say so rather than claiming the name doesn't exist.

Hub-qualified references: anywhere a tool takes an activity or device name, it
also takes "<hub>/<name>" ("Den/Listen to Music"), which is what the list
tools return as ``ref``. That lets the model copy one string instead of
pairing a name with a hub argument. If a name itself contains "/" and also
reads as a qualified reference, the call is refused as ambiguous rather than
guessed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any, TypeVar

import aioharmony.hubconnector_websocket as ws_connector
from aioharmony.harmonyapi import HarmonyAPI

from .catalog import Activity, Command, Device
from .channels import favorite
from .client import ApiFactory, HarmonyError, HubClient, NgFactory, Prober
from .config import Settings, config_dir
from .history import HISTORY_FILE, History
from .ng_client import ACTIVITY_KEYS_SINCE, NgApi

T = TypeVar("T")
log = logging.getLogger(__name__)

STOP_TIMEOUT = 5.0  # seconds per hub to close its connection at shutdown

ALL = "all"


def _list(items: list[str]) -> str:
    return ", ".join(items) if items else "(none)"


def ref(hub: HubClient, name: str) -> str:
    """The hub-qualified reference the list tools return, e.g. "Den/Watch TV"."""
    return f"{hub.name}/{name}"


# Shared by the actions' refusal and get_status's hint, so a first run says the same thing either way.
NO_HUBS = "No Harmony hub configured. Run `mcp-server-harmony check --host <ip>` once per hub, or set HARMONY_HOSTS."


class HubRegistry:
    # A client may call a tool the moment it launches us (get_status at startup, `call`), while the hubs
    # are still connecting. The first call waits up to this long for each hub's first attempt to finish,
    # once; later calls never wait, so a hub that drops is reported at once.
    startup_grace = 5.0

    def __init__(
        self,
        settings: Settings,
        api_factory: ApiFactory = HarmonyAPI,
        history: History | None = None,
        probe: Prober | None = None,
        ng_factory: NgFactory = NgApi,
    ) -> None:
        self.settings = settings
        # One record for every hub (history.py). Tests pass their own, with a fake clock and a temp file.
        self.history = (
            history
            if history is not None
            else History(config_dir() / HISTORY_FILE if settings.history else None, enabled=settings.history)
        )
        self._ready_checked = False
        self.hubs = [
            HubClient(
                h,
                settings.protocol,
                api_factory,
                dry_run=settings.dry_run,
                history=self.history,
                volume_up_limit=settings.volume_up_limit,
                probe=probe,  # None: firmware.probe (the firmware check before 8088 is used; firmware.py)
                ng_port=settings.ng_port,
                # Every hub gets the same HubClient: the backend (aioharmony on 8088, or Harmony-NG's own API) is
                # the connection behind it, chosen when the firmware is known, which for an `auto` hub can change
                # while the server runs. So the guards, the timer and history never move between objects.
                ng_factory=ng_factory,
            )
            for h in settings.hubs
        ]
        if settings.port is not None:
            # aioharmony has one module-level port for every hub (ASSUMPTION
            # H-PORT); only the simulator ever needs another one.
            ws_connector.DEFAULT_HUB_PORT = settings.port

    async def start(self) -> None:
        for problem in self.settings.problems:
            log.warning("Config: %s", problem)
        if self.settings.dry_run:
            log.warning("DRY RUN: hubs are read, but nothing that changes anything is sent.")
        for h in self.hubs:
            await h.start()

    async def ready(self) -> None:
        """On the first call only: let hubs still on their first connection attempt finish it."""
        if self._ready_checked:
            return
        self._ready_checked = True
        pending = [h.tried.wait() for h in self.hubs if not h.tried.is_set()]
        if pending:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self.startup_grace):
                    await asyncio.gather(*pending)

    async def stop(self) -> None:
        """Close every hub, giving each a bounded time so one wedged hub can't hang shutdown."""

        async def stop_one(h: HubClient) -> None:
            try:
                async with asyncio.timeout(STOP_TIMEOUT):
                    await h.stop()
            except TimeoutError:
                log.warning("%s: didn't close within %.0fs; abandoning it", h.name, STOP_TIMEOUT)

        with contextlib.suppress(Exception):
            await asyncio.gather(*(stop_one(h) for h in self.hubs))

    # --- health ----------------------------------------------------------------------
    # From each hub's `available` (the socket is up), so they're instant and send nothing; HubClient.ping
    # is the active check.
    @property
    def healthy_count(self) -> int:
        return sum(1 for h in self.hubs if h.available)

    @property
    def status_summary(self) -> dict[str, Any]:
        """Online vs offline hubs by name, e.g. {"total": 2, "online": ["Den"], "offline": ["Living Room"]}."""
        return {
            "total": len(self.hubs),
            "online": [h.name for h in self.hubs if h.available],
            "offline": [h.name for h in self.hubs if not h.available],
        }

    # --- choosing hubs -------------------------------------------------------------
    def names(self) -> str:
        return _list([h.name for h in self.hubs])

    def candidates(self, hub: str | None) -> list[HubClient]:
        """The hubs a call may be about: the named one, or all of them."""
        if not self.hubs:
            raise HarmonyError(NO_HUBS)
        if hub is None:
            return list(self.hubs)
        match = [h for h in self.hubs if h.answers_to(hub)]
        if not match:
            raise HarmonyError(f"No hub named {hub!r}. Hubs: {self.names()}")
        return match[:1]

    def _offline_note(self, pool: list[HubClient]) -> str:
        blocked = [h.name for h in pool if not h.available and h.problem is not None]
        offline = [h.name for h in pool if not h.available and h.problem is None]
        note = f" ({_list(offline)} not connected, so its names are unknown.)" if offline else ""
        if blocked:
            note += f" ({_list(blocked)} can't be used right now; harmony_get_status says why.)"
        return note

    @staticmethod
    def activity_buttons(h: HubClient, activity: Activity) -> tuple[Command, ...]:
        """The buttons an activity routes, for "send through the running activity". Refused on Harmony-NG.

        A Harmony-NG activity names its devices and its start and stop sequences, but no button routing
        (docs/API.md 4.1, 4.6; its remotes' key maps are separate, per remote, and admin-only). Picking a device
        for "volume up" from that would be a guess, and a guess is the wrong device: so the caller names one.
        A hub whose firmware offers activity keys resolves the running activity's keys itself (``buttons``).
        """
        if h.catalog.origin == "harmony-ng":
            names = [h.catalog.device_name(i) for i in activity.device_ids]
            if h.activity_keys_supported:
                # Only the running activity's keys can be resolved: the hub answers for "now", not for an activity.
                how = " Its key map answers for the running activity only: start it, then list its keys with no target."
            else:
                how = (
                    f" Harmony-NG {ACTIVITY_KEYS_SINCE} and later can resolve the running activity's keys itself (the "
                    "activity_keys capability), which this hub's firmware doesn't list."
                )
            raise HarmonyError(
                f"{h.name} runs Harmony-NG, whose activities don't say which device gets which button, so this "
                f"server can't send through {activity.name}. Name the device (device=...)"
                + (f": {activity.name} uses {_list(names)}." if names else ".")
                + how
            )
        return activity.commands

    async def buttons(self, h: HubClient, activity: Activity, doing: str | None = None) -> tuple[Command, ...]:
        """What "through `activity`" can press on hub `h`: the activity's routed buttons on a stock hub; on a
        Harmony-NG hub whose firmware offers activity keys, the keys its remote slot's map runs now, while that
        activity is the running one (the hub picks each key's device when it is pressed; HubClient.activity_keys).
        Anything else is activity_buttons' refusal. ``doing``: a press follows (see HubClient.activity_keys).
        """
        if h.catalog.origin == "harmony-ng" and h.activity_keys_supported and h.activity_id == activity.activity_id:
            return await h.activity_keys(doing)
        return self.activity_buttons(h, activity)

    def _one(
        self,
        pool: list[HubClient],
        find: Callable[[HubClient], T | None],
        kind: str,
        wanted: str,
        known: Callable[[HubClient], list[str]],
    ) -> tuple[HubClient, T]:
        hits = [(h, x) for h in pool if (x := find(h)) is not None]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise HarmonyError(
                f"{kind.capitalize()} {wanted!r} exists on {_list([h.name for h, _ in hits])}; pass hub to choose."
            )
        per_hub = "; ".join(f"{h.name}: {_list(known(h))}" for h in pool)
        raise HarmonyError(f"Unknown {kind} {wanted!r}. {per_hub}.{self._offline_note(pool)}")

    # --- hub-qualified references ------------------------------------------------
    def qualify(self, name: str, hub: str | None, exists: Callable[[HubClient, str], bool]) -> tuple[str, str | None]:
        """Split "Den/Watch TV" into ("Watch TV", "Den") when "Den" names a hub.

        `exists(hub, name)` says whether a hub has an item by that exact name;
        it decides the ambiguous case of a name that itself contains "/".
        """
        prefix, sep, rest = name.partition("/")
        if not sep or not rest.strip():
            return name, hub
        named = [h for h in self.hubs if h.answers_to(prefix)]
        if not named:
            return name, hub
        if any(exists(h, name) for h in self.hubs):
            raise HarmonyError(
                f"{name!r} could be the name itself or {rest.strip()!r} on {named[0].name}; "
                "pass the name and hub separately."
            )
        if hub is not None and not named[0].answers_to(hub):
            raise HarmonyError(f"{name!r} names hub {named[0].name}, but hub={hub!r} was also given.")
        return rest.strip(), prefix.strip()

    # --- lookups -----------------------------------------------------------------
    def activity(self, name: str, hub: str | None) -> tuple[HubClient, Activity]:
        name, hub = self.qualify(name, hub, lambda h, n: h.catalog.activity(n) is not None)
        return self._one(
            self.candidates(hub),
            lambda h: h.catalog.activity(name),
            "activity",
            name,
            lambda h: [a.name for a in h.catalog.activities],
        )

    def device(self, name: str, hub: str | None) -> tuple[HubClient, Device]:
        name, hub = self.qualify(name, hub, lambda h, n: h.catalog.device(n) is not None)
        return self._one(
            self.candidates(hub),
            lambda h: h.catalog.device(name),
            "device",
            name,
            lambda h: [d.name for d in h.catalog.devices],
        )

    async def commands_for(self, target: str | None, hub: str | None) -> tuple[HubClient, str, tuple[Command, ...]]:
        """(hub, "activity X" or "device Y", its commands) for an activity or device name.

        None means the running activity. A name may be an activity on one hub
        and a device on another; that's ambiguous like any other repeat.
        """
        if target is None:
            running_hub, running = self.running(hub)
            return running_hub, f"activity {running.name}", await self.buttons(running_hub, running)
        target, hub = self.qualify(
            target, hub, lambda h, n: h.catalog.activity(n) is not None or h.catalog.device(n) is not None
        )
        pool = self.candidates(hub)
        hits: list[tuple[HubClient, str, tuple[Command, ...]]] = []
        activities: dict[int, Activity] = {}  # index in hits -> the activity it is, for the Harmony-NG refusal
        for h in pool:
            if (a := h.catalog.activity(target)) is not None:
                activities[len(hits)] = a
                hits.append((h, f"activity {a.name}", a.commands))
            if (d := h.catalog.device(target)) is not None:
                hits.append((h, f"device {d.name}", d.commands))
        if len(hits) == 1:
            if 0 in activities:  # refuses on Harmony-NG, unless it is the running activity of a hub with activity keys
                h, what, _ = hits[0]
                return h, what, await self.buttons(h, activities[0])
            return hits[0]
        if hits:
            where = _list([f"{h.name} ({what})" for h, what, _ in hits])
            raise HarmonyError(f"{target!r} matches {where}; pass hub to choose.")
        per_hub = "; ".join(
            f"{h.name}: {_list([a.name for a in h.catalog.activities] + [d.name for d in h.catalog.devices])}"
            for h in pool
        )
        raise HarmonyError(f"No activity or device named {target!r}. {per_hub}.{self._offline_note(pool)}")

    def running(self, hub: str | None) -> tuple[HubClient, Activity]:
        """The running activity, when exactly one of the candidate hubs has one."""
        pool = self.candidates(hub)
        on = [(h, a) for h in pool if (a := h.current_activity()) is not None]
        if len(on) == 1:
            return on[0]
        if on:
            running = _list([f"{h.name} ({a.name})" for h, a in on])
            raise HarmonyError(f"Activities are running on {running}; pass hub to choose.")
        where = pool[0].name if hub is not None else "any hub"
        raise HarmonyError(f"No activity is running on {where}. Name a device, or start an activity first.")

    def favorite(self, name: str, hub: str | None, device: str | None) -> tuple[HubClient, str, str]:
        """(hub, favorite's name, its number) for a channel favorite.

        Favorites belong to a hub (its provider's lineup), so the hub decides. Given a hub, or a device
        (which belongs to one), that is the hub. Otherwise the hubs that have the name; when several do,
        the one with an activity running, and when that is still not one hub, the question goes back
        with their names. Never a guess: the wrong hub is the wrong room's TV.
        """
        pool = [self.device(device, hub)[0]] if device is not None else self.candidates(hub)
        hits = [(h, f) for h in pool if (f := favorite(h.hub.channels, name)) is not None]
        if len(hits) > 1:
            on = [(h, f) for h, f in hits if h.current_activity() is not None]
            if len(on) == 1:
                hits = on
        if len(hits) == 1:
            h, (fav, number) = hits[0]
            return h, fav, number
        if hits:
            raise HarmonyError(
                f"Channel {name!r} is a favorite on {_list([h.name for h, _ in hits])}; pass hub to choose."
            )
        per_hub = "; ".join(f"{h.name}: {_list(list(h.hub.channels))}" for h in pool)
        raise HarmonyError(
            f"Unknown channel {name!r}. Favorites: {per_hub}. Or give a number like 702 or 5.1."
            + ("" if any(h.hub.channels for h in pool) else ' Add favorites under "channels" for a hub in config.json.')
        )

    def to_power_off(self, hub: str | None) -> list[HubClient]:
        """Which hubs power_off should act on. Empty means everything is already off.

        A named hub is returned as is: its own power_off says "already off", or
        why it can't be reached. With no hub, the one hub that is on; two or more
        on is ambiguous (they're different TVs). "all" means every hub that is on,
        plus any not connected, so the caller can report that it couldn't check them.
        """
        if hub is not None and hub.strip().lower() != ALL:
            return self.candidates(hub)
        pool = self.candidates(None)
        on = [h for h in pool if h.current_activity() is not None or h.starting_id is not None]
        if hub is None:
            if len(on) > 1:
                raise HarmonyError(
                    f"Several hubs are on ({_list([h.name for h in on])}); pass hub, or hub='all' for every one."
                )
            return on
        return [h for h in pool if h in on or not h.available]

    def sleep_target(self, hub: str | None, *, cancel: bool = False) -> HubClient:
        """Which hub a sleep timer call is about. Never guessed, like power_off.

        Setting: a named hub, else the one hub that is on (two on is ambiguous: different TVs). A hub that
        is off is refused later, by the hub itself, with its own wording.
        Cancelling: a named hub, else the one hub that has a timer. That is looser than "the one hub that is
        on" on purpose: cancelling can never turn off the wrong room, and a timer only exists on a hub that is on.
        """
        if hub is not None:
            return self.candidates(hub)[0]
        pool = self.candidates(None)
        if cancel:
            with_timer = [h for h in pool if h.has_sleep_timer()]
            if len(with_timer) > 1:
                raise HarmonyError(
                    f"Sleep timers are set on {_list([h.name for h in with_timer])}; pass hub to choose."
                )
            if with_timer:
                return with_timer[0]
            raise HarmonyError("No sleep timer is set on any hub.")
        on = [h for h in pool if h.is_on]
        if len(on) == 1:
            return on[0]
        if on:
            raise HarmonyError(f"Several hubs are on ({_list([h.name for h in on])}); pass hub to choose.")
        raise HarmonyError("No hub is on, so there is nothing to turn off later.")
