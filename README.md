# Tectum Loom

*Part of the Tectum platform family. The tool gateway: one MCP endpoint in front of every
backend you run.*

Licensed under the MIT License (see `LICENSE`).

## What it does

Agents connect once, to Loom, and see every tool from every backend as a flat list named
`<namespace>__<tool>` — `peer__list_devices`, `nas_fs__list_files`, `ollama__chat`,
`app__docker_ps`. Each backend is a *connector* declared in `loom.yaml`; no code is
written to add a REST endpoint, an SSH host, or another MCP server.

```
Claude / Cursor / any MCP client
        │  streamable HTTP  :9000/mcp
        ▼
┌───────────────────────────────────────────────┐
│ Tectum Loom                                   │
│  guards: key ring → rate limit → breaker →    │
│          call log (Prometheus)                │
│  registry: namespace → connector              │
└──┬────────────────────────────────────────────┘
   ├─ peer         mcp_peer  → another MCP server     192.0.2.10:8802
   ├─ ollama       ollama    → Ollama                 192.0.2.10:11434
   ├─ search       rest      → SearXNG                192.0.2.20:8888
   ├─ monitor      rest      → Uptime Kuma            192.0.2.20:3001
   ├─ api          openapi   → any OpenAPI 3 service  192.0.2.30:8080
   ├─ app, nas, router       ssh → allow-listed exec
   ├─ nas_fs       synology  → DSM File Station       198.51.100.10:5000
   └─ syslog       syslog    → udp :5140
```

| Port | Protocol | Purpose |
|---|---|---|
| `9000` | TCP | MCP gateway (`/mcp`, streamable HTTP) |
| `9001` | TCP | Status sidecar: `/health` `/status` `/registry` `/metrics` `/metrics/summary` `/metrics/recent` `/breakers` |
| `5140` | UDP | Syslog intake, only when the `syslog` connector is enabled |

## Connector types

| `connector:` | Backend | Tools |
|---|---|---|
| `mcp_peer` | Any MCP server over streamable HTTP (does the real `initialize` handshake, keeps the session, handles JSON *and* SSE replies, re-inits on 404) | whatever the peer publishes |
| `rest` | HTTP endpoints described in YAML (`{arg}` placeholders in path/params/body/headers) | one per entry |
| `openapi` | Fetch an OpenAPI 3 spec, get a tool per operation (`include:` globs to trim) | generated |
| `ollama` | Ollama's native API | `list_models` `loaded_models` `chat` `generate` |
| `ssh` | Allow-listed remote exec (asyncssh, key or password, `sudo -S` when a password is set) | `exec` `docker_ps` `docker_logs` |
| `synology` | DSM File Station, session cached, re-login on 106/119 | `get_info` `list_shares` `list_files` `search_files` `dir_size` |
| `syslog` | RFC 5424 / 3164 UDP intake with ring buffer + optional HTTP forward | `recent_events` `search_events` `stats` |

## Auth model

Every call resolves a credential in this order: the `agent_key` argument → an
`Authorization: Bearer` header on the HTTP request → nothing. The key ring then checks it:
the master key (`LOOM_AUTH_KEY`) reaches every namespace; `gateway.auth.keys` entries are
scoped to listed namespaces; an empty credential is accepted only if
`gateway.auth.allow_anonymous: true`.

Keep `allow_anonymous: false` (the default). There is no OAuth endpoint: clients send the
key as `Authorization: Bearer <key>` (preferred) or as `agent_key`, or arrive with a
Cloudflare Access assertion (see Authentication below). Secrets never appear in `/metrics`,
`/metrics/recent` or log lines; callers are labelled `key:<sha256 prefix>` or the scoped
key's `label`.

## Run

Quick start: no decisions needed, press Enter at every question.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install .                  # installs the `loom` command
loom init                      # or: loom init --defaults (same result, no questions)
loom config check              # validate loom.yaml + .env, list namespaces, flag problems
loom                           # serve
```

`loom init` writes two files in the current directory (`--dir` for another):

- **`loom.yaml`**: the packaged example registry with every backend off, the gateway
  bound to `127.0.0.1` (this machine only), and one scoped key per agent.
- **`.env`** (mode 600): a fresh 256-bit master key, `LOOM_AUTH_KEY`, and one key per agent
  (`LOOM_KEY_AGENT` by default). Each install gets its own keys. `init` says where they
  are and never prints them; clients send one as `Authorization: Bearer <key>`.

It never replaces existing files unless you pass `--force`, and `--force` backs them up
first (`loom.yaml.bak-<time>`, `.env.bak-<time>`, keeping other lines of `.env` such as
backend passwords). Its questions are also flags: `--lan` (serve the network) with
`--lan-name`, `--port`, `--status-port`, `--agents claude-code,ci` (`''` for none).

### Changing things

The CLI and your editor change the same two files. `loom.yaml` keeps its comments,
order, quoting and any keys Loom does not know, and an edit is validated before it is
written (the previous version is kept as `loom.yaml.bak`).

```bash
loom init --add-host                        # add an SSH or docker host: read-only allow-list,
                                            # host-key check (asks; flags: --host --user --kind …)
loom config set gateway.port 9100           # also moves the matching allowed_hosts entries
loom config set services.app_server.enabled true
loom config set gateway.allowed_origins '[https://claude.ai, http://localhost]'
loom config set LOOM_KEY_AGENT --generate   # rotate a key in .env (the value is never shown)
loom config set SYNOLOGY_PASS < pass.txt    # secrets come from stdin or --generate, never argv
loom config check                           # after hand edits too
```

Restart Loom after a change. `loom --help` lists every command; the older forms
`python -m tectum_loom [loom.yaml]` and `--check` still work.

Loom reads `.env` on its own (`LOOM_ENV_FILE`, default `./.env`) — no `set -a; source .env`.
Pass a path to use a different registry: `loom serve /path/loom.yaml`, or set `LOOM_CONFIG`.
Without either and without `./loom.yaml`, Loom serves the packaged example (every backend
off) with a warning to run `loom init`. A missing or placeholder `LOOM_AUTH_KEY` (such as
`change-me`) stops it at start and points to `loom init`.

**Docker:** create the files without installing Python, then start:

```bash
docker compose -f deploy/docker-compose.yml build
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" -w /work \
  ghcr.io/tectum-ai/tectum-loom:latest loom init --defaults        # (or your LOOM_IMAGE)
touch kuma_tokens.json && docker compose -f deploy/docker-compose.yml up -d
```

Prebuilt instead of built: each release pushes `ghcr.io/tectum-ai/tectum-loom:<version>`
and `:latest`, so `docker compose -f deploy/docker-compose.yml pull` can replace the
`build` line above (set `LOOM_IMAGE` to pin a version).

The image binds all interfaces inside the container (`LOOM_HOST=0.0.0.0`) and reports
health from `/health`; compose bind-mounts `loom.yaml`, `.env` and `~/.ssh` read-only
with `restart: unless-stopped`.

**systemd (WSL2 with `systemd=true`, or any Linux host):** `deploy/tectum-loom.service` —
edit `User`/paths, `systemctl enable --now tectum-loom`, and Loom restarts on failure and
after a reboot.

**No supervisor at all:** `deploy/start-loom.sh` (nohup, logs to `/tmp/tectum-loom.log`).

## Check it

```bash
curl -s localhost:9001/health
curl -s localhost:9001/status | python3 -m json.tool      # per-namespace probes + tool inventory
curl -s localhost:9001/registry | python3 -m json.tool    # every tool, with read_only flag
curl -s localhost:9001/metrics                             # Prometheus: loom_calls_total{namespace,tool} …

# MCP handshake
curl -s -X POST localhost:9000/mcp -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

`/status` is the truth about what is actually reachable; the boot log shows
`open failed … registered unhealthy` for any backend Loom could not reach, and the tool
list still registers so `/registry` is stable while a backend is down. The breaker opens a
namespace after `failure_threshold` consecutive failures and half-opens after `reset_after_s`.

## Authentication

Two paths. Which one applies is decided by one header.

**1. Cloudflare Access (`Cf-Access-Jwt-Assertion` present).** The assertion decides,
and the gateway's own key is not consulted. It is verified RS256-only against
`https://<team_domain>/cdn-cgi/access/certs`, `iss` must equal `https://<team_domain>`
exactly, `aud` must contain the configured application AUD, and `exp`/`iat` are required
with `nbf` enforced when present — all with 60s leeway. The caller identity is the
`email` claim, or `common_name` for a service token, and it must appear in
`allowed_identities`. The JWKS is cached in memory and refetched when an unknown `kid`
turns up, at most once a minute.

> A present-but-invalid assertion **fails the call**. It never falls back to the key
> path and never degrades to anonymous — including when a valid `LOOM_AUTH_KEY` is also
> presented. An allow-listed identity gets **every** namespace, the same reach as the
> master key; `allowed_identities` is a flat list with no per-namespace scoping.

**2. Gateway key (no assertion present).** Unchanged: `agent_key` on the call, else
`Authorization: Bearer <key>`, matched against `LOOM_AUTH_KEY` or a scoped key. This is
what LAN clients, curl and Claude Code use, and what requests covered by an Access
*bypass* policy fall back to, since those arrive with no assertion.

Access verification is off unless both `team_domain` and `audience` are set; when it is
off the header is ignored entirely. An empty `allowed_identities` denies every assertion.

Rejections log the reason, the `kid`, boolean outcomes, and the identity *only* once the
signature has verified. The assertion itself is never logged, not even a prefix.

## Configuration reference (`loom.yaml`)

```yaml
gateway:
  name: Tectum Loom
  port: 9000
  status_port: 9001
  auth:
    key: ${LOOM_AUTH_KEY}
    allow_anonymous: false        # true admits calls with no key; a master key is still required
    default_caller: anonymous     # label for anonymous calls in metrics/logs
    keys:                         # optional scoped keys
      - {key: ${LOOM_KEY_READER}, label: reader, namespaces: [search, monitor]}
  access:                         # Cloudflare Access — see below
    team_domain: ${LOOM_ACCESS_TEAM_DOMAIN:-}     # <team>.cloudflareaccess.com; empty = off
    audience: ${LOOM_ACCESS_AUD:-}                # the Access application AUD; empty = off
    allowed_identities: [you@example.com]
  rate_limit_rpm: 120             # per caller, per namespace
  circuit_breaker: {failure_threshold: 3, reset_after_s: 30}
  allowed_hosts: [...]            # Host headers (DNS-rebinding protection) — include every hostname you proxy under
  allowed_origins: [...]          # Origin headers
  heartbeat: {url: ${KUMA_URL:-}, username: ${KUMA_USERNAME:-}, password: ${KUMA_PASSWORD:-}}

services:
  - name: my_service
    namespace: myns               # tools appear as myns__<tool>; [A-Za-z0-9_] only, unique
    connector: rest               # mcp_peer | rest | openapi | ollama | ssh | synology | syslog
    enabled: true
    ...connector options...
```

`${VAR}` is required; `${VAR:-fallback}` is optional. A missing required variable is a
config error at boot naming the variable — the old "starts, then every call fails" mode is gone.

### SSH hosts

The example registry (`src/tectum_loom/loom.example.yaml`, the starting point of
`loom init`) ships three SSH services, all disabled:

| Namespace | Host | User | Docker shortcut |
|---|---|---|---|
| `app` | 192.0.2.10 | `loom` | `docker …` |
| `nas` | 198.51.100.10 | `loom` | `sudo /usr/local/bin/docker …` |
| `router` | 192.0.2.1 | `loom` | — (read-only `ip` and `/proc`) |

Host keys are verified against `~/.ssh/known_hosts` (or a service's `known_hosts:`) and a
host that is not listed is refused; add it with `ssh-keyscan <host> >> ~/.ssh/known_hosts`
after checking the fingerprint. `insecure_skip_host_key: true` turns verification off.

`docker:` and `docker_sudo:` per connector drive the `docker_ps` / `docker_logs` shortcuts,
and the generated command must still pass that connector's `allowed_commands`, so set
`docker:` to the binary path the host actually uses (for example `/usr/local/bin/docker`
on Synology DSM).

**How `allowed_commands` is enforced (1.0.1+).** Each entry is a regex that must match the
*whole* command, arguments included: `df -h` permits exactly `df -h`, and
`df -h( /[A-Za-z0-9._/-]*)?` permits one optional path. On top of the patterns, and
regardless of them:

- only `A-Z a-z 0-9`, space and `. _ / : = , @ % + -` may appear, so `; & | ` $ ( ) < >`,
  newlines, quotes, backslashes, globs, braces, `~`, `!` and `#` are all refused;
- `docker`/`podman` `run`, `exec`, `create`, `cp`, `build`, `container …` and host-access
  flags (`-v`, `--mount`, `--privileged`, `-H`, …) are refused;
- shells, interpreters and wrappers (`bash`, `sh -c`, `env`, `xargs`, `python`, `find`, …)
  are refused as the command;
- path arguments containing `..`, `.env`, `.ssh/`, private-key names, `/etc/shadow`,
  `/root` or a per-process `/proc/<pid|self>/` tree are refused;
- `cat`, `head`, `tail` and other file readers may only open paths under the connector's
  `readable_paths` (default `/proc/` and `/sys/`).

Patterns written for 1.0.0 were prefix matches (`^docker` allowed anything after it).
They now permit only their literal text, so rewrite each one as a full command grammar.
`reject_shell_metacharacters: false` is ignored.

## Uptime Kuma

Push model: Loom creates a `Tectum Loom` group with one push monitor per namespace
(`loom-<namespace>`), stores the push tokens in `kuma_tokens.json`, and pushes up/down +
latency every `interval_s`. Monitor creation needs `uptime-kuma-api`; pushing does not.
Set `KUMA_URL`, `KUMA_USERNAME`, `KUMA_PASSWORD` to enable.

## Test

```bash
pip install -e '.[dev]'              # once per venv: the package plus pytest
python -m pytest -q tests            # pytest runner (subtests and failures are reported per case)

python -m unittest discover -s tests -v   # or the stdlib runner — needs nothing beyond requirements.txt
```

Both runners execute the same suite; it needs no network, LAN or GPU. `scripts/ci.sh`
runs everything CI runs (both runners, gitleaks if installed, the site-data check);
see `CONTRIBUTING.md`. Security reports go through `SECURITY.md`.

Covers config parsing (`${VAR}`, dotenv), every guard, each
connector against `httpx.MockTransport` (peer MCP handshake/SSE/session-loss, REST
path/params/body/auth, OpenAPI generation, Synology re-login, SSH allow-list and `sudo -S`,
syslog decoding), and an end-to-end run of a real FastMCP server over streamable HTTP with
the SDK client (typed schemas, `agent_key`, bearer header, anonymous mode) plus the status
sidecar (and that no OAuth routes exist). No LAN needed.

## Layout

```
tectum-loom/
├── loom.yaml, .env              created by `loom init` (both gitignored); loom.yaml is the only file you edit to add a backend
├── .env.example                secrets template → .env
├── deploy/                     Dockerfile, docker-compose.yml, tectum-loom.service, start-loom.sh
├── src/tectum_loom/
│   ├── cli.py                  `loom`: serve, init, config check / set
│   ├── firstrun.py             loom init and --add-host (prompts, generated keys)
│   ├── app.py                  entry: load → open connectors → serve MCP + sidecar → heartbeat
│   ├── config.py               loom.yaml + dotenv + ${VAR} expansion → typed settings
│   ├── schema.py               every loom.yaml setting: type, range, help (config check / set)
│   ├── configfile.py           round-trip loom.yaml (ruamel.yaml) and .env editing, atomic writes
│   ├── loom.example.yaml       the example registry `loom init` starts from
│   ├── registry.py             specs → live connectors, tool table, concurrent boot, probes
│   ├── guards.py               KeyRing, TokenBucket, Breaker, CallLog, Guards.run
│   ├── gateway.py              FastMCP assembly, typed tool signatures, credential resolution
│   ├── sidecar.py              FastAPI status/metrics API
│   ├── heartbeat.py            Uptime Kuma push
│   └── connectors/             base, mcp_peer, rest, openapi, ollama, ssh, synology, syslog
└── tests/
```
