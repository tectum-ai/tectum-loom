"""Uptime Kuma heartbeats — Loom pushes, Kuma listens.

On boot, Loom makes sure a monitor group exists with one *push* monitor per
namespace, remembers each monitor's push token in `tokens_file`, and then every
`interval_s` probes all connectors and pushes up/down + latency to Kuma.

Monitor creation needs the optional `uptime-kuma-api` package (socket.io login).
Pushing heartbeats only needs the tokens, so once the file is populated the
package is not required at runtime.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx

from .config import HeartbeatSettings
from .registry import Registry

log = logging.getLogger("tectum_loom.heartbeat")


class Heartbeat:
    def __init__(self, settings: HeartbeatSettings, registry: Registry):
        self.s = settings
        self.registry = registry
        self._tokens: dict[str, str] = {}
        self._path = Path(settings.tokens_file)
        self._task: asyncio.Task | None = None

    # ── setup ────────────────────────────────────────────────────────────

    def _load_tokens(self) -> None:
        try:
            self._tokens = json.loads(self._path.read_text()) if self._path.is_file() else {}
        except (OSError, ValueError):
            self._tokens = {}

    def _save_tokens(self) -> None:
        try:
            self._path.write_text(json.dumps(self._tokens, indent=2, sort_keys=True))
        except OSError as e:
            log.warning("could not persist Kuma tokens to %s: %s", self._path, e)

    def _ensure_monitors(self, namespaces: list[str]) -> None:
        """Blocking: create the group + any missing push monitors (runs in a thread)."""
        try:
            from uptime_kuma_api import MonitorType, UptimeKumaApi  # type: ignore
        except ImportError:
            log.warning("uptime-kuma-api not installed — cannot create monitors, pushing to known tokens only")
            return
        api = None
        try:
            api = UptimeKumaApi(self.s.url)
            api.login(self.s.username, self.s.password)
            monitors = {m["name"]: m for m in api.get_monitors()}
            group = monitors.get(self.s.group)
            group_id = group["id"] if group else api.add_monitor(type=MonitorType.GROUP, name=self.s.group)["monitorID"]
            monitors = {m["name"]: m for m in api.get_monitors()}
            for ns in namespaces:
                mname = f"{self.s.monitor_prefix}{ns}"
                mon = monitors.get(mname)
                if mon is None:
                    created = api.add_monitor(type=MonitorType.PUSH, name=mname, parent=group_id,
                                              interval=self.s.interval_s, maxretries=2)
                    mon = api.get_monitor(created["monitorID"])
                    log.info("kuma: created push monitor %s", mname)
                token = mon.get("pushToken")
                if token:
                    self._tokens[ns] = token
            self._save_tokens()
        except Exception as e:  # noqa: BLE001
            log.warning("kuma: monitor sync failed: %s", e)
        finally:
            if api is not None:
                try:
                    api.disconnect()
                except Exception:  # noqa: BLE001
                    pass

    async def start(self) -> None:
        if not self.s.enabled:
            log.info("heartbeat disabled (set gateway.heartbeat url/username/password to enable)")
            return
        self._load_tokens()
        missing = [ns for ns in self.registry.namespaces if ns not in self._tokens]
        if missing:
            await asyncio.get_running_loop().run_in_executor(None, self._ensure_monitors, self.registry.namespaces)
        self._task = asyncio.create_task(self._loop(), name="loom-heartbeat")
        log.info("heartbeat every %ss to %s (%d monitors)", self.s.interval_s, self.s.url, len(self._tokens))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ── pushing ──────────────────────────────────────────────────────────

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.s.interval_s)
            try:
                results = await self.registry.probe_all()
                await self.push_all(results)
            except Exception as e:  # noqa: BLE001
                log.debug("heartbeat cycle: %s", e)

    async def push_all(self, results: dict[str, dict[str, Any]]) -> None:
        async with httpx.AsyncClient(timeout=5) as client:
            await asyncio.gather(*(self._push(client, ns, r) for ns, r in results.items()
                                   if ns in self._tokens), return_exceptions=True)

    async def _push(self, client: httpx.AsyncClient, ns: str, r: dict[str, Any]) -> None:
        params = {"status": "up" if r.get("ok") else "down",
                  "msg": (r.get("detail") or ("ok" if r.get("ok") else "down"))[:100],
                  "ping": max(0, int(r.get("latency_ms") or 0))}
        try:
            await client.get(f"{self.s.url}/api/push/{self._tokens[ns]}", params=params)
        except Exception as e:  # noqa: BLE001
            log.debug("kuma push %s: %s", ns, e)
