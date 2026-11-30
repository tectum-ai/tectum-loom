"""MCP server assembly — every registry tool becomes a typed FastMCP tool.

Each tool gets a real keyword-only signature built from its JSON Schema (so MCP
clients see proper argument names and types, not a `kwargs` blob) plus an optional
`agent_key` argument. The credential for a call is resolved in this order:

    1. `agent_key` argument on the call
    2. `Authorization: Bearer <key>` on the HTTP request
    3. nothing — allowed only when `gateway.auth.allow_anonymous` is true

A `Cf-Access-Jwt-Assertion` header takes precedence over all three: when one is
present and Access verification is configured, it alone decides identity, and an
invalid assertion fails the call outright. See `access.py` and `guards.Guards.run`.

Tool names keep the `<namespace>__<tool>` convention.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import __version__
from .config import GatewaySettings
from .connectors.base import ToolSpec
from .guards import Guards
from .registry import Registry

log = logging.getLogger("tectum_loom.gateway")

_JSON_TYPES: dict[str, Any] = {
    "string": str, "integer": int, "number": float, "boolean": bool,
    "array": list, "object": dict, "null": type(None),
}


def python_type(prop: Any) -> Any:
    """Best-effort Python annotation for a JSON Schema property."""
    if not isinstance(prop, dict):
        return Any
    t = prop.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    if t is None and "enum" in prop:
        return str
    return _JSON_TYPES.get(t, Any)


def bearer_from(ctx: Context | None) -> str:
    """Pull a Bearer token off the underlying HTTP request, if there is one."""
    try:
        request = ctx.request_context.request  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — no request context on stdio
        return ""
    if request is None:
        return ""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def access_token_from(ctx: Context | None) -> str:
    """Pull the Cloudflare Access assertion off the HTTP request, if there is one."""
    try:
        request = ctx.request_context.request  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — no request context on stdio
        return ""
    if request is None:
        return ""
    return request.headers.get("cf-access-jwt-assertion", "").strip()


def build_signature(spec: ToolSpec) -> tuple[inspect.Signature, dict[str, Any]]:
    props = (spec.schema or {}).get("properties") or {}
    required = set((spec.schema or {}).get("required") or [])
    params = [inspect.Parameter("agent_key", inspect.Parameter.KEYWORD_ONLY, default="", annotation=str)]
    annotations: dict[str, Any] = {"agent_key": str, "return": Any}
    for arg, prop in props.items():
        if arg in ("agent_key", "ctx"):
            continue
        ann = python_type(prop)
        if arg in required:
            default = inspect.Parameter.empty
        else:
            default = prop.get("default") if isinstance(prop, dict) else None
            ann = ann | None if ann is not Any else Any  # type: ignore[operator]
        params.append(inspect.Parameter(arg, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=ann))
        annotations[arg] = ann
    params.append(inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Context))
    annotations["ctx"] = Context
    return inspect.Signature(params), annotations


def attach_tool(server: FastMCP, spec: ToolSpec, registry: Registry, guards: Guards) -> None:
    signature, annotations = build_signature(spec)
    description = f"[{spec.namespace}] {spec.description}".strip()
    connector = registry.connector(spec.namespace)

    async def tool_fn(**kwargs: Any) -> Any:
        ctx = kwargs.pop("ctx", None)
        credential = str(kwargs.pop("agent_key", "") or "") or bearer_from(ctx)
        args = {k: v for k, v in kwargs.items() if v is not None}
        return await guards.run(spec.namespace, spec.name, args, credential,
                                connector.invoke, access_token=access_token_from(ctx))

    tool_fn.__signature__ = signature  # type: ignore[attr-defined]
    tool_fn.__annotations__ = annotations
    tool_fn.__name__ = spec.qualified
    tool_fn.__doc__ = description
    server.tool(
        name=spec.qualified,
        description=description,
        annotations=ToolAnnotations(readOnlyHint=spec.read_only, destructiveHint=not spec.read_only),
    )(tool_fn)


def build(settings: GatewaySettings, registry: Registry, guards: Guards) -> FastMCP:
    server = FastMCP(
        settings.name,
        instructions=f"{settings.name} {__version__} — tools are named <namespace>__<tool>. "
                     "Pass `agent_key` on each call unless your client sends a Bearer token.",
        host=settings.host,
        port=settings.port,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=settings.allowed_origins,
        ),
    )
    for spec in registry.tools:
        attach_tool(server, spec, registry, guards)
    log.info("%d tools across %d namespaces registered", len(registry.tools), len(registry.namespaces))
    return server
