"""End-to-end: registry + guards + FastMCP over streamable HTTP, and the status sidecar."""

import asyncio
import contextlib
import os
import socket
import sys
import unittest
from unittest import mock
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamablehttp_client  # noqa: E402

from tectum_loom import gateway, sidecar  # noqa: E402
from tectum_loom.config import GatewaySettings, ServiceSpec  # noqa: E402
from tectum_loom.connectors.base import Connector, Probe, ToolSpec  # noqa: E402
from tectum_loom.guards import Guards  # noqa: E402
from tectum_loom.registry import Registry  # noqa: E402


class Echo(Connector):
    kind = "echo"
    opened = 0

    async def open(self) -> None:
        Echo.opened += 1
        if self.opt("fail_open"):
            raise RuntimeError("cannot open")

    async def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec("ping", "Reply", {"type": "object", "properties": {}}),
            ToolSpec("add", "Add two numbers", {"type": "object",
                                                "properties": {"a": {"type": "integer"},
                                                               "b": {"type": "integer", "default": 1}},
                                                "required": ["a"]}, read_only=False),
        ]

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        if tool == "ping":
            return "pong"
        if tool == "add":
            return {"sum": args["a"] + args.get("b", 1)}
        raise ValueError(tool)

    async def probe(self) -> Probe:
        return Probe(True, 1.0, "fine")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestRegistry(unittest.IsolatedAsyncioTestCase):
    async def test_open_all_tolerates_failures(self):
        reg = Registry([
            ServiceSpec("a", "a", "echo"),
            ServiceSpec("b", "b", "echo", {"fail_open": True}),
            ServiceSpec("c", "c", "nope"),
            ServiceSpec("d", "d", "echo", enabled=False),
        ], {"echo": Echo})
        await reg.open_all()
        self.assertEqual(sorted(reg.namespaces), ["a", "b"])
        self.assertEqual(sorted(t.qualified for t in reg.tools), ["a__add", "a__ping", "b__add", "b__ping"])
        self.assertEqual(await reg.call("a__add", {"a": 2, "b": 3}), {"sum": 5})
        health = await reg.probe_all()
        self.assertTrue(health["a"]["ok"])
        await reg.close_all()


class TestGatewayHTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.port = free_port()
        self.status_port = free_port()
        self.settings = GatewaySettings(name="loom-test", host="127.0.0.1", port=self.port,
                                        status_port=self.status_port, auth_key="MASTER",
                                        allowed_hosts=["127.0.0.1", f"127.0.0.1:{self.port}", "localhost",
                                                       f"localhost:{self.status_port}", f"127.0.0.1:{self.status_port}"])
        self.registry = Registry([ServiceSpec("svc", "echo", "echo")], {"echo": Echo})
        await self.registry.open_all()
        self.guards = Guards.from_settings(self.settings)
        self.mcp = gateway.build(self.settings, self.registry, self.guards)
        self.status = sidecar.build(self.settings, self.registry, self.guards)
        self.mcp_task = asyncio.create_task(self.mcp.run_streamable_http_async())
        self.status_server = uvicorn.Server(uvicorn.Config(self.status, host="127.0.0.1",
                                                           port=self.status_port, log_level="error"))
        self.status_task = asyncio.create_task(self.status_server.serve())
        await self._wait(self.status_port)
        await self._wait(self.port)

    async def _wait(self, port: int) -> None:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError(f"port {port} never opened")

    async def asyncTearDown(self):
        self.status_server.should_exit = True
        self.mcp_task.cancel()
        with contextlib.suppress(BaseException):
            await self.mcp_task
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.status_task, 5)
        await self.registry.close_all()

    @contextlib.asynccontextmanager
    async def client(self, headers: dict[str, str] | None = None):
        async with streamablehttp_client(f"http://127.0.0.1:{self.port}/mcp", headers=headers) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                yield s

    async def test_tools_listed_with_typed_schema(self):
        async with self.client() as s:
            tools = {t.name: t for t in (await s.list_tools()).tools}
        self.assertEqual(set(tools), {"echo__ping", "echo__add"})
        props = tools["echo__add"].inputSchema["properties"]
        self.assertIn("agent_key", props)
        self.assertEqual(props["a"]["type"], "integer")
        self.assertNotIn("ctx", props)
        self.assertEqual(tools["echo__add"].inputSchema.get("required"), ["a"])
        self.assertTrue(tools["echo__ping"].annotations.readOnlyHint)
        self.assertFalse(tools["echo__add"].annotations.readOnlyHint)

    async def test_call_with_agent_key(self):
        async with self.client() as s:
            res = await s.call_tool("echo__add", {"a": 2, "b": 5, "agent_key": "MASTER"})
            self.assertFalse(res.isError)
            self.assertIn("7", res.content[0].text)
            bad = await s.call_tool("echo__ping", {"agent_key": "wrong"})
            self.assertTrue(bad.isError)
            self.assertIn("unknown API key", bad.content[0].text)
            missing = await s.call_tool("echo__ping", {})
            self.assertTrue(missing.isError)

    async def test_call_with_bearer_header(self):
        async with self.client({"Authorization": "Bearer MASTER"}) as s:
            res = await s.call_tool("echo__ping", {})
            self.assertFalse(res.isError)
            self.assertEqual(res.content[0].text, "pong")

    async def test_anonymous_when_allowed(self):
        self.guards.keys._allow_anonymous = True
        async with self.client() as s:
            res = await s.call_tool("echo__ping", {})
            self.assertFalse(res.isError)

    async def test_status_sidecar_and_no_oauth_routes(self):
        async with self.client({"Authorization": "Bearer MASTER"}) as s:
            await s.call_tool("echo__ping", {})
        base = f"http://127.0.0.1:{self.status_port}"
        async with httpx.AsyncClient(base_url=base) as c:
            self.assertTrue((await c.get("/health")).json()["ok"])
            st = (await c.get("/status")).json()
            self.assertEqual(st["namespaces"], {"echo": ["ping", "add"]})
            self.assertTrue(st["health"]["echo"]["ok"])
            reg = (await c.get("/registry")).json()["tools"]
            self.assertEqual({t["name"] for t in reg}, {"echo__ping", "echo__add"})
            metrics = (await c.get("/metrics")).text
            self.assertIn('loom_calls_total{namespace="echo",tool="ping"} 1', metrics)
            self.assertNotIn("MASTER", metrics)
            recent = (await c.get("/metrics/recent")).json()
            self.assertNotIn("MASTER", recent[0]["caller"])

            # The OAuth shim was removed: none of its routes exist, with or without the old flag.
            for path in ("/.well-known/oauth-authorization-server",
                         "/.well-known/oauth-protected-resource", "/oauth/authorize"):
                self.assertEqual((await c.get(path)).status_code, 404, path)
            for path in ("/oauth/register", "/oauth/token"):
                self.assertEqual((await c.post(path, data={"code": "x"})).status_code, 404, path)

        with mock.patch.dict(os.environ, {"LOOM_OAUTH_SHIM": "1"}):
            legacy = sidecar.build(self.settings, self.registry, self.guards)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=legacy), base_url="http://s") as c:
            self.assertEqual((await c.post("/oauth/token", data={"code": "x"})).status_code, 404)
            self.assertEqual((await c.get("/.well-known/oauth-authorization-server")).status_code, 404)

if __name__ == "__main__":
    unittest.main()
