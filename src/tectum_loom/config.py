"""Configuration for Tectum Loom.

Two inputs:

* ``loom.yaml`` — the connector registry. One ``gateway:`` block for Loom itself and one
  entry under ``services:`` per backend. Values may reference environment variables as
  ``${NAME}`` (required) or ``${NAME:-fallback}`` (optional).
* the process environment — secrets and per-deployment overrides. Loom reads a ``.env``
  file itself (``LOOM_ENV_FILE``, default ``./.env``) so a plain ``python -m tectum_loom``
  works without ``set -a; source .env`` gymnastics.

Environment variables Loom itself looks at:

    LOOM_CONFIG        path to the registry   (default: ./loom.yaml, else the packaged example)
    LOOM_ENV_FILE      path to a dotenv file         (default: ./.env, if present)
    LOOM_AUTH_KEY      master key agents present      (referenced from loom.yaml)
    LOOM_LOG_LEVEL     DEBUG / INFO / WARNING

    LOOM_ACCESS_TEAM_DOMAIN   Cloudflare Access team domain (no scheme)
    LOOM_ACCESS_AUD           AUD tag of the Access application
    LOOM_ACCESS_IDENTITIES    comma/space separated allow-list of emails and
                              service-token common_names

Each of the three LOOM_ACCESS_* names overrides the matching key in the
``gateway.access:`` block of loom.yaml.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("tectum_loom.config")

# Values that are never accepted as the master key: well-known placeholders, plus every
# value in .env.example (read at parse time from the working directory and the source
# checkout, see _example_values). Compared case-insensitively after stripping.
PLACEHOLDER_KEYS = frozenset({
    "change-me", "changeme", "change_me", "change-this", "replace-me", "replaceme",
    "your-key-here", "your_key_here", "your-master-key", "secret", "password", "loom",
    "test", "example", "xxx", "todo", "none", "null",
})

KEY_HINT = ("run `loom init` to create loom.yaml and .env with a strong generated key "
            "(or `loom config set LOOM_AUTH_KEY --generate` to replace just the key); by hand: "
            'python3 -c "import secrets; print(secrets.token_urlsafe(32))" → LOOM_AUTH_KEY in .env')

_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ConfigError(Exception):
    """Raised when loom.yaml is missing, malformed, or references unset variables."""


# ── dotenv ───────────────────────────────────────────────────────────────────

def read_dotenv(path: Path) -> dict[str, str]:
    """Parse a dotenv file. Supports `KEY=value`, `export KEY=value`, quotes, `#` comments."""
    if not path.is_file():
        return {}
    return parse_dotenv(path.read_text(encoding="utf-8-sig"))


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse dotenv text (see read_dotenv)."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif val.startswith("#"):
            val = ""                     # `KEY=   # comment` is an empty value, not the comment
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key:
            values[key] = val
    return values


def apply_dotenv(path: Path | None = None) -> list[str]:
    """Load a dotenv file into os.environ without overriding what is already set."""
    target = path or Path(os.getenv("LOOM_ENV_FILE", ".env"))
    loaded = []
    for k, v in read_dotenv(target).items():
        if k not in os.environ:
            os.environ[k] = v
            loaded.append(k)
    return loaded


def _example_values(extra_dirs: tuple[Path, ...] = ()) -> set[str]:
    """Every non-empty value in any .env.example Loom can see, lower-cased."""
    dirs = [*extra_dirs, Path.cwd(), Path(__file__).resolve().parents[2]]
    values: set[str] = set()
    for d in dirs:
        values.update(v.strip().lower() for v in read_dotenv(d / ".env.example").values() if v.strip())
    return values


def check_master_key(key: str, extra_dirs: tuple[Path, ...] = ()) -> None:
    """Refuse a missing or placeholder master key. Never echoes the key itself."""
    if not key:
        raise ConfigError(f"no master key: LOOM_AUTH_KEY is empty or unset — {KEY_HINT}")
    k = key.strip().lower()
    if k in PLACEHOLDER_KEYS:
        raise ConfigError(f"LOOM_AUTH_KEY is a placeholder value — {KEY_HINT}")
    if k in _example_values(extra_dirs):
        raise ConfigError(f"LOOM_AUTH_KEY equals a value from .env.example — {KEY_HINT}")


# ── ${VAR} expansion ─────────────────────────────────────────────────────────

def expand(value: Any, env: dict[str, str] | None = None) -> Any:
    """Recursively replace ${VAR} / ${VAR:-default} in strings, lists and dicts."""
    source = os.environ if env is None else env

    def _one(text: str) -> str:
        def sub(m: re.Match) -> str:
            name, fallback = m.group(1), m.group(2)
            if name in source:
                return source[name]
            if fallback is not None:
                return fallback
            raise ConfigError(f"loom.yaml references ${{{name}}} but it is not set")
        return _REF.sub(sub, text)

    if isinstance(value, str):
        return _one(value)
    if isinstance(value, list):
        return [expand(v, env) for v in value]
    if isinstance(value, dict):
        return {k: expand(v, env) for k, v in value.items()}
    return value


# ── typed settings ───────────────────────────────────────────────────────────

@dataclass
class ScopedKey:
    """A non-master API key limited to a set of namespaces."""
    key: str
    namespaces: set[str]
    label: str = ""


@dataclass
class AccessSettings:
    """Cloudflare Access verification. Disabled unless team_domain and audience are set.

    `allowed_identities` holds lower-cased emails and service-token common_names.
    An empty allow-list denies every assertion — this fails closed on purpose, so a
    half-finished config cannot silently admit the whole team.
    """
    team_domain: str = ""
    audience: str = ""
    allowed_identities: frozenset[str] = frozenset()

    @property
    def enabled(self) -> bool:
        return bool(self.team_domain and self.audience)

    @property
    def issuer(self) -> str:
        return f"https://{self.team_domain}"

    @property
    def jwks_url(self) -> str:
        return f"https://{self.team_domain}/cdn-cgi/access/certs"


@dataclass
class HeartbeatSettings:
    """Uptime Kuma push monitors. Disabled unless url+username+password are all set."""
    url: str = ""
    username: str = ""
    password: str = ""
    group: str = "Tectum Loom"
    interval_s: int = 60
    tokens_file: str = "kuma_tokens.json"
    monitor_prefix: str = "loom-"

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.username and self.password)


@dataclass
class GatewaySettings:
    name: str = "Tectum Loom"
    host: str = "0.0.0.0"
    port: int = 9000
    status_port: int = 9001
    auth_key: str = ""
    scoped_keys: list[ScopedKey] = field(default_factory=list)
    allow_anonymous: bool = False
    default_caller: str = "anonymous"
    rate_limit_rpm: int = 120
    breaker_threshold: int = 3
    breaker_reset_s: float = 30.0
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])
    allowed_origins: list[str] = field(default_factory=list)
    log_level: str = "INFO"
    heartbeat: HeartbeatSettings = field(default_factory=HeartbeatSettings)
    access: AccessSettings = field(default_factory=AccessSettings)

    def summary(self) -> str:
        auth = "anonymous allowed" if self.allow_anonymous else "key required"
        cf = (f"cf-access=on({len(self.access.allowed_identities)} identities)"
              if self.access.enabled else "cf-access=off")
        return (f"{self.name} mcp=:{self.port} status=:{self.status_port} "
                f"auth={auth} scoped_keys={len(self.scoped_keys)} {cf}")


@dataclass
class ServiceSpec:
    """One backend from `services:`. `options` is everything else in the block."""
    name: str
    namespace: str
    connector: str
    options: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True


@dataclass
class LoomConfig:
    gateway: GatewaySettings
    services: list[ServiceSpec]
    source: Path | None = None


def _int(d: dict, key: str, default: int) -> int:
    v = d.get(key, default)
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ConfigError(f"gateway.{key} must be an integer, got {v!r}")


def _identities(value: Any) -> frozenset[str]:
    """Accept a YAML list or a comma/space separated string; normalise to lower case."""
    if value is None:
        return frozenset()
    if isinstance(value, str):
        parts = [p.strip() for p in value.replace(",", " ").split()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = [str(p).strip() for p in value]
    else:
        raise ConfigError("gateway.access.allowed_identities must be a list or a string")
    return frozenset(p.lower() for p in parts if p)


def _truthy(value: Any) -> bool:
    """YAML booleans, plus the strings an env expansion can produce ("false", "0", …)."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def parse(raw: dict[str, Any], env: dict[str, str] | None = None,
          *, config_dir: Path | None = None) -> LoomConfig:
    """Turn the loaded YAML document into typed settings."""
    if not isinstance(raw, dict):
        raise ConfigError("loom.yaml must be a mapping with `gateway:` and `services:`")

    g = expand(raw.get("gateway") or {}, env)
    if not isinstance(g, dict):
        raise ConfigError("`gateway:` must be a mapping")

    auth = g.get("auth") or {}
    if not isinstance(auth, dict):
        raise ConfigError("`gateway.auth:` must be a mapping")

    # Master key: gateway.auth.key, else legacy gateway.auth_key, else LOOM_AUTH_KEY env.
    source = os.environ if env is None else env
    master = str(auth.get("key") or g.get("auth_key") or source.get("LOOM_AUTH_KEY", "")).strip()

    scoped: list[ScopedKey] = []
    for entry in auth.get("keys") or []:
        if not isinstance(entry, dict) or not entry.get("key"):
            raise ConfigError("each gateway.auth.keys entry needs `key:` and `namespaces:`")
        scoped.append(ScopedKey(
            key=str(entry["key"]),
            namespaces=set(entry.get("namespaces") or []),
            label=str(entry.get("label", "")),
        ))

    acc_raw = g.get("access") or {}
    if not isinstance(acc_raw, dict):
        raise ConfigError("`gateway.access:` must be a mapping")
    # Env wins over the file for each key independently.
    team = str(source.get("LOOM_ACCESS_TEAM_DOMAIN")
               or acc_raw.get("team_domain") or "").strip()
    team = team.removeprefix("https://").removeprefix("http://").strip("/")
    ident_env = source.get("LOOM_ACCESS_IDENTITIES")
    access = AccessSettings(
        team_domain=team,
        audience=str(source.get("LOOM_ACCESS_AUD") or acc_raw.get("audience") or "").strip(),
        allowed_identities=_identities(ident_env if ident_env and ident_env.strip()
                                       else acc_raw.get("allowed_identities")),
    )

    hb_raw = g.get("heartbeat") or {}
    hb = HeartbeatSettings(
        url=str(hb_raw.get("url", "")).rstrip("/"),
        username=str(hb_raw.get("username", "")),
        password=str(hb_raw.get("password", "")),
        group=str(hb_raw.get("group", "Tectum Loom")),
        interval_s=int(hb_raw.get("interval_s", 60)),
        tokens_file=str(hb_raw.get("tokens_file", "kuma_tokens.json")),
        monitor_prefix=str(hb_raw.get("monitor_prefix", "loom-")),
    )

    breaker = g.get("circuit_breaker") or {}
    gateway = GatewaySettings(
        name=str(g.get("name", "Tectum Loom")),
        host=str(g.get("host", "0.0.0.0")),
        port=_int(g, "port", 9000),
        status_port=_int(g, "status_port", _int(g, "metrics_port", 9001)),
        auth_key=master,
        scoped_keys=scoped,
        allow_anonymous=bool(auth.get("allow_anonymous", False)),
        default_caller=str(auth.get("default_caller") or source.get("LOOM_DEFAULT_CALLER", "anonymous")),
        rate_limit_rpm=_int(g, "rate_limit_rpm", 120),
        breaker_threshold=int(breaker.get("failure_threshold", g.get("circuit_breaker_threshold", 3))),
        breaker_reset_s=float(breaker.get("reset_after_s", g.get("circuit_breaker_reset_s", 30))),
        allowed_hosts=[str(h) for h in (g.get("allowed_hosts") or ["127.0.0.1", "localhost"])],
        allowed_origins=[str(o) for o in (g.get("allowed_origins") or [])],
        log_level=str(g.get("log_level") or source.get("LOOM_LOG_LEVEL", "INFO")).upper(),
        heartbeat=hb,
        access=access,
    )
    if "public_url" in g:
        log.warning("gateway.public_url is ignored — it only served the OAuth shim, "
                    "which was removed in 1.1.0; delete the line")
    # A master key is required even with allow_anonymous: true (which only lets keyless
    # calls through); a missing or placeholder key would otherwise be the whole defence.
    check_master_key(gateway.auth_key, (config_dir,) if config_dir else ())

    services: list[ServiceSpec] = []
    seen: set[str] = set()
    for i, block in enumerate(raw.get("services") or []):
        if not isinstance(block, dict):
            raise ConfigError(f"services[{i}] must be a mapping")
        # A disabled service is not expanded beyond its identity, so the secrets it would
        # need (`${SYNOLOGY_PASS}` …) are only required once it is turned on.
        enabled = _truthy(expand(block.get("enabled", True), env))
        if enabled:
            block = expand(block, env)
        else:
            block = {**block, **{k: expand(block[k], env)
                                 for k in ("name", "namespace", "connector") if k in block}}
        name = block.get("name")
        ns = block.get("namespace") or name
        kind = block.get("connector")
        if not name or not kind:
            raise ConfigError(f"services[{i}] needs `name:` and `connector:`")
        if not re.fullmatch(r"[A-Za-z0-9_]+", str(ns)):
            raise ConfigError(f"service {name!r}: namespace {ns!r} may only contain [A-Za-z0-9_]")
        if ns in seen:
            raise ConfigError(f"namespace {ns!r} is declared twice")
        seen.add(ns)
        opts = {k: v for k, v in block.items() if k not in ("name", "namespace", "connector", "enabled")}
        services.append(ServiceSpec(
            name=str(name), namespace=str(ns), connector=str(kind),
            options=opts, enabled=enabled,
        ))

    return LoomConfig(gateway=gateway, services=services)


DEFAULT_CONFIG = "loom.yaml"
EXAMPLE_CONFIG = "loom.example.yaml"


def example_path() -> Path:
    """The packaged example registry (inside tectum_loom, so a pip install has it)."""
    return Path(__file__).resolve().parent / EXAMPLE_CONFIG


def resolve_config_path(path: str | Path | None = None) -> Path:
    """Which registry to read: an explicit path, else LOOM_CONFIG, else ./loom.yaml,
    else the packaged loom.example.yaml (with a warning, so a fresh install starts)."""
    explicit = path or os.getenv("LOOM_CONFIG")
    if explicit:
        target = Path(explicit)
        if not target.is_file():
            raise ConfigError(f"config file not found: {target}")
        return target
    target = Path(DEFAULT_CONFIG)
    if target.is_file():
        return target
    example = example_path()
    if example.is_file():
        log.warning("%s not found — using the example registry (every service disabled). "
                    "Run `loom init` to create your own %s.", DEFAULT_CONFIG, DEFAULT_CONFIG)
        return example
    raise ConfigError(f"config file not found: {DEFAULT_CONFIG} in {Path.cwd()} — run `loom init`")


def load(path: str | Path | None = None, *, dotenv: bool = True) -> LoomConfig:
    """Load loom.yaml (after the dotenv file)."""
    if dotenv:
        apply_dotenv()
    target = resolve_config_path(path)
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{target}: {e}") from e
    cfg = parse(raw, config_dir=target.resolve().parent)
    cfg.source = target
    return cfg
