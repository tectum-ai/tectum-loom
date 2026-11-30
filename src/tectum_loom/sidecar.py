"""Status sidecar — a small HTTP API next to the MCP port.

    GET  /health              liveness (200 as soon as the process is up)
    GET  /status              per-namespace probes + tool inventory
    GET  /registry            every tool with its namespace and description
    GET  /metrics             Prometheus text
    GET  /metrics/summary     per-tool totals as JSON
    GET  /metrics/recent      last N calls (caller labels only, never keys)
    GET  /breakers            circuits currently open

No OAuth endpoints: the shim that handed out the master key was removed in 1.1.0.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import PlainTextResponse

from . import __version__
from .config import GatewaySettings
from .guards import Guards
from .registry import Registry

log = logging.getLogger("tectum_loom.sidecar")


def build(settings: GatewaySettings, registry: Registry, guards: Guards) -> FastAPI:
    app = FastAPI(title=f"{settings.name} status", version=__version__, docs_url=None, redoc_url=None)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "name": settings.name, "version": __version__,
                "namespaces": len(registry.namespaces), "tools": len(registry.tools)}

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return {"name": settings.name, "version": __version__,
                "namespaces": registry.tools_by_namespace(),
                "health": await registry.probe_all(),
                "breakers": guards.breaker.state()}

    @app.get("/registry")
    async def tools() -> dict[str, Any]:
        return {"tools": [{"name": t.qualified, "namespace": t.namespace, "tool": t.name,
                           "description": t.description, "read_only": t.read_only}
                          for t in registry.tools]}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> str:
        return guards.calls.prometheus()

    @app.get("/metrics/summary")
    async def metrics_summary() -> list[dict[str, Any]]:
        return guards.calls.summary()

    @app.get("/metrics/recent")
    async def metrics_recent(limit: int = Query(50, ge=1, le=1000)) -> list[dict[str, Any]]:
        return guards.calls.recent(limit)

    @app.get("/breakers")
    async def breakers() -> dict[str, str]:
        return guards.breaker.state()

    return app
