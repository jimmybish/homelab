"""Focused unit tests for mcp-server-omada auth, Home site scoping, ES switch fallback, and error handling."""

import json
import unittest
from typing import Any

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


if __name__ == "__main__":
    unittest.main()
