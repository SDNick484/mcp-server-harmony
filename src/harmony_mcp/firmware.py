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

What this module does not do: talk to Harmony-NG's API. That is the native backend, a later change;
until it exists, ``not_supported`` is the one sentence a Harmony-NG hub answers every request with.

Three seams for that change, each in one place:
  - the probe and its result: ``probe`` and ``Firmware``, here;
  - the per-hub settings: ``HubSettings.backend`` and ``HubSettings.token`` (config.py);
  - the refusal: ``not_supported`` here, raised by ``HubClient._require`` and shown as ``problem`` in
    ``harmony_get_status``, while ``HubClient._hold_harmony_ng`` keeps the version fresh.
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


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


async def _read_capped(resp: aiohttp.ClientResponse) -> bytes | None:
    """The body, or None when it is longer than MAX_BODY (only MAX_BODY + 1 bytes are ever read)."""
    if resp.content_length is not None and resp.content_length > MAX_BODY:
        return None
    body = bytearray()
    while len(body) <= MAX_BODY:
        chunk = await resp.content.read(MAX_BODY + 1 - len(body))
        if not chunk:
            break
        body += chunk
    return None if len(body) > MAX_BODY else bytes(body)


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
    url = f"http://{_url_host(host)}:{port}/health"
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
            body = await _read_capped(resp)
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


def not_supported(name: str, version: str | None, *, last: Firmware | None = None, configured: bool = False) -> str:
    """Why a Harmony-NG hub can't be used yet, and the opt-in alternative. The one refusal, everywhere.

    `version` is the last one the hub reported (None if it never answered); `last` is the latest probe,
    which for a hub set to "harmony-ng" in config.json may say it didn't answer as one just now.
    """
    if configured:
        head = f'{name} is set to "backend": "harmony-ng" in config.json'
        if version:
            head += f" and runs Harmony-NG {version}"
        if last is not None and not last.is_harmony_ng:
            head += f" (its Harmony-NG API didn't answer just now: {last.detail})"
    else:
        head = f"{name} runs Harmony-NG {version or '(version not reported)'}"
    return (
        f"{head}. This server can't use Harmony-NG's own API (port 8089) yet: the native backend is not there yet, "
        "and it never falls back to the Logitech protocol on its own. To use this hub now, turn on Harmony-NG's "
        'Logitech protocol shim on the hub and set "backend": "stock" for it in config.json. The shim (port '
        "8088) has no authentication: anyone on the network can then control the hub (see the README)."
    )
