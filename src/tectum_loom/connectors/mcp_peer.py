"""Peer MCP connector — proxies another MCP server over streamable HTTP.

This is how "point Loom at someone else's running MCP" works (plan §6, proxy mode).
The upstream sees ordinary MCP traffic: Loom performs the `initialize` handshake,
keeps the `Mcp-Session-Id` it hands back, enumerates `tools/list`, and forwards
`tools/call` verbatim. Responses may arrive as plain JSON or as a text/event-stream
body — both are handled. A session that the upstream forgets (404/400) is
re-established once and the call retried.

Options:
    url            base URL of the peer, e.g. http://192.0.2.20:8100
    path           MCP path (default /mcp)
    health_path    GET path for probes (default /health; falls back to a tools/list)
    headers        extra headers, e.g. {X-API-KEY: ${PEER_KEY}}
    auth_header / auth_key   single-header shorthand for the above
    timeout        per-call seconds (default 60)
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from .base import Connector, ConnectorError, Probe, ToolSpec

log = logging.getLogger("tectum_loom.connectors.mcp_peer")

PROTOCOL_VERSION = "2025-06-18"
_ACCEPT = "application/json, text/event-stream"


def parse_rpc_body(content_type: str, body: str) -> dict[str, Any]:
    """Return the JSON-RPC response object from a JSON or SSE body."""
    if "text/event-stream" in content_type:
        last: dict[str, Any] | None = None
        for chunk in body.replace("\r\n", "\n").split("\n\n"):
            data_lines = [ln[5:].lstrip() for ln in chunk.split("\n") if ln.startswith("data:")]
            if not data_lines:
                continue
            try:
                msg = json.loads("\n".join(data_lines))
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and ("result" in msg or "error" in msg):
                last = msg
        if last is None:
            raise ConnectorError("peer returned an event stream without a JSON-RPC response")
        return last
    if not body.strip():
        return {}
    msg = json.loads(body)
    if not isinstance(msg, dict):
        raise ConnectorError("peer returned a non-object JSON-RPC response")
    return msg


def unwrap_tool_result(result: dict[str, Any]) -> Any:
    """Collapse an MCP tools/call result into what the caller most likely wants."""
    if result.get("isError"):
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        raise ConnectorError("\n".join(texts) or "peer reported a tool error")
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    content = result.get("content")
    if isinstance(content, list) and content:
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        if len(texts) == len(content):
            joined = "\n".join(texts)
            try:
                return json.loads(joined)
            except (json.JSONDecodeError, ValueError):
                return joined
        return content
    return result


class MCPPeerConnector(Connector):
    kind = "mcp_peer"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.base = str(self.require("url")).rstrip("/")
        self.endpoint = self.base + str(self.opt("path", "/mcp"))
        self.health_path = self.opt("health_path", "/health")
        self.timeout = float(self.opt("timeout", 60))
        headers = {str(k): str(v) for k, v in (self.opt("headers") or {}).items()}
        if self.opt("auth_header") and self.opt("auth_key"):
            headers[str(self.opt("auth_header"))] = str(self.opt("auth_key"))
        self._headers = headers
        self._session_id: str | None = None
        self._tools: list[ToolSpec] = []
        self._next_id = 1
        self._client = httpx.AsyncClient(timeout=self.timeout, headers=headers,
                                         transport=options.get("_transport"))

    # ── lifecycle ────────────────────────────────────────────────────────

    async def open(self) -> None:
        await self._handshake()
        self._tools = await self._discover()
        log.info("[%s] %d tools from %s", self.name, len(self._tools), self.endpoint)

    async def close(self) -> None:
        if self._session_id:
            try:
                await self._client.delete(self.endpoint, headers={"Mcp-Session-Id": self._session_id})
            except Exception:  # noqa: BLE001
                pass
        await self._client.aclose()

    async def tools(self) -> list[ToolSpec]:
        return self._tools

    # ── calls ────────────────────────────────────────────────────────────

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        resp = await self._rpc("tools/call", {"name": tool, "arguments": args})
        return unwrap_tool_result(resp.get("result") or {})

    async def probe(self) -> Probe:
        t0 = time.monotonic()
        try:
            if self.health_path:
                r = await self._client.get(self.base + self.health_path, timeout=5)
                if r.status_code < 400:
                    return Probe(True, (time.monotonic() - t0) * 1000)
            await self._rpc("tools/list", {}, timeout=5)
            return Probe(True, (time.monotonic() - t0) * 1000, "tools/list ok")
        except Exception as e:  # noqa: BLE001
            return Probe(False, -1, f"{type(e).__name__}: {e}")

    # ── protocol ─────────────────────────────────────────────────────────

    def _rid(self) -> int:
        rid, self._next_id = self._next_id, self._next_id + 1
        return rid

    async def _post(self, payload: dict[str, Any], timeout: float | None = None) -> httpx.Response:
        headers = {"Content-Type": "application/json", "Accept": _ACCEPT,
                   "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return await self._client.post(self.endpoint, json=payload, headers=headers,
                                       timeout=timeout or self.timeout)

    async def _handshake(self) -> None:
        self._session_id = None
        init = {"jsonrpc": "2.0", "id": self._rid(), "method": "initialize", "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "tectum-loom", "version": "1"},
        }}
        r = await self._post(init, timeout=15)
        r.raise_for_status()
        msg = parse_rpc_body(r.headers.get("content-type", ""), r.text)
        if "error" in msg:
            raise ConnectorError(f"initialize rejected: {msg['error']}")
        self._session_id = r.headers.get("mcp-session-id") or None
        # Servers that skip the session header still expect the initialized notification.
        notify = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        try:
            await self._post(notify, timeout=15)
        except httpx.HTTPError as e:
            log.debug("[%s] initialized notification: %s", self.name, e)

    async def _rpc(self, method: str, params: dict[str, Any], timeout: float | None = None,
                   _retry: bool = True) -> dict[str, Any]:
        if self._session_id is None and method != "initialize":
            await self._handshake()
        payload = {"jsonrpc": "2.0", "id": self._rid(), "method": method, "params": params}
        r = await self._post(payload, timeout)
        if r.status_code in (400, 404) and _retry:
            # session expired or server restarted — re-initialise once
            log.info("[%s] session lost (%s) — re-initialising", self.name, r.status_code)
            await self._handshake()
            return await self._rpc(method, params, timeout, _retry=False)
        r.raise_for_status()
        msg = parse_rpc_body(r.headers.get("content-type", ""), r.text)
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message", err) if isinstance(err, dict) else err
            raise ConnectorError(f"{self.name}: {detail}")
        return msg

    async def _discover(self) -> list[ToolSpec]:
        found: list[ToolSpec] = []
        cursor: str | None = None
        while True:
            params = {"cursor": cursor} if cursor else {}
            msg = await self._rpc("tools/list", params, timeout=15)
            result = msg.get("result") or {}
            for t in result.get("tools", []):
                ann = t.get("annotations") or {}
                found.append(ToolSpec(
                    name=t["name"],
                    description=t.get("description", ""),
                    schema=t.get("inputSchema") or {"type": "object", "properties": {}},
                    read_only=bool(ann.get("readOnlyHint", False)),
                ))
            cursor = result.get("nextCursor")
            if not cursor:
                return found
