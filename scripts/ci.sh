#!/usr/bin/env bash
# Tectum Loom CI — the single entry point for Forgejo Actions, GitHub Actions and local runs.
#
#   scripts/ci.sh
#
# Steps (all run; the script exits non-zero if any failed):
#   1. virtualenv   .venv-ci (or $CI_VENV) with `pip install -e '.[dev]'`  — fatal if it fails
#   2. pytest       python -m pytest -q tests
#   3. unittest     python -m unittest discover -s tests  (the stdlib runner, same suite)
#   4. gitleaks     secret scan of the files git tracks or would add, when gitleaks is installed
#   5. site data    tests/test_no_site_data.py on its own: documentation-only IPs, no site
#                   terms (.site-terms / LOOM_SITE_TERMS), every top-level entry covered
#   6. container    scripts/container-smoke.sh: a fresh image, `loom init --defaults`, healthy
#                   — only where docker works (CI_SKIP_CONTAINER=1 skips it)
#
# Environment:
#   PYTHON                 interpreter for the virtualenv (default: python3)
#   CI_VENV                virtualenv directory (default: .venv-ci)
#   LOOM_SITE_TERMS        comma-separated site terms for step 5 (never printed)
#   CI_REQUIRE_SITE_TERMS  1 = step 5 fails when no site terms are available
#   CI_SKIP_CONTAINER      1 = skip step 6
#
# Steps 2-5 need no network (step 6 builds an image), and no step prints a secret or a
# site term.

set -uo pipefail

cd "$(dirname "$0")/.." || exit 1
PYTHON="${PYTHON:-python3}"
VENV="${CI_VENV:-.venv-ci}"
failed=()

section() { printf '\n==> %s\n' "$*"; }

run_step() {  # run_step <name> <command...>
    local name="$1"; shift
    section "$name"
    if "$@"; then
        echo "--- $name: ok"
    else
        echo "--- $name: FAILED"
        failed+=("$name")
    fi
}

# ── 1. virtualenv ────────────────────────────────────────────────────────────
section "virtualenv ($VENV, .[dev])"
if ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "--- virtualenv: FAILED — Python 3.11 or later is required ($("$PYTHON" --version 2>&1))"
    exit 1
fi
if [ ! -x "$VENV/bin/python" ]; then
    "$PYTHON" -m venv "$VENV" || { echo "--- virtualenv: FAILED (python -m venv)"; exit 1; }
fi
PY="$VENV/bin/python"
if ! "$PY" -m pip install --quiet --disable-pip-version-check -e '.[dev]'; then
    echo "--- virtualenv: FAILED (pip install -e '.[dev]')"
    exit 1
fi
echo "--- virtualenv: ok ($("$PY" --version 2>&1))"

# ── 2-3. the test suite, under both runners ──────────────────────────────────
run_step "pytest" "$PY" -m pytest -q tests
run_step "unittest" "$PY" -m unittest discover -s tests

# ── 4. secret scan ───────────────────────────────────────────────────────────
gitleaks_scan() {
    if ! command -v gitleaks >/dev/null 2>&1; then
        echo "gitleaks is not installed; skipped (install it to enable this step)"
        return 0
    fi
    if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        echo "not a git checkout; skipped"
        return 0
    fi
    # Scan exactly what git tracks or would add — never the virtualenvs, .env or loom.yaml,
    # which are gitignored and hold real values on a developer's machine.
    local snap rc
    snap="$(mktemp -d)"
    git ls-files -z -co --exclude-standard | tar --null -T - -cf - | tar -xf - -C "$snap"
    gitleaks dir "$snap" --no-banner --redact --log-level warn --exit-code 1
    rc=$?
    rm -rf "$snap"
    [ "$rc" -eq 0 ] && echo "no leaks found"
    return "$rc"
}
run_step "gitleaks" gitleaks_scan

# ── 5. site data ─────────────────────────────────────────────────────────────
site_data() {
    local n=0
    [ -f .site-terms ] && n=$(grep -cvE '^[[:space:]]*(#|$)' .site-terms || true)
    if [ -n "${LOOM_SITE_TERMS:-}${TECTUM_SITE_TERMS:-}" ]; then
        echo "site terms: .site-terms ($n) plus the environment (count not shown)"
    else
        echo "site terms: .site-terms ($n), none from the environment"
    fi
    "$PY" -m pytest -q -rs tests/test_no_site_data.py
}
run_step "site data" site_data

# ── 6. fresh container ───────────────────────────────────────────────────────
container() {
    if [ "${CI_SKIP_CONTAINER:-}" = "1" ]; then
        echo "CI_SKIP_CONTAINER=1; skipped"
        return 0
    fi
    if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
        echo "docker is not available here; skipped"
        return 0
    fi
    scripts/container-smoke.sh
}
run_step "container" container

# ── summary ──────────────────────────────────────────────────────────────────
section "summary"
if [ "${#failed[@]}" -gt 0 ]; then
    echo "FAILED: ${failed[*]}"
    exit 1
fi
echo "all steps passed"
