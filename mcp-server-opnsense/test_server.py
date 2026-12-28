"""Focused unit tests for mcp-server-opnsense auth, WAN write guardrail, path validation, and OPNsense HTTP quirks."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

import server


class _FakeTransport(httpx.AsyncBaseTransport):
    """Minimal mock HTTP transport recording requests and returning scripted JSON responses."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        self.calls.append((request.method, str(request.url), dict(request.headers), body))
        status_code, payload = self._handler(request.method, request.url, dict(request.headers), body)
        return httpx.Response(status_code=status_code, json=payload, request=request)


class OPNsenseClientAndGuardrailTests(unittest.IsolatedAsyncioTestCase):
    def _make_client(self, handler) -> tuple[server.OPNsenseClient, _FakeTransport]:
        transport = _FakeTransport(handler)
        client = server.OPNsenseClient(
            base_url="https://opnsense.test",
            api_key="key-123",
            api_secret="sec-456",
            verify_ssl=False,
        )
        client._http_client = lambda: httpx.AsyncClient(  # type: ignore[method-assign]
            base_url=client.base_url,
            auth=httpx.BasicAuth(client.api_key, client.api_secret),
            transport=transport,
        )
        return client, transport

    async def test_get_omits_content_type_and_uses_basic_auth(self) -> None:
        def handler(method, url, headers, body):
            self.assertEqual(method, "GET")
            self.assertNotIn("content-type", {k.lower() for k in headers})
            self.assertTrue(headers.get("authorization", "").startswith("Basic "))
            return 200, {"status": "running"}

        client, transport = self._make_client(handler)
        res = await client.get("/api/dnsmasq/service/status")
        self.assertEqual(res["status"], "running")
        self.assertEqual(len(transport.calls), 1)

    async def test_403_raises_clear_acl_hint(self) -> None:
        def handler(method, url, headers, body):
            return 403, {"status": 403, "message": "Forbidden"}

        client, _ = self._make_client(handler)
        with self.assertRaisesRegex(RuntimeError, "403 Forbidden.*ACL"):
            await client.get("/api/diagnostics/interface/get_arp")

    async def test_wan_floating_and_interfacenot_firewall_writes_blocked(self) -> None:
        def handler(method, url, headers, body):
            if url.path == "/api/firewall/filter/get_rule/wan-uuid-1":
                return 200, {
                    "rule": {
                        "interface": {"wan": {"selected": 1}, "lan": {"selected": 0}},
                        "interfacenot": "0",
                    }
                }
            if url.path == "/api/firewall/filter/get_rule/lan-uuid-1":
                return 200, {
                    "rule": {
                        "interface": {"wan": {"selected": 0}, "lan": {"selected": 1}},
                        "interfacenot": "0",
                    }
                }
            if url.path == "/api/firewall/filter/get_rule/floating-uuid-1":
                return 200, {
                    "rule": {
                        "interface": {"wan": {"selected": 0}, "lan": {"selected": 0}},
                        "interfacenot": "0",
                    }
                }
            if url.path == "/api/firewall/filter/get_rule/group-uuid-1":
                return 200, {
                    "rule": {
                        "interface": {"wan_group": {"selected": 1}, "lan": {"selected": 0}},
                        "interfacenot": "0",
                    }
                }
            if url.path == "/api/firewall/filter/get_rule/auto-rule-id":
                return 200, []
            if method == "POST" and url.path.startswith("/api/firewall/filter/"):
                return 200, {"result": "saved", "uuid": "new-lan-uuid"}
            raise AssertionError(f"Unexpected request: {method} {url}")

        client, transport = self._make_client(handler)
        orig_client = server._client
        server._client = client
        try:
            # Creating WAN, interface groups, unknown IDs, floating/empty, or interfacenot rules must fail BEFORE POST
            for blocked_rule in (
                {"interface": "wan", "action": "pass"},
                {"interface": "lan,wan", "action": "pass"},
                {"interface": "wan_group", "action": "pass"},
                {"interface": "lan,all_ifaces", "action": "pass"},
                {"interface": "opt99", "action": "pass"},
                {"interface": "", "action": "pass"},
                {"action": "pass"},
                {"interface": "__floating", "action": "pass"},
                {"interface": "lan", "interfacenot": "1", "action": "pass"},
                {"interface": {"wan": {"selected": 1}}, "action": "pass"},
                {"interface": {"wan_group": {"selected": 1}}, "action": "pass"},
            ):
                with self.assertRaises(PermissionError):
                    await server.add_firewall_rule(blocked_rule)

            # Mutating/deleting/toggling/moving an existing WAN, group, floating, or automatic rule must fail
            with self.assertRaises(PermissionError):
                await server.delete_firewall_rule("wan-uuid-1")
            with self.assertRaises(PermissionError):
                await server.delete_firewall_rule("group-uuid-1")
            with self.assertRaises(PermissionError):
                await server.toggle_firewall_rule("wan-uuid-1", 0)
            with self.assertRaises(PermissionError):
                await server.delete_firewall_rule("floating-uuid-1")
            with self.assertRaises(PermissionError):
                await server.delete_firewall_rule("auto-rule-id")
            with self.assertRaises(PermissionError):
                await server.move_firewall_rule_before("lan-uuid-1", "wan-uuid-1")
            # Changing an existing LAN rule into a WAN or group rule must fail
            with self.assertRaises(PermissionError):
                await server.update_firewall_rule("lan-uuid-1", {"interface": "wan", "action": "pass"})
            with self.assertRaises(PermissionError):
                await server.update_firewall_rule("lan-uuid-1", {"interface": "wan_group", "action": "pass"})

            # Zero POST calls should have been issued for any of the blocked operations above
            self.assertEqual([c for c in transport.calls if c[0] == "POST"], [])

            # Creating & updating an inter-VLAN rule on lan / opt3 / opt4 succeeds
            res_add = json.loads(
                await server.add_firewall_rule(
                    {"interface": "opt3", "action": "pass", "source_net": "opt3", "destination_net": "opt4"}
                )
            )
            self.assertEqual(res_add["result"], "saved")
            res_add_cameras = json.loads(
                await server.add_firewall_rule(
                    {"interface": "opt5", "action": "block", "source_net": "opt5", "destination_net": "lan"}
                )
            )
            self.assertEqual(res_add_cameras["result"], "saved")
            res_upd = json.loads(
                await server.update_firewall_rule("lan-uuid-1", {"interface": "lan", "action": "block"})
            )
            self.assertEqual(res_upd["result"], "saved")
        finally:
            server._client = orig_client

    async def test_path_traversal_and_delimiters_rejected_before_http(self) -> None:
        def fail_if_called(method, url, headers, body):
            raise AssertionError(f"HTTP call should never be made for unsafe path: {method} {url}")

        client, transport = self._make_client(fail_if_called)
        orig_client = server._client
        server._client = client
        try:
            for bad in (
                "../../core/system/halt",
                "..%2f..%2fcore",
                r"..\core",
                "abc?x=1",
                "abc#frag",
                "..",
                ".",
                "",
                "a/b",
            ):
                with self.assertRaises(ValueError):
                    await server.delete_dnsmasq_host(bad)
                with self.assertRaises(ValueError):
                    await server.list_firewall_alias_entries(bad)

            with self.assertRaises(ValueError):
                await client.get("/api/../etc/passwd")
            with self.assertRaises(ValueError):
                await client.get("/notapi/foo")
        finally:
            server._client = orig_client

        self.assertEqual(len(transport.calls), 0)

    async def test_search_endpoints_use_post_json_and_preserve_interface_query_param(self) -> None:
        def handler(method, url, headers, body):
            self.assertEqual(method, "POST")
            return 200, {"rows": [], "total": 0, "current": body["current"], "rowCount": body["rowCount"]}

        client, transport = self._make_client(handler)
        orig_client = server._client
        server._client = client
        try:
            await server.search_firewall_rules(current=2, row_count=10, search_phrase="dns", interface="lan")
            await server.search_firewall_rules(current=1, row_count=5)
            await server.search_dnsmasq_leases(current=1, row_count=20, search_phrase="192.168")
            await server.search_source_nat_rules(current=1, row_count=15, search_phrase="wan")
            await server.search_ping_jobs(current=1, row_count=5, search_phrase="1.1.1.1")
            await server.search_packet_capture_jobs(current=1, row_count=5, search_phrase="igc1")
        finally:
            server._client = orig_client

        # 1st call: interface query param present + JSON body with pagination/searchPhrase
        self.assertEqual(transport.calls[0][1], "https://opnsense.test/api/firewall/filter/search_rule?interface=lan")
        self.assertEqual(transport.calls[0][3], {"current": 2, "rowCount": 10, "searchPhrase": "dns"})
        # 2nd call: interface omitted when None
        self.assertEqual(transport.calls[1][1], "https://opnsense.test/api/firewall/filter/search_rule")
        self.assertEqual(transport.calls[1][3], {"current": 1, "rowCount": 5})
        # Remaining search tools use POST JSON bodies
        self.assertEqual(transport.calls[2][3], {"current": 1, "rowCount": 20, "searchPhrase": "192.168"})
        self.assertEqual(transport.calls[3][3], {"current": 1, "rowCount": 15, "searchPhrase": "wan"})
        self.assertEqual(transport.calls[4][3], {"current": 1, "rowCount": 5, "searchPhrase": "1.1.1.1"})
        self.assertEqual(transport.calls[5][3], {"current": 1, "rowCount": 5, "searchPhrase": "igc1"})


class BearerAuthMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def _call_asgi(self, app, headers: list[tuple[bytes, bytes]]) -> tuple[int, bytes]:
        status = 0
        body = bytearray()

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}
        await app(scope, receive, send)
        return status, bytes(body)

    async def test_bearer_auth_blocks_unauthenticated_and_non_ascii_tokens(self) -> None:
        inner_called = 0

        async def ok_app(scope, receive, send):
            nonlocal inner_called
            inner_called += 1
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        app = server._BearerAuthMiddleware(ok_app, "secret-opnsense-token")

        for bad_headers in (
            [],
            [(b"authorization", b"Bearer wrong-token")],
            [(b"authorization", b"Bearer \xff\xfe")],
            [(b"authorization", b"Basic secret-opnsense-token")],
            [(b"authorization", b"Bearer ")],
        ):
            status, _ = await self._call_asgi(app, bad_headers)
            self.assertEqual(status, 401)
        self.assertEqual(inner_called, 0)

        status, body = await self._call_asgi(app, [(b"authorization", b"Bearer secret-opnsense-token")])
        self.assertEqual(status, 200)
        self.assertEqual(body, b"ok")
        self.assertEqual(inner_called, 1)

    def test_create_app_fails_closed_without_token(self) -> None:
        with self.assertRaises(RuntimeError):
            server.create_app("")


class SecretFileTests(unittest.TestCase):
    def test_secrets_come_from_files_and_a_missing_token_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            environment = {}
            for name in ('OPNSENSE_API_KEY', 'OPNSENSE_API_SECRET', 'OPNSENSE_MCP_AUTH_TOKEN'):
                path = Path(folder) / name
                path.write_text(f"file-{name}\n")
                environment[f"{name}_FILE"] = str(path)
            with mock.patch.dict(os.environ, environment, clear=True):
                client = server.OPNsenseClient.from_env()
                self.assertEqual((client.api_key, client.api_secret), ("file-OPNSENSE_API_KEY", "file-OPNSENSE_API_SECRET"))
                server.create_app()
                (Path(folder) / "OPNSENSE_MCP_AUTH_TOKEN").write_text("\n")
                with self.assertRaises(RuntimeError):
                    server.create_app()


if __name__ == "__main__":
    unittest.main()
