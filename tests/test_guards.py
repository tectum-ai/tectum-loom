import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from tectum_loom.config import GatewaySettings, ScopedKey  # noqa: E402
from tectum_loom.guards import (BackendOpen, Breaker, CallLog, Guards, KeyRing,  # noqa: E402
                                NotAuthorised, RateLimited, TokenBucket, caller_label)


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestKeyRing(unittest.TestCase):
    def test_master_and_scoped(self):
        ring = KeyRing("master", [ScopedKey("s", {"search"}, "reader")])
        ring.authorise("master", "anything")
        ring.authorise("s", "search")
        with self.assertRaises(NotAuthorised):
            ring.authorise("s", "ssh")
        with self.assertRaises(NotAuthorised):
            ring.authorise("nope", "search")
        with self.assertRaises(NotAuthorised):
            ring.authorise("", "search")
        self.assertEqual(ring.label("s"), "reader")
        self.assertTrue(ring.label("master").startswith("key:"))
        self.assertNotIn("master", ring.label("master"))

    def test_anonymous(self):
        KeyRing("m", allow_anonymous=True).authorise("", "x")
        self.assertEqual(caller_label("", "edge"), "edge")


class TestTokenBucket(unittest.TestCase):
    def test_limit_and_refill(self):
        clock = FakeClock()
        b = TokenBucket(rpm=60, clock=clock)
        for _ in range(60):
            b.take("a", "ns")
        with self.assertRaises(RateLimited):
            b.take("a", "ns")
        b.take("b", "ns")  # different caller, own bucket
        clock.t += 2  # 2 tokens back
        b.take("a", "ns")
        b.take("a", "ns")
        with self.assertRaises(RateLimited):
            b.take("a", "ns")


class TestBreaker(unittest.TestCase):
    def test_open_half_open_close(self):
        clock = FakeClock()
        br = Breaker(threshold=2, reset_after=30, clock=clock)
        br.admit("x")
        br.report("x", False)
        br.admit("x")
        br.report("x", False)
        with self.assertRaises(BackendOpen):
            br.admit("x")
        self.assertIn("x", br.state())
        clock.t += 31
        br.admit("x")           # half-open probe allowed
        br.report("x", False)   # probe failed → open again immediately
        with self.assertRaises(BackendOpen):
            br.admit("x")
        clock.t += 31
        br.admit("x")
        br.report("x", True)
        br.admit("x")
        self.assertEqual(br.state(), {})


class TestGuardsChain(unittest.IsolatedAsyncioTestCase):
    async def test_run_records_and_hides_secret(self):
        g = Guards.from_settings(GatewaySettings(auth_key="SECRET", rate_limit_rpm=100))
        calls = []

        async def invoke(tool, args):
            calls.append((tool, args))
            return {"ok": 1}

        out = await g.run("ns", "t", {"a": 1}, "SECRET", invoke)
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(calls, [("t", {"a": 1})])
        recent = g.calls.recent()
        self.assertEqual(len(recent), 1)
        self.assertTrue(recent[0]["ok"])
        self.assertNotIn("SECRET", recent[0]["caller"])
        self.assertNotIn("SECRET", g.calls.prometheus())

        with self.assertRaises(NotAuthorised):
            await g.run("ns", "t", {}, "wrong", invoke)
        self.assertEqual(len(calls), 1)  # backend never touched
        self.assertEqual(g.calls.summary()[0]["errors"], 1)

    async def test_backend_failure_trips_breaker(self):
        g = Guards.from_settings(GatewaySettings(auth_key="k", breaker_threshold=1))

        async def boom(tool, args):
            raise RuntimeError("down")

        with self.assertRaises(RuntimeError):
            await g.run("ns", "t", {}, "k", boom)
        with self.assertRaises(BackendOpen):
            await g.run("ns", "t", {}, "k", boom)


class TestCallLog(unittest.TestCase):
    def test_prometheus_shape(self):
        from tectum_loom.guards import Call
        log = CallLog(metric_prefix="loom")
        log.record(Call("a", "b", "c", 12.0, True))
        log.record(Call("a", "b", "c", 20.0, False, "x"))
        text = log.prometheus()
        self.assertIn('loom_calls_total{namespace="a",tool="b"} 2', text)
        self.assertIn('loom_errors_total{namespace="a",tool="b"} 1', text)
        self.assertEqual(log.summary()[0]["avg_latency_ms"], 16.0)


if __name__ == "__main__":
    unittest.main()
