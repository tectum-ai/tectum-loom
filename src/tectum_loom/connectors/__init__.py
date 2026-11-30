"""Connector types available to `loom.yaml`'s `connector:` key."""

from __future__ import annotations

from .base import Connector, ConnectorError, Probe, ToolSpec
from .mcp_peer import MCPPeerConnector
from .ollama import OllamaConnector
from .openapi import OpenAPIConnector
from .rest import RESTConnector
from .ssh import SSHConnector
from .synology import SynologyConnector
from .syslog import SyslogConnector

CONNECTORS: dict[str, type[Connector]] = {
    "mcp_peer": MCPPeerConnector,
    "rest": RESTConnector,
    "openapi": OpenAPIConnector,
    "ollama": OllamaConnector,
    "ssh": SSHConnector,
    "synology": SynologyConnector,
    "syslog": SyslogConnector,
}

__all__ = ["CONNECTORS", "Connector", "ConnectorError", "Probe", "ToolSpec"]
