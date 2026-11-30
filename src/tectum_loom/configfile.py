"""Reading and writing loom.yaml and .env without losing what people wrote.

The CLI (`loom init`, `loom config set`) and hand edits change the same two files:

* ``loom.yaml`` is loaded and written with ruamel.yaml in round-trip mode, so
  comments, key order, quoting, flow style and unknown keys all survive. An untouched
  document is written back byte for byte.
* ``.env`` is edited line by line: an existing ``NAME=`` line is replaced in place,
  a new one is appended, and every other line (comments, blanks, other names) is kept.
  It is always written with mode 600.

Every write is atomic (temp file + rename in the same directory). Secrets never pass
through this module's return values or messages: callers get names, not values.
"""

from __future__ import annotations

import io
import os
import re
import secrets
import stat
import tempfile
import time
from importlib import resources
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import schema
from .config import ConfigError, LoomConfig, _truthy, expand, parse, parse_dotenv, read_dotenv

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
KEY_BYTES = 32  # token_urlsafe(32): 256 bits, 43 characters


def generate_key() -> str:
    return secrets.token_urlsafe(KEY_BYTES)


# ── YAML ─────────────────────────────────────────────────────────────────────

def _yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096                       # never re-wrap long lines (regexes, comments)
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def loads(text: str) -> CommentedMap:
    try:
        doc = _yaml().load(text)
    except Exception as e:  # noqa: BLE001 — ruamel raises several error types
        raise ConfigError(f"not valid YAML: {e}") from None
    if doc is None:
        doc = CommentedMap()
    if not isinstance(doc, dict):
        raise ConfigError("loom.yaml must be a mapping with `gateway:` and `services:`")
    return doc


def dumps(doc: Any) -> str:
    out = io.StringIO()
    _yaml().dump(doc, out)
    return out.getvalue()


def load(path: Path) -> CommentedMap:
    try:
        return loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path} does not exist — run `loom init` to create it") from None


def example_text() -> str:
    """The shipped example registry (packaged, so it exists in a pip install too)."""
    return resources.files("tectum_loom").joinpath("loom.example.yaml").read_text(encoding="utf-8")


def plain(node: Any) -> Any:
    """Round-trip nodes → plain dicts/lists/scalars, for config.parse."""
    if isinstance(node, dict):
        return {str(k): plain(v) for k, v in node.items()}
    if isinstance(node, list):
        return [plain(v) for v in node]
    if isinstance(node, bool) or node is None:
        return node
    if isinstance(node, int):
        return int(node)
    if isinstance(node, float):
        return float(node)
    if isinstance(node, str):
        return str(node)
    return node


def parse_value(text: str) -> Any:
    """A command-line value as YAML: `9100` → int, `true` → bool, `[a, b]` → list."""
    if text == "":
        return ""
    try:
        value = _yaml().load(text)
    except Exception:  # noqa: BLE001
        return text
    return text if value is None else value


# ── atomic writes ────────────────────────────────────────────────────────────

def write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    """Replace `path` with `text` in one rename. `mode` defaults to the old file's."""
    path = Path(path)
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def backup(path: Path) -> Path | None:
    """Copy `path` to `<name>.bak-<timestamp>` (same mode) before it is replaced."""
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while target.exists():
        target = path.with_name(f"{path.name}.bak-{stamp}-{n}")
        n += 1
    write_atomic(target, path.read_text(encoding="utf-8"), stat.S_IMODE(path.stat().st_mode))
    return target


# ── .env ─────────────────────────────────────────────────────────────────────

class EnvFile:
    """A dotenv file edited in place. Values are readable by code, never by messages."""

    def __init__(self, path: Path, lines: list[str] | None = None):
        self.path = Path(path)
        self.lines = lines if lines is not None else []

    @classmethod
    def load(cls, path: Path) -> "EnvFile":
        path = Path(path)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return cls(path, lines)

    def _index(self, name: str) -> int | None:
        pat = re.compile(rf"^\s*(export\s+)?{re.escape(name)}\s*=")
        for i, line in enumerate(self.lines):
            if pat.match(line):
                return i
        return None

    def values(self) -> dict[str, str]:
        return parse_dotenv(self.text())

    def has(self, name: str) -> bool:
        return bool(self.values().get(name))

    def set(self, name: str, value: str) -> None:
        if not ENV_NAME.fullmatch(name):
            raise ConfigError(f"{name!r} is not a valid variable name (A-Z, 0-9, _)")
        if "\n" in value or "\r" in value:
            raise ConfigError(f"the value for {name} contains a newline")
        line = f"{name}={value}"
        i = self._index(name)
        if i is None:
            if self.lines and self.lines[-1].strip():
                self.lines.append("")
            self.lines.append(line)
        else:
            self.lines[i] = line

    def text(self) -> str:
        return "\n".join(self.lines) + ("\n" if self.lines else "")

    def save(self) -> None:
        write_atomic(self.path, self.text(), 0o600)

    def mode_is_private(self) -> bool:
        return not self.path.exists() or not (stat.S_IMODE(self.path.stat().st_mode) & 0o077)


# ── dotted-path editing ──────────────────────────────────────────────────────

def _find_service(doc: CommentedMap, ident: str) -> CommentedMap:
    services = doc.get("services") or []
    matches = [s for s in services if isinstance(s, dict)
               and ident in (str(s.get("name")), str(s.get("namespace")))]
    if not matches:
        names = ", ".join(str(s.get("name")) for s in services if isinstance(s, dict))
        raise ConfigError(f"no service named {ident!r} (services: {names or 'none'})")
    if len(matches) > 1:
        raise ConfigError(f"{ident!r} matches more than one service; use its name")
    return matches[0]


def get_path(doc: CommentedMap, path: str) -> Any:
    """The current value at a `loom config set` path, or None."""
    parts = path.split(".")
    if parts[0] == "services" and len(parts) == 3:
        return _find_service(doc, parts[1]).get(parts[2])
    node: Any = doc
    for p in parts:
        if not isinstance(node, dict) or p not in node:
            return None
        node = node[p]
    return node


def move_port(hosts: Any, old: int, new: int) -> list[str]:
    """Rewrite `<host>:<old>` entries of allowed_hosts to `<host>:<new>` (`:*` entries are left
    alone). Without this, clients sending `Host: 127.0.0.1:<new>` would be refused."""
    changed = []
    if not isinstance(hosts, list) or old == new:
        return changed
    for i, h in enumerate(list(hosts)):
        if isinstance(h, str) and h.endswith(f":{old}"):
            hosts[i] = f"{h.rsplit(':', 1)[0]}:{new}"
            changed.append(f"{h} → {hosts[i]}")
    return changed


def set_path(doc: CommentedMap, path: str, value: Any) -> list[str]:
    """Set `gateway.a.b` or `services.<name|namespace>.<option>` in place.

    Known paths are coerced and checked against the schema first; unknown gateway paths
    are refused (a typo would otherwise be silently ignored by Loom). Service options are
    free-form, as each connector defines its own. Returns notes on related changes made
    to keep the document consistent (allowed_hosts following gateway.port).
    """
    notes: list[str] = []
    parts = path.split(".")
    if parts[0] == "services":
        if len(parts) != 3:
            raise ConfigError("use services.<name>.<option>, e.g. services.app_server.enabled")
        target = _find_service(doc, parts[1])
        key = parts[2]
        spec = schema.field_for(path)
    elif parts[0] == "gateway" and len(parts) >= 2:
        spec = schema.GATEWAY_FIELDS.get(path)
        if spec is None:
            known = ", ".join(sorted(schema.GATEWAY_FIELDS))
            raise ConfigError(f"unknown setting {path!r}. Known gateway settings: {known}")
        target = doc
        for p in parts[:-1]:
            if not isinstance(target.get(p), dict):
                target[p] = CommentedMap()
            target = target[p]
        key = parts[-1]
    else:
        raise ConfigError(f"unknown setting {path!r}: use gateway.<…> or services.<name>.<option>")

    if spec is not None:
        if spec.secret and not schema.is_env_ref(value):
            raise ConfigError(f"{path} is a secret reference: secrets go in .env. Set the variable "
                              f"with `loom config set NAME --generate` (or from stdin) and point "
                              f"{path} at it as ${{NAME}}")
        if not schema.is_env_ref(value):
            try:
                value = schema.coerce(spec, value, path)
            except ValueError as e:
                raise ConfigError(str(e)) from None
            if spec.kind == "float" and float(value).is_integer():
                value = int(value)          # `reset_after_s: 30`, not `30.0`
    if isinstance(value, list) and not isinstance(value, CommentedSeq):
        seq = CommentedSeq(value)
        seq.fa.set_flow_style()
        value = seq
    old = target.get(key)
    target[key] = value
    if path == "gateway.port" and isinstance(value, int) and not isinstance(value, bool):
        old_port = old if isinstance(old, int) and not isinstance(old, bool) else 9000
        moved = move_port((doc.get("gateway") or {}).get("allowed_hosts"), old_port, value)
        if moved:
            notes.append("allowed_hosts: " + ", ".join(moved))
    return notes


# ── validation ───────────────────────────────────────────────────────────────

def validate(doc: Any, env: dict[str, str], config_dir: Path | None = None
             ) -> tuple[LoomConfig, schema.Report]:
    """Schema check + config.parse. Raises ConfigError on the first semantic error;
    returns the parsed config and the schema report (whose errors the caller shows)."""
    raw = plain(doc)
    if not isinstance(raw, dict):
        raise ConfigError("loom.yaml must be a mapping with `gateway:` and `services:`")
    gw = expand(raw.get("gateway") or {}, env)
    services = []
    for block in raw.get("services") or []:
        if isinstance(block, dict) and _truthy(expand(block.get("enabled", True), env)):
            services.append(expand(block, env))
        elif isinstance(block, dict):
            services.append({k: block[k] for k in ("name", "namespace", "connector", "enabled")
                             if k in block})
    report = schema.check_document(raw, gw if isinstance(gw, dict) else {}, services,
                                   lambda v: expand(v, env))
    cfg = parse(raw, env, config_dir=config_dir)
    return cfg, report


def environment(env_path: Path) -> dict[str, str]:
    """What Loom would see at start: the process environment over the .env file."""
    merged = dict(read_dotenv(env_path)) if env_path.exists() else {}
    merged.update(os.environ)
    return merged
