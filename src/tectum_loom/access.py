"""Cloudflare Access JWT verification — a first-class auth path.

Cloudflare Access terminates the user login (or service-token exchange) at the edge
and forwards a signed assertion in the `Cf-Access-Jwt-Assertion` header. When that
header is present it — not the gateway's own API key — decides who the caller is.

The contract is deliberately strict:

    RS256 only      any other `alg` is rejected *before* a key is looked up, so
                    `none` and HS256-confusion never get near the verifier
    signature       checked against the team's JWKS
    iss             must equal `https://<team_domain>` exactly
    aud             must contain the configured application AUD
    exp / iat       required; `nbf` enforced whenever the token carries one
    leeway          60s — the maximum the spec allows, applied to exp/nbf

Failure is always closed. A present-but-invalid assertion is rejected outright and
never falls back to the key path or to anonymous — see `guards.Guards.run`.

**Logging discipline.** Nothing derived from the token is logged except the `kid`,
boolean outcomes, and — only once the signature has verified — the derived identity
(email, or common_name for a service token). Reason strings come from a fixed table
rather than being echoed from the JWT library, so no token material can reach the
log through an exception message. The assertion itself is never logged, not even a
prefix of it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
import jwt
from jwt import PyJWK

from .config import AccessSettings

log = logging.getLogger("tectum_loom.access")

#: Maximum clock skew tolerated on exp/nbf. The brief caps this at 60s.
LEEWAY_S = 60

#: An unknown `kid` triggers at most one JWKS refetch per this many seconds. This
#: bounds how hard a stream of junk assertions can make us hammer Cloudflare.
JWKS_MIN_REFETCH_S = 60.0

JWKS_TIMEOUT_S = 10.0


class AccessError(Exception):
    """A present assertion that could not be accepted.

    `reason` is a short stable token for logs/metrics; `message` is the human
    sentence handed back to the caller. Neither ever contains token material.
    """

    def __init__(self, reason: str, message: str, kid: str = "") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.kid = kid


@dataclass(frozen=True)
class AccessIdentity:
    """Who the edge says is calling, once the signature has checked out."""
    identity: str          # email, else common_name — always lower-cased
    email: str
    common_name: str
    kid: str

    @property
    def is_service_token(self) -> bool:
        return not self.email and bool(self.common_name)

    @property
    def label(self) -> str:
        """Caller label for the rate limiter, call log and metrics."""
        return f"access:{self.identity}"


class AccessVerifier:
    """Verifies Cloudflare Access assertions against the team JWKS.

    The JWKS is cached in memory. An unknown `kid` triggers a refetch (keys rotate),
    throttled to once per `JWKS_MIN_REFETCH_S` so a flood of bogus kids cannot turn
    into a flood of outbound requests.

    `fetch` and `clock` are injectable purely so the tests can run offline and drive
    the throttle deterministically.
    """

    def __init__(self, settings: AccessSettings,
                 fetch: Callable[[], Awaitable[dict[str, Any]]] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._fetch = fetch or self._http_fetch
        self._clock = clock
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def settings(self) -> AccessSettings:
        return self._settings

    # ── JWKS ─────────────────────────────────────────────────────────────────

    async def _http_fetch(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=JWKS_TIMEOUT_S) as client:
            r = await client.get(self._settings.jwks_url)
            r.raise_for_status()
            return r.json()

    async def _refresh(self) -> None:
        # Stamp before the call, not after: a JWKS endpoint that is down should be
        # throttled exactly like one that returns no matching kid.
        self._fetched_at = self._clock()
        try:
            raw = await self._fetch()
        except Exception as e:  # noqa: BLE001 — never leak transport detail upward
            log.warning("access: JWKS fetch failed (%s)", type(e).__name__)
            raise AccessError("jwks_unavailable",
                              "could not reach the Access JWKS endpoint") from None

        keys: dict[str, Any] = {}
        for entry in (raw or {}).get("keys") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("kty") != "RSA" or entry.get("alg") not in (None, "RS256"):
                continue
            kid = str(entry.get("kid") or "")
            if not kid:
                continue
            try:
                keys[kid] = PyJWK.from_dict(entry).key
            except Exception:  # noqa: BLE001 — one bad entry must not void the set
                continue
        if keys:
            self._keys = keys
        log.info("access: JWKS refreshed keys=%d", len(keys))

    async def _key_for(self, kid: str) -> Any:
        key = self._keys.get(kid)
        if key is not None:
            return key
        async with self._lock:
            key = self._keys.get(kid)        # another waiter may have refreshed
            if key is not None:
                return key
            if self._fetched_at is not None and \
                    (self._clock() - self._fetched_at) < JWKS_MIN_REFETCH_S:
                raise AccessError("unknown_kid_throttled",
                                  "signing key not recognised", kid=kid)
            await self._refresh()
            key = self._keys.get(kid)
            if key is None:
                raise AccessError("unknown_kid", "signing key not recognised", kid=kid)
            return key

    # ── verification ─────────────────────────────────────────────────────────

    async def verify(self, token: str) -> AccessIdentity:
        """Verify an assertion. Raises `AccessError` on anything short of perfect."""
        if not token:
            raise AccessError("missing_token", "no Access assertion presented")

        try:
            header = jwt.get_unverified_header(token)
        except Exception:  # noqa: BLE001
            raise AccessError("malformed_token",
                              "assertion is not a well-formed JWT") from None

        alg = str(header.get("alg") or "")
        kid = str(header.get("kid") or "")
        # Checked before the key lookup so `none`/HS256 never reach the verifier.
        if alg != "RS256":
            raise AccessError("bad_alg", f"alg must be RS256, got {alg or 'none'!r}", kid=kid)
        if not kid:
            raise AccessError("no_kid", "assertion header carries no kid")

        key = await self._key_for(kid)

        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=self._settings.audience,
                issuer=self._settings.issuer,
                leeway=LEEWAY_S,
                options={
                    "require": ["exp", "iat"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except jwt.ExpiredSignatureError:
            raise AccessError("expired", "assertion has expired", kid=kid) from None
        except jwt.ImmatureSignatureError:
            raise AccessError("not_yet_valid", "assertion is not valid yet", kid=kid) from None
        except jwt.InvalidAudienceError:
            raise AccessError("bad_aud", "assertion is for a different application", kid=kid) from None
        except jwt.InvalidIssuerError:
            raise AccessError("bad_iss", "assertion is from a different issuer", kid=kid) from None
        except jwt.MissingRequiredClaimError as e:
            raise AccessError("missing_claim",
                              f"assertion is missing the {e.claim!r} claim", kid=kid) from None
        except jwt.InvalidSignatureError:
            raise AccessError("bad_signature", "assertion signature is invalid", kid=kid) from None
        except jwt.InvalidTokenError:
            # Catch-all for the rest of PyJWT's tree. The message is ours, not the
            # library's, so nothing token-derived can escape here.
            raise AccessError("invalid_token", "assertion failed verification", kid=kid) from None

        email = str(claims.get("email") or "").strip().lower()
        common_name = str(claims.get("common_name") or "").strip()
        identity = email or common_name.lower()
        if not identity:
            raise AccessError("no_identity",
                              "assertion carries neither email nor common_name", kid=kid)
        return AccessIdentity(identity=identity, email=email,
                              common_name=common_name, kid=kid)

    # ── allow-list ───────────────────────────────────────────────────────────

    def authorise(self, ident: AccessIdentity) -> None:
        """Check a verified identity against `gateway.access.allowed_identities`."""
        if not self._settings.allowed_identities:
            raise AccessError("empty_allow_list",
                              "no Access identities are allow-listed", kid=ident.kid)
        if ident.identity not in self._settings.allowed_identities:
            raise AccessError("identity_not_allowed",
                              "identity is not allow-listed for this gateway",
                              kid=ident.kid)

    async def verify_and_authorise(self, token: str) -> AccessIdentity:
        """`verify` then `authorise`, logging the outcome under the rules above."""
        try:
            ident = await self.verify(token)
        except AccessError as e:
            log.warning("access: REJECT reason=%s kid=%s verified=False allowed=False",
                        e.reason, e.kid or "-")
            raise
        try:
            self.authorise(ident)
        except AccessError as e:
            log.warning("access: REJECT reason=%s kid=%s verified=True allowed=False "
                        "identity=%s service_token=%s",
                        e.reason, ident.kid, ident.identity, ident.is_service_token)
            raise
        log.info("access: ACCEPT kid=%s verified=True allowed=True identity=%s service_token=%s",
                 ident.kid, ident.identity, ident.is_service_token)
        return ident
