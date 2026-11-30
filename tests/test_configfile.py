"""Round-trip editing of loom.yaml and .env, and the schema behind `loom config`."""

import difflib
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from tectum_loom import configfile as cf  # noqa: E402
from tectum_loom import schema  # noqa: E402
from tectum_loom.config import ConfigError, example_path  # noqa: E402
from tectum_loom.guards import KeyRing, NotAuthorised  # noqa: E402
from tectum_loom.config import ScopedKey  # noqa: E402

ENV = {"LOOM_AUTH_KEY": "a-real-key-for-tests-0123456789abcdef"}

HAND_WRITTEN = """\
# my Loom — hand edited, keep my notes!
gateway:
  # name first on purpose
  name: "Home Loom"          # quoted on purpose
  port: 9000
  host: ${LOOM_HOST:-127.0.0.1}
  my_own_note: keep me       # unknown key: must survive
  auth:
    key: ${LOOM_AUTH_KEY}
    allow_anonymous: false
  allowed_hosts: [127.0.0.1, 127.0.0.1:9000, localhost, 'localhost:9000']
  rate_limit_rpm: 120

services:

  - name: search
    namespace: search
    connector: rest
    enabled: false
    url: http://192.0.2.20:8888
    tools:
      - name: search
        params: {q: "{query}", format: json}    # flow map + braces

  # an ssh host, off for now
  - name: box
    connector: ssh
    enabled: false
    host: 192.0.2.10
    user: loom
    allowed_commands:
      - 'docker ps( -a)?'
x_extension: {owner: me}   # unknown top-level key
"""


def changed_lines(a: str, b: str) -> list[str]:
    return [ln for ln in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0)
            if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


class TestRoundTrip(unittest.TestCase):
    def test_shipped_example_round_trips_byte_for_byte(self):
        text = cf.example_text()
        self.assertEqual(cf.dumps(cf.loads(text)), text)
        self.assertEqual(text, example_path().read_text())

    def test_hand_written_document_round_trips_byte_for_byte(self):
        self.assertEqual(cf.dumps(cf.loads(HAND_WRITTEN)), HAND_WRITTEN)

    def test_set_changes_one_line_and_keeps_comments_order_quotes_and_unknown_keys(self):
        doc = cf.loads(HAND_WRITTEN)
        cf.set_path(doc, "gateway.rate_limit_rpm", cf.parse_value("300"))
        out = cf.dumps(doc)
        self.assertEqual(changed_lines(HAND_WRITTEN, out),
                         ["-  rate_limit_rpm: 120", "+  rate_limit_rpm: 300"])
        for kept in ("# my Loom — hand edited", "my_own_note: keep me", '"Home Loom"',
                     "x_extension: {owner: me}", "# an ssh host, off for now",
                     'params: {q: "{query}", format: json}', "'localhost:9000'"):
            self.assertIn(kept, out)

    def test_set_service_option_by_name_or_namespace(self):
        doc = cf.loads(HAND_WRITTEN)
        cf.set_path(doc, "services.box.enabled", cf.parse_value("true"))
        cf.set_path(doc, "services.search.timeout", cf.parse_value("20"))
        out = cf.dumps(doc)
        self.assertEqual(sorted(changed_lines(HAND_WRITTEN, out)), sorted([
            "-    enabled: false", "+    enabled: true", "+    timeout: 20"]))
        self.assertIs(cf.get_path(doc, "services.box.enabled"), True)

    def test_port_change_moves_allowed_hosts_entries(self):
        doc = cf.loads(HAND_WRITTEN)
        notes = cf.set_path(doc, "gateway.port", 9100)
        self.assertEqual(list(doc["gateway"]["allowed_hosts"]),
                         ["127.0.0.1", "127.0.0.1:9100", "localhost", "localhost:9100"])
        self.assertTrue(notes and "127.0.0.1:9000 → 127.0.0.1:9100" in notes[0])
        self.assertIn("'localhost:9100'", cf.dumps(doc))      # quoting kept on the moved entry

    def test_list_values_are_written_in_flow_style(self):
        doc = cf.loads(HAND_WRITTEN)
        cf.set_path(doc, "gateway.allowed_origins", cf.parse_value("[https://claude.ai, http://localhost]"))
        self.assertIn("allowed_origins: [https://claude.ai, http://localhost]", cf.dumps(doc))

    def test_refusals(self):
        doc = cf.loads(HAND_WRITTEN)
        cases = [
            ("gateway.prot", 1, "unknown setting"),
            ("nonsense", 1, "unknown setting"),
            ("gateway.port", 70000, "at most 65535"),
            ("gateway.port", "abc", "integer"),
            ("gateway.log_level", "LOUD", "one of"),
            ("gateway.auth.allow_anonymous", "maybe", "true or false"),
            ("gateway.auth.key", "hunter2-literal", "secret"),
            ("services.nope.enabled", True, "no service named"),
            ("services.box", True, "services.<name>.<option>"),
        ]
        before = cf.dumps(doc)
        for path, value, msg in cases:
            with self.subTest(path=path):
                with self.assertRaisesRegex(ConfigError, msg):
                    cf.set_path(doc, path, value)
        self.assertEqual(cf.dumps(doc), before, "a refused set must not change the document")

    def test_env_reference_is_accepted_for_secret_paths(self):
        doc = cf.loads(HAND_WRITTEN)
        cf.set_path(doc, "gateway.auth.key", "${MY_MASTER}")
        self.assertEqual(doc["gateway"]["auth"]["key"], "${MY_MASTER}")


class TestSchema(unittest.TestCase):
    def check(self, text: str, env=ENV):
        return cf.validate(cf.loads(text), dict(env))[1]

    def test_example_is_clean(self):
        report = self.check(cf.example_text())
        self.assertEqual((report.errors, report.warnings), ([], []))

    def test_unknown_keys_warn_and_literal_secrets_error(self):
        report = self.check(HAND_WRITTEN)
        self.assertEqual(report.errors, [])
        self.assertIn("unknown key gateway.my_own_note (kept, ignored by Loom)", report.warnings)
        self.assertTrue(any("x_extension" in w for w in report.warnings))
        literal = HAND_WRITTEN.replace("key: ${LOOM_AUTH_KEY}", "key: literal-master-key-abcdef123456")
        self.assertTrue(any("literal value" in e for e in self.check(literal).errors))

    def test_values_are_checked_after_expansion(self):
        text = HAND_WRITTEN.replace("port: 9000", "port: ${LOOM_PORT:-9000}")
        self.assertEqual(self.check(text).errors, [])
        bad = self.check(text, {**ENV, "LOOM_PORT": "99999"})
        self.assertTrue(any("gateway.port must be at most 65535" in e for e in bad.errors))

    def test_disabled_service_types_still_checked_but_secrets_not_required(self):
        text = HAND_WRITTEN.replace("    enabled: false\n    host:", "    enabled: maybe\n    host:")
        self.assertTrue(any("enabled must be true or false" in e for e in self.check(text).errors))

    def test_semantic_errors_come_from_config_parse(self):
        with self.assertRaisesRegex(ConfigError, "LOOM_AUTH_KEY"):     # unset ${LOOM_AUTH_KEY}
            cf.validate(cf.loads(HAND_WRITTEN), {})
        with self.assertRaisesRegex(ConfigError, "no master key"):
            cf.validate(cf.loads(HAND_WRITTEN), {"LOOM_AUTH_KEY": ""})
        with self.assertRaisesRegex(ConfigError, "placeholder"):
            cf.validate(cf.loads(HAND_WRITTEN), {"LOOM_AUTH_KEY": "change-me"})

    def test_coerce(self):
        f = schema.GATEWAY_FIELDS
        self.assertIs(schema.coerce(f["gateway.auth.allow_anonymous"], "yes", "x"), True)
        self.assertEqual(schema.coerce(f["gateway.port"], "9100", "x"), 9100)
        with self.assertRaises(ValueError):
            schema.coerce(f["gateway.port"], True, "x")
        with self.assertRaises(ValueError):
            schema.coerce(f["gateway.port"], 0, "x")


class TestEnvFile(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name, ".env")

    def tearDown(self):
        self._tmp.cleanup()

    def test_edits_in_place_and_keeps_everything_else(self):
        self.path.write_text("# my notes\nA=1\n\nexport B=two  # comment\nC='3'\n")
        os.chmod(self.path, 0o644)
        env = cf.EnvFile.load(self.path)
        env.set("B", "new")
        env.set("D", "4")
        env.save()
        self.assertEqual(self.path.read_text(), "# my notes\nA=1\n\nB=new\nC='3'\n\nD=4\n")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600, "always saved as 600")
        self.assertEqual(cf.EnvFile.load(self.path).values(), {"A": "1", "B": "new", "C": "3", "D": "4"})

    def test_rejects_bad_names_and_newlines(self):
        env = cf.EnvFile(self.path)
        with self.assertRaises(ConfigError):
            env.set("lower", "x")
        with self.assertRaises(ConfigError):
            env.set("OK", "a\nB=injected")

    def test_new_file_is_private(self):
        env = cf.EnvFile(self.path)
        env.set("K", cf.generate_key())
        env.save()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(len(env.values()["K"]), 43)
        self.assertTrue(env.mode_is_private())


class TestAtomicWritesAndBackups(unittest.TestCase):
    def test_backup_keeps_mode_and_failed_write_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, ".env")
            p.write_text("A=1\n")
            os.chmod(p, 0o600)
            b = cf.backup(p)
            self.assertTrue(b.name.startswith(".env.bak-"))
            self.assertEqual(stat.S_IMODE(b.stat().st_mode), 0o600)
            self.assertNotEqual(cf.backup(p), b, "a second backup never overwrites the first")

            with self.assertRaises(TypeError):
                cf.write_atomic(p, 123)  # type: ignore[arg-type]
            self.assertEqual(p.read_text(), "A=1\n")
            self.assertEqual(sorted(x.name for x in Path(d).iterdir() if not x.name.startswith(".env.bak")),
                             [".env"])


class TestWildcardScopedKey(unittest.TestCase):
    def test_star_reaches_every_namespace_but_stays_a_scoped_key(self):
        ring = KeyRing("master", [ScopedKey(key="agent-key", label="agent", namespaces=["*"]),
                                  ScopedKey(key="narrow", label="n", namespaces=["search"])])
        ring.authorise("agent-key", "anything")
        ring.authorise("narrow", "search")
        with self.assertRaises(NotAuthorised):
            ring.authorise("narrow", "app")
        self.assertEqual(ring.label("agent-key"), "agent")


if __name__ == "__main__":
    unittest.main()
