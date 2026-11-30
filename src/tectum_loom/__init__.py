"""Tectum Loom — the Tectum platform's tool gateway.

One MCP endpoint in front of every backend you run: peer MCP servers, REST and
OpenAPI services, an LLM runtime, SSH hosts, Synology DSM, and a syslog intake.
Every backend is a *connector* declared in `loom.yaml`; every tool it exposes is
surfaced through Loom as `<namespace>__<tool>`.
"""

__version__ = "1.1.0"
__all__ = ["__version__"]
