"""REST connector — endpoints declared in loom.yaml become tools.

    - name: searxng
      namespace: search
      connector: rest
      url: http://192.0.2.20:8888
      tools:
        - name: search
          description: Search the web privately via SearXNG
          method: GET
          path: /search
          params: {q: "{query}", format: json}
          args:
            query: {type: string, description: Search query}

`{arg}` placeholders are filled from the call arguments in `path`, `params`, `body`
and `headers`. An argument with a `default` is optional; the rest are required.
"""

from __future__ import annotations

import logging
import string
import time
from typing import Any

import httpx

from .base import Connector, ConnectorError, Probe, ToolSpec

log = logging.getLogger("tectum_loom.connectors.rest")

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


class _Safe(dict):
    """format_map helper that reports which placeholder was missing."""
    def __missing__(self, key: str) -> str:
        raise ConnectorError(f"missing argument {key!r}")


def fill(template: Any, args: dict[str, Any]) -> Any:
    """Substitute {placeholders} in strings, recursing into lists and dicts."""
    if isinstance(template, str):
        # A bare "{x}" template returns the raw value so numbers/booleans survive.
        fields = [f for _, f, _, _ in string.Formatter().parse(template) if f]
        if len(fields) == 1 and template == "{" + fields[0] + "}":
            return _Safe(args)[fields[0]]
        return template.format_map(_Safe(args))
    if isinstance(template, dict):
        return {k: fill(v, args) for k, v in template.items()}
    if isinstance(template, list):
        return [fill(v, args) for v in template]
    return template


def schema_for(arg_defs: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {}
    required: list[str] = []
    for name, d in (arg_defs or {}).items():
        d = dict(d) if isinstance(d, dict) else {"type": str(d or "string")}
        d.setdefault("type", "string")
        props[name] = d
        if "default" not in d:
            required.append(name)
    return {"type": "object", "properties": props, "required": required}


class RESTConnector(Connector):
    kind = "rest"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.base = str(self.require("url")).rstrip("/")
        self.timeout = float(self.opt("timeout", 30))
        self._defs = {t["name"]: t for t in (self.opt("tools") or []) if "name" in t}
        headers = {"Accept": "application/json"}
        headers.update({str(k): str(v) for k, v in (self.opt("headers") or {}).items()})
        if self.opt("auth_header") and self.opt("auth_key"):
            headers[str(self.opt("auth_header"))] = str(self.opt("auth_key"))
        self._client = httpx.AsyncClient(timeout=self.timeout, headers=headers,
                                         transport=options.get("_transport"))

    async def close(self) -> None:
        await self._client.aclose()

    async def tools(self) -> list[ToolSpec]:
        out = []
        for name, d in self._defs.items():
            method = str(d.get("method", "GET")).upper()
            out.append(ToolSpec(
                name=name,
                description=d.get("description") or f"{method} {d.get('path', '/')}",
                schema=schema_for(d.get("args") or {}),
                read_only=method not in _MUTATING,
            ))
        return out

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        d = self._defs.get(tool)
        if d is None:
            raise ConnectorError(f"unknown tool {tool!r}")
        # apply defaults so optional placeholders resolve
        merged = {k: v.get("default") for k, v in (d.get("args") or {}).items()
                  if isinstance(v, dict) and "default" in v}
        merged.update(args)

        method = str(d.get("method", "GET")).upper()
        path = fill(str(d.get("path", "/")), merged)
        params = fill(d.get("params") or {}, merged)
        body = fill(d.get("body"), merged) if d.get("body") is not None else None
        headers = fill(d.get("headers") or {}, merged)

        r = await self._client.request(method, self.base + path, params=params or None,
                                       json=body, headers=headers or None)
        if r.status_code >= 400:
            raise ConnectorError(f"{method} {path} → HTTP {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    async def probe(self) -> Probe:
        t0 = time.monotonic()
        try:
            r = await self._client.get(self.base + str(self.opt("health_path", "/")), timeout=5)
            return Probe(r.status_code < 500, (time.monotonic() - t0) * 1000, f"HTTP {r.status_code}")
        except Exception as e:  # noqa: BLE001
            return Probe(False, -1, f"{type(e).__name__}: {e}")
