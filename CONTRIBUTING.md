# Contributing to Tectum Loom

Thanks for helping. Bug reports, docs fixes and pull requests are all welcome. Before
a larger change, open an issue to talk it through: it saves rework on both sides.

By contributing, you agree that your contribution is licensed under the MIT license
(`LICENSE`), the same as the rest of the project. Everyone taking part follows the
`CODE_OF_CONDUCT.md`. Security problems go through `SECURITY.md`, never a public issue.

## Getting set up

You need Python 3.11 or later and `git`. Docker is optional (for the image).

    scripts/ci.sh                # everything CI runs: builds .venv-ci, both test runners,
                                 # gitleaks (if installed), the site-data check

Or step by step:

    python3 -m venv .venv && . .venv/bin/activate
    pip install -e '.[dev]'      # the package plus pytest
    python -m pytest -q tests    # or: python -m unittest discover -s tests

To run Loom itself: `loom init --defaults`, `loom config check`, `loom`. The files it
writes (`loom.yaml`, `.env`) are gitignored. The README covers the rest.

## Making a change

- **One branch per change**: `feat/<slug>`, `fix/<slug>`, `docs/<slug>`, `chore/<slug>`.
- **Conventional commits**: `feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`.
- **`scripts/ci.sh` passes** before you push, and new behaviour comes with tests. Tests
  use `httpx.MockTransport` and stubs: no test may need a LAN, a real backend, SSH, or
  a model server.
- **Docs move with the code.** A new connector option or setting is in
  `src/tectum_loom/loom.example.yaml` with a comment, in the connector's docstring, and
  in the README; a setting `loom config set` should accept goes in `schema.py`.
  A new environment variable is in `.env.example` (a test checks this).

## What Loom must keep doing

- **Start when backends are down.** A connector that cannot open is registered
  unhealthy and reported on `/status`; it never stops the gateway from serving.
- **Fail at boot, naming the variable**, when a required setting is missing, and refuse
  a missing or placeholder master key.
- **Every network call has a timeout**, and every retry a cap.
- **Fail closed on authorization.** Keys, scoped keys and Cloudflare Access assertions
  are checked on every call; an invalid assertion never falls back to another path.
- **The SSH allow-list stays whole-command.** Patterns `fullmatch` the entire command;
  shell metacharacters, `docker run`/`exec`, wrappers and protected paths are refused
  whatever the patterns say, and host keys are verified. A change here needs tests for
  the bypass it might open, not just the feature it adds.

## No secrets, no site data

- **Secrets** come from the environment only. Never put a value in a commit, a test
  fixture, an issue or a log line. `.env.example` holds names, never values, and Loom
  never logs a key: callers are labelled by a hash prefix or a scoped key's label.
- **Site data**: no real hostnames, IP addresses, user names or site names in code,
  tests or docs. Use placeholders: `*.example` host names, and the documentation
  address ranges `192.0.2.0/24`, `198.51.100.0/24` and `203.0.113.0/24`.
  `tests/test_no_site_data.py` checks this. To have it also look for your own site's
  names, list them one per line in `.site-terms` (gitignored) or in `LOOM_SITE_TERMS`
  (comma separated). Its failures name the file and line, never the term.

## Pull requests

- Describe what changed and why, and how you tested it.
- Keep a pull request to one change. Small ones are reviewed faster.
- CI runs `scripts/ci.sh` on Python 3.11, 3.12 and 3.13; it must be green.
- A maintainer may push small fixes to your branch before merging, and will say so.

## Agents

If you use a coding agent, point it at this file: the rules above apply to agents too,
especially the ones on secrets and site data.
