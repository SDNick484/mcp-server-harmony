"""Which firmware a hub runs: Logitech's own (or Melodious, which keeps its protocol), or Harmony-NG.

Harmony-NG (github.com/iranl/harmony-ng) is open firmware for the same hub. Its own API is HTTP and
WebSocket on port 8089, with token authentication. It can also speak the Logitech protocol on 8088,
through a shim that is off by default and never authenticated: with it on, anyone on the LAN can start
activities and send any command. So a converted hub must not be driven over 8088 unless the owner chose
that (``"backend": "stock"`` in config.json), and this module is how the server tells the two apart.

The probe is one ``GET http://<hub>:8089/health``. Harmony-NG answers it without credentials with
``{"status": "ok", "service": "hub_daemon", "version": ...}`` (its docs/API.md section 1.1, at tag
v4.0.0). Only ``service == "hub_daemon"`` counts. Anything else is "stock": a refused connection (a
stock hub, or Melodious, has nothing on 8089), a timeout, a redirect (never followed), a body that
isn't JSON or is too big, another service's JSON. Wrong in that direction costs a connection attempt
on 8088 that fails like any unreachable hub; wrong in the other would mean talking to the wrong API.

What this module does not do: talk to Harmony-NG's API beyond /health. That is the native backend,
ng_client.py, which HubClient connects once this module says a hub runs Harmony-NG. Here are the
sentences a Harmony-NG hub's ``problem`` is made of when that can't happen: ``needs_token`` (no token
in config.json) and ``token_refused`` (the hub answered 401 or 403), and ``cli_refusal`` for the CLI
commands that only speak the Logitech protocol (``check``, ``export``).
"""

from __future__ import annotations

import asyncio
import errno
import json
import re
from dataclasses import dataclass
from typing import Literal

import aiohttp

# Harmony-NG's own API (docs/API.md, the preamble and 1.1). ASSUMPTION H-NG-HEALTH
NG_PORT = 8089
NG_SERVICE = "hub_daemon"
# Short: a stock hub refuses at once, so this only bounds a host that drops packets. It is paid before
# the first connection attempt to an `auto` hub, and HubRegistry.ready gives the first call 5 s.
PROBE_TIMEOUT = 2.0
# The real answer is about 100 bytes. Anything over this isn't it, and isn't read further.
MAX_BODY = 4096
# A version is shown to the model and in logs: keep it to what a version looks like, never raw text.
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_~-]{0,31}")

Kind = Literal["stock", "harmony-ng"]


@dataclass(frozen=True)
class Firmware:
    """One probe's result. ``detail`` says why, in words fit for doctor and get_status (no address)."""

    kind: Kind
    version: str | None = None
    detail: str = ""

    @property
    def is_harmony_ng(self) -> bool:
        return self.kind == "harmony-ng"


def url_host(host: str) -> str:
    """`host` as it goes in a URL: an IPv6 address in brackets."""
    return f"[{host}]" if ":" in host else host


async def read_capped(resp: aiohttp.ClientResponse, limit: int = MAX_BODY) -> bytes | None:
    """The body, or None when it is longer than `limit` (only `limit` + 1 bytes are ever read)."""
    if resp.content_length is not None and resp.content_length > limit:
        return None
    body = bytearray()
    while len(body) <= limit:
        chunk = await resp.content.read(limit + 1 - len(body))
        if not chunk:
            break
        body += chunk
    return None if len(body) > limit else bytes(body)


def _verdict(body: bytes, port: int) -> Firmware:
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Firmware("stock", detail=f"port {port} answered /health with something that isn't JSON")
    if not isinstance(doc, dict) or doc.get("service") != NG_SERVICE:
        return Firmware("stock", detail=f"port {port} answered /health, but not as Harmony-NG's {NG_SERVICE}")
    raw = doc.get("version")
    version = raw if isinstance(raw, str) and _VERSION.fullmatch(raw) else None
    return Firmware("harmony-ng", version, f"{NG_SERVICE} answered /health on port {port}")


async def probe(host: str, *, port: int = NG_PORT, timeout: float = PROBE_TIMEOUT) -> Firmware:
    """Ask `host` whether it runs Harmony-NG. Never raises for anything the network does.

    Callers look this up as ``firmware.probe`` at call time, so tests can swap it (conftest.py does, so
    no test sends a probe to a documentation address by accident).
    """
    url = f"http://{url_host(host)}:{port}/health"
    try:
        async with (
            asyncio.timeout(timeout),
            # No proxy from the environment (trust_env is off): this is a LAN address.
            aiohttp.ClientSession() as session,
            session.get(url, allow_redirects=False, headers={"Accept": "application/json"}) as resp,
        ):
            if resp.status != 200:
                # A redirect lands here too: allow_redirects=False, so a 3xx is the answer, not a hop.
                return Firmware("stock", detail=f"port {port} answered /health with HTTP {resp.status}")
            body = await read_capped(resp)
    except TimeoutError:
        return Firmware("stock", detail=f"no answer on port {port} within {timeout:g} s")
    except aiohttp.ClientConnectorError as exc:
        refused = isinstance(exc.os_error, ConnectionRefusedError) or exc.os_error.errno == errno.ECONNREFUSED
        why = "connection refused" if refused else f"can't connect: {type(exc.os_error).__name__}"
        return Firmware("stock", detail=f"nothing answered on port {port} ({why})")
    except (aiohttp.ClientError, OSError, ValueError) as exc:
        # Only the type: an exception's text can carry the URL, and so the address.
        return Firmware("stock", detail=f"port {port} didn't answer like a web server ({type(exc).__name__})")
    if body is None:
        return Firmware("stock", detail=f"port {port} answered /health with more than {MAX_BODY} bytes")
    return _verdict(body, port)


# How to get a token, said the same way everywhere (docs/API.md 11, 11.3 and 11.6 at v4.0.0). Role "user" is
# enough for everything this server does (11.5: status, inventory, activities, start, power off, ir-send).
TOKEN_HOWTO = (
    "To create one, turn authentication on at the hub (Harmony-NG's web UI, System page, User Accounts & Access "
    "Control), then ask the hub for a personal access token with role user: curl -u <admin account> -H "
    '"Content-Type: application/json" -d \'{"name": "mcp-server-harmony", "role": "user"}\' '
    "http://<hub>:8089/api/auth/tokens (curl asks for the password). Put the pat_... value it answers in "
    'config.json as "token" for this hub, keep the file readable only by you, and restart the server (see the '
    "README, Harmony-NG hubs)."
)


def _head(name: str, version: str | None, last: Firmware | None, configured: bool) -> str:
    if configured:
        head = f'{name} is set to "backend": "harmony-ng" in config.json'
        if version:
            head += f" and runs Harmony-NG {version}"
        if last is not None and not last.is_harmony_ng:
            head += f" (its Harmony-NG API didn't answer just now: {last.detail})"
        return head
    return f"{name} runs Harmony-NG {version or '(version not reported)'}"


def needs_token(name: str, version: str | None, *, last: Firmware | None = None, configured: bool = False) -> str:
    """Why a Harmony-NG hub without a token can't be used, and how to fix it. HubClient's ``problem`` for it.

    `version` is the last one the hub reported (None if it never answered); `last` is the latest probe,
    which for a hub set to "harmony-ng" in config.json may say it didn't answer as one just now.
    """
    return (
        f"{_head(name, version, last, configured)}. This server uses Harmony-NG's own API (port 8089) with a "
        "personal access token, and config.json has none for this hub. It never falls back to the Logitech "
        f"protocol on 8088 on its own. {TOKEN_HOWTO}"
    )


def token_refused(name: str, status: int) -> str:
    """The hub answered 401 or 403 to this server's token. Not retried: the same token will be refused again."""
    why = (
        "it may be mistyped, revoked, or its account deleted"
        if status == 401
        else "its role may not allow what this server asked"
    )
    return (
        f"{name} runs Harmony-NG and refused this server's token (HTTP {status}): {why}. This server won't retry "
        f"with it until it is restarted. {TOKEN_HOWTO}"
    )


def cli_refusal(name: str, version: str | None, *, last: Firmware | None = None, configured: bool = False) -> str:
    """Why `check` and `export` leave a Harmony-NG hub alone: they only speak the Logitech protocol on 8088."""
    return (
        f"{_head(name, version, last, configured)}. `check` and `export` speak only the Logitech protocol "
        "(port 8088), which this server never uses on a Harmony-NG hub on its own: its shim there has no "
        'authentication. Add the hub to config.json with its personal access token ("token") and run `doctor` '
        "to check it; the server then uses Harmony-NG's own API (see the README, Harmony-NG hubs)."
    )
