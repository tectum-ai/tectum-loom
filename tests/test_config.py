import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from tectum_loom import config as cfg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class TestExpand(unittest.TestCase):
    def test_required_and_fallback(self):
        env = {"A": "1"}
        self.assertEqual(cfg.expand("x${A}y", env), "x1y")
        self.assertEqual(cfg.expand("${B:-dflt}", env), "dflt")
        self.assertEqual(cfg.expand("${B:-}", env), "")
        with self.assertRaises(cfg.ConfigError):
            cfg.expand("${B}", env)

    def test_recursion(self):
        env = {"K": "v"}
        out = cfg.expand({"a": ["${K}", {"b": "${K}"}], "n": 3}, env)
        self.assertEqual(out, {"a": ["v", {"b": "v"}], "n": 3})


class TestDotenv(unittest.TestCase):
    def test_parse(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("# c\nA=1\nexport B='two words'\nC=\"q\" \nD=x # trailing\n\nBAD\n")
            self.assertEqual(cfg.read_dotenv(p), {"A": "1", "B": "two words", "C": "q", "D": "x"})

    def test_apply_does_not_override(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("LOOM_T_X=file\nLOOM_T_Y=file\n")
            os.environ["LOOM_T_X"] = "env"
            os.environ.pop("LOOM_T_Y", None)
            try:
                loaded = cfg.apply_dotenv(p)
                self.assertEqual(os.environ["LOOM_T_X"], "env")
                self.assertEqual(os.environ["LOOM_T_Y"], "file")
                self.assertEqual(loaded, ["LOOM_T_Y"])
            finally:
                os.environ.pop("LOOM_T_X", None)
                os.environ.pop("LOOM_T_Y", None)


class TestParse(unittest.TestCase):
    def test_full_document(self):
        env = {"LOOM_AUTH_KEY": "master", "SCOPED": "s1", "PW": "pw"}
        raw = {
            "gateway": {
                "name": "Loom", "port": "9000", "status_port": 9001,
                "auth": {"key": "${LOOM_AUTH_KEY}", "allow_anonymous": False,
                         "keys": [{"key": "${SCOPED}", "label": "reader", "namespaces": ["search"]}]},
                "circuit_breaker": {"failure_threshold": 5, "reset_after_s": 10},
                "allowed_hosts": ["localhost"], "allowed_origins": ["https://claude.ai"],
                "heartbeat": {"url": "http://k/", "username": "u", "password": "${PW}", "interval_s": "30"},
            },
            "services": [
                {"name": "s", "namespace": "search", "connector": "rest", "url": "http://x"},
                {"name": "off", "namespace": "off", "connector": "rest", "url": "http://y", "enabled": False},
            ],
        }
        c = cfg.parse(raw, env)
        g = c.gateway
        self.assertEqual((g.name, g.port, g.status_port, g.auth_key), ("Loom", 9000, 9001, "master"))
        self.assertEqual(g.scoped_keys[0].key, "s1")
        self.assertEqual(g.scoped_keys[0].namespaces, {"search"})
        self.assertEqual((g.breaker_threshold, g.breaker_reset_s), (5, 10.0))
        self.assertTrue(g.heartbeat.enabled)
        self.assertEqual(g.heartbeat.url, "http://k")
        self.assertEqual(g.heartbeat.interval_s, 30)
        self.assertEqual(len(c.services), 2)
        self.assertEqual(c.services[0].options, {"url": "http://x"})
        self.assertFalse(c.services[1].enabled)

    def test_legacy_gateway_keys(self):
        env = {"K": "m"}
        c = cfg.parse({"gateway": {"auth_key": "${K}", "metrics_port": 9009}, "services": []}, env)
        self.assertEqual(c.gateway.auth_key, "m")
        self.assertEqual(c.gateway.status_port, 9009)

    def test_missing_master_key_rejected(self):
        with self.assertRaisesRegex(cfg.ConfigError, "no master key"):
            cfg.parse({"gateway": {}, "services": []}, {})
        for blank in ("", "   "):
            with self.assertRaisesRegex(cfg.ConfigError, "no master key"):
                cfg.parse({"gateway": {}, "services": []}, {"LOOM_AUTH_KEY": blank})
        # allow_anonymous only admits keyless calls; it no longer excuses a missing key.
        with self.assertRaisesRegex(cfg.ConfigError, "no master key"):
            cfg.parse({"gateway": {"auth": {"allow_anonymous": True}}, "services": []}, {})
        c = cfg.parse({"gateway": {"auth": {"allow_anonymous": True}}, "services": []},
                      {"LOOM_AUTH_KEY": "a-real-key-9f3b"})
        self.assertTrue(c.gateway.allow_anonymous)

    def test_placeholder_master_keys_rejected(self):
        for key in ("change-me", "CHANGE-ME", " change-me ", "changeme", "replace-me", "secret"):
            for where in ("env", "yaml"):
                with self.subTest(key=key, where=where):
                    raw = {"gateway": {"auth": {"key": key}} if where == "yaml" else {}, "services": []}
                    env = {"LOOM_AUTH_KEY": key} if where == "env" else {}
                    with self.assertRaisesRegex(cfg.ConfigError, "placeholder|.env.example"):
                        cfg.parse(raw, env)

    def test_every_env_example_value_is_rejected_as_master_key(self):
        example = cfg.read_dotenv(ROOT / ".env.example")
        values = {v for v in example.values() if v.strip()}
        for v in values:
            with self.subTest(value_of=[k for k, x in example.items() if x == v]):
                with self.assertRaises(cfg.ConfigError):
                    cfg.parse({"gateway": {}, "services": []}, {"LOOM_AUTH_KEY": v})

    def test_example_file_next_to_config_is_honoured(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env.example").write_text("LOOM_AUTH_KEY=site-specific-placeholder\n")
            Path(d, "loom.yaml").write_text("gateway: {}\nservices: []\n")
            with mock.patch.dict(os.environ, {"LOOM_AUTH_KEY": "site-specific-placeholder",
                                              "LOOM_ENV_FILE": str(Path(d, "none"))}):
                with self.assertRaisesRegex(cfg.ConfigError, ".env.example"):
                    cfg.load(Path(d, "loom.yaml"))

    def test_disabled_services_need_no_secrets(self):
        raw = {"gateway": {}, "services": [
            {"name": "off", "connector": "synology", "enabled": False, "password": "${UNSET_PASS}"},
            {"name": "off2", "connector": "rest", "enabled": "${OFF_FLAG:-false}", "url": "${UNSET_URL}"},
        ]}
        c = cfg.parse(raw, {"LOOM_AUTH_KEY": "a-real-key-9f3b"})
        self.assertEqual([s.enabled for s in c.services], [False, False])
        raw["services"][0]["enabled"] = True
        with self.assertRaisesRegex(cfg.ConfigError, "UNSET_PASS"):
            cfg.parse(raw, {"LOOM_AUTH_KEY": "a-real-key-9f3b"})

    def test_loader_prefers_loom_yaml_then_example(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOM_CONFIG", None)
            cwd = os.getcwd()
            os.chdir(d)
            try:
                # no loom.yaml: the packaged example, with a warning pointing at `loom init`
                with self.assertLogs("tectum_loom.config", "WARNING") as logs:
                    self.assertEqual(cfg.resolve_config_path(), cfg.example_path())
                self.assertIn("loom init", logs.output[0])
                self.assertTrue(cfg.example_path().is_file())
                with mock.patch.object(cfg, "example_path", lambda: Path(d, "missing.yaml")):
                    with self.assertRaisesRegex(cfg.ConfigError, "loom init"):
                        cfg.resolve_config_path()
                Path(d, "loom.example.yaml").write_text("gateway: {}\n")
                Path(d, "loom.yaml").write_text("gateway: {}\n")
                self.assertEqual(cfg.resolve_config_path(), Path("loom.yaml"))
                os.environ["LOOM_CONFIG"] = str(Path(d, "other.yaml"))
                with self.assertRaisesRegex(cfg.ConfigError, "other.yaml"):
                    cfg.resolve_config_path()          # an explicit path never falls back
                self.assertEqual(cfg.resolve_config_path("loom.example.yaml"), Path("loom.example.yaml"))
            finally:
                os.chdir(cwd)

    def test_shipped_example_loads_with_only_a_master_key(self):
        import yaml
        raw = yaml.safe_load((ROOT / "src" / "tectum_loom" / "loom.example.yaml").read_text())
        c = cfg.parse(raw, {"LOOM_AUTH_KEY": "a-real-key-9f3b"})
        self.assertTrue(c.services)
        self.assertFalse(any(s.enabled for s in c.services), "example services must ship disabled")
        self.assertFalse(c.gateway.access.enabled)
        self.assertFalse(c.gateway.allow_anonymous)
        self.assertEqual(c.gateway.host, "127.0.0.1")
        # Containers must bind all interfaces or published ports are unreachable.
        c = cfg.parse(raw, {"LOOM_AUTH_KEY": "a-real-key-9f3b", "LOOM_HOST": "0.0.0.0"})
        self.assertEqual(c.gateway.host, "0.0.0.0")
        self.assertIn("LOOM_HOST=0.0.0.0", (ROOT / "deploy" / "Dockerfile").read_text())

    def test_example_uses_only_documentation_addresses(self):
        import ipaddress
        import re
        text = (ROOT / "src" / "tectum_loom" / "loom.example.yaml").read_text()
        docs = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",
                                                  "127.0.0.0/8", "0.0.0.0/32")]
        for ip in re.findall(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])", text):
            with self.subTest(ip=ip):
                self.assertTrue(any(ipaddress.ip_address(ip) in n for n in docs), ip)
        for host in re.findall(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)+\.(?:com|net|org|lan|home|local))\b", text):
            with self.subTest(host=host):
                self.assertTrue(host.endswith(("example.com",)) or ".example" in host, host)

    def test_env_example_documents_every_variable_loom_reads(self):
        import re
        documented = set(re.findall(r"\b([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text()))
        read = set()
        for f in (ROOT / "src").rglob("*.py"):
            # whole names only: a prefix such as "LOOM_KEY_" (for LOOM_KEY_<AGENT>) is not a variable
            read |= set(re.findall(r'"((?:LOOM|KUMA)_[A-Z0-9_]*[A-Z0-9])"', f.read_text()))
        for f in (ROOT / "src" / "tectum_loom" / "loom.example.yaml", ROOT / "deploy" / "docker-compose.yml"):
            read |= set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", f.read_text()))
        read.discard("VAR")  # the `${VAR}` syntax explained in the example's header comment
        self.assertEqual(sorted(read - documented), [])
        self.assertIn("LOOM_KEY_READER", (ROOT / ".env.example").read_text())  # the neutral example

    def test_env_example_values_are_empty(self):
        values = cfg.read_dotenv(ROOT / ".env.example")
        self.assertIn("LOOM_AUTH_KEY", values)
        self.assertEqual({k: v for k, v in values.items() if v}, {})

    def test_dotenv_value_that_is_only_a_comment_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "e")
            f.write_text("A=   # note\nB=x # note\nC='# literal'\nD=#x\n")
            self.assertEqual(cfg.read_dotenv(f), {"A": "", "B": "x", "C": "# literal", "D": ""})

    def test_rejection_never_echoes_the_key(self):
        for key in ("change-me", "replace-me"):
            with self.subTest(key=key):
                with self.assertRaises(cfg.ConfigError) as ctx:
                    cfg.parse({"gateway": {}, "services": []}, {"LOOM_AUTH_KEY": key})
                self.assertNotIn(key, str(ctx.exception))  # the message names the rule, not the value
                self.assertIn("token_urlsafe", str(ctx.exception))

    def test_duplicate_namespace_and_bad_name(self):
        env = {"LOOM_AUTH_KEY": "k"}
        with self.assertRaises(cfg.ConfigError):
            cfg.parse({"gateway": {}, "services": [
                {"name": "a", "namespace": "x", "connector": "rest"},
                {"name": "b", "namespace": "x", "connector": "rest"}]}, env)
        with self.assertRaises(cfg.ConfigError):
            cfg.parse({"gateway": {}, "services": [{"name": "a", "namespace": "bad-ns", "connector": "rest"}]}, env)


if __name__ == "__main__":
    unittest.main()
