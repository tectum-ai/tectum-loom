"""Guard: the published tree holds no real network addresses or site identifiers.

Everything an outside user sees (code, tests, docs, the example config, deploy and CI
files) may only use documentation addresses (RFC 5737, loopback) and example names.
Site configuration lives in the gitignored loom.yaml / .env; private notes in .reports/.

Three checks:

1. No IPv4 address outside the documentation ranges and loopback.
2. None of the owner's own site terms appear. The terms are not written here (that
   would publish them): they are read from `.site-terms` (gitignored, one per line,
   `#` comments) and from `LOOM_SITE_TERMS` / `TECTUM_SITE_TERMS` (comma separated).
   Without any, the check is skipped — unless `CI_REQUIRE_SITE_TERMS=1`, which the
   private CI sets so a missing secret fails instead of passing silently.
3. Every top-level entry is either scanned or deliberately private, so a new file
   cannot slip past the first two checks.

Failures name the file, the line and the term's position in the list, never a value.
"""

import ipaddress
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLISHED = ["src", "tests", "deploy", "scripts", ".forgejo", ".github",
             "README.md", "LICENSE", "CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md",
             ".env.example", "pyproject.toml", "requirements.txt", "CHANGELOG.md", "docs"]
# Tracked but never published (dropped from the public squash) or not text worth scanning.
PRIVATE = {".reports", ".gitignore"}
ALLOWED_NETS = [ipaddress.ip_network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",  # RFC 5737 documentation
    "127.0.0.0/8", "0.0.0.0/32",                           # loopback, bind-all
)]
IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")


def site_terms() -> list[str]:
    """The owner's terms, lower-cased: .site-terms plus the env lists. Never logged."""
    terms: list[str] = []
    path = ROOT / ".site-terms"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                terms.append(line.lower())
    for var in ("LOOM_SITE_TERMS", "TECTUM_SITE_TERMS"):
        terms += [t.strip().lower() for t in os.environ.get(var, "").split(",") if t.strip()]
    return sorted(set(terms))


def published_files():
    for entry in PUBLISHED:
        path = ROOT / entry
        if path.is_file():
            yield path
        elif path.is_dir():
            for f in path.rglob("*"):
                if (f.is_file() and f.suffix != ".pyc"
                        and not any(p == "__pycache__" or p.endswith(".egg-info") for p in f.parts)):
                    yield f


class TestNoSiteData(unittest.TestCase):
    def test_only_documentation_ip_addresses(self):
        for f in published_files():
            for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                for ip in IPV4.findall(line):
                    try:
                        addr = ipaddress.ip_address(ip)
                    except ValueError:
                        continue  # version strings and the like
                    with self.subTest(file=str(f.relative_to(ROOT)), line=n):
                        self.assertTrue(any(addr in net for net in ALLOWED_NETS),
                                        "non-documentation IPv4 address (value not shown)")

    def test_no_site_terms(self):
        terms = site_terms()
        if not terms:
            if os.environ.get("CI_REQUIRE_SITE_TERMS") == "1":
                self.fail("CI_REQUIRE_SITE_TERMS=1 but no site terms were provided "
                          "(.site-terms or LOOM_SITE_TERMS)")
            self.skipTest("no site terms: add .site-terms or LOOM_SITE_TERMS to enable")
        for f in published_files():
            lines = f.read_text(encoding="utf-8", errors="replace").lower().splitlines()
            for i, term in enumerate(terms):
                for n, line in enumerate(lines, 1):
                    if term in line:
                        with self.subTest(file=str(f.relative_to(ROOT)), line=n, term_index=i):
                            self.fail("site term found (value not shown)")

    def test_every_top_level_entry_is_scanned_or_private(self):
        try:
            out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT,
                                 capture_output=True, text=True, timeout=30, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            self.skipTest("not a git checkout")
        top = {line.split("/", 1)[0] for line in out.splitlines() if line}
        self.assertEqual(sorted(top - set(PUBLISHED) - PRIVATE), [],
                         "new top-level entries: add them to PUBLISHED (scanned) or PRIVATE")

    def test_site_files_are_ignored(self):
        ignored = (ROOT / ".gitignore").read_text().splitlines()
        for name in ("loom.yaml", ".env", "kuma_tokens.json", ".site-terms"):
            self.assertIn(name, ignored)


if __name__ == "__main__":
    unittest.main()
