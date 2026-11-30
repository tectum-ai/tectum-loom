"""The loom.yaml schema: one description of every setting Loom understands.

`config.parse` turns a document into typed settings and enforces the semantic rules
(a real master key, unique namespaces, `${VAR}` references that resolve). This module
describes the *shape*: which keys exist, what type each holds, and the allowed range or
choices. `loom config check` reports a document against it, and `loom config set`
uses it to coerce and validate a value before anything is written.

Unknown keys are reported as warnings, never errors, and are never removed: a newer
Loom, or a tinkerer's own annotations, may put them there.

Values are checked *after* `${VAR}` expansion, so `port: ${LOOM_PORT:-9000}` is checked
as the number it becomes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .connectors import CONNECTORS

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True)
class Field:
    kind: str                      # str | int | float | bool | list | map | keys
    help: str
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    item: str = ""                 # element kind for lists ("str")
    secret: bool = False           # must be a ${VAR} reference, never a literal


# Dotted paths under the document root. `gateway.auth.keys` is a list of mappings
# described by SCOPED_KEY_FIELDS.
GATEWAY_FIELDS: dict[str, Field] = {
    "gateway.name": Field("str", "display name, also the MCP server name"),
    "gateway.host": Field("str", "bind address: 127.0.0.1 (this machine) or 0.0.0.0 (the network)"),
    "gateway.port": Field("int", "MCP port (streamable HTTP, /mcp)", minimum=1, maximum=65535),
    "gateway.status_port": Field("int", "status sidecar port (/health /status /metrics)",
                                 minimum=1, maximum=65535),
    "gateway.log_level": Field("str", "log verbosity", choices=LOG_LEVELS),
    "gateway.auth.key": Field("str", "master key reference, normally ${LOOM_AUTH_KEY}", secret=True),
    "gateway.auth.allow_anonymous": Field("bool", "admit calls that carry no key"),
    "gateway.auth.default_caller": Field("str", "label for keyless calls in logs and metrics"),
    "gateway.auth.keys": Field("keys", "scoped keys: [{key: ${VAR}, label, namespaces}]"),
    "gateway.access.team_domain": Field("str", "Cloudflare Access team domain (empty = off)"),
    "gateway.access.audience": Field("str", "Cloudflare Access application AUD (empty = off)"),
    "gateway.access.allowed_identities": Field("list", "emails / service-token common_names",
                                               item="str"),
    "gateway.rate_limit_rpm": Field("int", "calls per minute per caller and namespace", minimum=1),
    "gateway.circuit_breaker.failure_threshold": Field("int", "failures before a namespace opens",
                                                       minimum=1),
    "gateway.circuit_breaker.reset_after_s": Field("float", "seconds before a half-open probe",
                                                   minimum=0),
    "gateway.allowed_hosts": Field("list", "accepted Host headers (DNS-rebinding protection)",
                                   item="str"),
    "gateway.allowed_origins": Field("list", "accepted Origin headers", item="str"),
    "gateway.heartbeat.url": Field("str", "Uptime Kuma URL (heartbeats off when empty)"),
    "gateway.heartbeat.username": Field("str", "Uptime Kuma user"),
    "gateway.heartbeat.password": Field("str", "Uptime Kuma password reference", secret=True),
    "gateway.heartbeat.group": Field("str", "Uptime Kuma monitor group"),
    "gateway.heartbeat.interval_s": Field("int", "seconds between heartbeats", minimum=5),
    "gateway.heartbeat.tokens_file": Field("str", "where push tokens are kept"),
}
# Mapping nodes that only group other fields.
GROUPS = {"gateway", "gateway.auth", "gateway.access", "gateway.circuit_breaker",
          "gateway.heartbeat"}
# Older spellings config.parse still reads.
LEGACY_GATEWAY_KEYS = {"gateway.auth_key", "gateway.metrics_port", "gateway.public_url",
                       "gateway.circuit_breaker_threshold", "gateway.circuit_breaker_reset_s"}

SCOPED_KEY_FIELDS: dict[str, Field] = {
    "key": Field("str", "${VAR} holding the key", secret=True),
    "label": Field("str", "name shown in logs and metrics"),
    "namespaces": Field("list", "namespaces the key may call, or ['*'] for all", item="str"),
}

SERVICE_FIELDS: dict[str, Field] = {
    "name": Field("str", "unique service name"),
    "namespace": Field("str", "tool prefix: [A-Za-z0-9_]+, unique"),
    "connector": Field("str", "connector type", choices=tuple(sorted(CONNECTORS))),
    "enabled": Field("bool", "false keeps the service configured but off"),
}
# Connector options are each connector's own business (see its docstring); the ones
# whose type matters for safety are checked here.
SERVICE_OPTION_FIELDS: dict[str, Field] = {
    "timeout": Field("float", "per-call seconds", minimum=0),
    "port": Field("int", "port", minimum=1, maximum=65535),
    "allowed_commands": Field("list", "ssh: whole-command regexes", item="str"),
    "readable_paths": Field("list", "ssh: prefixes file readers may open", item="str"),
    "insecure_skip_host_key": Field("bool", "ssh: turn host-key verification OFF"),
    "docker_sudo": Field("bool", "ssh: prefix docker shortcuts with sudo"),
    "password": Field("str", "password reference", secret=True),
}


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


# ── value checks ─────────────────────────────────────────────────────────────

_BOOL_STRINGS = {"true": True, "yes": True, "on": True, "1": True,
                 "false": False, "no": False, "off": False, "0": False}


def coerce(spec: Field, value: Any, where: str) -> Any:
    """Return `value` as the field's type, or raise ValueError naming `where`."""
    if spec.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in _BOOL_STRINGS:
            return _BOOL_STRINGS[value.strip().lower()]
        raise ValueError(f"{where} must be true or false")
    if spec.kind in ("int", "float"):
        if isinstance(value, bool):
            raise ValueError(f"{where} must be a number")
        try:
            num: float = int(value) if spec.kind == "int" else float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{where} must be {'an integer' if spec.kind == 'int' else 'a number'}") from None
        if spec.kind == "int" and isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{where} must be an integer")
        if spec.minimum is not None and num < spec.minimum:
            raise ValueError(f"{where} must be at least {spec.minimum:g}")
        if spec.maximum is not None and num > spec.maximum:
            raise ValueError(f"{where} must be at most {spec.maximum:g}")
        return num
    if spec.kind == "str":
        if isinstance(value, (dict, list)):
            raise ValueError(f"{where} must be a string")
        text = "" if value is None else str(value)
        if spec.choices and text.upper() not in spec.choices and text not in spec.choices:
            raise ValueError(f"{where} must be one of {', '.join(spec.choices)}")
        return text
    if spec.kind == "list":
        if not isinstance(value, list):
            raise ValueError(f"{where} must be a list, e.g. [a, b]")
        if spec.item == "str" and any(isinstance(v, (dict, list)) for v in value):
            raise ValueError(f"{where} must be a list of strings")
        return value
    if spec.kind == "keys":
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            raise ValueError(f"{where} must be a list of {{key, label, namespaces}} mappings")
        return value
    return value


def is_env_ref(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith("${") and value.strip().endswith("}")


def check_secret(spec: Field, raw: Any, where: str, report: Report) -> None:
    """Secrets belong in .env: the YAML should hold a ${VAR} reference, not the value."""
    if spec.secret and raw not in (None, "") and not is_env_ref(raw):
        report.errors.append(f"{where} holds a literal value; secrets go in .env — "
                             f"reference them as ${{NAME}} (loom config set NAME --generate)")


# ── document check ───────────────────────────────────────────────────────────

def check_document(raw: dict[str, Any], expanded_gateway: dict[str, Any],
                   expanded_services: list[dict[str, Any]], expand: Callable[[Any], Any]) -> Report:
    """Check shape and types. `raw` is the document as written (for secret checks);
    the expanded parts are what Loom will actually use."""
    report = Report()
    for top in raw:
        if top not in ("gateway", "services"):
            report.warnings.append(f"unknown top-level key {top!r} (kept, ignored by Loom)")

    def walk(node: dict[str, Any], raw_node: dict[str, Any], prefix: str) -> None:
        for key, value in node.items():
            path = f"{prefix}.{key}"
            raw_value = raw_node.get(key) if isinstance(raw_node, dict) else None
            if path in GROUPS:
                if not isinstance(value, dict):
                    report.errors.append(f"{path} must be a mapping")
                    continue
                walk(value, raw_value if isinstance(raw_value, dict) else {}, path)
                continue
            spec = GATEWAY_FIELDS.get(path)
            if spec is None:
                if path not in LEGACY_GATEWAY_KEYS:
                    report.warnings.append(f"unknown key {path} (kept, ignored by Loom)")
                continue
            check_secret(spec, raw_value, path, report)
            if value in (None, "") and spec.kind not in ("bool",):
                continue
            try:
                coerce(spec, value, path)
            except ValueError as e:
                report.errors.append(str(e))
            if spec.kind == "keys" and isinstance(value, list):
                for i, entry in enumerate(value):
                    raw_entry = raw_value[i] if isinstance(raw_value, list) and i < len(raw_value) else {}
                    check_scoped_key(entry, raw_entry, f"{path}[{i}]", report)

    walk(expanded_gateway, raw.get("gateway") or {}, "gateway")

    raw_services = raw.get("services") or []
    for i, svc in enumerate(expanded_services):
        name = svc.get("name", f"#{i}")
        where = f"services[{name}]"
        raw_svc = raw_services[i] if i < len(raw_services) else {}
        for key, spec in SERVICE_FIELDS.items():
            if key in svc:
                try:
                    coerce(spec, svc[key], f"{where}.{key}")
                except ValueError as e:
                    report.errors.append(str(e))
        for key, spec in SERVICE_OPTION_FIELDS.items():
            if key in svc and svc[key] not in (None, ""):
                check_secret(spec, raw_svc.get(key), f"{where}.{key}", report)
                try:
                    coerce(spec, svc[key], f"{where}.{key}")
                except ValueError as e:
                    report.errors.append(str(e))
    return report


def check_scoped_key(entry: Any, raw_entry: Any, where: str, report: Report) -> None:
    if not isinstance(entry, dict):
        report.errors.append(f"{where} must be a mapping")
        return
    for key in entry:
        if key not in SCOPED_KEY_FIELDS:
            report.warnings.append(f"unknown key {where}.{key} (kept, ignored by Loom)")
    for key, spec in SCOPED_KEY_FIELDS.items():
        if key == "key":
            check_secret(spec, raw_entry.get("key") if isinstance(raw_entry, dict) else None,
                         f"{where}.key", report)
        if key in entry:
            try:
                coerce(spec, entry[key], f"{where}.{key}")
            except ValueError as e:
                report.errors.append(str(e))


def field_for(path: str) -> Field | None:
    """The schema entry for a dotted `loom config set` path, if there is one."""
    if path in GATEWAY_FIELDS:
        return GATEWAY_FIELDS[path]
    parts = path.split(".")
    if len(parts) == 3 and parts[0] == "services":
        return SERVICE_FIELDS.get(parts[2]) or SERVICE_OPTION_FIELDS.get(parts[2])
    return None
