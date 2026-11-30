"""Syslog connector — UDP intake with an in-memory event buffer.

Accepts RFC 5424 and RFC 3164 datagrams, normalises them, keeps the last N in a
ring buffer, and can forward each event as JSON to an HTTP endpoint (Tectum Sense
or any HTTP intake that accepts JSON events).

Tools: `recent_events`, `search_events`, `stats`.

Options:
    listen_host   default 0.0.0.0
    listen_port   default 5140
    keep          ring size (default 2000)
    forward_to    optional URL to POST every event to
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter, deque
from datetime import datetime, timezone
from typing import Any

import httpx

from .base import Connector, ConnectorError, Probe, ToolSpec

log = logging.getLogger("tectum_loom.connectors.syslog")

SEVERITY = ["emergency", "alert", "critical", "error", "warning", "notice", "informational", "debug"]
FACILITY = ["kern", "user", "mail", "daemon", "auth", "syslog", "lpr", "news", "uucp", "cron",
            "authpriv", "ftp", "ntp", "audit", "alert", "clock"] + [f"local{i}" for i in range(8)]

_PRI = re.compile(r"^<(\d{1,3})>")
_RFC5424 = re.compile(r"^(\d)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(?:(-|\[.*?\])\s*)?(.*)$", re.S)
_RFC3164 = re.compile(r"^([A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+(\S+)\s+([^:\s]+):\s*(.*)$", re.S)


def decode(raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").strip()
    now = datetime.now(timezone.utc).isoformat()
    event: dict[str, Any] = {"format": "raw", "message": text, "raw": text, "received_at": now}

    m = _PRI.match(text)
    if not m:
        return event
    pri = int(m.group(1))
    fac, sev = pri >> 3, pri & 7
    event.update(facility=FACILITY[fac] if fac < len(FACILITY) else str(fac), severity=SEVERITY[sev])
    rest = text[m.end():]

    m5 = _RFC5424.match(rest)
    if m5 and m5.group(1) == "1":
        event.update(format="rfc5424", timestamp=m5.group(2), hostname=m5.group(3), app=m5.group(4),
                     pid=m5.group(5), msgid=m5.group(6), message=m5.group(8).strip())
        return event
    m3 = _RFC3164.match(rest)
    if m3:
        event.update(format="rfc3164", timestamp=m3.group(1), hostname=m3.group(2), app=m3.group(3),
                     message=m3.group(4).strip())
        return event
    event.update(format="pri-only", message=rest.strip())
    return event


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, sink: "SyslogConnector"):
        self._sink = sink

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        event = decode(data)
        event["source_ip"] = addr[0]
        self._sink.accept(event)


class SyslogConnector(Connector):
    kind = "syslog"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.host = str(self.opt("listen_host", "0.0.0.0"))
        self.port = int(self.opt("listen_port", 5140))
        self.forward_to = self.opt("forward_to")
        self._events: deque[dict[str, Any]] = deque(maxlen=int(self.opt("keep", 2000)))
        self._transport: asyncio.DatagramTransport | None = None
        self._client = httpx.AsyncClient(timeout=5, transport=options.get("_transport"))
        self._received = 0
        self._forward_failures = 0

    async def open(self) -> None:
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _Protocol(self), local_addr=(self.host, self.port))
        log.info("[%s] listening on udp://%s:%d", self.name, self.host, self.port)

    async def close(self) -> None:
        if self._transport:
            self._transport.close()
            self._transport = None
        await self._client.aclose()

    def accept(self, event: dict[str, Any]) -> None:
        self._events.append(event)
        self._received += 1
        if self.forward_to:
            asyncio.get_running_loop().create_task(self._forward(event))

    async def _forward(self, event: dict[str, Any]) -> None:
        try:
            await self._client.post(str(self.forward_to), json=event)
        except Exception as e:  # noqa: BLE001
            self._forward_failures += 1
            log.debug("[%s] forward failed: %s", self.name, e)

    async def tools(self) -> list[ToolSpec]:
        sev = {"type": "string", "description": "Filter by severity (error, warning, ...)"}
        return [
            ToolSpec("recent_events", "Most recent syslog events", {
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 50}, "severity": sev}}),
            ToolSpec("search_events", "Search buffered syslog events by keyword, host or severity", {
                "type": "object",
                "properties": {"query": {"type": "string"}, "hostname": {"type": "string"},
                               "severity": sev, "limit": {"type": "integer", "default": 50}}}),
            ToolSpec("stats", "Counts by severity and source host"),
        ]

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        events = list(self._events)
        if tool == "recent_events":
            sev = args.get("severity")
            if sev:
                events = [e for e in events if e.get("severity") == sev]
            return events[-int(args.get("limit", 50)):]
        if tool == "search_events":
            q = str(args.get("query") or "").lower()
            host = str(args.get("hostname") or "").lower()
            sev = str(args.get("severity") or "").lower()
            limit = int(args.get("limit", 50))
            hits = []
            for e in reversed(events):
                if host and host not in str(e.get("hostname", "")).lower():
                    continue
                if sev and e.get("severity") != sev:
                    continue
                if q and q not in str(e.get("message", "")).lower():
                    continue
                hits.append(e)
                if len(hits) >= limit:
                    break
            return hits
        if tool == "stats":
            return {"buffered": len(events), "received_total": self._received,
                    "forward_failures": self._forward_failures,
                    "by_severity": dict(Counter(e.get("severity", "unknown") for e in events)),
                    "by_host": dict(Counter(e.get("hostname", "unknown") for e in events).most_common(20))}
        raise ConnectorError(f"unknown tool {tool!r}")

    async def probe(self) -> Probe:
        return Probe(self._transport is not None, 0.0,
                     f"udp:{self.port} buffered={len(self._events)} total={self._received}")
