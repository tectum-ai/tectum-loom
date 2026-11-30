"""Connector contract.

A connector adapts one backend protocol into a list of tools. The registry opens it
once at boot, asks it for its tools, and later routes calls to it by namespace. The
connector never sees auth, rate limiting, metrics or heartbeats — Loom's guards wrap
every call transparently.

Implement `tools()`, `invoke()` and `probe()`; override `open()`/`close()` when the
backend needs a persistent session.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

# Namespace and tool are joined with a double underscore: `unifi__list_devices`.
SEP = "__"

EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


@dataclass
class ToolSpec:
    """One tool a connector exposes. `schema` is JSON Schema for the arguments."""
    name: str
    description: str
    schema: dict[str, Any] = field(default_factory=lambda: dict(EMPTY_SCHEMA))
    read_only: bool = True
    namespace: str = ""  # stamped by the registry

    @property
    def qualified(self) -> str:
        return f"{self.namespace}{SEP}{self.name}" if self.namespace else self.name


@dataclass
class Probe:
    """Result of a liveness check."""
    ok: bool
    latency_ms: float = 0.0
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "latency_ms": round(self.latency_ms, 1), "detail": self.detail}


class ConnectorError(Exception):
    """A backend-side failure with a message the calling agent can act on."""


class Connector(ABC):
    """Base class for every backend adapter."""

    kind: str = "base"

    def __init__(self, name: str, options: dict[str, Any]):
        self.name = name
        self.options = options

    async def open(self) -> None:
        """Establish sessions / fetch specs. Failure here must not abort boot."""

    @abstractmethod
    async def tools(self) -> list[ToolSpec]:
        """Every tool this connector currently exposes."""

    @abstractmethod
    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        """Run one tool; return something JSON-serialisable (or text)."""

    @abstractmethod
    async def probe(self) -> Probe:
        """Cheap liveness check for /status and heartbeats."""

    async def close(self) -> None:
        """Tear down sessions on shutdown."""

    def opt(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)

    def require(self, key: str) -> Any:
        try:
            return self.options[key]
        except KeyError:
            raise ConnectorError(f"connector {self.name!r} ({self.kind}) needs `{key}:` in loom.yaml")


def split_qualified(qualified: str) -> tuple[str, str]:
    ns, _, tool = qualified.partition(SEP)
    return ns, tool
