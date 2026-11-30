"""Synology DSM connector — File Station over the DSM Web API.

Logs in once (SYNO.API.Auth, sid format), caches the session id, and transparently
re-authenticates when DSM reports the session gone (error 106 / 119).

Tools: `get_info`, `list_shares`, `list_files`, `search_files`, `dir_size`.

Options:
    url            http://198.51.100.10:5000
    username / password
    session_name   label DSM shows for the session (default: "Tectum Loom <name>")
    timeout        seconds (default 15)
    verify_tls     default true; set false for a self-signed https DSM
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

import httpx

from .base import Connector, ConnectorError, Probe, ToolSpec

log = logging.getLogger("tectum_loom.connectors.synology")

SESSION_GONE = {106, 119}


class SessionGone(Exception):
    pass


class SynologyConnector(Connector):
    kind = "synology"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.base = str(self.require("url")).rstrip("/")
        self.username = str(self.require("username"))
        self.password = str(self.require("password"))
        self.session_name = str(self.opt("session_name") or f"Tectum Loom {name}")
        self.timeout = float(self.opt("timeout", 15))
        self._sid: str | None = None
        self._client = httpx.AsyncClient(timeout=self.timeout, verify=bool(self.opt("verify_tls", True)),
                                         transport=options.get("_transport"))
        self._lock = asyncio.Lock()

    # ── lifecycle ────────────────────────────────────────────────────────

    async def open(self) -> None:
        await self._login()

    async def close(self) -> None:
        if self._sid:
            try:
                await self._client.get(f"{self.base}/webapi/auth.cgi", params={
                    "api": "SYNO.API.Auth", "version": 1, "method": "logout",
                    "session": self.session_name, "_sid": self._sid})
            except Exception:  # noqa: BLE001
                pass
        await self._client.aclose()

    # ── tools ────────────────────────────────────────────────────────────

    async def tools(self) -> list[ToolSpec]:
        path = {"type": "string", "description": "Folder path, e.g. /video or /homes/alice"}
        return [
            ToolSpec("get_info", f"DSM hostname and File Station capabilities ({self.base})"),
            ToolSpec("list_shares", f"List shared folders on {self.base}"),
            ToolSpec("list_files", f"List files and folders inside a path on {self.base}", {
                "type": "object",
                "properties": {"path": path, "limit": {"type": "integer", "default": 100}},
                "required": ["path"]}),
            ToolSpec("search_files", f"Search by filename pattern under a folder on {self.base}", {
                "type": "object",
                "properties": {"folder_path": path,
                               "pattern": {"type": "string", "description": "Filename pattern / keyword"},
                               "limit": {"type": "integer", "default": 50}},
                "required": ["folder_path", "pattern"]}),
            ToolSpec("dir_size", f"Recursive size of a folder on {self.base}", {
                "type": "object", "properties": {"path": path}, "required": ["path"]}),
        ]

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        handlers: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
            "get_info": self._info, "list_shares": self._shares, "list_files": self._list,
            "search_files": self._search, "dir_size": self._dir_size,
        }
        fn = handlers.get(tool)
        if fn is None:
            raise ConnectorError(f"unknown tool {tool!r}")
        return await self._with_session(fn, args)

    async def probe(self) -> Probe:
        t0 = time.monotonic()
        try:
            info = await self._with_session(self._info, {})
            ok = "hostname" in info
            return Probe(ok, (time.monotonic() - t0) * 1000, info.get("hostname", ""))
        except Exception as e:  # noqa: BLE001
            return Probe(False, -1, f"{type(e).__name__}: {e}")

    # ── DSM operations ───────────────────────────────────────────────────

    async def _info(self, _: dict[str, Any]) -> dict[str, Any]:
        return await self._api({"api": "SYNO.FileStation.Info", "version": 2, "method": "get"})

    async def _shares(self, _: dict[str, Any]) -> dict[str, Any]:
        return await self._api({"api": "SYNO.FileStation.List", "version": 2, "method": "list_share",
                                "additional": '["real_path","size","owner"]'})

    async def _list(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._api({"api": "SYNO.FileStation.List", "version": 2, "method": "list",
                                "folder_path": args["path"], "limit": int(args.get("limit", 100)),
                                "additional": '["size","time","type"]'})

    async def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        started = await self._api({"api": "SYNO.FileStation.Search", "version": 2, "method": "start",
                                   "folder_path": args["folder_path"], "pattern": args["pattern"]})
        task = started.get("taskid")
        if not task:
            return started
        try:
            for _ in range(15):
                await asyncio.sleep(1)
                page = await self._api({"api": "SYNO.FileStation.Search", "version": 2, "method": "list",
                                        "taskid": task, "limit": int(args.get("limit", 50))})
                if page.get("finished"):
                    return page
            return {"error": "search timed out", "taskid": task}
        finally:
            try:
                await self._api({"api": "SYNO.FileStation.Search", "version": 2, "method": "stop",
                                 "taskid": task})
            except Exception:  # noqa: BLE001
                pass

    async def _dir_size(self, args: dict[str, Any]) -> dict[str, Any]:
        started = await self._api({"api": "SYNO.FileStation.DirSize", "version": 2, "method": "start",
                                   "path": args["path"]})
        task = started.get("taskid")
        if not task:
            return started
        for _ in range(20):
            await asyncio.sleep(1)
            status = await self._api({"api": "SYNO.FileStation.DirSize", "version": 2,
                                      "method": "status", "taskid": task})
            if status.get("finished"):
                return status
        return {"error": "dir_size timed out", "taskid": task}

    # ── session plumbing ─────────────────────────────────────────────────

    async def _login(self) -> None:
        async with self._lock:
            r = await self._client.get(f"{self.base}/webapi/auth.cgi", params={
                "api": "SYNO.API.Auth", "version": 3, "method": "login",
                "account": self.username, "passwd": self.password,
                "session": self.session_name, "format": "sid"})
            r.raise_for_status()
            body = r.json()
            if not body.get("success"):
                code = (body.get("error") or {}).get("code")
                raise ConnectorError(f"DSM login failed (error {code}) for {self.username}@{self.base}")
            self._sid = body["data"]["sid"]
            log.info("[%s] DSM session established", self.name)

    async def _with_session(self, fn: Callable[[dict[str, Any]], Awaitable[Any]], args: dict[str, Any]) -> Any:
        if not self._sid:
            await self._login()
        try:
            return await fn(args)
        except SessionGone:
            log.info("[%s] DSM session expired — logging in again", self.name)
            self._sid = None
            await self._login()
            return await fn(args)

    async def _api(self, params: dict[str, Any]) -> dict[str, Any]:
        r = await self._client.get(f"{self.base}/webapi/entry.cgi", params={**params, "_sid": self._sid})
        r.raise_for_status()
        body = r.json()
        if not body.get("success"):
            code = (body.get("error") or {}).get("code", 0)
            if code in SESSION_GONE:
                raise SessionGone(code)
            raise ConnectorError(f"DSM API error {code} for {params.get('api')}.{params.get('method')}")
        return body.get("data") or {}
