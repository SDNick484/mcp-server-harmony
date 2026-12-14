"""A fake Harmony-NG hub: only what the firmware probe asks (firmware.py).

Harmony-NG's own API is HTTP and WebSocket on port 8089. This serves one route of it, ``GET /health``,
answered without credentials the way Harmony-NG's docs/API.md (section 1.1, tag v4.0.0) says
(ASSUMPTION H-NG-HEALTH). Nothing listens on 8088: that is Harmony-NG with its Logitech shim off, its
default. Everything else answers 404, as a route the hub doesn't have would.

It is enough for `simulate --ng` to show a Harmony-NG hub next to the stock ones, and for the tests
of the probe and of a hub converted while the server runs. The native backend will need more.
"""

from __future__ import annotations

import logging
from typing import Any

from aiohttp import web

log = logging.getLogger(__name__)


class FakeHarmonyNg:
    """``await start()``, probe host:port, ``await stop()``. ``health`` is the JSON /health answers."""

    def __init__(self, *, name: str = "Office", version: str = "4.0.0", host: str = "127.0.0.1", port: int = 0) -> None:
        self.name = name
        self.version = version
        self.host = host
        self.port = port
        self.health: dict[str, Any] = {
            "status": "ok",
            "service": "hub_daemon",
            "version": version,
            "min_app_version": "1.3.0",
        }
        self.requests: list[str] = []  # every path asked for, in order
        self._runner: web.AppRunner | None = None

    async def start(self) -> tuple[str, int]:
        app = web.Application()
        app.router.add_get("/health", self._health)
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
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _health(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        return web.json_response(self.health)
