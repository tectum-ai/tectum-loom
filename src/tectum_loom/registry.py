"""Connector registry — turns `services:` into live connectors and a tool table.

Boot never fails because of one backend: a connector that cannot open or enumerate
tools is still registered (so /status shows it unhealthy and the breaker can manage
it), just with whatever tools it managed to report.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .config import ServiceSpec
from .connectors import CONNECTORS
from .connectors.base import Connector, Probe, ToolSpec, split_qualified

log = logging.getLogger("tectum_loom.registry")


def _describe(e: BaseException) -> str:
    text = str(e).strip()
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


class Registry:
    def __init__(self, specs: list[ServiceSpec], connectors: dict[str, type[Connector]] | None = None):
        self._specs = [s for s in specs if s.enabled]
        self._types = connectors or CONNECTORS
        self._by_ns: dict[str, Connector] = {}
        self._tools: dict[str, ToolSpec] = {}
        self._failures: dict[str, str] = {}

    # ── lifecycle ────────────────────────────────────────────────────────

    async def open_all(self, open_timeout: float = 20.0) -> None:
        """Construct every connector, then open them all concurrently.

        Tool order stays deterministic (spec order) regardless of which backend answers first.
        """
        pending: list[tuple[ServiceSpec, Connector]] = []
        for spec in self._specs:
            cls = self._types.get(spec.connector)
            if cls is None:
                log.error("[%s] unknown connector type %r — skipped (known: %s)",
                          spec.name, spec.connector, ", ".join(sorted(self._types)))
                continue
            try:
                pending.append((spec, cls(spec.name, spec.options)))
            except Exception as e:  # noqa: BLE001
                log.error("[%s] bad configuration: %s — skipped", spec.name, e)

        async def bring_up(spec: ServiceSpec, connector: Connector) -> list[ToolSpec]:
            try:
                await asyncio.wait_for(connector.open(), timeout=open_timeout)
            except BaseException as e:  # noqa: BLE001 — includes CancelledError from timeouts
                self._failures[spec.namespace] = _describe(e)
                log.warning("[%s] open failed: %s — registered unhealthy", spec.name, _describe(e))
            try:
                return await connector.tools()
            except BaseException as e:  # noqa: BLE001
                log.warning("[%s] tool discovery failed: %s", spec.name, _describe(e))
                return []

        results = await asyncio.gather(*(bring_up(s, c) for s, c in pending), return_exceptions=True)
        for (spec, connector), found in zip(pending, results):
            if isinstance(found, BaseException):
                log.warning("[%s] failed to come up: %s", spec.name, _describe(found))
                found = []
            for t in found:
                t.namespace = spec.namespace
                if t.qualified in self._tools:
                    log.warning("duplicate tool %s — later definition wins", t.qualified)
                self._tools[t.qualified] = t
            self._by_ns[spec.namespace] = connector
            log.info("[%s] %s → namespace %r, %d tools", spec.name, spec.connector,
                     spec.namespace, len(found))

    @property
    def failures(self) -> dict[str, str]:
        """Namespaces whose connector failed to open at boot, with the reason."""
        return dict(self._failures)

    async def close_all(self) -> None:
        for ns, c in self._by_ns.items():
            try:
                await c.close()
            except Exception as e:  # noqa: BLE001
                log.debug("[%s] close: %s", ns, e)

    # ── lookup ───────────────────────────────────────────────────────────

    @property
    def tools(self) -> list[ToolSpec]:
        return list(self._tools.values())

    @property
    def namespaces(self) -> list[str]:
        return list(self._by_ns)

    def tools_by_namespace(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {ns: [] for ns in self._by_ns}
        for t in self._tools.values():
            out.setdefault(t.namespace, []).append(t.name)
        return out

    def connector(self, namespace: str) -> Connector:
        try:
            return self._by_ns[namespace]
        except KeyError:
            raise KeyError(f"no connector registered for namespace {namespace!r}")

    async def call(self, qualified: str, args: dict[str, Any]) -> Any:
        """Direct dispatch, bypassing guards — for tests and internal use."""
        ns, tool = split_qualified(qualified)
        return await self.connector(ns).invoke(tool, args)

    # ── health ───────────────────────────────────────────────────────────

    async def probe_all(self, timeout: float = 10.0) -> dict[str, dict[str, Any]]:
        async def one(ns: str, c: Connector) -> tuple[str, dict[str, Any]]:
            try:
                p = await asyncio.wait_for(c.probe(), timeout=timeout)
            except BaseException as e:  # noqa: BLE001
                p = Probe(ok=False, latency_ms=-1, detail=_describe(e))
            return ns, p.as_dict()

        results = await asyncio.gather(*(one(ns, c) for ns, c in self._by_ns.items()),
                                       return_exceptions=True)
        out: dict[str, dict[str, Any]] = {}
        for r in results:
            if isinstance(r, BaseException):
                continue
            ns, data = r
            out[ns] = data
        return out
