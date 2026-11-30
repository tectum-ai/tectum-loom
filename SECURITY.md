# Security policy

## Reporting a vulnerability

Please report it privately, through a GitHub security advisory:
<https://github.com/tectum-ai/tectum-loom/security/advisories/new>
(the repository's **Security** tab, then **Report a vulnerability**).

Do not open a public issue, pull request or discussion for it. Include what you found,
the version or commit, how to reproduce it, and what an attacker could do with it. Never
include a real secret, token or key, yours or anyone else's: describe it instead.

We aim to acknowledge a report within a week, and to agree a fix and a disclosure date
with you before anything is published. Credit is given in the advisory unless you would
rather not be named.

## Supported versions

Tectum Loom is young. Fixes go into `main` and the latest release only.

## What is in scope

Anything in this repository, in particular:

- authentication and authorization: the master key and its refusal of missing or
  placeholder values, scoped keys and their namespaces, the `agent_key` argument and
  `Authorization: Bearer` header, and the Cloudflare Access assertion checks
  (signature, issuer, audience, expiry, allowed identities, no fallback on failure);
- the `ssh` connector: the whole-command allow-list, the refusal of shell
  metacharacters, `docker run`/`exec`, wrappers and protected paths, `readable_paths`,
  `sudo -S` password handling, and host-key verification;
- the other connectors: argument substitution into REST paths, query strings and
  bodies, OpenAPI tool generation, Synology File Station paths, the MCP peer proxy;
- DNS-rebinding protection (`allowed_hosts`, `allowed_origins`);
- configuration loading: `${VAR}` expansion, `.env` parsing, the example-config
  fallback;
- anything that can make Loom print, log, return or store a secret.

## What is not a vulnerability

- **`allow_anonymous: true` is keyless on purpose.** It lets calls with no key through
  (a master key must still be configured). A report that such a deployment accepts
  keyless calls is expected behaviour.
- **The status port (`9001`) has no authentication.** It serves health, tool inventory,
  breaker state and call metrics (caller labels, never keys), and the example config
  binds it to loopback. Exposing it is a deployment choice; a way for it to leak a
  secret is in scope.
- **What an operator allows, Loom does.** A command matched by an operator's own
  `allowed_commands` pattern, or a backend reachable through a configured connector,
  is the operator's decision. A way to run something the patterns and hard denials do
  *not* allow is in scope.
- Findings that need an attacker who already controls the host, `.env`, `loom.yaml` or
  the SSH keys Loom uses.
- Denial of service by a client that holds a valid master key.
