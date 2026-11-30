import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import httpx  # noqa: E402

from tectum_loom.connectors import CONNECTORS  # noqa: E402
from tectum_loom.connectors.base import ConnectorError  # noqa: E402
from tectum_loom.connectors.mcp_peer import MCPPeerConnector, parse_rpc_body, unwrap_tool_result  # noqa: E402
from tectum_loom.connectors.openapi import OpenAPIConnector, parse_spec, snake  # noqa: E402
from tectum_loom.connectors.rest import RESTConnector, fill, schema_for  # noqa: E402
from tectum_loom.connectors.ssh import SSHConnector  # noqa: E402
from tectum_loom.connectors.synology import SynologyConnector  # noqa: E402
from tectum_loom.connectors.syslog import decode  # noqa: E402


class TestRegistryMap(unittest.TestCase):
    def test_connector_types(self):
        self.assertEqual(sorted(CONNECTORS),
                         ["mcp_peer", "ollama", "openapi", "rest", "ssh", "synology", "syslog"])


class TestREST(unittest.IsolatedAsyncioTestCase):
    def test_fill_and_schema(self):
        self.assertEqual(fill("/d/{id}/x", {"id": 7}), "/d/7/x")
        self.assertEqual(fill({"q": "{query}", "n": "{n}"}, {"query": "a b", "n": 3}), {"q": "a b", "n": 3})
        with self.assertRaises(ConnectorError):
            fill("{missing}", {})
        s = schema_for({"a": {"type": "string"}, "b": {"type": "integer", "default": 5}, "c": None})
        self.assertEqual(s["required"], ["a", "c"])
        self.assertEqual(s["properties"]["c"], {"type": "string"})

    async def test_call_routes_path_params_body_and_auth(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["method"] = request.method
            seen["auth"] = request.headers.get("authorization")
            seen["body"] = request.content
            return httpx.Response(200, json={"ok": True})

        c = RESTConnector("u", {
            "url": "http://h/", "auth_header": "Authorization", "auth_key": "Bearer k",
            "_transport": httpx.MockTransport(handler),
            "tools": [
                {"name": "search", "method": "GET", "path": "/search", "params": {"q": "{query}", "format": "json"},
                 "args": {"query": {"type": "string"}}},
                {"name": "mk", "method": "POST", "path": "/dns/{zone}", "body": {"record": "{record}"},
                 "args": {"zone": {"type": "string"}, "record": {"type": "string"}}},
            ]})
        tools = await c.tools()
        self.assertEqual([t.name for t in tools], ["search", "mk"])
        self.assertTrue(tools[0].read_only)
        self.assertFalse(tools[1].read_only)

        await c.invoke("search", {"query": "x y"})
        self.assertEqual(seen["url"], "http://h/search?q=x+y&format=json")
        self.assertEqual(seen["auth"], "Bearer k")

        await c.invoke("mk", {"zone": "home", "record": "nas"})
        self.assertEqual(seen["url"], "http://h/dns/home")
        self.assertEqual(json.loads(seen["body"]), {"record": "nas"})

        with self.assertRaises(ConnectorError):
            await c.invoke("nope", {})
        await c.close()

    async def test_http_error_is_actionable(self):
        c = RESTConnector("u", {"url": "http://h", "tools": [{"name": "t", "path": "/t"}],
                               "_transport": httpx.MockTransport(lambda r: httpx.Response(503, text="down"))})
        with self.assertRaises(ConnectorError) as ctx:
            await c.invoke("t", {})
        self.assertIn("503", str(ctx.exception))
        await c.close()


class TestOpenAPI(unittest.IsolatedAsyncioTestCase):
    SPEC = {
        "servers": [{"url": "http://api"}],
        "paths": {
            "/devices/{id}": {"get": {"operationId": "getDevice", "summary": "One device",
                                      "parameters": [{"name": "id", "in": "path", "required": True,
                                                      "schema": {"type": "string"}},
                                                     {"name": "verbose", "in": "query",
                                                      "schema": {"type": "boolean"}}]}},
            "/devices": {"post": {"requestBody": {"content": {"application/json": {"schema": {
                "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}}}}},
        },
    }

    def test_parse(self):
        self.assertEqual(snake("getDeviceStats"), "get_device_stats")
        self.assertEqual(snake("list-things"), "list_things")
        ops, tools = parse_spec(self.SPEC)
        names = {t.name: t for t in tools}
        self.assertIn("get_device", names)
        self.assertIn("post_devices", names)
        self.assertEqual(names["get_device"].schema["required"], ["id"])
        self.assertTrue(names["get_device"].read_only)
        self.assertFalse(names["post_devices"].read_only)
        self.assertEqual(names["post_devices"].schema["required"], ["name"])

    async def test_call(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/openapi.json":
                return httpx.Response(200, json=self.SPEC)
            seen["url"] = str(request.url)
            seen["body"] = request.content
            return httpx.Response(200, json={"id": "abc"})

        c = OpenAPIConnector("o", {"spec_url": "http://api/openapi.json", "_transport": httpx.MockTransport(handler)})
        await c.open()
        self.assertEqual(len(await c.tools()), 2)
        await c.invoke("get_device", {"id": "abc", "verbose": True})
        self.assertEqual(seen["url"], "http://api/devices/abc?verbose=true")
        await c.invoke("post_devices", {"name": "n"})
        self.assertEqual(json.loads(seen["body"]), {"name": "n"})
        await c.close()


class TestMCPPeer(unittest.IsolatedAsyncioTestCase):
    def test_body_parsing(self):
        sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"tools":[]}}\n\n'
        self.assertEqual(parse_rpc_body("text/event-stream", sse)["result"], {"tools": []})
        self.assertEqual(parse_rpc_body("application/json", '{"result": 1}'), {"result": 1})
        with self.assertRaises(ConnectorError):
            parse_rpc_body("text/event-stream", "data: notjson\n\n")

    def test_unwrap(self):
        self.assertEqual(unwrap_tool_result({"content": [{"type": "text", "text": '{"a": 1}'}]}), {"a": 1})
        self.assertEqual(unwrap_tool_result({"content": [{"type": "text", "text": "hi"}]}), "hi")
        self.assertEqual(unwrap_tool_result({"structuredContent": {"x": 2}, "content": []}), {"x": 2})
        with self.assertRaises(ConnectorError):
            unwrap_tool_result({"isError": True, "content": [{"type": "text", "text": "bad"}]})

    async def test_handshake_discovery_and_call(self):
        log = []

        def handler(request: httpx.Request) -> httpx.Response:
            msg = json.loads(request.content) if request.content else {}
            log.append((msg.get("method"), request.headers.get("mcp-session-id")))
            m = msg.get("method")
            if m == "initialize":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}},
                                      headers={"mcp-session-id": "S1"})
            if m == "notifications/initialized":
                return httpx.Response(202)
            if m == "tools/list":
                body = ('data: ' + json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                    {"name": "ask", "description": "Ask", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                     "annotations": {"readOnlyHint": True}}]}}) + "\n\n")
                return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
            if m == "tools/call":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                                 "result": {"content": [{"type": "text", "text": "42"}]}})
            return httpx.Response(404)

        c = MCPPeerConnector("t", {"url": "http://peer", "_transport": httpx.MockTransport(handler)})
        await c.open()
        tools = await c.tools()
        self.assertEqual([t.name for t in tools], ["ask"])
        self.assertTrue(tools[0].read_only)
        self.assertEqual(await c.invoke("ask", {"q": "life"}), 42)
        self.assertEqual(log[0], ("initialize", None))
        self.assertEqual(log[1], ("notifications/initialized", "S1"))
        self.assertEqual(log[-1], ("tools/call", "S1"))
        await c.close()

    async def test_session_loss_reinitialises(self):
        state = {"session": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            msg = json.loads(request.content) if request.content else {}
            m = msg.get("method")
            if m == "initialize":
                state["session"] += 1
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {}},
                                      headers={"mcp-session-id": f"S{state['session']}"})
            if m == "notifications/initialized":
                return httpx.Response(202)
            if request.headers.get("mcp-session-id") == "S1":
                return httpx.Response(404)  # server restarted and forgot S1
            if m == "tools/list":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": []}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"content": []}})

        c = MCPPeerConnector("t", {"url": "http://peer", "_transport": httpx.MockTransport(handler)})
        # first handshake yields S1, which the server then "forgets" (404) → re-init to S2
        await c._handshake()
        self.assertEqual(c._session_id, "S1")
        await c._rpc("tools/list", {})
        self.assertEqual(c._session_id, "S2")
        await c.close()


class TestSSH(unittest.IsolatedAsyncioTestCase):
    async def test_allowlist_and_sudo(self):
        c = SSHConnector("n", {"host": "h", "user": "u", "password": "pw", "docker": "/usr/local/bin/docker",
                               "allowed_commands": ["^df -h", "^sudo /usr/local/bin/docker (ps|logs)"]})
        c.check_allowed("df -h")
        with self.assertRaises(ConnectorError):
            c.check_allowed("rm -rf /")
        cmd, stdin = c.with_sudo_stdin("sudo /usr/local/bin/docker ps")
        self.assertTrue(cmd.startswith("sudo -S -p '' /usr/local/bin/docker ps"))
        self.assertEqual(stdin, "pw\n")
        self.assertEqual(c.with_sudo_stdin("df -h"), ("df -h", None))
        # docker shortcuts respect the configured binary + sudo and still pass the allow-list
        self.assertEqual(c._docker("ps"), "sudo /usr/local/bin/docker ps")
        c.check_allowed(c._docker("ps"))
        with self.assertRaises(ConnectorError):
            await c.invoke("docker_logs", {"container": "x; rm -rf /"})
        none = SSHConnector("n", {"host": "h", "user": "u"})
        with self.assertRaises(ConnectorError):
            none.check_allowed("ls")
        tools = await c.tools()
        self.assertEqual([t.name for t in tools], ["exec", "docker_ps", "docker_logs"])


class TestSynology(unittest.IsolatedAsyncioTestCase):
    async def test_login_and_relogin_on_expiry(self):
        state = {"logins": 0, "sid": "A"}

        def handler(request: httpx.Request) -> httpx.Response:
            q = dict(request.url.params)
            if request.url.path.endswith("auth.cgi"):
                state["logins"] += 1
                state["sid"] = f"SID{state['logins']}"
                self.assertEqual(q["format"], "sid")
                return httpx.Response(200, json={"success": True, "data": {"sid": state["sid"]}})
            if q.get("_sid") != state["sid"] or q.get("_sid") == "SID1" and state.get("expire_once"):
                state["expire_once"] = False
                return httpx.Response(200, json={"success": False, "error": {"code": 106}})
            if q["api"] == "SYNO.FileStation.Info":
                return httpx.Response(200, json={"success": True, "data": {"hostname": "Syn1"}})
            if q["api"] == "SYNO.FileStation.List":
                return httpx.Response(200, json={"success": True, "data": {"shares": [{"name": "video"}]}})
            return httpx.Response(200, json={"success": False, "error": {"code": 400}})

        c = SynologyConnector("nas", {"url": "http://nas:5000", "username": "u", "password": "p",
                                      "_transport": httpx.MockTransport(handler)})
        await c.open()
        self.assertEqual(state["logins"], 1)
        self.assertEqual((await c.invoke("get_info", {}))["hostname"], "Syn1")
        state["expire_once"] = True
        self.assertEqual(await c.invoke("list_shares", {}), {"shares": [{"name": "video"}]})
        self.assertEqual(state["logins"], 2)
        p = await c.probe()
        self.assertTrue(p.ok)
        with self.assertRaises(ConnectorError):
            await c.invoke("dir_size", {"path": "/x"})
        await c.close()


class TestSyslog(unittest.TestCase):
    def test_decode(self):
        e = decode(b"<134>1 2026-08-30T10:00:00Z router-1 ubios 123 - - link up on eth0")
        self.assertEqual((e["format"], e["facility"], e["severity"]), ("rfc5424", "local0", "informational"))
        self.assertEqual((e["hostname"], e["app"], e["message"]), ("router-1", "ubios", "link up on eth0"))
        e = decode(b"<11>Aug 30 10:00:00 nas-1 kernel: oops")
        self.assertEqual((e["format"], e["facility"], e["severity"], e["hostname"]), ("rfc3164", "user", "error", "nas-1"))
        self.assertEqual(e["message"], "oops")
        self.assertEqual(decode(b"garbage")["format"], "raw")


if __name__ == "__main__":
    unittest.main()
