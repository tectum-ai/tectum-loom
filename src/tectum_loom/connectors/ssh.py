"""SSH connector — allow-listed remote execution on one host.

Tools: `exec` (any command matching the allow-list), `docker_ps`, `docker_logs`.

Every command — including the docker shortcuts — must pass `check_allowed` before
it runs. No patterns means nothing runs. The liveness probe is the one thing that
bypasses the check: it runs a fixed `echo` over the same connection.

`check_allowed` is fail-closed and applies, in order:

1. **Character whitelist.** Only `A-Z a-z 0-9`, space and `. _ / : = , @ % + -` may
   appear. Everything a POSIX shell treats specially — `; & | ` $ ( ) < >`, newline,
   quotes, backslash, globs, braces, `~`, `!`, `#` — is rejected, so the words the
   shell runs are exactly the words that were matched.
2. **Hard denials** no pattern can override: docker/podman subcommands that run code
   or reach the host (`run`, `exec`, `create`, `cp`, `build`, …) and host-access flags
   (`-v`, `--mount`, `--privileged`, `-H`, …); path arguments that climb (`..`) or name
   secrets (`.env`, `.ssh/`, private keys, `/etc/shadow`, …); and file readers (`cat`,
   `head`, `tail`, …) on anything outside `readable_paths`.
3. **Whole-command match.** The command must `fullmatch` one of `allowed_commands`.
   A pattern is the complete grammar of a command, arguments included: `df -h` permits
   `df -h` and nothing else. (Before 1.0.1 patterns were prefix matches; prefix-style
   patterns now permit only their literal text — rewrite them to spell out arguments.)

Options:
    host, port (22), user
    key_file       private key path (~ expanded)
    password       optional; also fed to `sudo -S` when a command starts with `sudo `
    known_hosts    known_hosts file the host key is verified against
                   (default ~/.ssh/known_hosts; it must exist and list the host)
    insecure_skip_host_key   true turns host-key verification OFF (logged as a warning
                   on every connect). Only for throwaway lab hosts: without it, anyone who
                   can intercept the connection can impersonate the host, and receive the
                   sudo password if one is configured.
    timeout        per-command seconds (default 30)
    docker         path to the docker binary for the shortcuts (default: docker)
    docker_sudo    prefix the shortcuts with sudo (default: true when password is set,
                   else false)
    allowed_commands   list of regex patterns, each matched against the WHOLE command
    readable_paths     path prefixes file readers (cat, head, tail, …) may open
                       (default: /proc/ and /sys/)
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any

import asyncssh

from .base import Connector, ConnectorError, Probe, ToolSpec

log = logging.getLogger("tectum_loom.connectors.ssh")

# The only characters a command may contain. Nothing here means anything to a shell
# beyond word splitting on the space, so what was matched is what runs.
_SAFE_COMMAND = re.compile(r"[A-Za-z0-9 ._/:=,@%+-]+")

# docker/podman words that execute code in a container, write to it, build images or
# point the client at another daemon. Denied wherever they appear after the binary,
# whatever the patterns say.
_DOCKER_BINARIES = frozenset({"docker", "podman"})
_DOCKER_DENY = frozenset({
    "run", "exec", "create", "cp", "attach", "build", "buildx", "builder", "commit",
    "import", "load", "plugin", "debug", "update", "container", "context",
    "-v", "--volume", "--volumes-from", "--mount", "--privileged", "--pid", "--ipc",
    "--cap-add", "--device", "--security-opt", "-H", "--host", "--config", "--context",
})
_DOCKER_DENY_PREFIX = ("--volume=", "--mount=", "--pid=", "--ipc=", "--cap-add=", "--device=",
                       "--security-opt=", "--host=", "--config=", "--context=", "-H=", "-v=")

# Any argument naming one of these is refused outright.
_SENSITIVE_PATH = re.compile(
    r"(^|/)\.\.(/|$)"                         # climbing out of a directory
    r"|(^|/)\.env"                             # .env, .env.local, …
    r"|(^|/)\.(ssh|gnupg|aws|kube|docker)(/|$)"
    r"|(^|/)\.(netrc|pgpass|git-credentials)$"
    r"|(^|/)id_(rsa|dsa|ecdsa|ed25519)"
    r"|\.(pem|key|p12|pfx)$"
    r"|^/etc/(shadow|gshadow|sudoers)"
    r"|^/root(/|$)"
    # Per-process /proc trees reach other processes' environments (environ) and the
    # whole filesystem (root/, cwd/, fd/), so /proc/ as a readable prefix must not
    # include them. Top-level files such as /proc/meminfo stay reachable.
    r"|^/proc/+(self|thread-self|[0-9]+)(/|$)"
    r"|^/proc/+(kcore|kmem|mem)$"
)

# Commands that print a file's contents. Their path arguments must sit under one of
# the connector's `readable_paths`.
_FILE_READERS = frozenset({"cat", "tac", "head", "tail", "less", "more", "strings", "od",
                           "xxd", "hexdump", "base64", "nl", "grep", "sed", "awk"})
_DEFAULT_READABLE = ("/proc/", "/sys/")

# Programs that run another program or interpret code from their arguments. Any of
# them as the command (after sudo) defeats the allow-list, e.g. `bash -c id` needs no
# metacharacters at all.
_WRAPPERS = frozenset({
    "sh", "bash", "dash", "zsh", "ksh", "csh", "tcsh", "fish", "ash", "busybox",
    "env", "xargs", "nohup", "timeout", "nice", "ionice", "stdbuf", "chroot", "setsid",
    "script", "su", "runuser", "doas", "pkexec", "watch", "flock", "unshare", "nsenter",
    "find", "eval", "exec", "command", "builtin", "source", ".",
    "python", "python2", "python3", "perl", "ruby", "node", "php", "lua", "tclsh", "awk",
    "gawk", "mawk", "sed", "vi", "vim", "less", "more", "man", "ssh", "scp", "rsync",
    "socat", "nc", "ncat", "telnet", "openssl", "tee", "dd", "install", "cp", "mv", "ln",
})

# sudo options that take a value (`sudo -u root …`), so the value is not the program.
_SUDO_VALUE_FLAGS = frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t", "-T", "-R"})


class SSHConnector(Connector):
    kind = "ssh"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.host = str(self.require("host"))
        self.port = int(self.opt("port", 22))
        self.user = str(self.require("user"))
        key = self.opt("key_file")
        self.key_file = Path(str(key)).expanduser() if key else None
        self.password = str(self.opt("password") or "") or None
        self.skip_host_key = self.opt("insecure_skip_host_key", False) is True
        self.known_hosts = Path(str(self.opt("known_hosts") or "~/.ssh/known_hosts")).expanduser()
        self.timeout = float(self.opt("timeout", 30))
        self.docker_bin = str(self.opt("docker", "docker"))
        self.docker_sudo = bool(self.opt("docker_sudo", self.password is not None))
        if self.opt("reject_shell_metacharacters") is False:
            log.warning("[%s] reject_shell_metacharacters: false is ignored — shell "
                        "metacharacters are always rejected", name)
        self._patterns = [re.compile(str(p)) for p in (self.opt("allowed_commands") or [])]
        self.readable_paths = tuple(str(p) for p in (self.opt("readable_paths") or _DEFAULT_READABLE))
        self._conn: asyncssh.SSHClientConnection | None = None
        self._lock = asyncio.Lock()
        self._warned_key = False

    # ── connection ───────────────────────────────────────────────────────

    async def open(self) -> None:
        await self._connect()

    async def _connect(self) -> None:
        kwargs: dict[str, Any] = {"host": self.host, "port": self.port, "username": self.user}
        if self.skip_host_key:
            log.warning("[%s] host-key verification is OFF for %s (insecure_skip_host_key: true)",
                        self.name, self.host)
            kwargs["known_hosts"] = None
        else:
            if not self.known_hosts.is_file():
                raise ConnectorError(
                    f"cannot verify the host key of {self.host}: {self.known_hosts} does not exist. "
                    f"Add the host with `ssh-keyscan -p {self.port} {self.host} >> {self.known_hosts}` "
                    "and check the fingerprint, or set `known_hosts:` on this service")
            kwargs["known_hosts"] = str(self.known_hosts)
        if self.key_file and self.key_file.exists():
            kwargs["client_keys"] = [str(self.key_file)]
        elif self.key_file and not self._warned_key:
            self._warned_key = True
            log.warning("[%s] key_file %s not found — relying on agent/password", self.name, self.key_file)
        if self.password:
            kwargs["password"] = self.password
        try:
            self._conn = await asyncio.wait_for(asyncssh.connect(**kwargs), timeout=15)
        except asyncssh.HostKeyNotVerifiable as e:
            raise ConnectorError(
                f"host key of {self.host} is not in {self.known_hosts} or does not match it ({e}). "
                f"If the host is new, add it with `ssh-keyscan -p {self.port} {self.host} >> "
                f"{self.known_hosts}` and check the fingerprint; if it changed unexpectedly, "
                "investigate before trusting it") from None
        log.info("[%s] connected to %s@%s:%d", self.name, self.user, self.host, self.port)

    async def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    async def _session(self) -> asyncssh.SSHClientConnection:
        if self._conn is None or self._conn.is_closed():
            async with self._lock:
                if self._conn is None or self._conn.is_closed():
                    await self._connect()
        assert self._conn is not None
        return self._conn

    # ── tools ────────────────────────────────────────────────────────────

    async def tools(self) -> list[ToolSpec]:
        patterns = [p.pattern for p in self._patterns]
        return [
            ToolSpec("exec", f"Run an allow-listed shell command on {self.host}. Allowed: {patterns}",
                     {"type": "object",
                      "properties": {"command": {"type": "string", "description": "Command line"}},
                      "required": ["command"]}, read_only=False),
            ToolSpec("docker_ps", f"List running containers on {self.host}"),
            ToolSpec("docker_logs", f"Tail a container's logs on {self.host}",
                     {"type": "object",
                      "properties": {"container": {"type": "string"},
                                     "tail": {"type": "integer", "default": 50}},
                      "required": ["container"]}),
        ]

    def _docker(self, rest: str) -> str:
        prefix = "sudo " if self.docker_sudo else ""
        return f"{prefix}{self.docker_bin} {rest}"

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        if tool == "exec":
            command = str(args["command"])
        elif tool == "docker_ps":
            command = self._docker("ps")
        elif tool == "docker_logs":
            container = str(args["container"])
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", container):
                raise ConnectorError("container must be a plain container name")
            tail = max(1, min(int(args.get("tail", 50)), 5000))
            command = self._docker(f"logs {container} --tail {tail}")
        else:
            raise ConnectorError(f"unknown tool {tool!r}")
        return await self.run(command)

    # ── execution ────────────────────────────────────────────────────────

    def check_allowed(self, command: str) -> None:
        """Raise ConnectorError unless `command` is safe to hand to the remote shell.

        See the module docstring for the three rules. Every rejection names the rule,
        never just "blocked", so an agent can tell a typo from a denied capability.
        """
        if not self._patterns:
            raise ConnectorError("no allowed_commands configured — every command is blocked")
        if not isinstance(command, str) or not command.strip():
            raise ConnectorError("empty command")
        if not _SAFE_COMMAND.fullmatch(command):
            bad = sorted({ch for ch in command if not _SAFE_COMMAND.fullmatch(ch)})
            raise ConnectorError(
                "shell metacharacters, quotes, globs and control characters are not "
                f"permitted (found {''.join(bad)!r}); send one plain command")
        words = command.split()
        self._deny_dangerous(words)
        if not any(p.fullmatch(command) for p in self._patterns):
            raise ConnectorError(f"command blocked by allow-list: {command!r}\n"
                                 "the whole command, arguments included, must match one of: "
                                 f"{[p.pattern for p in self._patterns]}")

    def _deny_dangerous(self, words: list[str]) -> None:
        """Denials that hold regardless of `allowed_commands`."""
        for w in words:
            if _SENSITIVE_PATH.search(w):
                raise ConnectorError(f"argument {w!r} names a protected path")
        prog_at = self._program_index(words)
        prog = words[prog_at].rsplit("/", 1)[-1]
        rest = words[prog_at + 1:]
        if prog in _WRAPPERS:
            raise ConnectorError(f"`{prog}` runs or rewrites other commands and is never "
                                 "permitted through Loom")
        # docker anywhere in the line, not only as the program: `sudo -u x docker run`.
        for j, w in enumerate(words):
            if w.rsplit("/", 1)[-1] in _DOCKER_BINARIES:
                for arg in words[j + 1:]:
                    if arg in _DOCKER_DENY or arg.startswith(_DOCKER_DENY_PREFIX):
                        raise ConnectorError(
                            f"`docker {arg}` is never permitted through Loom "
                            "(it can run code in a container or reach the host)")
        if prog in _FILE_READERS:
            paths = [w for w in rest if not w.startswith("-")]
            if not paths:
                raise ConnectorError(f"`{prog}` needs an explicit path")
            for path in paths:
                if not path.startswith(self.readable_paths):
                    raise ConnectorError(f"`{prog}` may only read under {list(self.readable_paths)}, "
                                         f"not {path!r}")

    @staticmethod
    def _program_index(words: list[str]) -> int:
        """Index of the program actually run, looking past `sudo` and its options."""
        if not words or words[0] != "sudo":
            return 0
        i = 1
        while i < len(words) and words[i].startswith("-"):
            i += 2 if words[i] in _SUDO_VALUE_FLAGS else 1
        if i >= len(words):
            raise ConnectorError("no command after sudo")
        return i

    def with_sudo_stdin(self, command: str) -> tuple[str, str | None]:
        """Turn `sudo X` into `sudo -S X` fed by the password, when we have one."""
        if self.password and command.startswith("sudo ") and not command.startswith(("sudo -S", "sudo -n")):
            return "sudo -S -p '' " + command[len("sudo "):], self.password + "\n"
        return command, None

    async def run(self, command: str) -> str:
        self.check_allowed(command)
        cmd, stdin = self.with_sudo_stdin(command)
        try:
            return await self._exec(cmd, stdin)
        except (asyncssh.DisconnectError, ConnectionResetError, BrokenPipeError, OSError):
            self._conn = None
            return await self._exec(cmd, stdin)

    async def _exec(self, cmd: str, stdin: str | None) -> str:
        conn = await self._session()
        result = await asyncio.wait_for(conn.run(cmd, input=stdin, check=False), timeout=self.timeout)
        out = result.stdout or ""
        if result.exit_status not in (0, None):
            err = (result.stderr or "").strip()
            return f"[exit {result.exit_status}]\n{out}{err}"
        return out

    async def probe(self) -> Probe:
        t0 = time.monotonic()
        try:
            out = await asyncio.wait_for(self._exec("echo loom-ok", None), timeout=8)
            ok = out.strip().endswith("loom-ok")
            return Probe(ok, (time.monotonic() - t0) * 1000, "" if ok else out[:120])
        except Exception as e:  # noqa: BLE001
            self._conn = None
            return Probe(False, -1, f"{type(e).__name__}: {e}")
