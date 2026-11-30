"""Process entry — load config, open connectors, serve MCP + status, push heartbeats."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

import uvicorn

from . import __version__, gateway, sidecar
from .config import ConfigError, LoomConfig, load
from .guards import Guards
from .heartbeat import Heartbeat
from .registry import Registry

log = logging.getLogger("tectum_loom")


class Loom:
    def __init__(self, cfg: LoomConfig):
        self.cfg = cfg
        self.registry = Registry(cfg.services)
        self.guards = Guards.from_settings(cfg.gateway)
        self.heartbeat = Heartbeat(cfg.gateway.heartbeat, self.registry)
        self.mcp = None
        self.status_app = None

    async def start(self) -> None:
        g = self.cfg.gateway
        log.info("Tectum Loom %s — %s", __version__, g.summary())
        await self.registry.open_all()
        self.mcp = gateway.build(g, self.registry, self.guards)
        self.status_app = sidecar.build(g, self.registry, self.guards)
        await self.heartbeat.start()
        log.info("MCP on http://%s:%d/mcp  status on http://%s:%d/status", g.host, g.port, g.host, g.status_port)
        log.info("host allow-list: %s", g.allowed_hosts)
        log.info("origin allow-list: %s", g.allowed_origins or "(none)")

    async def serve(self) -> None:
        g = self.cfg.gateway
        assert self.mcp is not None and self.status_app is not None
        status = uvicorn.Server(uvicorn.Config(self.status_app, host=g.host, port=g.status_port,
                                               log_level="warning"))
        await asyncio.gather(self.mcp.run_streamable_http_async(), status.serve())

    async def stop(self) -> None:
        await self.heartbeat.stop()
        await self.registry.close_all()


async def run(config_path: str | None = None) -> int:
    try:
        cfg = load(config_path)
    except ConfigError as e:
        print(f"tectum-loom: {e}", file=sys.stderr)
        return 2
    logging.basicConfig(level=cfg.gateway.log_level,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    loom = Loom(cfg)
    await loom.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    server_task = asyncio.create_task(loom.serve())
    stop_task = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait({server_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    if server_task in done and server_task.exception():
        log.error("server exited: %s", server_task.exception())
    server_task.cancel()
    await loom.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help"):
        from .cli import build_parser
        build_parser().print_help()
        return 0
    if argv and argv[0] == "--check":
        from .cli import config_check
        return config_check(argv[1] if len(argv) > 1 else None)
    path = argv[0] if argv else None
    if path and not Path(path).is_file():
        print(f"tectum-loom: no such file {path}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(run(path))
    except KeyboardInterrupt:
        return 0
