"""Settings: which hubs, and what to call them.

A stock Harmony hub's local API needs no pairing and no credentials: anything on
the LAN that can reach TCP 8088 (websocket API) can control it. The one secret
is for a hub running Harmony-NG (firmware.py): its own API takes a personal
access token, ``"token"`` in that hub's entry. It lives only here, in
config.json in the state directory (owner-only), never on the command line or
in the environment, and it never appears in a log line, an error or any output.

One server can drive several hubs (say, one per TV). ``config.json``::

    {
      "hubs": [
        {"host": "192.0.2.60", "name": "Living Room"},
        {"host": "192.0.2.61"}
      ]
    }

A hub may also list channel favorites, a name for each number harmony_tune_channel can press::

    {"host": "192.0.2.60", "name": "Living Room", "channels": {"ESPN": "702", "KQED": "9.1"}}

A hub may say which firmware it runs, ``"backend"``: ``"auto"`` (the default: ask the hub, see
firmware.py), ``"stock"`` (Logitech's protocol on 8088, whatever the hub runs; on a Harmony-NG hub
that is its unauthenticated shim, so it is a deliberate choice) or ``"harmony-ng"``::

    {"host": "192.0.2.62", "name": "Office", "backend": "harmony-ng", "token": "pat_..."}

A Harmony-NG hub may also say which remote slot's key map a press "through the running activity" uses,
``"remote_slot"``, 1 to 6 (default 1; ng_client.py, activity keys).

``name`` is optional. Each hub has its own name, set in the Harmony app
(aioharmony reports it as ``friendlyName``), and ``check`` saves that name here
the first time it sees the hub, so the name is known even when a hub is
offline at startup. A name you write yourself is kept; ``check`` never
overwrites one.

``"volume_up_limit"`` (or ``HARMONY_VOLUME_UP_LIMIT``, which wins) lowers the
cap on volume-up presses per hub in any five minutes: 1 to 20, default 20
(limits.py says why).

``"feedback": true`` (or ``HARMONY_FEEDBACK=on``, which wins) offers the harmony_send_feedback tool; it is off
by default, since it is an experiment and a release must not add a tool to everyone's list.

``HARMONY_HOSTS`` (comma-separated) or ``HARMONY_HOST`` replaces the file's
list, picking up names from the file for hosts it also lists. The old
single-hub form ``{"host": "..."}`` still works.

Loading never fails: anything wrong becomes a sentence in
``Settings.problems`` (logged at startup, shown by `doctor`) and the bad part
is skipped, so one typo doesn't take every hub down.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, get_args

from .channels import favorite, looks_like_number, number_problem
from .limits import VOLUME_UP_LIMIT
from .logsafe import register_custom_pattern

log = logging.getLogger(__name__)

# The transports aioharmony speaks. None lets it try websockets first and fall
# back to XMPP. Late-2018 firmware turned local XMPP off by default (the app
# can re-enable it), so on a current hub websockets is what works; forcing it
# skips the fallback race.
Protocol = Literal["WEBSOCKETS", "XMPP"]

# Which firmware a hub runs, as config.json says it (firmware.py has what each means).
BackendSetting = Literal["auto", "stock", "harmony-ng"]
BACKENDS: tuple[str, ...] = get_args(BackendSetting)
# Harmony-NG's personal access tokens are "pat_" and 32 hex digits, its session tokens "hht_" and more (its
# docs/API.md 11.2, 11.3). Redacted in every log line and output, configured or not, on top of the exact
# configured value (load_settings registers that).
_TOKEN_SHAPE = r"\b(pat|hht)_[0-9A-Za-z]{8,}"


def config_dir() -> Path:
    override = os.environ.get("HARMONY_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mcp-server-harmony"


@dataclass(frozen=True)
class HubSettings:
    host: str
    name: str | None = None  # from config.json; None until `check` saves the hub's own name
    # Favorite channels, name -> number ("ESPN": "702"). Channel lineups differ per TV provider, so
    # they belong to a hub, not to the server. Validated in _channels; only good entries get here.
    channels: dict[str, str] = field(default_factory=dict)
    # "auto" asks the hub at startup and after a connection failure (firmware.py); "stock" never asks.
    backend: BackendSetting = "auto"
    # Harmony-NG's personal access token, for its own API (ng_client.py, the Authorization header). Kept out
    # of repr, so a log line or a traceback that prints the settings can't carry it.
    token: str | None = field(default=None, repr=False)
    # Harmony-NG only: the remote slot (1 to 6) whose key map resolves a press sent "through the running
    # activity" (ng_client.py, activity keys; Harmony-NG's docs/API.md 4.12). Slot 1 is the first paired remote.
    remote_slot: int = 1


@dataclass(frozen=True)
class Settings:
    hubs: tuple[HubSettings, ...]
    protocol: Protocol | None = None
    # Overrides aioharmony's fixed port 8088 for *every* hub. Only useful
    # against the simulator (a real hub always listens on 8088).
    port: int | None = None
    # Overrides Harmony-NG's port 8089 for the firmware probe, the same way: only the simulator needs it.
    ng_port: int | None = None
    # Read the hubs for real, but send nothing that changes anything; every
    # write reports what it would have sent (HARMONY_DRY_RUN=1, serve --dry-run).
    dry_run: bool = False
    # Record activity changes (history.py), in memory and in history.jsonl in the config directory.
    # HARMONY_HISTORY=off or "history": false in config.json turns it off.
    history: bool = True
    # Offer harmony_send_feedback (feedback.py, shared), which keeps a report in feedback.jsonl in the config
    # directory. An experiment, so unlike history it is OFF unless HARMONY_FEEDBACK=on or "feedback": true.
    feedback: bool = False
    # Volume-up presses allowed per hub in any VOLUME_UP_WINDOW (limits.py); settings can only lower it.
    volume_up_limit: int = VOLUME_UP_LIMIT
    # Problems found while loading, as sentences; logged at startup and shown by `doctor`.
    problems: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return bool(self.hubs)


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _shown(value: Any) -> str:
    """A config.json value for a problem line: a plain value as written, a list or an object only by its kind.

    A problem is printed and logged, and a mistyped config.json can hold a token anywhere: a whole entry is
    never echoed (and neither is a long string), only what kind of thing stood where something else belongs.
    """
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, str) and len(value) > _SHOWN_MAX:
        return f"a string of {len(value)} characters"
    return repr(value)


_SHOWN_MAX = 40  # longer than any value these settings take

_OFF = ("0", "false", "no", "off")
_ON = ("1", "true", "yes", "on")


def _history_enabled(env: str | None, data: dict[str, Any], problems: list[str]) -> bool:
    """HARMONY_HISTORY wins over config.json's "history"; the default is on."""
    if env is not None and env.strip():
        word = env.strip().lower()
        if word in _OFF:
            return False
        if word in _ON:
            return True
        problems.append(f"ignoring HARMONY_HISTORY={env!r}: expected on or off")
    value = data.get("history")
    if value is None or isinstance(value, bool):
        return value is not False
    problems.append(f"ignoring history {_shown(value)} in config.json: expected true or false")
    return True


def _feedback_enabled(env: str | None, data: dict[str, Any], problems: list[str]) -> bool:
    """HARMONY_FEEDBACK wins over config.json's "feedback"; the default is off (the reverse of history)."""
    if env is not None and env.strip():
        word = env.strip().lower()
        if word in _ON:
            return True
        if word in _OFF:
            return False
        problems.append(f"ignoring HARMONY_FEEDBACK={env!r}: expected on or off")
    value = data.get("feedback")
    if value is None or isinstance(value, bool):
        return value is True
    problems.append(f"ignoring feedback {_shown(value)} in config.json: expected true or false")
    return False


def _host_problem(host: str) -> str | None:
    """Why `host` can't be a hub address, or None if it can."""
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if ":" in host:
        return (
            f"hub host {host!r} includes a port; aioharmony always uses 8088. Drop the port "
            '(a top-level "port" exists only for the simulator).'
        )
    if not _HOSTNAME.fullmatch(host):
        return f"hub host {host!r} is not an IP address or hostname"
    return None


_HOSTNAME = re.compile(
    r"(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?"
)


def _read_json(path: Path, problems: list[str] | None = None) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        if problems is not None:
            problems.append(f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg}); ignoring it")
        return {}
    if not isinstance(data, dict):
        if problems is not None:
            problems.append(f"{path} should hold a JSON object, not {type(data).__name__}; ignoring it")
        return {}
    return data


def _channels(raw: Any, hub: str, problems: list[str]) -> dict[str, str]:
    """A hub's "channels" map, keeping the entries that are a name and a channel number."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f'ignoring "channels" for hub {hub} in config.json: expected an object like {{"ESPN": "702"}}')
        return {}
    out: dict[str, str] = {}
    for name, number in raw.items():
        # A JSON number would lose "5.10" to 5.1, and a float can't say "5-1"; the value is typed as text.
        if not isinstance(number, str):
            problems.append(f'ignoring channel {name!r} for hub {hub}: the number must be a string like "702" or "5.1"')
        elif looks_like_number(name):
            # harmony_tune_channel reads digits-and-separators as a number before it looks at favorites.
            problems.append(f"ignoring channel {name!r} for hub {hub}: a name made of digits would read as a number")
        elif not any(ch.isalnum() for ch in name):
            problems.append(f"ignoring channel {name!r} for hub {hub}: the name needs a letter or a digit")
        elif (why := number_problem(number)) is not None:
            problems.append(f"ignoring channel {name!r} for hub {hub}: {why}")
        elif (dup := favorite(out, name)) is not None:
            problems.append(f"channels {dup[0]!r} and {name!r} for hub {hub} are the same name; using the first")
        else:
            out[name.strip()] = number.strip()
    return out


def _backend(raw: Any, hub: str, problems: list[str]) -> BackendSetting:
    if raw is None:
        return "auto"
    if raw in BACKENDS:
        return raw  # type: ignore[no-any-return]
    problems.append(f"ignoring backend {_shown(raw)} for hub {hub} in config.json: expected auto, stock or harmony-ng")
    return "auto"


def _token(raw: Any, hub: str, problems: list[str]) -> str | None:
    """A hub's Harmony-NG token. Every problem names the hub, never the value: a typo is still a secret."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        problems.append(f"ignoring token for hub {hub} in config.json: expected the token as a non-empty string")
        return None
    token = raw.strip()
    if len(token) > 512 or any(ch.isspace() or not ch.isprintable() for ch in token):
        problems.append(f"ignoring token for hub {hub} in config.json: it has spaces or control characters in it")
        return None
    # The exact value, so even a token of an unexpected shape is redacted wherever logsafe applies.
    register_custom_pattern(re.escape(token))
    return token


REMOTE_SLOTS = range(1, 7)  # Harmony-NG's slots 1 to 6 (docs/API.md 4.12, 7.6)


def _remote_slot(raw: Any, hub: str, problems: list[str]) -> int:
    if raw is None:
        return 1
    if isinstance(raw, int) and not isinstance(raw, bool) and raw in REMOTE_SLOTS:
        return raw
    problems.append(
        f"ignoring remote_slot {_shown(raw)} for hub {hub} in config.json: expected a whole number from 1 to 6"
    )
    return 1


def _entry_problem(e: Any) -> str:
    """What is wrong with a hub entry, by its shape alone. Never its values or its keys: an entry with a typo in
    it can still hold a token, and this text is printed by the CLI and written to the log."""
    if isinstance(e, str):
        return "an empty string"
    if isinstance(e, dict):
        return 'an object without "host"' if "host" not in e else 'its "host" is not a non-empty string'
    if isinstance(e, list):
        return "a list"
    if e is None:
        return "null"
    return "true or false" if isinstance(e, bool) else "a number"


def _file_hubs(data: dict[str, Any], problems: list[str] | None = None) -> list[HubSettings]:
    """The hubs in config.json, in order, without duplicates."""
    problems = [] if problems is None else problems
    # Each entry with what a problem calls it: its place in "hubs" (1 is the first), never what it holds.
    entries: list[tuple[str, Any]] = [(f"hub entry {i}", e) for i, e in enumerate(data.get("hubs") or [], 1)]
    if isinstance(data.get("host"), str):  # the single-hub form
        entries.insert(0, ('the top-level "host"', data["host"]))
    hubs: list[HubSettings] = []
    for where, e in entries:
        if isinstance(e, str) and e.strip():
            hub = HubSettings(e.strip())
        elif isinstance(e, dict) and isinstance(e.get("host"), str) and e["host"].strip():
            name = e.get("name")
            host = e["host"].strip()
            hub = HubSettings(
                host,
                name.strip() if isinstance(name, str) and name.strip() else None,
                _channels(e.get("channels"), host, problems),
                _backend(e.get("backend"), host, problems),
                _token(e.get("token"), host, problems),
                remote_slot=_remote_slot(e.get("remote_slot"), host, problems),
            )
        else:
            problems.append(f"ignoring {where} in config.json ({_entry_problem(e)}): expected a host or {{host, name}}")
            continue
        if (why := _host_problem(hub.host)) is not None:
            problems.append(f"ignoring a hub: {why}")
            continue
        if any(h.host == hub.host for h in hubs):
            problems.append(f"hub {hub.host} is listed twice in config.json; using the first entry")
            continue
        hubs.append(hub)
    return hubs


def load_settings() -> Settings:
    register_custom_pattern(_TOKEN_SHAPE, r"\1_[redacted]")  # here, not at import: a test may clear the rules
    problems: list[str] = []
    data = _read_json(config_dir() / "config.json", problems)
    hubs = _file_hubs(data, problems)
    env = os.environ.get("HARMONY_HOSTS") or os.environ.get("HARMONY_HOST")
    if env:
        # The environment replaces the list of hubs, not what the file says about each one.
        known = {h.host: h for h in hubs}
        hubs = []
        for host in dict.fromkeys(h.strip() for h in env.split(",") if h.strip()):
            if (why := _host_problem(host)) is not None:
                problems.append(f"ignoring a hub from HARMONY_HOSTS: {why}")
            else:
                # Everything config.json says about a host it also lists: name, channels, backend, token.
                hubs.append(known.get(host, HubSettings(host)))
    seen: dict[str, str] = {}
    for h in hubs:
        if h.name:
            key = "".join(ch for ch in h.name.lower() if ch.isalnum())
            if key in seen:
                problems.append(
                    f"two hubs are named {h.name!r} ({seen[key]} and {h.host}); give one a different name in "
                    "config.json, or tools can only tell them apart by address"
                )
            seen[key] = h.host
    protocol = data.get("protocol")
    if protocol not in (None, "WEBSOCKETS", "XMPP"):
        problems.append(f"ignoring protocol {_shown(protocol)} in config.json: expected WEBSOCKETS or XMPP")
        protocol = None
    port = _port(data, "port", problems)
    ng_port = _port(data, "ng_port", problems)
    if any(h.token for h in hubs):
        _check_private(config_dir() / "config.json", problems)
    return Settings(
        hubs=tuple(hubs),
        protocol=protocol,
        port=port,
        ng_port=ng_port,
        dry_run=_flag(os.environ.get("HARMONY_DRY_RUN")),
        history=_history_enabled(os.environ.get("HARMONY_HISTORY"), data, problems),
        feedback=_feedback_enabled(os.environ.get("HARMONY_FEEDBACK"), data, problems),
        volume_up_limit=_volume_up_limit(os.environ.get("HARMONY_VOLUME_UP_LIMIT"), data, problems),
        problems=tuple(problems),
    )


def _port(data: dict[str, Any], key: str, problems: list[str]) -> int | None:
    port = data.get(key)
    if port is not None and not (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536):
        problems.append(f"ignoring {key} {_shown(port)} in config.json: expected a number from 1 to 65535")
        return None
    return port


def _check_private(path: Path, problems: list[str]) -> None:
    """A token in a file other users can read is a token they have. The deployed state directory is 0700."""
    if os.name != "posix":
        return
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if mode & 0o077:
        problems.append(f"{path} holds a Harmony-NG token but other users can read it; run: chmod 600 {path}")


def _volume_up_limit(env: str | None, data: dict[str, Any], problems: list[str]) -> int:
    """HARMONY_VOLUME_UP_LIMIT wins over config.json's "volume_up_limit"; either may only lower the default."""
    expected = f"expected a whole number from 1 to {VOLUME_UP_LIMIT}"
    if env is not None and env.strip():
        if env.strip().isdigit() and 1 <= int(env) <= VOLUME_UP_LIMIT:
            return int(env)
        problems.append(f"ignoring HARMONY_VOLUME_UP_LIMIT={env!r}: {expected}")
    value = data.get("volume_up_limit")
    if value is None:
        return VOLUME_UP_LIMIT
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= VOLUME_UP_LIMIT:
        return value
    problems.append(f"ignoring volume_up_limit {_shown(value)} in config.json: {expected}")
    return VOLUME_UP_LIMIT


def save_hub(host: str, name: str | None) -> Path:
    """Add a hub to config.json, or fill in its name if it has none yet.

    Keeps every other hub and key, and every key of a hub's entry but its name as written (channels,
    backend, token). Rewrites the single-hub form as a list. Writes the file owner-only, since it may
    hold a Harmony-NG token.
    """
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / "config.json"
    data = _read_json(path)
    hubs = _file_hubs(data)
    # Keep each hub's other keys ("channels", "backend", "token") as written. Rewriting them from the parsed
    # settings would silently drop an entry that failed validation, and the owner's typo is theirs to fix,
    # not ours to delete. reversed(): the first entry for a host wins, as it does when loading.
    raw_extra = {
        e["host"].strip(): {k: v for k, v in e.items() if k not in ("host", "name")}
        for e in reversed(data.get("hubs") or [])
        if isinstance(e, dict) and isinstance(e.get("host"), str)
    }
    data.pop("host", None)
    for i, h in enumerate(hubs):
        if h.host == host:
            if h.name is None and name:
                hubs[i] = HubSettings(host, name)
            break
    else:
        hubs.append(HubSettings(host, name))
    data["hubs"] = [{"host": h.host, **({"name": h.name} if h.name else {}), **raw_extra.get(h.host, {})} for h in hubs]
    _write_private(path, json.dumps(data, indent=2) + "\n")
    return path


def _write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read (0600 on POSIX), even if it existed with wider permissions."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        if hasattr(os, "fchmod"):
            os.fchmod(f.fileno(), 0o600)
        f.write(text)
