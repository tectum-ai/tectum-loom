"""OpenAPI connector — fetch a spec, get tools.

Every operation in an OpenAPI 3.x document becomes a tool named after its
`operationId` (snake_cased) or `<method>_<path>` when it has none. Path and query
parameters plus the JSON request-body properties form the argument schema.

Options:
    spec_url     where to GET the spec (JSON)
    base_url     override the spec's servers[0].url
    headers / auth_header + auth_key
    timeout      per-call seconds (default 30)
    include      optional list of glob patterns; only matching tool names register
"""

from __future__ import annotations

import fnmatch
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .base import Connector, ConnectorError, Probe, ToolSpec

log = logging.getLogger("tectum_loom.connectors.openapi")

_METHODS = ("get", "post", "put", "patch", "delete")


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    s = re.sub(r"[^A-Za-z0-9_]+", "_", s)
    return re.sub(r"_+", "_", s).strip("_").lower()


@dataclass
class Operation:
    tool: str
    method: str
    path: str
    path_params: list[str] = field(default_factory=list)
    query_params: list[str] = field(default_factory=list)
    body_fields: list[str] = field(default_factory=list)


def parse_spec(spec: dict[str, Any]) -> tuple[list[Operation], list[ToolSpec]]:
    ops: list[Operation] = []
    tools: list[ToolSpec] = []
    for path, item in (spec.get("paths") or {}).items():
        shared = item.get("parameters") or []
        for method in _METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            op_id = op.get("operationId") or f"{method}_{path.strip('/').replace('/', '_') or 'root'}"
            tool = snake(op_id)
            params = shared + (op.get("parameters") or [])
            props: dict[str, Any] = {}
            required: list[str] = []
            path_params, query_params = [], []
            for p in params:
                pname, where = p.get("name"), p.get("in")
                if not pname:
                    continue
                schema = dict(p.get("schema") or {"type": "string"})
                if p.get("description"):
                    schema["description"] = p["description"]
                props[pname] = schema
                if p.get("required") or where == "path":
                    required.append(pname)
                (path_params if where == "path" else query_params).append(pname)
            body_fields: list[str] = []
            body = ((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}
            bschema = body.get("schema") or {}
            for bname, bdef in (bschema.get("properties") or {}).items():
                props[bname] = bdef
                body_fields.append(bname)
            required.extend(b for b in bschema.get("required") or [] if b in body_fields)
            ops.append(Operation(tool, method.upper(), path, path_params, query_params, body_fields))
            tools.append(ToolSpec(
                name=tool,
                description=op.get("summary") or op.get("description") or op_id,
                schema={"type": "object", "properties": props, "required": sorted(set(required))},
                read_only=method == "get",
            ))
    return ops, tools


class OpenAPIConnector(Connector):
    kind = "openapi"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.spec_url = str(self.require("spec_url"))
        self.base = str(self.opt("base_url", "")).rstrip("/")
        self.timeout = float(self.opt("timeout", 30))
        self._include = [str(p) for p in (self.opt("include") or [])]
        headers = {str(k): str(v) for k, v in (self.opt("headers") or {}).items()}
        if self.opt("auth_header") and self.opt("auth_key"):
            headers[str(self.opt("auth_header"))] = str(self.opt("auth_key"))
        self._client = httpx.AsyncClient(timeout=self.timeout, headers=headers,
                                         transport=options.get("_transport"))
        self._ops: dict[str, Operation] = {}
        self._tools: list[ToolSpec] = []

    async def open(self) -> None:
        r = await self._client.get(self.spec_url, timeout=15)
        r.raise_for_status()
        spec = r.json()
        if not self.base:
            servers = spec.get("servers") or []
            self.base = str(servers[0].get("url", "")).rstrip("/") if servers else ""
        if not self.base:
            self.base = self.spec_url.rsplit("/", 1)[0]
        ops, tools = parse_spec(spec)
        if self._include:
            keep = {t.name for t in tools if any(fnmatch.fnmatch(t.name, g) for g in self._include)}
            ops = [o for o in ops if o.tool in keep]
            tools = [t for t in tools if t.name in keep]
        self._ops = {o.tool: o for o in ops}
        self._tools = tools
        log.info("[%s] %d tools generated from %s", self.name, len(tools), self.spec_url)

    async def close(self) -> None:
        await self._client.aclose()

    async def tools(self) -> list[ToolSpec]:
        return self._tools

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        op = self._ops.get(tool)
        if op is None:
            raise ConnectorError(f"unknown tool {tool!r}")
        args = dict(args)
        path = op.path
        for p in op.path_params:
            if p not in args:
                raise ConnectorError(f"missing path argument {p!r}")
            path = path.replace("{" + p + "}", str(args.pop(p)))
        query = {k: args.pop(k) for k in op.query_params if k in args}
        body = {k: v for k, v in args.items() if k in op.body_fields} or None
        r = await self._client.request(op.method, self.base + path, params=query or None, json=body)
        if r.status_code >= 400:
            raise ConnectorError(f"{op.method} {path} → HTTP {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    async def probe(self) -> Probe:
        t0 = time.monotonic()
        try:
            r = await self._client.get(self.spec_url, timeout=5)
            return Probe(r.status_code == 200, (time.monotonic() - t0) * 1000,
                         f"{len(self._tools)} tools")
        except Exception as e:  # noqa: BLE001
            return Probe(False, -1, f"{type(e).__name__}: {e}")
