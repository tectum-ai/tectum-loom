"""Cloudflare Access JWT verification.

Everything here runs offline: two RSA keypairs are generated in-process, the JWKS
is served from a stub, and tokens are minted locally. The "real" key is what the
stub JWKS publishes; the "attacker" key is not, which is what makes the forgery
tests meaningful.
"""

from __future__ import annotations

import json
import logging
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import jwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from tectum_loom.access import (AccessError, AccessVerifier,  # noqa: E402
                                JWKS_MIN_REFETCH_S)
from tectum_loom.config import AccessSettings, parse  # noqa: E402
from tectum_loom.guards import (Breaker, CallLog, Guards, KeyRing,  # noqa: E402
                                NotAuthorised, TokenBucket)

TEAM = "example-team.cloudflareaccess.com"
ISS = f"https://{TEAM}"
AUD = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c4b5a69788796a5b4c3d2e1f0"  # fake
ALLOWED = "alice@example.com"

REAL_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ATTACKER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ROTATED_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwk_for(private, kid: str) -> dict:
    d = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    d.update(kid=kid, alg="RS256", use="sig")
    return d


def settings(identities=(ALLOWED,), team=TEAM, aud=AUD) -> AccessSettings:
    return AccessSettings(team_domain=team, audience=aud,
                          allowed_identities=frozenset(i.lower() for i in identities))


def mint(key=REAL_KEY, kid="k1", *, iss=ISS, aud=AUD, email=ALLOWED,
         common_name=None, exp_delta=300, iat_delta=0, nbf_delta=None,
         alg="RS256", drop=()) -> str:
    now = int(time.time())
    claims = {"iss": iss, "aud": aud, "iat": now + iat_delta, "exp": now + exp_delta,
              "sub": "user-1", "type": "app"}
    if nbf_delta is not None:
        claims["nbf"] = now + nbf_delta
    if email is not None:
        claims["email"] = email
    if common_name is not None:
        claims["common_name"] = common_name
    for c in drop:
        claims.pop(c, None)
    signing_key = "secret" if alg.startswith("HS") else key
    return jwt.encode(claims, signing_key, algorithm=alg, headers={"kid": kid})


class StubJWKS:
    """Serves a JWKS and counts fetches, so the refetch throttle can be asserted."""

    def __init__(self, *keys):
        self.keys = list(keys)
        self.calls = 0
        self.fail = False

    async def __call__(self) -> dict:
        self.calls += 1
        if self.fail:
            raise RuntimeError("jwks endpoint down")
        return {"keys": self.keys}


def verifier(jwks=None, ident=(ALLOWED,), clock=None, **kw):
    jwks = jwks or StubJWKS(jwk_for(REAL_KEY, "k1"))
    v = AccessVerifier(settings(ident, **kw), fetch=jwks, clock=clock or time.monotonic)
    return v, jwks


class TestHappyPath(unittest.IsolatedAsyncioTestCase):

    async def test_valid_token_accepted(self):
        v, jwks = verifier()
        ident = await v.verify_and_authorise(mint())
        self.assertEqual(ident.identity, ALLOWED)
        self.assertEqual(ident.email, ALLOWED)
        self.assertEqual(ident.kid, "k1")
        self.assertFalse(ident.is_service_token)
        self.assertEqual(ident.label, f"access:{ALLOWED}")
        self.assertEqual(jwks.calls, 1)

    async def test_jwks_cached_across_calls(self):
        v, jwks = verifier()
        for _ in range(5):
            await v.verify_and_authorise(mint())
        self.assertEqual(jwks.calls, 1, "JWKS should be fetched once and cached")

    async def test_service_token_uses_common_name(self):
        cn = "portal-service.access"
        v, _ = verifier(ident=(cn,))
        ident = await v.verify_and_authorise(mint(email=None, common_name=cn))
        self.assertEqual(ident.identity, cn)
        self.assertTrue(ident.is_service_token)

    async def test_email_case_insensitive(self):
        v, _ = verifier()
        ident = await v.verify_and_authorise(mint(email="Alice@Example.COM"))
        self.assertEqual(ident.identity, ALLOWED)

    async def test_expiry_within_leeway_accepted(self):
        v, _ = verifier()
        await v.verify_and_authorise(mint(exp_delta=-30))   # 30s stale, leeway 60s

    async def test_nbf_in_past_accepted(self):
        v, _ = verifier()
        await v.verify_and_authorise(mint(nbf_delta=-10))


class TestRejection(unittest.IsolatedAsyncioTestCase):
    """Every one of these must raise, and must name a reason."""

    async def assertRejected(self, token, reason, *, v=None, ident=(ALLOWED,)):
        if v is None:
            v, _ = verifier(ident=ident)
        wanted = (reason,) if isinstance(reason, str) else tuple(reason)
        with self.assertRaises(AccessError) as cm:
            await v.verify_and_authorise(token)
        self.assertIn(cm.exception.reason, wanted,
                      f"expected reason in {wanted}, got {cm.exception.reason!r}")
        return cm.exception

    async def test_forged_signature_rejected(self):
        # Signed by a key the JWKS does not publish, but claiming the real kid.
        await self.assertRejected(mint(key=ATTACKER_KEY, kid="k1"), "bad_signature")

    async def test_wrong_audience_rejected(self):
        await self.assertRejected(mint(aud="some-other-application-aud"), "bad_aud")

    async def test_empty_audience_rejected(self):
        # PyJWT drops a falsy `aud` before comparing, so this surfaces as a missing
        # claim rather than a mismatch. Either way it must not be accepted.
        await self.assertRejected(mint(aud=""), ("bad_aud", "missing_claim"))

    async def test_aud_list_without_ours_rejected(self):
        await self.assertRejected(mint(aud=["aud-a", "aud-b"]), "bad_aud")

    async def test_aud_list_containing_ours_accepted(self):
        v, _ = verifier()
        await v.verify_and_authorise(mint(aud=["aud-a", AUD]))

    async def test_wrong_issuer_rejected(self):
        await self.assertRejected(mint(iss="https://evil.cloudflareaccess.com"), "bad_iss")

    async def test_issuer_prefix_attack_rejected(self):
        await self.assertRejected(
            mint(iss=f"https://{TEAM}.attacker.example"), "bad_iss")

    async def test_expired_beyond_leeway_rejected(self):
        await self.assertRejected(mint(exp_delta=-120), "expired")

    async def test_nbf_future_beyond_leeway_rejected(self):
        await self.assertRejected(mint(nbf_delta=600), "not_yet_valid")

    async def test_missing_exp_rejected(self):
        await self.assertRejected(mint(drop=("exp",)), "missing_claim")

    async def test_missing_iat_rejected(self):
        await self.assertRejected(mint(drop=("iat",)), "missing_claim")

    async def test_hs256_rejected(self):
        await self.assertRejected(mint(alg="HS256"), "bad_alg")

    async def test_alg_none_rejected(self):
        now = int(time.time())
        token = jwt.encode({"iss": ISS, "aud": AUD, "iat": now, "exp": now + 300,
                            "email": ALLOWED}, None, algorithm="none",
                           headers={"kid": "k1"})
        await self.assertRejected(token, "bad_alg")

    async def test_garbage_rejected(self):
        await self.assertRejected("not-a-jwt-at-all", "malformed_token")

    async def test_empty_token_rejected(self):
        await self.assertRejected("", "missing_token")

    async def test_identity_not_on_allow_list_rejected(self):
        e = await self.assertRejected(mint(email="stranger@example.com"),
                                      "identity_not_allowed")
        self.assertEqual(e.kid, "k1")   # signature verified, so kid is known-good

    async def test_empty_allow_list_denies_valid_token(self):
        await self.assertRejected(mint(), "empty_allow_list", ident=())

    async def test_token_without_identity_rejected(self):
        await self.assertRejected(mint(email=None), "no_identity")

    async def test_jwks_endpoint_down_rejected(self):
        jwks = StubJWKS(jwk_for(REAL_KEY, "k1"))
        jwks.fail = True
        v, _ = verifier(jwks=jwks)
        await self.assertRejected(mint(), "jwks_unavailable", v=v)


class TestJwksRotation(unittest.IsolatedAsyncioTestCase):

    async def test_unknown_kid_refetches_then_throttles(self):
        now = [1000.0]
        jwks = StubJWKS(jwk_for(REAL_KEY, "k1"))
        v, _ = verifier(jwks=jwks, clock=lambda: now[0])

        await v.verify_and_authorise(mint())                 # fetch #1
        self.assertEqual(jwks.calls, 1)

        # Cloudflare rotates: a token appears signed by a key we have never seen.
        jwks.keys = [jwk_for(ROTATED_KEY, "k2")]
        rotated = mint(key=ROTATED_KEY, kid="k2")

        now[0] += 1                                          # <60s since fetch #1
        with self.assertRaises(AccessError) as cm:
            await v.verify_and_authorise(rotated)
        self.assertEqual(cm.exception.reason, "unknown_kid_throttled")
        self.assertEqual(jwks.calls, 1, "must not refetch inside the throttle window")

        now[0] += JWKS_MIN_REFETCH_S                         # window elapsed
        ident = await v.verify_and_authorise(rotated)
        self.assertEqual(jwks.calls, 2, "should refetch once the window has passed")
        self.assertEqual(ident.kid, "k2")

    async def test_unknown_kid_still_unknown_after_refetch(self):
        now = [1000.0]
        jwks = StubJWKS(jwk_for(REAL_KEY, "k1"))
        v, _ = verifier(jwks=jwks, clock=lambda: now[0])
        await v.verify_and_authorise(mint())
        now[0] += JWKS_MIN_REFETCH_S + 1
        with self.assertRaises(AccessError) as cm:
            await v.verify_and_authorise(mint(key=ATTACKER_KEY, kid="nope"))
        self.assertEqual(cm.exception.reason, "unknown_kid")
        self.assertEqual(jwks.calls, 2)


class TestLogHygiene(unittest.IsolatedAsyncioTestCase):
    """No token material may reach the log — not the assertion, not a prefix."""

    async def _capture(self, coro):
        buf = logging.StreamHandler(__import__("io").StringIO())
        buf.setFormatter(logging.Formatter("%(message)s"))
        lg = logging.getLogger("tectum_loom.access")
        old, lg.handlers, lg.propagate = lg.handlers, [buf], False
        lg.setLevel(logging.DEBUG)
        try:
            try:
                await coro
            except AccessError:
                pass
        finally:
            lg.handlers = old
        return buf.stream.getvalue()

    async def test_no_token_material_in_logs(self):
        tokens = {
            "valid": mint(),
            "forged": mint(key=ATTACKER_KEY),
            "wrong_aud": mint(aud="nope"),
            "not_allowed": mint(email="stranger@example.com"),
        }
        for label, token in tokens.items():
            v, _ = verifier()
            out = await self._capture(v.verify_and_authorise(token))
            self.assertNotIn(token, out, f"{label}: whole token leaked")
            for seg in token.split("."):
                self.assertNotIn(seg, out, f"{label}: a token segment leaked")
            self.assertNotIn(token[:16], out, f"{label}: a token prefix leaked")

    async def test_unverified_rejection_does_not_log_email(self):
        v, _ = verifier()
        out = await self._capture(v.verify_and_authorise(mint(key=ATTACKER_KEY)))
        self.assertIn("verified=False", out)
        self.assertNotIn(ALLOWED, out,
                         "email must not be logged when the signature did not verify")

    async def test_allow_list_rejection_logs_identity_and_kid(self):
        v, _ = verifier()
        out = await self._capture(v.verify_and_authorise(mint(email="stranger@example.com")))
        self.assertIn("verified=True", out)
        self.assertIn("allowed=False", out)
        self.assertIn("stranger@example.com", out)
        self.assertIn("kid=k1", out)


class TestGuardsIntegration(unittest.IsolatedAsyncioTestCase):
    """The fail-closed contract, exercised through the real guard chain."""

    def build(self, *, access=True, ident=(ALLOWED,), master="MASTERKEY"):
        v, _ = verifier(ident=ident) if access else (None, None)
        return Guards(keys=KeyRing(master, [], allow_anonymous=False),
                      bucket=TokenBucket(1000), breaker=Breaker(), calls=CallLog(),
                      default_caller="edge", access=v)

    async def invoke(self, tool, args):
        return {"ok": True, "tool": tool}

    async def test_valid_assertion_authorises_without_any_key(self):
        g = self.build()
        out = await g.run("monitor", "status", {}, "", self.invoke, access_token=mint())
        self.assertEqual(out["ok"], True)
        self.assertEqual(g.calls.recent(1)[0]["caller"], f"access:{ALLOWED}")

    async def test_forged_assertion_does_not_fall_through_to_anonymous(self):
        g = self.build()
        with self.assertRaises(NotAuthorised) as cm:
            await g.run("monitor", "status", {}, "", self.invoke,
                        access_token=mint(key=ATTACKER_KEY))
        self.assertIn("Cloudflare Access", str(cm.exception))

    async def test_forged_assertion_does_not_fall_through_to_a_valid_master_key(self):
        """Fail closed: a bad assertion beats a good key, rather than being ignored."""
        g = self.build()
        with self.assertRaises(NotAuthorised):
            await g.run("monitor", "status", {}, "MASTERKEY", self.invoke,
                        access_token=mint(key=ATTACKER_KEY))

    async def test_wrong_aud_assertion_rejected_through_guards(self):
        g = self.build()
        with self.assertRaises(NotAuthorised):
            await g.run("monitor", "status", {}, "", self.invoke,
                        access_token=mint(aud="wrong-aud"))

    async def test_rejected_assertion_never_reaches_the_backend(self):
        touched = []

        async def spy(tool, args):
            touched.append(tool)
            return "should not happen"

        g = self.build()
        with self.assertRaises(NotAuthorised):
            await g.run("monitor", "status", {}, "", spy,
                        access_token=mint(key=ATTACKER_KEY))
        self.assertEqual(touched, [], "backend was invoked despite a failed assertion")

    async def test_master_key_still_works_with_no_assertion(self):
        g = self.build()
        out = await g.run("monitor", "status", {}, "MASTERKEY", self.invoke)
        self.assertEqual(out["ok"], True)

    async def test_anonymous_still_rejected_with_no_assertion(self):
        g = self.build()
        with self.assertRaises(NotAuthorised):
            await g.run("monitor", "status", {}, "", self.invoke)

    async def test_access_disabled_leaves_key_path_untouched(self):
        g = self.build(access=False)
        out = await g.run("monitor", "status", {}, "MASTERKEY", self.invoke,
                          access_token="whatever-ignored")
        self.assertEqual(out["ok"], True)


class TestConfigBlock(unittest.TestCase):

    DOC = {
        "gateway": {
            "auth": {"key": "K"},
            "access": {"team_domain": TEAM, "audience": AUD,
                       "allowed_identities": [ALLOWED, "Svc-Token.access"]},
        },
        "services": [],
    }

    def test_parsed_from_yaml(self):
        a = parse(self.DOC, env={}).gateway.access
        self.assertTrue(a.enabled)
        self.assertEqual(a.team_domain, TEAM)
        self.assertEqual(a.audience, AUD)
        self.assertEqual(a.issuer, ISS)
        self.assertEqual(a.jwks_url, f"{ISS}/cdn-cgi/access/certs")
        self.assertEqual(a.allowed_identities, frozenset({ALLOWED, "svc-token.access"}))

    def test_env_overrides_each_key(self):
        env = {"LOOM_AUTH_KEY": "K",
               "LOOM_ACCESS_TEAM_DOMAIN": "other.cloudflareaccess.com",
               "LOOM_ACCESS_AUD": "other-aud",
               "LOOM_ACCESS_IDENTITIES": "a@x.com, b@x.com c@x.com"}
        a = parse(self.DOC, env=env).gateway.access
        self.assertEqual(a.team_domain, "other.cloudflareaccess.com")
        self.assertEqual(a.audience, "other-aud")
        self.assertEqual(a.allowed_identities,
                         frozenset({"a@x.com", "b@x.com", "c@x.com"}))

    def test_scheme_stripped_from_team_domain(self):
        env = {"LOOM_AUTH_KEY": "K", "LOOM_ACCESS_TEAM_DOMAIN": f"https://{TEAM}/"}
        a = parse(self.DOC, env=env).gateway.access
        self.assertEqual(a.team_domain, TEAM)
        self.assertEqual(a.issuer, ISS)

    def test_absent_block_means_disabled(self):
        a = parse({"gateway": {"auth": {"key": "K"}}, "services": []}, env={}).gateway.access
        self.assertFalse(a.enabled)


if __name__ == "__main__":
    unittest.main(verbosity=2)
