"""Focused unit tests for mcp-server-omada auth, Home site scoping, ES switch fallback, and error handling."""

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
    """Minimal mock HTTP transport that records requests and serves scripted responses."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        self.calls.append((request.method, str(request.url), dict(request.headers), body))
        status_code, payload = self._handler(request.method, request.url, dict(request.headers), body)
        return httpx.Response(status_code=status_code, json=payload, request=request)


class OmadaClientTests(unittest.IsolatedAsyncioTestCase):
    def _make_client(self, handler) -> tuple[server.OmadaClient, _FakeTransport]:
        transport = _FakeTransport(handler)
        client = server.OmadaClient(
            base_url="https://omada.test:8043",
            client_id="cid-123",
            client_secret="sec-456",
            site_name="Home",
            verify_ssl=False,
        )
        client._http_client = lambda: httpx.AsyncClient(  # type: ignore[method-assign]
            base_url=client.base_url,
            transport=transport,
        )
        return client, transport

    async def test_auth_site_scoping_and_caching(self) -> None:
        def handler(method, url, headers, body):
            if url.path == "/api/info":
                return 200, {"errorCode": 0, "result": {"omadacId": "omada-1"}}
            if url.path == "/openapi/authorize/token":
                self.assertEqual(url.params["grant_type"], "client_credentials")
                self.assertEqual(body["omadacId"], "omada-1")
                return 200, {
                    "errorCode": 0,
                    "result": {"accessToken": "AT-first", "refreshToken": "RT-1", "expiresIn": 7200},
                }
            if url.path == "/openapi/v1/omada-1/sites":
                self.assertEqual(headers.get("authorization"), "AccessToken=AT-first")
                return 200, {
                    "errorCode": 0,
                    "result": {
                        "totalRows": 2,
                        "data": [
                            {"name": "Office", "siteId": "site-office"},
                            {"name": "Home", "siteId": "site-home"},
                        ],
                    },
                }
            if url.path == "/openapi/v1/omada-1/sites/site-home/devices":
                return 200, {"errorCode": 0, "result": {"data": [{"name": "Office-Switch"}]}}
            raise AssertionError(f"Unexpected request: {method} {url}")

        client, transport = self._make_client(handler)
        res1 = await client.request("GET", "/devices", params={"page": 1, "pageSize": 50, "searchKey": None})
        res2 = await client.request("GET", "/devices", params={"page": 1, "pageSize": 50})

        self.assertEqual(res1["result"]["data"][0]["name"], "Office-Switch")
        self.assertEqual(res2["result"]["data"][0]["name"], "Office-Switch")
        # /api/info (1) + token (1) + sites (1) + 2 device calls = 5 total (omadacId, token, siteId cached)
        self.assertEqual(len(transport.calls), 5)
        self.assertNotIn("searchKey", transport.calls[3][1])

    async def test_token_expiry_error_code_triggers_single_retry(self) -> None:
        token_counter = 0

        def handler(method, url, headers, body):
            nonlocal token_counter
            if url.path == "/api/info":
                return 200, {"errorCode": 0, "result": {"omadacId": "omada-1"}}
            if url.path == "/openapi/authorize/token":
                token_counter += 1
                return 200, {
                    "errorCode": 0,
                    "result": {"accessToken": f"AT-{token_counter}", "refreshToken": "RT-1", "expiresIn": 7200},
                }
            if url.path == "/openapi/v1/omada-1/sites":
                return 200, {"errorCode": 0, "result": {"totalRows": 1, "data": [{"name": "Home", "siteId": "site-home"}]}}
            if url.path == "/openapi/v1/omada-1/sites/site-home/led":
                if headers.get("authorization") == "AccessToken=AT-1":
                    return 200, {"errorCode": -44112, "msg": "The access token has expired."}
                self.assertEqual(headers.get("authorization"), "AccessToken=AT-2")
                return 200, {"errorCode": 0, "result": {"enable": True}}
            raise AssertionError(f"Unexpected request: {method} {url}")

        client, _ = self._make_client(handler)
        res = await client.request("GET", "/led")
        self.assertTrue(res["result"]["enable"])
        self.assertEqual(token_counter, 2)

    async def test_site_discovery_token_expiry_invalidates_and_retries_once(self) -> None:
        token_counter = 0

        def handler(method, url, headers, body):
            nonlocal token_counter
            if url.path == "/api/info":
                return 200, {"errorCode": 0, "result": {"omadacId": "omada-1"}}
            if url.path == "/openapi/authorize/token":
                token_counter += 1
                return 200, {
                    "errorCode": 0,
                    "result": {"accessToken": f"AT-{token_counter}", "refreshToken": "RT-1", "expiresIn": 7200},
                }
            if url.path == "/openapi/v1/omada-1/sites":
                if headers.get("authorization") == "AccessToken=AT-1":
                    return 200, {"errorCode": -44112, "msg": "The access token has expired."}
                self.assertEqual(headers.get("authorization"), "AccessToken=AT-2")
                return 200, {"errorCode": 0, "result": {"totalRows": 1, "data": [{"name": "Home", "siteId": "site-home"}]}}
            if url.path == "/openapi/v1/omada-1/sites/site-home/led":
                self.assertEqual(headers.get("authorization"), "AccessToken=AT-2")
                return 200, {"errorCode": 0, "result": {"enable": False}}
            raise AssertionError(f"Unexpected request: {method} {url}")

        client, _ = self._make_client(handler)
        res = await client.request("GET", "/led")
        self.assertFalse(res["result"]["enable"])
        self.assertEqual(token_counter, 2)

    async def test_agile_series_switch_fallback_on_39742(self) -> None:
        def handler(method, url, headers, body):
            if url.path == "/api/info":
                return 200, {"errorCode": 0, "result": {"omadacId": "omada-1"}}
            if url.path == "/openapi/authorize/token":
                return 200, {"errorCode": 0, "result": {"accessToken": "AT-1", "expiresIn": 7200}}
            if url.path == "/openapi/v1/omada-1/sites":
                return 200, {"errorCode": 0, "result": {"totalRows": 1, "data": [{"name": "Home", "siteId": "site-home"}]}}
            if url.path == "/openapi/v1/omada-1/sites/site-home/switches/A8-29-48-D7-35-5D/networks":
                return 200, {"errorCode": -39742, "msg": "The Agile Series Switch should use the corresponding path."}
            if url.path == "/openapi/v1/omada-1/sites/site-home/switches/es/A8-29-48-D7-35-5D/network-overview":
                self.assertEqual(dict(url.params), {})
                return 200, {"errorCode": 0, "result": [{"name": "Default", "vlan": 1}]}
            raise AssertionError(f"Unexpected request: {method} {url}")

        client, _ = self._make_client(handler)
        res = await client.request_switch(
            "GET",
            "/switches/A8-29-48-D7-35-5D/networks",
            "/switches/es/A8-29-48-D7-35-5D/network-overview",
            params={"page": 1, "pageSize": 100},
            es_params=None,
        )
        self.assertEqual(res["result"][0]["vlan"], 1)

    async def test_nonzero_error_code_raises_omada_api_error(self) -> None:
        def handler(method, url, headers, body):
            if url.path == "/api/info":
                return 200, {"errorCode": 0, "result": {"omadacId": "omada-1"}}
            if url.path == "/openapi/authorize/token":
                return 200, {"errorCode": 0, "result": {"accessToken": "AT-1", "expiresIn": 7200}}
            if url.path == "/openapi/v1/omada-1/sites":
                return 200, {"errorCode": 0, "result": {"totalRows": 1, "data": [{"name": "Home", "siteId": "site-home"}]}}
            return 200, {"errorCode": -1005, "msg": "Operation forbidden"}

        client, _ = self._make_client(handler)
        with self.assertRaises(server.OmadaAPIError) as ctx:
            await client.request("POST", "/devices/AA-BB-CC-DD-EE-FF/reboot")
        self.assertEqual(ctx.exception.error_code, -1005)
        self.assertIn("Operation forbidden", str(ctx.exception))

    async def test_missing_home_site_raises_runtime_error(self) -> None:
        def handler(method, url, headers, body):
            if url.path == "/api/info":
                return 200, {"errorCode": 0, "result": {"omadacId": "omada-1"}}
            if url.path == "/openapi/authorize/token":
                return 200, {"errorCode": 0, "result": {"accessToken": "AT-1", "expiresIn": 7200}}
            if url.path == "/openapi/v1/omada-1/sites":
                return 200, {"errorCode": 0, "result": {"totalRows": 1, "data": [{"name": "Other", "siteId": "s2"}]}}
            raise AssertionError(f"Unexpected request: {method} {url}")

        client, _ = self._make_client(handler)
        with self.assertRaisesRegex(RuntimeError, "Home"):
            await client.request("GET", "/devices")

    def test_mac_normalization(self) -> None:
        self.assertEqual(server._normalize_mac("aa:bb:cc:dd:ee:ff"), "AA-BB-CC-DD-EE-FF")
        self.assertEqual(server._normalize_mac("aabb.ccdd.eeff"), "AA-BB-CC-DD-EE-FF")
        self.assertEqual(server._normalize_mac("A8-29-48-D7-35-5D"), "A8-29-48-D7-35-5D")
        for bad_mac in ("../../site-office", "AA-BB-CC", "AA-BB-CC-DD-EE-GG", "AA:BB:CC:DD:EE:FF?x=1", ""):
            with self.assertRaises(ValueError):
                server._normalize_mac(bad_mac)

    async def test_path_traversal_and_delimiters_rejected_before_http(self) -> None:
        def fail_if_called(method, url, headers, body):
            raise AssertionError(f"HTTP request should never be sent for unsafe path: {method} {url}")

        client, transport = self._make_client(fail_if_called)
        orig_client = server._client
        server._client = client
        try:
            for bad_id in (
                "../../site-office/lan-networks/network-1",
                "..%2f..%2fsite-office",
                r"..\site-office",
                "net1?extra=1",
                "net1#frag",
                "..",
                ".",
                "",
                "a/b",
            ):
                with self.assertRaises(ValueError):
                    await server.delete_lan_network(bad_id)

            with self.assertRaises(ValueError):
                await server.set_switch_port_status("A8-29-48-D7-35-5D", "../1", 0)
            with self.assertRaises(ValueError):
                await server.delete_ssid("../../other", "ssid-1")
            with self.assertRaises(ValueError):
                await server.get_vlan_affected_ports("net-1", 5000)
            with self.assertRaises(ValueError):
                await client.request("GET", "/../site-office/devices")
            with self.assertRaises(ValueError):
                await client.request("GET", "/devices?injected=1")
        finally:
            server._client = orig_client

        self.assertEqual(len(transport.calls), 0)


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

    async def test_bearer_auth_blocks_unauthenticated_and_allows_valid_token(self) -> None:
        inner_called = 0

        async def ok_app(scope, receive, send):
            nonlocal inner_called
            inner_called += 1
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        app = server._BearerAuthMiddleware(ok_app, "secret-token-123")

        for bad_headers in (
            [],
            [(b"authorization", b"Bearer wrong-token")],
            [(b"authorization", b"Bearer \xff\xfe")],
            [(b"authorization", b"Basic secret-token-123")],
            [(b"authorization", b"Bearer ")],
        ):
            status, _ = await self._call_asgi(app, bad_headers)
            self.assertEqual(status, 401)
        self.assertEqual(inner_called, 0)

        status, body = await self._call_asgi(app, [(b"authorization", b"Bearer secret-token-123")])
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
            for name in ('OMADA_CLIENT_ID', 'OMADA_CLIENT_SECRET', 'OMADA_MCP_AUTH_TOKEN'):
                path = Path(folder) / name
                path.write_text(f"file-{name}\n")
                environment[f"{name}_FILE"] = str(path)
            with mock.patch.dict(os.environ, environment, clear=True):
                client = server.OmadaClient.from_env()
                self.assertEqual((client.client_id, client.client_secret), ("file-OMADA_CLIENT_ID", "file-OMADA_CLIENT_SECRET"))
                server.create_app()
                (Path(folder) / "OMADA_MCP_AUTH_TOKEN").write_text("\n")
                with self.assertRaises(RuntimeError):
                    server.create_app()


if __name__ == "__main__":
    unittest.main()
