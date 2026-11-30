"""`loom init` and `loom init --add-host`: a working Loom with no decisions required.

`loom init` writes two files into the target directory:

* ``loom.yaml`` — the packaged example registry (every backend disabled), bound to this
  machine unless the network is chosen, with one scoped key per agent;
* ``.env`` (mode 600) — a fresh master key and one key per agent, 256 bits each.

Every question has a default, shown in brackets; pressing Enter (or `--defaults`, or
end of input) takes it, so Enter-Enter-Enter and `--defaults` produce the same files.
Existing files are never replaced without `--force`, and with it they are backed up
first. Key values are never printed: the summary says where they are.

`--add-host` appends an SSH target (optionally with docker shortcuts) to an existing
loom.yaml with a read-only allow-list, and checks that its host key is known.
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import configfile as cf
from .config import ConfigError

AGENT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
NAMESPACE = re.compile(r"[A-Za-z0-9_]+")
DEFAULT_AGENTS = "agent"


def agent_env_name(agent: str) -> str:
    return "LOOM_KEY_" + re.sub(r"[^A-Z0-9]", "_", agent.upper())


# ── prompting ────────────────────────────────────────────────────────────────

class Prompter:
    """Asks questions with pre-filled defaults. Non-interactive mode answers every one
    with its default; so does an empty line or end of input."""

    def __init__(self, interactive: bool, input_fn: Callable[[], str] | None = None,
                 out: TextIO | None = None):
        self.interactive = interactive
        self._input = input_fn or (lambda: input())
        self.out = out or sys.stdout

    def _read(self) -> str:
        try:
            return self._input()
        except EOFError:
            return ""

    def ask(self, question: str, default: str, check: Callable[[str], str | None] | None = None) -> str:
        """`check` returns an error message for a bad answer, or None."""
        if not self.interactive:
            if check and (err := check(default)):
                raise ConfigError(f"{question}: {err}")
            return default
        for _ in range(5):
            suffix = f" [{default}]" if default != "" else ""
            print(f"{question}{suffix}: ", end="", file=self.out, flush=True)
            answer = self._read().strip() or default
            err = check(answer) if check else None
            if not err:
                return answer
            print(f"  {err}", file=self.out)
        raise ConfigError(f"{question}: no valid answer after 5 tries")

    def yes(self, question: str, default: bool) -> bool:
        if not self.interactive:
            return default
        answer = self.ask(f"{question} ({'Y/n' if default else 'y/N'})", "",
                          check=lambda a: None if a.lower() in ("", "y", "yes", "n", "no")
                          else "answer y or n")
        return default if answer == "" else answer.lower() in ("y", "yes")

    def say(self, text: str = "") -> None:
        print(text, file=self.out)


def _port(answer: str) -> str | None:
    return None if answer.isdigit() and 1 <= int(answer) <= 65535 else "a port number, 1-65535"


def _agents(answer: str) -> str | None:
    names = [a.strip() for a in answer.split(",") if a.strip()]
    bad = [a for a in names if not AGENT_NAME.fullmatch(a)]
    if bad:
        return "names are lower-case letters, digits, - or _, starting with a letter"
    if len(set(names)) != len(names):
        return "each name once"
    return None


def lan_address() -> str:
    """This machine's address on its default route, for allowed_hosts. Sends nothing:
    connecting a UDP socket only picks the route (192.0.2.1 is a documentation address)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return socket.gethostname()


# ── loom init ────────────────────────────────────────────────────────────────

@dataclass
class InitOptions:
    directory: Path = Path(".")
    force: bool = False
    lan: bool | None = None          # None = ask (default: this machine only)
    lan_name: str | None = None      # host name / address clients use, when lan
    port: int | None = None
    status_port: int | None = None
    agents: str | None = None        # comma-separated agent names
    add_host: bool | None = None     # None = ask (default: no)


def init(opts: InitOptions, p: Prompter) -> int:
    d = opts.directory.resolve()
    cfg_path, env_path = d / "loom.yaml", d / ".env"
    existing = [x for x in (cfg_path, env_path) if x.exists()]
    if existing and not opts.force:
        names = " and ".join(x.name for x in existing)
        p.say(f"loom init: {names} already exist{'s' if len(existing) == 1 else ''} in {d} — nothing "
              "was changed.\n  Edit with `loom config set …` or by hand, or run `loom init --force` "
              "to start over (the old files are backed up first).")
        return 2
    if not d.is_dir():
        raise ConfigError(f"{d} is not a directory")

    if p.interactive:
        p.say("Tectum Loom setup — press Enter to accept each [default].\n")
    lan = opts.lan if opts.lan is not None else (
        p.ask("Who may connect: 'local' (this machine only) or 'lan' (other machines too)",
              "local", check=lambda a: None if a.lower() in ("local", "lan") else "local or lan").lower() == "lan")
    lan_name = None
    if lan:
        lan_name = opts.lan_name or p.ask("Address or host name clients will use to reach this machine",
                                          lan_address(),
                                          check=lambda a: None if re.fullmatch(r"[A-Za-z0-9.:-]+", a)
                                          else "a host name or IP address")
    port = opts.port or int(p.ask("MCP port", "9000", check=_port))
    status_port = opts.status_port or int(p.ask("Status port", "9001", check=_port))
    if port == status_port:
        raise ConfigError("the MCP port and the status port must differ")
    agents_answer = opts.agents if opts.agents is not None else p.ask(
        "Agent keys to create, comma-separated (one revocable key per agent)", DEFAULT_AGENTS,
        check=_agents)
    if opts.agents is not None and (err := _agents(opts.agents)):
        raise ConfigError(f"--agents: {err}")
    agents = [a.strip() for a in agents_answer.split(",") if a.strip()]

    # loom.yaml from the packaged example
    doc = cf.loads(cf.example_text())
    g = doc["gateway"]
    if lan:
        g["host"] = "0.0.0.0"
    if port != 9000:
        cf.set_path(doc, "gateway.port", port)            # also moves allowed_hosts entries
    if status_port != 9001:
        g["status_port"] = status_port
    if lan and lan_name:
        for h in (lan_name, f"{lan_name}:{port}"):
            if h not in g["allowed_hosts"]:
                g["allowed_hosts"].append(h)
    keys = CommentedSeq()
    for a in agents:
        entry = CommentedMap()
        entry["key"] = "${" + agent_env_name(a) + "}"
        entry["label"] = a
        ns = CommentedSeq(["*"])
        ns.fa.set_flow_style()
        entry["namespaces"] = ns
        keys.append(entry)
    if keys:
        g["auth"]["keys"] = keys

    # .env: keep any other lines on --force, replace the keys
    env = cf.EnvFile.load(env_path) if env_path.exists() else cf.EnvFile(env_path, _env_header())
    env.set("LOOM_AUTH_KEY", cf.generate_key())
    for a in agents:
        env.set(agent_env_name(a), cf.generate_key())

    cf.validate(doc, env.values(), config_dir=d)          # refuse to write anything invalid

    backups = [b for b in (cf.backup(cfg_path), cf.backup(env_path)) if b]
    cf.write_atomic(cfg_path, cf.dumps(doc), 0o644)
    env.save()

    p.say("")
    for b in backups:
        p.say(f"Backed up the previous {b.name.split('.bak-')[0]} to {b}")
    p.say(f"Created {cfg_path}")
    p.say(f"Created {env_path} (mode 600) with new keys — the values are not shown:")
    p.say("  LOOM_AUTH_KEY  master key, every namespace: keep it for yourself")
    for a in agents:
        p.say(f"  {agent_env_name(a):<14} key for agent '{a}' (all namespaces; narrow with "
              f"loom config set or by editing gateway.auth.keys)")
    p.say("Clients send a key as `Authorization: Bearer <key>`. Read one with: "
          f"grep '^LOOM_KEY_' {env_path}")
    p.say(f"Configured to listen on {'all interfaces' if lan else '127.0.0.1 (this machine only)'}, MCP :{port}, "
          f"status :{status_port}. No backends are enabled yet.")

    add = opts.add_host if opts.add_host is not None else p.yes("Add an SSH host now?", False)
    if add:
        p.say("")
        rc = add_host(HostOptions(config=cfg_path), p)
        if rc:
            return rc
    p.say("\nNext: `loom config check`, then `loom` to start "
          f"({'from ' + str(d) if d != Path.cwd().resolve() else 'from this directory'}).")
    return 0


def _env_header() -> list[str]:
    return [
        f"# Tectum Loom secrets — created by `loom init` on {time.strftime('%Y-%m-%d')}.",
        "# Mode 600: only this user may read it. Never commit it.",
        "# Loom reads this file at start (LOOM_ENV_FILE overrides the path).",
        "# Rotate a key with `loom config set NAME --generate`, then restart Loom.",
        "# Backend secrets referenced from loom.yaml as ${NAME} go here too.",
        "",
    ]


# ── loom init --add-host ─────────────────────────────────────────────────────

@dataclass
class HostOptions:
    config: Path = Path("loom.yaml")
    kind: str | None = None          # ssh | docker
    host: str | None = None
    name: str | None = None
    user: str | None = None
    port: int | None = None
    key_file: str | None = None
    docker_bin: str | None = None
    sudo: bool | None = None
    known_hosts: Path | None = None  # default ~/.ssh/known_hosts


DOCKER_NAME = "[A-Za-z0-9][A-Za-z0-9_.-]*"
TAIL = "[0-9]{1,4}"


def host_patterns(kind: str, docker: str, sudo: bool) -> list[str]:
    """A read-only allow-list (whole-command regexes; see connectors/ssh.py)."""
    patterns = [
        r"df -h( /[A-Za-z0-9._/-]*)?",
        r"cat /proc/(meminfo|cpuinfo|loadavg)",
        r"uptime",
        r"systemctl (status|is-active)( [A-Za-z0-9][A-Za-z0-9@_.-]*)?( --no-pager)?",
        r"ls( -[lahtrS1]+)?( /[A-Za-z0-9._/-]*)?",
    ]
    if kind == "docker":
        d = ("sudo " if sudo else "") + re.escape(docker)
        patterns += [
            f"{d} ps( -a)?",
            f"{d} logs {DOCKER_NAME} --tail {TAIL}",
            f"{d} stats --no-stream( {DOCKER_NAME})*",
            f"{d} compose ls",
            f"{d} compose -p {DOCKER_NAME} (ps|logs --tail {TAIL})",
        ]
    return patterns


def _default_key_file() -> str:
    for name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        if (Path.home() / ".ssh" / name).exists():
            return f"~/.ssh/{name}"
    return "~/.ssh/id_ed25519"


def _default_name(host: str, taken: set[str]) -> str:
    base = host.split(".")[0] if not re.fullmatch(r"[0-9.]+", host) else "host_" + host.replace(".", "_")
    base = re.sub(r"[^A-Za-z0-9_]", "_", base).strip("_").lower() or "host"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def host_key_known(host: str, port: int, known_hosts: Path) -> bool | None:
    """True/False when ssh-keygen can tell; None when it is not installed."""
    if not shutil.which("ssh-keygen"):
        return None
    if not known_hosts.exists():
        return False
    target = host if port == 22 else f"[{host}]:{port}"
    r = subprocess.run(["ssh-keygen", "-F", target, "-f", str(known_hosts)],
                       capture_output=True, timeout=10)
    return r.returncode == 0


def _trust_host_key(host: str, port: int, known_hosts: Path, p: Prompter) -> bool:
    """Scan the host's keys, show fingerprints, append them only if the user says yes."""
    if not (shutil.which("ssh-keyscan") and shutil.which("ssh-keygen")):
        return False
    scan = subprocess.run(["ssh-keyscan", "-T", "5", "-p", str(port), host],
                          capture_output=True, text=True, timeout=20)
    lines = [ln for ln in scan.stdout.splitlines() if ln and not ln.startswith("#")]
    if not lines:
        p.say(f"  could not read a host key from {host}:{port} (is SSH reachable?)")
        return False
    fp = subprocess.run(["ssh-keygen", "-lf", "-"], input="\n".join(lines) + "\n",
                        capture_output=True, text=True, timeout=10)
    p.say(f"  {host} presents these host keys:")
    for ln in fp.stdout.splitlines():
        p.say(f"    {ln}")
    p.say("  Compare them with the host's own `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.")
    if not p.yes("  Trust these keys and add them to known_hosts?", False):
        return False
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(known_hosts, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(known_hosts, 0o600)
    return True


def add_host(opts: HostOptions, p: Prompter) -> int:
    cfg_path = opts.config
    doc = cf.load(cfg_path)
    services = doc.get("services")
    if services is None:
        services = doc["services"] = CommentedSeq()
    taken = {str(s.get("namespace") or s.get("name")) for s in services if isinstance(s, dict)}
    taken |= {str(s.get("name")) for s in services if isinstance(s, dict)}

    kind = (opts.kind or p.ask("Kind: 'docker' (status commands, containers and logs) or 'ssh' "
                               "(status commands only)", "docker",
                               check=lambda a: None if a in ("docker", "ssh") else "docker or ssh"))
    if kind not in ("docker", "ssh"):
        raise ConfigError("--kind must be docker or ssh")

    def host_ok(a: str) -> str | None:
        return None if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", a) else "a host name or IPv4 address"

    host = opts.host or p.ask("Host name or address", "", check=lambda a: host_ok(a) if a else "required")
    if err := host_ok(host):
        raise ConfigError(f"--host: {err}")

    def name_ok(a: str) -> str | None:
        if not NAMESPACE.fullmatch(a):
            return "letters, digits and _ only"
        return f"{a!r} is already used" if a in taken else None

    name = opts.name or p.ask("Namespace (tools appear as <namespace>__exec)", _default_name(host, taken),
                              check=name_ok)
    if err := name_ok(name):
        raise ConfigError(f"--name: {err}")
    user = opts.user or p.ask("SSH user", getpass.getuser(),
                              check=lambda a: None if re.fullmatch(r"[a-z_][a-z0-9_.-]*", a) else "a user name")
    port = opts.port or int(p.ask("SSH port", "22", check=_port))
    key_file = opts.key_file or p.ask("Private key file", _default_key_file())
    docker_bin, sudo = "docker", False
    if kind == "docker":
        docker_bin = opts.docker_bin or p.ask("docker command on that host", "docker",
                                              check=lambda a: None if re.fullmatch(r"[A-Za-z0-9_./-]+", a)
                                              else "a command or path")
        sudo = opts.sudo if opts.sudo is not None else p.yes("Does docker need sudo there?", False)

    svc = CommentedMap()
    svc["name"] = name
    svc["namespace"] = name
    svc["connector"] = "ssh"
    svc["enabled"] = True
    svc["host"] = host
    if port != 22:
        svc["port"] = port
    svc["user"] = user
    svc["key_file"] = key_file
    svc["timeout"] = 30
    if kind == "docker":
        svc["docker"] = docker_bin
        svc["docker_sudo"] = sudo
    cmds = CommentedSeq(host_patterns(kind, docker_bin, sudo))
    svc["allowed_commands"] = cmds
    services.append(svc)
    if len(services) > 1:
        services.yaml_set_comment_before_after_key(len(services) - 1, before="\n")  # blank line

    env_path = Path(os.getenv("LOOM_ENV_FILE") or cfg_path.parent / ".env")
    cf.validate(doc, cf.environment(env_path), config_dir=cfg_path.parent)
    shutil.copy2(cfg_path, cfg_path.with_name(cfg_path.name + ".bak"))
    cf.write_atomic(cfg_path, cf.dumps(doc))
    p.say(f"Added {kind} host '{name}' ({user}@{host}:{port}) to {cfg_path} "
          f"(previous version: {cfg_path.name}.bak). Tools: {name}__exec"
          + (f", {name}__docker_ps, {name}__docker_logs" if kind == "docker" else "") + ".")

    kh = opts.known_hosts or Path("~/.ssh/known_hosts").expanduser()
    known = host_key_known(host, port, kh)
    if known is False:
        p.say(f"Loom verifies host keys and {host} is not in {kh} yet.")
        if not (p.interactive and _trust_host_key(host, port, kh, p)):
            target = host if port == 22 else f"-p {port} {host}"
            p.say(f"  Until it is, calls to {name} will fail. Add it after checking the fingerprint:\n"
                  f"    ssh-keyscan {target} >> {kh}")
    p.say("Restart Loom to load it. Widen what it may run under services → "
          f"{name} → allowed_commands (whole-command regexes).")
    return 0
