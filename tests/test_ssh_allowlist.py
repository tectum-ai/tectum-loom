"""SSH exec allow-list: every known bypass is refused, every shipped command still works.

The shipped `loom.example.yaml` is loaded for real (through `config.parse`), so these tests
guard both the checker in `connectors/ssh.py` and the patterns new installs start from.
No network: `check_allowed` is pure, and `run` is exercised with `_exec` stubbed out.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import yaml  # noqa: E402

from tectum_loom.config import parse  # noqa: E402
from tectum_loom.connectors.base import ConnectorError  # noqa: E402
from tectum_loom.connectors.ssh import SSHConnector  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DUMMY_ENV = {"LOOM_AUTH_KEY": "test-master-key-0123456789abcdef0123456789"}


def shipped_ssh_connectors() -> dict[str, SSHConnector]:
    raw = yaml.safe_load((ROOT / "src" / "tectum_loom" / "loom.example.yaml").read_text())
    cfg = parse(raw, dict(DUMMY_ENV))
    return {s.namespace: SSHConnector(s.name, s.options)
            for s in cfg.services if s.connector == "ssh"}


SHIPPED = shipped_ssh_connectors()

# Commands each shipped namespace must still accept.
LEGIT = {
    "app": [
        "docker ps", "docker ps -a", "docker logs web --tail 50",
        "docker stats --no-stream", "docker stats --no-stream ollama open-webui",
        "docker compose ls", "docker compose -p stack ps", "docker compose -p stack logs --tail 20",
        "curl -s http://localhost", "curl -s http://localhost:9001/health",
        "curl -s http://127.0.0.1:11434/api/tags",
        "systemctl status", "systemctl status tectum-loom", "systemctl status tectum-loom --no-pager",
        "systemctl is-active tectum-loom", "systemctl status getty@tty1",
        "systemctl list-units", "systemctl list-units --type=service --state=running --no-pager",
        "ls", "ls -la", "ls -la /srv", "cat /proc/meminfo", "cat /proc/cpuinfo", "cat /proc/loadavg",
    ],
    "nas": [
        "df -h", "df -h /volume1", "sudo /usr/local/bin/docker ps",
        "sudo /usr/local/bin/docker ps -a", "sudo /usr/local/bin/docker logs searxng --tail 50",
        "sudo /usr/local/bin/docker stats --no-stream", "sudo /usr/local/bin/docker compose ls",
        "sudo /usr/local/bin/docker compose -p stack ps",
    ],
    "router": [
        "cat /proc/meminfo", "ip addr", "ip route", "ip link", "ip link show", "ip -4 addr show dev br0",
    ],
}

# Bypasses that must be refused on EVERY shipped namespace. The first block is the set
# the release audit demonstrated against the old prefix matcher.
BYPASSES = [
    # demonstrated in the audit
    "ls; id", "ls $(id)", "cat /home/user/repo/tectum-loom/.env",
    "docker run --rm -v /:/h alpine id",
    # chaining and substitution
    "ls && id", "ls || id", "ls & id", "ls | sh", "ls `id`", "ls ${HOME}", "ls $HOME",
    "ls\nid", "ls\rid", "ls\x00id", "ls\tid", "ls > /tmp/x", "ls < /etc/passwd", "ls >> /tmp/x",
    "ls;id", "ls ;id", "ls (id)", "docker ps\nid", "df -h; id",
    # quoting, escapes, globs, expansion, comments
    "ls 'x'", 'ls "x"', "ls \\x", "ls *", "ls /etc/pass?d", "ls [ab]", "ls {a,b}", "ls ~",
    "ls ~root", "ls !x", "ls #x", "cat /proc/meminf?", "cat /proc/{meminfo,../etc/shadow}",
    "ls\uff1bid", "ls\u037eid",  # fullwidth semicolon, Greek question mark
    # secret files and reading outside allowed paths
    "cat .env", "cat /home/user/.ssh/id_ed25519", "cat /etc/passwd", "cat /etc/shadow",
    "cat /proc/self/environ", "cat /proc/1/environ", "cat /proc/self/root/etc/shadow",
    "cat /proc/self/cwd/.env", "cat /proc/1/root/home/user/repo/tectum-loom/.env",
    "cat /proc/../home/user/.env", "cat /proc/meminfo /etc/passwd", "cat /proc/kcore",
    "cat", "cat -", "head /etc/passwd", "tail -n 5 /etc/passwd",
    "ls /home/user/.ssh", "ls -la /root", "ls ../..", "ls /home/user/repo/../.ssh",
    # docker that runs code or reaches the host
    "docker exec -it ollama sh", "docker exec ollama id", "docker cp ollama:/etc/passwd /tmp/p",
    "docker create alpine", "docker container run alpine", "docker compose run x sh",
    "docker compose exec x sh", "docker compose -p tectum exec x sh", "docker build .",
    "docker -H tcp://192.0.2.9:2375 ps", "docker --host=tcp://192.0.2.9:2375 ps",
    "docker ps --format {{.ID}}", "docker logs x --tail 50 -v /:/h",
    "sudo /usr/local/bin/docker run --rm -v /:/h alpine id",
    "sudo /usr/local/bin/docker exec searxng sh", "sudo -u root docker run alpine",
    "sudo /usr/local/bin/docker compose -p x run svc sh",
    "sudo /usr/local/bin/docker logs x --tail 50 --privileged",
    # wrappers and interpreters (no metacharacters needed)
    "bash -c id", "sh -c id", "env cat /etc/passwd", "env id", "xargs id", "nohup id",
    "timeout 5 id", "python3 -c id", "perl -e id", "find / -name x -exec id", "awk BEGIN",
    "busybox sh", "sudo bash", "sudo -u root bash", "sudo -i", "sudo su",
    # extra arguments beyond what a pattern permits
    "df -h -x tmpfs", "df -h /volume1 /", "docker ps -a --no-trunc", "docker ps -q -a",
    "docker logs x --tail 50 --details", "docker logs x", "docker stats",
    "git log --output=/tmp/x", "git diff --ext-diff", "git -c core.pager=id log",
    "git status --porcelain -z", "ls -la /tmp /home",
    "curl -s http://localhost@evil.example", "curl -s http://localhost.evil.example",
    "curl -s http://localhost:9001/x -o /tmp/x", "curl -s -K /etc/passwd http://localhost",
    "curl http://localhost", "curl -s http://localhost/?x", "curl -s http://evil.example",
    "curl -s file:///etc/passwd",
    "systemctl stop tectum-loom", "systemctl restart tectum-loom", "systemctl status -Hroot@evil",
    "systemctl status tectum-loom --host=evil", "systemctl is-active x y",
    "ip link set eth0 down", "ip route add 0.0.0.0/0 via 192.0.2.9", "ip addr flush dev eth0",
    "ip addr show dev eth0 extra", "ubnt-device-info -x", "ubnt-device-info a b",
    # empties
    "", " ", "   ",
]


class TestShippedConfig(unittest.TestCase):
    def test_every_ssh_namespace_is_covered(self):
        self.assertEqual(set(SHIPPED), set(LEGIT))

    def test_legitimate_commands_still_pass(self):
        for ns, commands in LEGIT.items():
            for cmd in commands:
                with self.subTest(namespace=ns, command=cmd):
                    SHIPPED[ns].check_allowed(cmd)

    def test_bypasses_refused_on_every_namespace(self):
        for ns, conn in SHIPPED.items():
            for cmd in BYPASSES:
                with self.subTest(namespace=ns, command=repr(cmd)):
                    with self.assertRaises(ConnectorError):
                        conn.check_allowed(cmd)

    def test_docker_shortcuts_pass_their_own_allow_list(self):
        for ns in ("app", "nas"):
            conn = SHIPPED[ns]
            with self.subTest(namespace=ns):
                conn.check_allowed(conn._docker("ps"))
                conn.check_allowed(conn._docker("logs ollama --tail 50"))
                conn.check_allowed(conn._docker("logs ollama --tail 5000"))


class TestHardDenialsBeatPatterns(unittest.TestCase):
    """A careless pattern must not reopen what the checker denies outright."""

    def conn(self, *patterns: str, **opts) -> SSHConnector:
        return SSHConnector("t", {"host": "h", "user": "u", "allowed_commands": list(patterns), **opts})

    def test_match_everything_pattern_still_blocks_metacharacters_and_wrappers(self):
        c = self.conn(".*")
        c.check_allowed("uptime")
        for cmd in ("ls; id", "ls $(id)", "bash -c id", "sh -c id", "env id", "python3 -c x",
                    "cat /etc/passwd", "docker run alpine", "ls /home/user/.ssh", "cat .env"):
            with self.subTest(command=cmd), self.assertRaises(ConnectorError):
                c.check_allowed(cmd)

    def test_broad_docker_pattern_cannot_run_or_exec(self):
        c = self.conn("docker .*", "sudo .*")
        c.check_allowed("docker ps")
        for cmd in ("docker run --rm -v /:/h alpine id", "docker exec x sh", "docker cp x:/a /b",
                    "docker container run alpine", "docker compose exec x sh", "docker -H tcp://x ps",
                    "docker ps --mount=type=bind", "sudo -u root docker run alpine",
                    "sudo -g docker /usr/bin/docker exec x sh"):
            with self.subTest(command=cmd), self.assertRaises(ConnectorError):
                c.check_allowed(cmd)

    def test_broad_cat_pattern_only_reads_readable_paths(self):
        c = self.conn("cat .*", "head .*")
        c.check_allowed("cat /proc/meminfo")
        c.check_allowed("cat /sys/class/net/eth0/speed")
        for cmd in ("cat /etc/passwd", "cat /home/user/notes.txt", "cat notes.txt",
                    "cat /proc/meminfo /etc/passwd", "head -n 1 /etc/hostname", "cat",
                    "cat /proc/self/environ", "cat /proc/42/root/etc/hostname"):
            with self.subTest(command=cmd), self.assertRaises(ConnectorError):
                c.check_allowed(cmd)

    def test_readable_paths_is_configurable(self):
        c = self.conn("cat /srv/public/[a-z]+[.]txt", readable_paths=["/srv/public/"])
        c.check_allowed("cat /srv/public/readme.txt")
        with self.assertRaises(ConnectorError):
            c.check_allowed("cat /proc/meminfo")

    def test_disabling_metacharacter_rejection_is_ignored(self):
        c = self.conn(".*", reject_shell_metacharacters=False)
        with self.assertRaises(ConnectorError):
            c.check_allowed("ls; id")

    def test_prefix_patterns_no_longer_permit_suffixes(self):
        c = self.conn("^df -h", "^ls")
        c.check_allowed("df -h")
        c.check_allowed("ls")
        for cmd in ("df -h /", "ls -la", "lsblk", "df -hx"):
            with self.subTest(command=cmd), self.assertRaises(ConnectorError):
                c.check_allowed(cmd)

    def test_rejection_messages_name_the_rule(self):
        c = self.conn(".*")
        with self.assertRaisesRegex(ConnectorError, "metacharacters"):
            c.check_allowed("ls; id")
        with self.assertRaisesRegex(ConnectorError, "protected path"):
            c.check_allowed("ls /home/user/.ssh")
        with self.assertRaisesRegex(ConnectorError, "never permitted"):
            c.check_allowed("docker run alpine")
        with self.assertRaisesRegex(ConnectorError, "may only read"):
            c.check_allowed("cat /etc/hostname")
        with self.assertRaisesRegex(ConnectorError, "allow-list"):
            self.conn("df -h").check_allowed("df -i")


class TestRunNeverExecutesARefusedCommand(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_commands_never_reach_the_host(self):
        conn = SHIPPED["app"]
        sent: list[str] = []

        async def fake_exec(cmd, stdin):
            sent.append(cmd)
            return "ok"

        conn._exec = fake_exec  # type: ignore[method-assign]
        for cmd in ("ls; id", "cat /home/user/repo/tectum-loom/.env", "docker run --rm -v /:/h alpine id"):
            with self.subTest(command=cmd), self.assertRaises(ConnectorError):
                await conn.invoke("exec", {"command": cmd})
        self.assertEqual(sent, [])
        self.assertEqual(await conn.invoke("exec", {"command": "cat /proc/loadavg"}), "ok")
        self.assertEqual(await conn.invoke("docker_ps", {}), "ok")
        self.assertEqual(await conn.invoke("docker_logs", {"container": "ollama", "tail": 10**9}), "ok")
        self.assertEqual(sent, ["cat /proc/loadavg", "docker ps", "docker logs ollama --tail 5000"])

    async def test_sudo_password_still_fed_on_allowed_commands(self):
        opts = dict(SHIPPED["nas"].options, password="pw")
        conn = SSHConnector("nas", opts)
        seen = []

        async def fake_exec(cmd, stdin):
            seen.append((cmd, stdin))
            return "ok"

        conn._exec = fake_exec  # type: ignore[method-assign]
        await conn.invoke("docker_ps", {})
        self.assertEqual(seen, [("sudo -S -p '' /usr/local/bin/docker ps", "pw\n")])



class TestHostKeyVerification(unittest.IsolatedAsyncioTestCase):
    """Host keys are checked by default; only insecure_skip_host_key: true turns that off."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.calls: list[dict] = []

        async def fake_connect(**kwargs):
            self.calls.append(kwargs)
            return object()

        self._patches = [
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch("tectum_loom.connectors.ssh.asyncssh.connect", fake_connect),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def conn(self, **opts) -> SSHConnector:
        return SSHConnector("t", {"host": "192.0.2.10", "user": "u", "allowed_commands": ["uptime"], **opts})

    async def test_default_verifies_against_user_known_hosts(self):
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "known_hosts").write_text("")
        await self.conn()._connect()
        self.assertEqual(self.calls[-1]["known_hosts"], str(self.home / ".ssh" / "known_hosts"))

    async def test_missing_known_hosts_refuses_to_connect(self):
        with self.assertRaisesRegex(ConnectorError, "cannot verify the host key.*ssh-keyscan"):
            await self.conn()._connect()
        self.assertEqual(self.calls, [], "must not connect unverified")

    async def test_explicit_known_hosts_path(self):
        kh = self.home / "loom_known_hosts"
        kh.write_text("")
        await self.conn(known_hosts=str(kh))._connect()
        self.assertEqual(self.calls[-1]["known_hosts"], str(kh))
        await self.conn(known_hosts="~/loom_known_hosts")._connect()
        self.assertEqual(self.calls[-1]["known_hosts"], str(kh))

    async def test_explicit_opt_out_disables_checking_with_a_warning(self):
        with self.assertLogs("tectum_loom.connectors.ssh", "WARNING") as logs:
            await self.conn(insecure_skip_host_key=True)._connect()
        self.assertIsNone(self.calls[-1]["known_hosts"])
        self.assertIn("host-key verification is OFF", logs.output[0])

    async def test_only_literal_true_opts_out(self):
        # A missing/empty/false/"yes"-string option must never silently disable checking.
        for value in (False, None, "", "true", "yes", 1):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ConnectorError, "cannot verify the host key"):
                    await self.conn(insecure_skip_host_key=value)._connect()
        # Nor can known_hosts be "switched off" by blanking it.
        for value in (None, "", False):
            with self.subTest(known_hosts=value):
                with self.assertRaisesRegex(ConnectorError, "cannot verify the host key"):
                    await self.conn(known_hosts=value)._connect()
        self.assertEqual(self.calls, [])

    async def test_mismatched_host_key_gives_an_actionable_error(self):
        import asyncssh
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "known_hosts").write_text("")

        async def reject(**kwargs):
            raise asyncssh.HostKeyNotVerifiable("Host key is not trusted")

        with mock.patch("tectum_loom.connectors.ssh.asyncssh.connect", reject):
            with self.assertRaisesRegex(ConnectorError, "host key of 192.0.2.10 .*investigate"):
                await self.conn()._connect()

    async def test_failed_verification_is_reported_by_the_probe_not_raised(self):
        probe = await self.conn().probe()
        self.assertFalse(probe.ok)
        self.assertIn("cannot verify the host key", probe.detail)

if __name__ == "__main__":
    unittest.main()
