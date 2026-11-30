# Changelog

All notable changes to Tectum Loom are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Prebuilt image: `.github/workflows/images.yml` builds Loom on a `v*` tag (or by hand)
  and pushes `ghcr.io/tectum-ai/tectum-loom:<version>` and `:latest`, with OCI labels
  (source, MIT license), using the run's own `GITHUB_TOKEN`.

## [0.1.0] - unreleased
<!-- Set the date when the release is published. -->

The first public release. Tectum Loom is a tool gateway: agents connect once, to one MCP
endpoint, and see every tool from every backend you run as a flat list named
`<namespace>__<tool>`. Each backend is declared in `loom.yaml`, with no code to write.

### Added

**Gateway**

- MCP over streamable HTTP on port 9000 (`/mcp`).
- A status sidecar on port 9001: `/health`, `/status`, `/registry`, `/metrics`
  (Prometheus), `/metrics/summary`, `/metrics/recent` and `/breakers`.
- A guard chain on every call: key ring → per-caller, per-namespace rate limit
  (`rate_limit_rpm`) → circuit breaker per backend → call log.
- Loom starts and keeps serving when a backend is down. The backend is registered
  unhealthy, shown on `/status`, and its tools stay in `/registry`, so clients see a
  stable list.
- Host and origin allow-lists (`allowed_hosts`, `allowed_origins`) against DNS
  rebinding.

**Connectors**

| `connector:` | What it reaches |
|---|---|
| `mcp_peer` | any MCP server over streamable HTTP: real handshake, kept session, JSON and SSE replies, re-initialises on 404 |
| `rest` | HTTP endpoints described in YAML, with `{arg}` placeholders |
| `openapi` | an OpenAPI 3 spec, one tool per operation (`include:` globs to trim) |
| `ollama` | Ollama's native API: `list_models`, `loaded_models`, `chat`, `generate` |
| `ssh` | allow-listed remote commands: `exec`, `docker_ps`, `docker_logs` |
| `synology` | DSM File Station, with a cached session that logs in again on expiry |
| `syslog` | RFC 5424 / 3164 UDP intake with a ring buffer and an optional HTTP forward (off unless enabled) |

**Authentication**

- Gateway keys:
  - A master key (`LOOM_AUTH_KEY`) for every namespace.
  - Scoped keys, each limited to listed namespaces and labelled in logs and metrics.
  - Clients send `Authorization: Bearer <key>`, or the `agent_key` tool argument.
  - Anonymous calls are refused unless `allow_anonymous: true`.
- Cloudflare Access: when a request carries `Cf-Access-Jwt-Assertion`, that assertion
  decides who the caller is.
  - Verified RS256-only against the team JWKS, with exact `iss`, `aud`, and expiry checks
    (60 s leeway).
  - The caller is matched against `allowed_identities`: emails and service-token names.
  - **An invalid assertion fails the call. It never falls back to a key or to
    anonymous.**
- Loom refuses to start with a missing or placeholder master key, and names the setting.
- No key ever appears in logs or metrics. Callers are labelled by a hash prefix or the
  scoped key's label.

**SSH safety**

- Each `allowed_commands` entry must match the **whole** command, arguments included.
- Always refused, whatever the patterns say:
  - shell metacharacters, quotes and globs;
  - wrappers and interpreters (`bash -c`, `env`, `xargs`, `python`, …);
  - `docker`/`podman` `run`, `exec`, `cp`, `create`, `build` and host-access flags;
  - paths that name secrets (`.env`, `.ssh/`, private keys, per-process `/proc` trees).
- File readers (`cat`, `head`, …) may only read under `readable_paths`.
- Host keys are verified against `known_hosts`. An unknown host is refused, and turning
  verification off takes an explicit `insecure_skip_host_key: true`.

**Setup**

- `loom init`: writes a `loom.yaml` with every backend off and the gateway on
  `127.0.0.1`, plus a `.env` (mode 600) with a fresh 256-bit master key and one key per
  agent.
  - It never prints a key, and never overwrites existing files without `--force`, which
    takes a backup first.
  - `--lan` serves the network.
  - `loom init --add-host` adds an SSH or Docker host with a read-only allow-list.
- `loom config check` validates `loom.yaml` and `.env`, lists namespaces and flags
  problems.
- `loom config set` changes one setting. It keeps comments, order and unknown keys,
  validates before writing, and keeps the previous file as `loom.yaml.bak`.
- `.env` is read by Loom itself, and `${VAR}` / `${VAR:-default}` expand in `loom.yaml`.
- `deploy/`: a systemd unit, a `Dockerfile` and a compose file.

**Monitoring**

- Optional Uptime Kuma push monitors, one per namespace, created on first run.

**Project**

- `scripts/ci.sh`: what CI runs, on GitHub Actions and Forgejo Actions, on Python 3.11,
  3.12 and 3.13. It includes a secret scan and a fresh-container install check.
- A test that no shipped file holds a real address or a site name.
- MIT licence, contributing guide, code of conduct, security policy with private
  advisories.

### Known limitations

- No container image is published yet. `deploy/docker-compose.yml` names one: build
  your own with `deploy/Dockerfile` and set `LOOM_IMAGE`.
- An allow-listed Cloudflare Access identity reaches every namespace; there is no
  per-namespace scoping for Access identities yet.
- Loom answers authorization failures as MCP tool errors rather than HTTP `401`, so
  clients get no `WWW-Authenticate` challenge.

[Unreleased]: https://github.com/tectum-ai/tectum-loom/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/tectum-ai/tectum-loom/releases/tag/v0.1.0
