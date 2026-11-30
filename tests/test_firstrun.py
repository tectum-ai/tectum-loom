"""`loom init`, `loom init --add-host`, `loom config check|set`, and a fresh install that serves."""

import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from tectum_loom import cli  # noqa: E402
from tectum_loom import configfile as cf  # noqa: E402
from tectum_loom.config import ConfigError, parse_dotenv  # noqa: E402
from tectum_loom.connectors.base import ConnectorError  # noqa: E402
from tectum_loom.connectors.ssh import SSHConnector  # noqa: E402
from tectum_loom.firstrun import HostOptions, InitOptions, Prompter, add_host, host_patterns, init  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


def scripted(*answers: str) -> Prompter:
    it = iter(answers)

    def read() -> str:
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None
    return Prompter(interactive=True, input_fn=read, out=io.StringIO())


def quiet() -> Prompter:
    return Prompter(interactive=False, out=io.StringIO())


class Sandbox(unittest.TestCase):
    """A temp working directory and HOME, with no LOOM_* variables leaking in."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name).resolve()
        (self.dir / "home").mkdir()
        clean = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
        clean["HOME"] = str(self.dir / "home")
        self._env = mock.patch.dict(os.environ, clean, clear=True)
        self._env.start()
        self._cwd = os.getcwd()
        os.chdir(self.dir)

    def tearDown(self):
        os.chdir(self._cwd)
        self._env.stop()
        self._tmp.cleanup()

    def env_values(self) -> dict[str, str]:
        return parse_dotenv((self.dir / ".env").read_text())

    def run_cli(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("sys.stdin", io.StringIO(stdin)):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class TestInit(Sandbox):
    def test_defaults_create_working_private_files(self):
        p = quiet()
        self.assertEqual(init(InitOptions(directory=self.dir), p), 0)
        env = self.env_values()
        self.assertEqual(sorted(env), ["LOOM_AUTH_KEY", "LOOM_KEY_AGENT"])
        self.assertTrue(all(len(v) == 43 for v in env.values()))
        self.assertNotEqual(env["LOOM_AUTH_KEY"], env["LOOM_KEY_AGENT"])
        self.assertEqual(stat.S_IMODE((self.dir / ".env").stat().st_mode), 0o600)
        cfg, report = cf.validate(cf.load(self.dir / "loom.yaml"), env)
        self.assertEqual((report.errors, report.warnings), ([], []))
        self.assertEqual(cfg.gateway.host, "127.0.0.1", "localhost by default")
        self.assertFalse(any(s.enabled for s in cfg.services), "no hosts enabled")
        self.assertEqual([(k.label, sorted(k.namespaces)) for k in cfg.gateway.scoped_keys], [("agent", ["*"])])
        out = p.out.getvalue()
        self.assertIn("LOOM_AUTH_KEY", out)
        for value in env.values():
            self.assertNotIn(value, out, "a key value was printed")

    def test_loom_yaml_differs_from_the_example_only_in_the_agent_keys(self):
        init(InitOptions(directory=self.dir), quiet())
        from test_configfile import changed_lines
        diff = changed_lines(cf.example_text(), (self.dir / "loom.yaml").read_text())
        self.assertEqual(diff, ["-    keys: []", "+    keys:", "+      - key: ${LOOM_KEY_AGENT}",
                                "+        label: agent", "+        namespaces: ['*']"])

    def test_pressing_enter_throughout_equals_defaults(self):
        a, b = self.dir / "a", self.dir / "b"
        a.mkdir(), b.mkdir()
        init(InitOptions(directory=a), quiet())
        init(InitOptions(directory=b), scripted(*[""] * 10))
        self.assertEqual((a / "loom.yaml").read_text(), (b / "loom.yaml").read_text())
        self.assertEqual(sorted(parse_dotenv((a / ".env").read_text())),
                         sorted(parse_dotenv((b / ".env").read_text())))
        # end of input behaves the same as Enter
        c = self.dir / "c"
        c.mkdir()
        init(InitOptions(directory=c), scripted())
        self.assertEqual((a / "loom.yaml").read_text(), (c / "loom.yaml").read_text())

    def test_keys_differ_per_install(self):
        a, b = self.dir / "a", self.dir / "b"
        a.mkdir(), b.mkdir()
        init(InitOptions(directory=a), quiet())
        init(InitOptions(directory=b), quiet())
        ka, kb = parse_dotenv((a / ".env").read_text()), parse_dotenv((b / ".env").read_text())
        self.assertFalse(set(ka.values()) & set(kb.values()))

    def test_lan_opt_in_and_answers(self):
        p = scripted("lan", "loom.home.example", "9100", "9101", "claude-code, ci", "n")
        self.assertEqual(init(InitOptions(directory=self.dir), p), 0)
        cfg, _ = cf.validate(cf.load(self.dir / "loom.yaml"), self.env_values())
        g = cfg.gateway
        self.assertEqual((g.host, g.port, g.status_port), ("0.0.0.0", 9100, 9101))
        for h in ("127.0.0.1:9100", "localhost:9100", "loom.home.example", "loom.home.example:9100"):
            self.assertIn(h, g.allowed_hosts)
        self.assertNotIn("127.0.0.1:9000", g.allowed_hosts)
        self.assertEqual(sorted(k.label for k in g.scoped_keys), ["ci", "claude-code"])
        self.assertEqual(sorted(self.env_values()),
                         ["LOOM_AUTH_KEY", "LOOM_KEY_CI", "LOOM_KEY_CLAUDE_CODE"])

    def test_bad_answers_are_asked_again(self):
        p = scripted("wan", "local", "99999", "9000", "", "Bad Name!", "ok", "")
        self.assertEqual(init(InitOptions(directory=self.dir), p), 0)
        out = p.out.getvalue()
        self.assertIn("local or lan", out)
        self.assertIn("a port number", out)
        self.assertIn("names are lower-case", out)

    def test_no_agents(self):
        init(InitOptions(directory=self.dir, agents=""), quiet())
        self.assertEqual(sorted(self.env_values()), ["LOOM_AUTH_KEY"])
        self.assertIn("keys: []", (self.dir / "loom.yaml").read_text())

    def test_never_overwrites_without_force(self):
        init(InitOptions(directory=self.dir), quiet())
        before = {f: (self.dir / f).read_bytes() for f in ("loom.yaml", ".env")}
        p = quiet()
        self.assertEqual(init(InitOptions(directory=self.dir), p), 2)
        self.assertIn("nothing was changed", p.out.getvalue())
        self.assertEqual({f: (self.dir / f).read_bytes() for f in before}, before)
        # only one of the two present still refuses
        (self.dir / "loom.yaml").unlink()
        self.assertEqual(init(InitOptions(directory=self.dir), quiet()), 2)
        self.assertEqual((self.dir / ".env").read_bytes(), before[".env"])

    def test_force_backs_up_first_and_keeps_other_env_lines(self):
        init(InitOptions(directory=self.dir), quiet())
        env = cf.EnvFile.load(self.dir / ".env")
        env.set("SYNOLOGY_PASS", "backend-secret-value")
        env.save()
        old_env = (self.dir / ".env").read_text()
        old_yaml = (self.dir / "loom.yaml").read_text()
        self.assertEqual(init(InitOptions(directory=self.dir, force=True), quiet()), 0)
        backups = {b.name.split(".bak-")[0]: b for b in self.dir.glob("*.bak-*")}
        self.assertEqual(backups[".env"].read_text(), old_env)
        self.assertEqual(backups["loom.yaml"].read_text(), old_yaml)
        self.assertEqual(stat.S_IMODE(backups[".env"].stat().st_mode), 0o600)
        new = self.env_values()
        self.assertEqual(new["SYNOLOGY_PASS"], "backend-secret-value")
        self.assertNotEqual(new["LOOM_AUTH_KEY"], parse_dotenv(old_env)["LOOM_AUTH_KEY"], "keys rotated")

    def test_invalid_flags_fail_before_writing(self):
        with self.assertRaises(ConfigError):
            init(InitOptions(directory=self.dir, agents="Bad!"), quiet())
        with self.assertRaises(ConfigError):
            init(InitOptions(directory=self.dir, port=9000, status_port=9000), quiet())
        self.assertEqual(list(self.dir.glob("loom.yaml")) + list(self.dir.glob(".env")), [])


class TestAddHost(Sandbox):
    def setUp(self):
        super().setUp()
        init(InitOptions(directory=self.dir), quiet())
        self.kh = self.dir / "home" / ".ssh" / "known_hosts"

    def add(self, **kw):
        p = quiet()
        rc = add_host(HostOptions(config=self.dir / "loom.yaml", known_hosts=self.kh, **kw), p)
        return rc, p.out.getvalue()

    def test_docker_host_is_added_enabled_with_a_read_only_allow_list(self):
        before = (self.dir / "loom.yaml").read_text()
        rc, out = self.add(host="192.0.2.50", user="ops", sudo=True, docker_bin="/usr/local/bin/docker")
        self.assertEqual(rc, 0)
        doc = cf.load(self.dir / "loom.yaml")
        cfg, report = cf.validate(doc, self.env_values())
        self.assertEqual(report.errors, [])
        svc = next(s for s in cfg.services if s.namespace == "host_192_0_2_50")
        self.assertTrue(svc.enabled)
        self.assertEqual((svc.options["host"], svc.options["user"], svc.options["docker_sudo"]),
                         ("192.0.2.50", "ops", True))
        self.assertTrue((self.dir / "loom.yaml").read_text().startswith(before.rstrip("\n")),
                        "the rest of the file is untouched; the host is appended")
        self.assertEqual((self.dir / "loom.yaml.bak").read_text(), before)
        self.assertIn("ssh-keyscan 192.0.2.50", out)           # known_hosts does not list it

        conn = SSHConnector("t", svc.options)
        for ok in ("df -h", "uptime", "cat /proc/loadavg", "sudo /usr/local/bin/docker ps",
                   "sudo /usr/local/bin/docker logs web --tail 50", "systemctl status nginx"):
            conn.check_allowed(ok)
        for bad in ("ls; id", "sudo /usr/local/bin/docker run --rm -v /:/h alpine",
                    "sudo /usr/local/bin/docker exec web sh", "cat /etc/shadow", "bash -c id"):
            with self.subTest(bad=bad), self.assertRaises(ConnectorError):
                conn.check_allowed(bad)

    def test_ssh_kind_has_no_docker_patterns(self):
        self.assertFalse(any("docker" in p for p in host_patterns("ssh", "docker", False)))
        rc, _ = self.add(kind="ssh", host="web1.example", user="ops")
        self.assertEqual(rc, 0)
        doc = cf.load(self.dir / "loom.yaml")
        svc = next(s for s in doc["services"] if s["name"] == "web1")
        self.assertNotIn("docker", svc)
        self.assertFalse(any("docker" in c for c in svc["allowed_commands"]))

    def test_known_host_needs_no_keyscan_hint(self):
        import shutil
        if not shutil.which("ssh-keygen"):
            self.skipTest("ssh-keygen not installed")
        self.kh.parent.mkdir(parents=True)
        key = ("192.0.2.51 ssh-ed25519 "
               "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n")
        self.kh.write_text(key)
        _, out = self.add(host="192.0.2.51", user="ops")
        self.assertNotIn("ssh-keyscan", out)

    def test_interactive_answers(self):
        p = scripted("ssh", "192.0.2.60", "", "deploy", "2222", "~/.ssh/id_ed25519")
        self.assertEqual(add_host(HostOptions(config=self.dir / "loom.yaml", known_hosts=self.kh), p), 0)
        svc = next(s for s in cf.load(self.dir / "loom.yaml")["services"] if s["name"] == "host_192_0_2_60")
        self.assertEqual((svc["user"], svc["port"]), ("deploy", 2222))
        self.assertIn("-p 2222 192.0.2.60", p.out.getvalue())

    def test_refusals(self):
        self.add(host="192.0.2.50", user="ops")
        with self.assertRaisesRegex(ConfigError, "already used"):
            self.add(host="192.0.2.50", name="host_192_0_2_50", user="ops")
        with self.assertRaisesRegex(ConfigError, "required"):
            self.add(user="ops")
        with self.assertRaisesRegex(ConfigError, "host name or IPv4"):
            self.add(host="bad host;", user="ops")

    def test_cli_add_host_needs_an_existing_config(self):
        (self.dir / "loom.yaml").unlink()
        rc, _, err = self.run_cli("init", "--add-host", "--defaults", "--host", "192.0.2.5")
        self.assertEqual(rc, 2)
        self.assertIn("loom init", err)


class TestConfigCommands(Sandbox):
    def setUp(self):
        super().setUp()
        rc, self.init_out, _ = self.run_cli("init", "--defaults")
        self.assertEqual(rc, 0)

    def test_check_ok_and_legacy_check(self):
        rc, out, _ = self.run_cli("config", "check")
        self.assertEqual(rc, 0)
        self.assertIn("ok: Tectum Loom", out)
        self.assertNotIn("warning", out)
        rc, out2, _ = self.run_cli("--check")
        self.assertEqual((rc, out2), (0, out))

    def test_check_warns_on_loose_env_mode_and_stale_allowed_hosts(self):
        os.chmod(".env", 0o644)
        text = Path("loom.yaml").read_text().replace("port: 9000 ", "port: 9555 ")
        Path("loom.yaml").write_text(text)
        rc, out, _ = self.run_cli("config", "check")
        self.assertEqual(rc, 0)
        self.assertIn("chmod 600", out)
        self.assertIn("not 127.0.0.1:9555", out)

    def test_check_reports_errors(self):
        Path("loom.yaml").write_text(Path("loom.yaml").read_text().replace(
            "rate_limit_rpm: 120", "rate_limit_rpm: lots"))
        rc, _, err = self.run_cli("config", "check")
        self.assertEqual(rc, 2)
        self.assertIn("rate_limit_rpm must be an integer", err)

    def test_set_yaml_value(self):
        rc, out, _ = self.run_cli("config", "set", "gateway.port", "9100")
        self.assertEqual(rc, 0)
        self.assertIn("gateway.port: 9000 → 9100", out)
        self.assertIn("allowed_hosts", out)
        self.assertEqual(self.run_cli("config", "check")[0], 0)
        self.assertNotIn("warning", self.run_cli("config", "check")[1])

    def test_set_refuses_invalid_without_writing(self):
        before = Path("loom.yaml").read_text()
        for args in (("gateway.port", "0"), ("gateway.bogus", "1"), ("gateway.auth.key", "literal")):
            rc, _, err = self.run_cli("config", "set", *args)
            self.assertEqual(rc, 2, args)
        self.assertEqual(Path("loom.yaml").read_text(), before)

    def test_set_env_generate_rotates_without_printing(self):
        old = self.env_values()["LOOM_KEY_AGENT"]
        rc, out, _ = self.run_cli("config", "set", "LOOM_KEY_AGENT", "--generate")
        self.assertEqual(rc, 0)
        new = self.env_values()["LOOM_KEY_AGENT"]
        self.assertNotEqual(old, new)
        self.assertNotIn(new, out)
        self.assertEqual(stat.S_IMODE(Path(".env").stat().st_mode), 0o600)

    def test_set_env_secret_on_argv_is_refused_stdin_is_accepted(self):
        rc, _, err = self.run_cli("config", "set", "SYNOLOGY_PASS", "hunter2")
        self.assertEqual(rc, 2)
        self.assertIn("shell history", err)
        rc, out, _ = self.run_cli("config", "set", "SYNOLOGY_PASS", stdin="from-stdin-value\n")
        self.assertEqual(rc, 0)
        self.assertEqual(self.env_values()["SYNOLOGY_PASS"], "from-stdin-value")
        self.assertNotIn("from-stdin-value", out)

    def test_placeholder_master_key_is_refused_and_points_to_init(self):
        before = Path(".env").read_text()
        rc, _, err = self.run_cli("config", "set", "LOOM_AUTH_KEY", stdin="change-me\n")
        self.assertEqual(rc, 2)
        self.assertIn("loom init", err)
        self.assertEqual(Path(".env").read_text(), before)

    def test_no_config_yet(self):
        Path("loom.yaml").unlink()
        rc, _, err = self.run_cli("config", "set", "gateway.port", "9100")
        self.assertEqual(rc, 2)
        self.assertIn("loom init", err)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestFreshInstallServes(Sandbox):
    """`loom init --defaults` then `loom` in a clean directory: /health answers and the
    MCP handshake works with the generated agent key."""

    def test_init_then_serve(self):
        port, status = free_port(), free_port()
        env = {k: v for k, v in os.environ.items()}
        env["PYTHONPATH"] = str(SRC)
        init_run = subprocess.run([sys.executable, "-m", "tectum_loom", "init", "--defaults",
                                   "--port", str(port), "--status-port", str(status)],
                                  cwd=self.dir, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(init_run.returncode, 0, init_run.stderr)
        keys = self.env_values()
        for v in keys.values():
            self.assertNotIn(v, init_run.stdout + init_run.stderr)

        server = subprocess.Popen([sys.executable, "-m", "tectum_loom"], cwd=self.dir, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            health = None
            for _ in range(100):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{status}/health", timeout=1) as r:
                        health = json.loads(r.read())
                    break
                except OSError:
                    if server.poll() is not None:
                        break
                    time.sleep(0.2)
            self.assertIsNotNone(health, server.stdout.read() if server.poll() is not None else "no answer")
            self.assertTrue(health["ok"])

            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}}}).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp", data=body, method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                         "Authorization": f"Bearer {keys['LOOM_KEY_AGENT']}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
        finally:
            server.terminate()
            try:
                out, _ = server.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                out, _ = server.communicate()
        for v in keys.values():
            self.assertNotIn(v, out, "a key value reached the server log")


if __name__ == "__main__":
    unittest.main()
