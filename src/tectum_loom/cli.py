"""Command line: `loom` (also `tectum-loom`, `python -m tectum_loom`).

    loom                         serve ./loom.yaml (LOOM_CONFIG / a path also work)
    loom serve [CONFIG]          the same, explicitly
    loom init                    create loom.yaml + .env with generated keys (asks; Enter = default)
    loom init --defaults         the same with no questions
    loom init --add-host         add an SSH / docker target to an existing loom.yaml
    loom config check [CONFIG]   validate loom.yaml + .env and report problems
    loom config set PATH VALUE   change a loom.yaml setting, e.g. gateway.port 9100
    loom config set NAME --generate   put a fresh key in .env (or read the value from stdin)

The older forms keep working: `loom CONFIG` and `loom --check [CONFIG]`.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import re
import shutil
import sys
from pathlib import Path

from . import __version__
from . import configfile as cf
from .config import ConfigError, example_path, resolve_config_path
from .firstrun import HostOptions, InitOptions, Prompter, add_host, host_key_known, init

SUBCOMMANDS = ("init", "config", "serve")
SECRET_NAME = re.compile(r"KEY|PASS|TOKEN|SECRET|AUD|CREDENTIAL", re.I)


def env_file_path() -> Path:
    """Where Loom reads its .env at start (see config.apply_dotenv)."""
    return Path(os.getenv("LOOM_ENV_FILE", ".env"))


# ── loom config check ────────────────────────────────────────────────────────

def config_check(path: str | None = None, out=None) -> int:
    out = out or sys.stdout
    logging.basicConfig(level=logging.WARNING, format="warning: %(message)s")
    try:
        target = resolve_config_path(path)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    env_path = env_file_path()
    env = cf.environment(env_path)
    try:
        doc = cf.load(target)
        cfg, report = cf.validate(doc, env, config_dir=target.resolve().parent)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    if report.errors:
        for err in report.errors:
            print(f"config error: {err}", file=sys.stderr)
        return 2

    warnings = list(report.warnings)
    if target.resolve() == example_path():
        warnings.append("using the packaged example (every service disabled) — run `loom init`")
    if env_path.exists() and not cf.EnvFile(env_path).mode_is_private():
        warnings.append(f"{env_path} is readable by other users — chmod 600 {env_path}")
    hosts = set(cfg.gateway.allowed_hosts)
    for name in ("127.0.0.1", "localhost"):
        if name in hosts and not ({f"{name}:{cfg.gateway.port}", f"{name}:*"} & hosts):
            warnings.append(f"gateway.allowed_hosts has {name} but not {name}:{cfg.gateway.port}: local "
                            f"clients of the MCP port will be refused — add it "
                            f"(loom config set gateway.allowed_hosts '[…]' or edit loom.yaml)")
    for s in cfg.services:
        if s.enabled and s.connector == "ssh" and s.options.get("insecure_skip_host_key") is not True:
            kh = Path(str(s.options.get("known_hosts") or "~/.ssh/known_hosts")).expanduser()
            port = int(s.options.get("port", 22))
            if host_key_known(str(s.options.get("host")), port, kh) is False:
                warnings.append(f"{s.namespace}: the host key of {s.options.get('host')} is not in {kh}; "
                                f"Loom will refuse to connect (ssh-keyscan it after checking the fingerprint)")

    print(f"ok: {cfg.gateway.summary()}", file=out)
    print(f"  config: {target}", file=out)
    print(f"  env:    {env_path}{'' if env_path.exists() else ' (not present)'}", file=out)
    for s in cfg.services:
        print(f"  {s.namespace:<14} {s.connector:<10} {s.name}{'' if s.enabled else '  (disabled)'}", file=out)
    for w in warnings:
        print(f"warning: {w}", file=out)
    return 0


# ── loom config set ──────────────────────────────────────────────────────────

def config_set(path: str, value: str | None, generate: bool, config: str | None, out=None) -> int:
    out = out or sys.stdout
    if cf.ENV_NAME.fullmatch(path):
        return _set_env(path, value, generate, config, out)
    if generate:
        print("config set: --generate is for .env variables (NAME in capitals)", file=sys.stderr)
        return 2
    if value is None:
        print(f"config set: give a value, e.g. `loom config set {path} …`", file=sys.stderr)
        return 2
    target = resolve_config_path(config)
    if target.resolve() == example_path():
        print("config set: there is no loom.yaml here yet — run `loom init` first", file=sys.stderr)
        return 2
    doc = cf.load(target)
    old = cf.get_path(doc, path)
    notes = cf.set_path(doc, path, cf.parse_value(value))
    _, report = cf.validate(doc, cf.environment(env_file_path()), config_dir=target.resolve().parent)
    if report.errors:
        raise ConfigError("; ".join(report.errors))
    shutil.copy2(target, target.with_name(target.name + ".bak"))
    cf.write_atomic(target, cf.dumps(doc))
    new = cf.get_path(doc, path)
    print(f"{path}: {_show(old)} → {_show(new)}  ({target}; previous version: {target.name}.bak). "
          "Restart Loom to apply.", file=out)
    for note in notes:
        print(f"  also changed {note}", file=out)
    return 0


def _show(v) -> str:
    if v is None:
        return "(unset)"
    if isinstance(v, bool):
        return "true" if v else "false"
    plain = cf.plain(v)
    return cf.dumps(plain).strip() if isinstance(plain, (list, dict)) else str(plain)


def _set_env(name: str, value: str | None, generate: bool, config: str | None, out) -> int:
    if generate and value is not None:
        print("config set: give a value or --generate, not both", file=sys.stderr)
        return 2
    if value is not None and SECRET_NAME.search(name):
        print(f"config set: {name} looks like a secret; values on the command line end up in shell "
              f"history and process lists. Use --generate, or pipe it in: "
              f"`loom config set {name} < file`", file=sys.stderr)
        return 2
    if generate:
        value = cf.generate_key()
    elif value is None:
        value = (getpass.getpass(f"{name}: ") if sys.stdin.isatty()
                 else sys.stdin.readline().rstrip("\r\n"))
    env_path = env_file_path()
    env = cf.EnvFile.load(env_path)
    existed = env.has(name)
    env.set(name, value)
    try:
        target = resolve_config_path(config)
    except ConfigError:
        target = None
    if target is not None:                      # check the change against the config it serves
        merged = cf.environment(env_path)
        merged.update(env.values())
        if name in os.environ:
            merged[name] = value
        cf.validate(cf.load(target), merged, config_dir=target.resolve().parent)
    env.save()
    print(f"{name} {'replaced' if existed else 'set'} in {env_path} (mode 600; value not shown). "
          "Restart Loom to apply." + (f" Note: {name} is also set in this shell's environment, "
                                      "which takes precedence over .env." if name in os.environ else ""),
          file=out)
    return 0


# ── argument parsing ─────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="loom", description="Tectum Loom — one MCP gateway in front "
                                 "of every backend you run.")
    ap.add_argument("--version", action="version", version=f"Tectum Loom {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="run the gateway")
    s.add_argument("config", nargs="?", help="loom.yaml path (default ./loom.yaml or LOOM_CONFIG)")

    i = sub.add_parser("init", help="create loom.yaml and .env (or --add-host)")
    i.add_argument("--defaults", action="store_true", help="take every default, ask nothing")
    i.add_argument("--force", action="store_true", help="replace existing files (backed up first)")
    i.add_argument("--dir", default=".", help="where to write loom.yaml and .env (default .)")
    lan = i.add_mutually_exclusive_group()
    lan.add_argument("--lan", dest="lan", action="store_true", default=None,
                     help="serve other machines (bind 0.0.0.0)")
    lan.add_argument("--local", dest="lan", action="store_false", help="this machine only (default)")
    i.add_argument("--lan-name", help="host name or address LAN clients use (allowed_hosts)")
    i.add_argument("--port", type=int, help="MCP port (default 9000)")
    i.add_argument("--status-port", type=int, help="status port (default 9001)")
    i.add_argument("--agents", help="comma-separated agent names, one key each (default: agent; "
                                    "'' for none)")
    i.add_argument("--add-host", action="store_true",
                   help="add an SSH/docker host to an existing loom.yaml instead")
    i.add_argument("--kind", choices=("docker", "ssh"), help="--add-host: docker (default) or ssh")
    i.add_argument("--host", help="--add-host: host name or address")
    i.add_argument("--name", help="--add-host: namespace")
    i.add_argument("--user", help="--add-host: SSH user")
    i.add_argument("--ssh-port", type=int, help="--add-host: SSH port (default 22)")
    i.add_argument("--key-file", help="--add-host: private key file")
    i.add_argument("--docker-bin", help="--add-host: docker command on the host")
    sudo = i.add_mutually_exclusive_group()
    sudo.add_argument("--sudo", dest="sudo", action="store_true", default=None,
                      help="--add-host: docker needs sudo")
    sudo.add_argument("--no-sudo", dest="sudo", action="store_false")

    c = sub.add_parser("config", help="check or change the configuration")
    csub = c.add_subparsers(dest="config_cmd", required=True)
    cc = csub.add_parser("check", help="validate loom.yaml and .env")
    cc.add_argument("config", nargs="?")
    cs = csub.add_parser("set", help="change a setting (loom.yaml path, or NAME for .env)")
    cs.add_argument("path", help="gateway.port, services.<name>.enabled, … or an .env NAME")
    cs.add_argument("value", nargs="?", help="new value (YAML: 9100, true, [a, b]); .env secrets "
                                             "come from --generate or stdin")
    cs.add_argument("--generate", action="store_true", help=".env NAME: store a fresh random key")
    cs.add_argument("--config", help="loom.yaml path (default ./loom.yaml or LOOM_CONFIG)")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--check":                      # legacy form
        return config_check(argv[1] if len(argv) > 1 else None)
    if not argv or (argv[0] not in SUBCOMMANDS and argv[0] not in ("-h", "--help", "--version")):
        from .app import main as serve_main                # legacy: bare, or a config path
        return serve_main(argv)

    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "serve":
            from .app import main as serve_main
            return serve_main([args.config] if args.config else [])
        if args.cmd == "config":
            if args.config_cmd == "check":
                return config_check(args.config)
            return config_set(args.path, args.value, args.generate, args.config)
        if args.cmd == "init":
            p = Prompter(interactive=not args.defaults)
            if args.add_host:
                target = Path(args.dir) / "loom.yaml"
                return add_host(HostOptions(config=target, kind=args.kind, host=args.host,
                                            name=args.name, user=args.user, port=args.ssh_port,
                                            key_file=args.key_file, docker_bin=args.docker_bin,
                                            sudo=args.sudo), p)
            return init(InitOptions(directory=Path(args.dir), force=args.force, lan=args.lan,
                                    lan_name=args.lan_name, port=args.port,
                                    status_port=args.status_port, agents=args.agents,
                                    add_host=False if args.defaults else None), p)
    except ConfigError as e:
        print(f"loom: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nloom: interrupted", file=sys.stderr)
        return 130
    build_parser().print_help()
    return 0
