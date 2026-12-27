"""Omada SDN MCP Server — tools wrapping the Omada Software Controller 6.2.14 Open API.

Hard-scoped to a single configured site (default: "Home") with OAuth 2.0 Client Credentials
token management and transparent Agile Series (ES) switch path fallback. Covers site settings,
devices, switches, Wi-Fi access points, VLANs/LAN profiles, WLANs/SSIDs, and connected clients
(routing/gateway/WAN/VPN endpoints are intentionally omitted).
"""

import asyncio
import hmac
import json
import os
import posixpath
import re
import time
from typing import Any, Optional

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP


def _secret(name: str) -> str:
    """Return a secret from the file named by <name>_FILE, or from <name> itself if that is unset."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    return os.environ.get(name, "").strip()


OMADA_BASE_URL = os.environ.get("OMADA_BASE_URL", "https://localhost:8043").rstrip("/")
OMADA_SITE_NAME = os.environ.get("OMADA_SITE_NAME", "Home")
OMADA_VERIFY_SSL = os.environ.get("OMADA_VERIFY_SSL", "false").lower() in ("true", "1", "yes")
OMADA_MCP_PORT = int(os.environ.get("OMADA_MCP_PORT", "8853"))

# Omada application-level error codes that indicate token expiration/invalidity or Agile Series path mismatch.
TOKEN_ERROR_CODES = {-44112, -44113}
AGILE_SERIES_ERROR_CODE = -39742

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VALID_MAC_CHARS_RE = re.compile(r"^[0-9a-fA-F:.-]+$")

mcp = FastMCP("Omada", host="0.0.0.0", port=OMADA_MCP_PORT)


class OmadaAPIError(RuntimeError):
    """Raised when the Omada Open API returns a non-zero errorCode."""

    def __init__(self, error_code: int, message: str) -> None:
        self.error_code = error_code
        self.message = message
        super().__init__(f"Omada API error {error_code}: {message}")


def _validate_path_segment(value: str, name: str) -> str:
    """Validate a single URL path segment against traversal, encoding, and delimiter injection."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid {name}: must be a non-empty string")
    if value in (".", "..") or ".." in value or not _SAFE_SEGMENT_RE.fullmatch(value):
        raise ValueError(
            f"Invalid {name}: contains disallowed characters or traversal sequence"
        )
    return value


def _validate_vlan(vlan: int) -> int:
    """Validate an IEEE 802.1Q VLAN ID."""
    if isinstance(vlan, bool) or not isinstance(vlan, int) or not (1 <= vlan <= 4094):
        raise ValueError("Invalid vlan: must be an integer between 1 and 4094")
    return vlan


def _normalize_mac(mac: str) -> str:
    """Validate and normalize MAC addresses to Omada's AA-BB-CC-DD-EE-FF format."""
    if not isinstance(mac, str):
        raise ValueError("Invalid MAC address: must be a string")
    stripped = mac.strip()
    if not stripped or not _VALID_MAC_CHARS_RE.fullmatch(stripped):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    cleaned = re.sub(r"[^0-9a-fA-F]", "", stripped)
    if len(cleaned) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return "-".join(cleaned[i : i + 2] for i in range(0, 12, 2)).upper()


def _build_site_url(api_version: str, omadac_id: str, site_id: str, site_path: str) -> str:
    """Construct a site-scoped Open API path and enforce that it cannot escape /sites/{siteId}."""
    if api_version not in ("v1", "v2"):
        raise ValueError(f"Unsupported API version: {api_version!r}")
    safe_omadac = _validate_path_segment(omadac_id, "omadac_id")
    safe_site = _validate_path_segment(site_id, "site_id")
    base_prefix = f"/openapi/{api_version}/{safe_omadac}/sites/{safe_site}"

    if site_path == "":
        return base_prefix
    if not site_path.startswith("/"):
        raise ValueError(f"Invalid site_path: must be empty or start with '/'")
    if any(ch in site_path for ch in ("?", "#", "\\", "%")) or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in site_path
    ):
        raise ValueError("Invalid site_path: contains disallowed URL delimiters or control characters")

    segments = site_path.lstrip("/").split("/")
    for seg in segments:
        _validate_path_segment(seg, "site_path segment")

    url = f"{base_prefix}/{'/'.join(segments)}"
    normalized = posixpath.normpath(url)
    if normalized != url or not (normalized == base_prefix or normalized.startswith(base_prefix + "/")):
        raise ValueError("Invalid site_path: resolved path escapes configured site boundary")
    return url


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2)


class _BearerAuthMiddleware:
    """Pure-ASGI Bearer token guard for the Streamable HTTP MCP endpoint."""

    def __init__(self, app: Any, expected_token: str) -> None:
        self._app = app
        self._expected_token_bytes = expected_token.encode("utf-8")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        auth_header = b""
        for raw_name, raw_value in scope.get("headers") or ():
            if raw_name.lower() == b"authorization":
                auth_header = raw_value
                break

        scheme, _, raw_token = auth_header.partition(b" ")
        if (
            scheme.lower() != b"bearer"
            or not raw_token
            or not hmac.compare_digest(raw_token, self._expected_token_bytes)
        ):
            body = json.dumps({"error": "Unauthorized"}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self._app(scope, receive, send)


def create_app(auth_token: Optional[str] = None) -> Any:
    """Build the authenticated Streamable HTTP ASGI application (fails closed if token missing)."""
    token = auth_token if auth_token is not None else _secret("OMADA_MCP_AUTH_TOKEN")
    token = token.strip()
    if not token:
        raise RuntimeError("OMADA_MCP_AUTH_TOKEN (or its _FILE variant) is required")
    return _BearerAuthMiddleware(mcp.streamable_http_app(), token)


class OmadaClient:
    """Async Omada Open API client with OAuth token caching and single-site scoping."""

    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        site_name: str = "Home",
        omadac_id: Optional[str] = None,
        verify_ssl: bool = False,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.site_name = site_name
        self.verify_ssl = verify_ssl
        self.timeout = timeout

        self._omadac_id: Optional[str] = omadac_id
        self._site_id: Optional[str] = None
        self._access_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "OmadaClient":
        client_id = _secret("OMADA_CLIENT_ID")
        client_secret = _secret("OMADA_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise RuntimeError("OMADA_CLIENT_ID and OMADA_CLIENT_SECRET (or their _FILE variants) are required")
        return cls(
            base_url=os.environ.get("OMADA_BASE_URL", OMADA_BASE_URL),
            client_id=client_id,
            client_secret=client_secret,
            site_name=os.environ.get("OMADA_SITE_NAME", OMADA_SITE_NAME),
            omadac_id=os.environ.get("OMADA_OMADAC_ID") or None,
            verify_ssl=os.environ.get("OMADA_VERIFY_SSL", str(OMADA_VERIFY_SSL)).lower()
            in ("true", "1", "yes"),
        )

    def _http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            verify=self.verify_ssl,
            timeout=self.timeout,
        )

    async def _ensure_omadac_id(self, http: httpx.AsyncClient) -> str:
        if self._omadac_id:
            return self._omadac_id
        resp = await http.get("/api/info")
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errorCode", 0) != 0:
            raise OmadaAPIError(payload.get("errorCode", -1), payload.get("msg", "Failed to query /api/info"))
        omadac_id = (payload.get("result") or {}).get("omadacId")
        if not omadac_id:
            raise RuntimeError("Controller /api/info response did not include omadacId")
        self._omadac_id = omadac_id
        return omadac_id

    async def _authenticate(self, http: httpx.AsyncClient, force_client_credentials: bool = False) -> str:
        omadac_id = await self._ensure_omadac_id(http)

        if self._refresh_token and not force_client_credentials:
            resp = await http.post(
                "/openapi/authorize/token",
                params={"grant_type": "refresh_token", "refresh_token": self._refresh_token},
                json={"client_id": self.client_id, "client_secret": self.client_secret},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if payload.get("errorCode") == 0 and (payload.get("result") or {}).get("accessToken"):
                    return self._store_token(payload["result"])

        resp = await http.post(
            "/openapi/authorize/token",
            params={"grant_type": "client_credentials"},
            json={
                "omadacId": omadac_id,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errorCode", -1) != 0:
            raise OmadaAPIError(payload.get("errorCode", -1), payload.get("msg", "Authentication failed"))
        result = payload.get("result") or {}
        if not result.get("accessToken"):
            raise RuntimeError("Omada token response missing accessToken")
        return self._store_token(result)

    def _store_token(self, result: dict[str, Any]) -> str:
        token = result["accessToken"]
        expires_in = int(result.get("expiresIn", 7200))
        self._access_token = token
        self._refresh_token = result.get("refreshToken", self._refresh_token)
        # Refresh 2 minutes early to avoid mid-request expiry.
        self._token_expires_at = time.monotonic() + max(expires_in - 120, 60)
        return token

    async def _get_token(self, http: httpx.AsyncClient, force_refresh: bool = False) -> str:
        if not force_refresh and self._access_token and time.monotonic() < self._token_expires_at:
            return self._access_token
        async with self._lock:
            if not force_refresh and self._access_token and time.monotonic() < self._token_expires_at:
                return self._access_token
            return await self._authenticate(http, force_client_credentials=force_refresh)

    async def _ensure_site_id(self, http: httpx.AsyncClient) -> str:
        if self._site_id:
            return self._site_id
        omadac_id = await self._ensure_omadac_id(http)
        page = 1
        page_size = 100
        while True:
            payload: Optional[dict[str, Any]] = None
            for attempt in range(2):
                token = await self._get_token(http, force_refresh=(attempt == 1))
                resp = await http.get(
                    f"/openapi/v1/{omadac_id}/sites",
                    params={"page": page, "pageSize": page_size},
                    headers={"Authorization": f"AccessToken={token}"},
                )
                if resp.status_code == 401 and attempt == 0:
                    self._access_token = None
                    continue
                resp.raise_for_status()
                candidate = resp.json()
                error_code = candidate.get("errorCode", -1)
                if error_code in TOKEN_ERROR_CODES and attempt == 0:
                    self._access_token = None
                    continue
                if error_code != 0:
                    raise OmadaAPIError(error_code, candidate.get("msg", "Failed to list sites"))
                payload = candidate
                break

            if payload is None:
                raise RuntimeError("Omada site discovery failed after token refresh retry")

            result = payload.get("result") or {}
            sites = result.get("data") or []
            for site in sites:
                if site.get("name") == self.site_name:
                    self._site_id = site["siteId"]
                    return self._site_id
            total_rows = int(result.get("totalRows", len(sites)))
            if page * page_size >= total_rows or not sites:
                break
            page += 1
        raise RuntimeError(f"Omada site '{self.site_name}' not found on controller")

    async def request(
        self,
        method: str,
        site_path: str,
        *,
        api_version: str = "v1",
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
        allow_error_codes: Optional[set[int]] = None,
    ) -> dict[str, Any]:
        """Execute an authenticated request strictly scoped to the configured site."""
        # Validate site_path eagerly before opening any HTTP connection or minting tokens.
        _build_site_url(api_version, "placeholder", "placeholder", site_path)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        async with self._http_client() as http:
            omadac_id = await self._ensure_omadac_id(http)
            site_id = await self._ensure_site_id(http)
            url = _build_site_url(api_version, omadac_id, site_id, site_path)

            for attempt in range(2):
                token = await self._get_token(http, force_refresh=(attempt == 1))
                headers = {"Authorization": f"AccessToken={token}"}
                resp = await http.request(
                    method,
                    url,
                    headers=headers,
                    params=clean_params or None,
                    json=body,
                )
                if resp.status_code == 401 and attempt == 0:
                    self._access_token = None
                    continue
                resp.raise_for_status()
                payload = resp.json()
                error_code = payload.get("errorCode", 0)
                if error_code in TOKEN_ERROR_CODES and attempt == 0:
                    self._access_token = None
                    continue
                if error_code != 0 and error_code not in (allow_error_codes or set()):
                    raise OmadaAPIError(error_code, payload.get("msg", "Unknown error"))
                return payload

        raise RuntimeError("Omada request failed after token refresh retry")

    async def request_switch(
        self,
        method: str,
        standard_path: str,
        es_path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        es_params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Run a switch request and transparently fall back to the Agile Series (/switches/es/) path on -39742."""
        payload = await self.request(
            method,
            standard_path,
            params=params,
            body=body,
            allow_error_codes={AGILE_SERIES_ERROR_CODE},
        )
        if payload.get("errorCode") == AGILE_SERIES_ERROR_CODE:
            return await self.request(method, es_path, params=es_params, body=body)
        return payload


_client: Optional[OmadaClient] = None


def _get_client() -> OmadaClient:
    global _client
    if _client is None:
        _client = OmadaClient.from_env()
    return _client


# =============================================================================
# Site Overview & Site Settings (locked to the configured "Home" site)
# =============================================================================


@mcp.tool()
async def get_site_info() -> str:
    """Get overall site metadata and settings for the Home site (name, region, timeZone, scenario, NTP, DST, capabilities)."""
    return _dump(await _get_client().request("GET", ""))


@mcp.tool()
async def update_site_info(config: dict[str, Any]) -> str:
    """Update overall site settings for the Home site (PUT /sites/{siteId}). Call get_site_info first and preserve required fields ('region', 'timeZone', 'scenario')."""
    return _dump(await _get_client().request("PUT", "", body=config))


@mcp.tool()
async def get_site_led_setting() -> str:
    """Get site-wide device LED enable/disable setting for the Home site."""
    return _dump(await _get_client().request("GET", "/led"))


@mcp.tool()
async def update_site_led_setting(enable: bool) -> str:
    """Enable or disable site-wide device LEDs for the Home site."""
    return _dump(await _get_client().request("PUT", "/led", body={"enable": enable}))


@mcp.tool()
async def get_site_lldp_setting() -> str:
    """Get site-wide LLDP setting for the Home site."""
    return _dump(await _get_client().request("GET", "/lldp"))


@mcp.tool()
async def update_site_lldp_setting(enable: bool) -> str:
    """Enable or disable site-wide LLDP for the Home site."""
    return _dump(await _get_client().request("PATCH", "/lldp", body={"lldp": {"enable": enable}}))


@mcp.tool()
async def get_site_roaming_setting() -> str:
    """Get site-wide Wi-Fi roaming settings (fast roaming, AI roaming, non-stick roaming) for the Home site."""
    return _dump(await _get_client().request("GET", "/roaming"))


@mcp.tool()
async def update_site_roaming_setting(
    fast_roaming_enable: bool,
    ai_roaming_enable: bool,
    non_stick_roaming_enable: Optional[bool] = None,
) -> str:
    """Update site-wide Wi-Fi roaming settings for the Home site. ai_roaming_enable takes effect only when fast_roaming_enable is true."""
    roaming: dict[str, Any] = {
        "fastRoamingEnable": fast_roaming_enable,
        "aiRoamingEnable": ai_roaming_enable,
    }
    if non_stick_roaming_enable is not None:
        roaming["nonStickRoamingEnable"] = non_stick_roaming_enable
    return _dump(await _get_client().request("PATCH", "/roaming", body={"roaming": roaming}))


@mcp.tool()
async def get_site_band_steering_setting() -> str:
    """Get site-wide Wi-Fi band steering setting for the Home site."""
    return _dump(await _get_client().request("GET", "/band-steering"))


@mcp.tool()
async def update_site_band_steering_setting(mode: int) -> str:
    """Update site-wide Wi-Fi band steering mode for the Home site. mode: 0 = Disable, 1 = Prefer 5GHz/6GHz, 2 = Balance."""
    return _dump(
        await _get_client().request(
            "PATCH",
            "/band-steering",
            body={"bandSteeringForMultiBand": {"mode": mode}},
        )
    )


@mcp.tool()
async def get_site_mesh_setting() -> str:
    """Get site-wide wireless mesh settings for the Home site."""
    return _dump(await _get_client().request("GET", "/mesh"))


@mcp.tool()
async def update_site_mesh_setting(
    mesh_enable: bool,
    auto_failover_enable: Optional[bool] = None,
    def_gateway_enable: Optional[bool] = None,
    gateway: Optional[str] = None,
    full_sector: Optional[bool] = None,
) -> str:
    """Update site-wide wireless mesh settings for the Home site."""
    mesh: dict[str, Any] = {"meshEnable": mesh_enable}
    if auto_failover_enable is not None:
        mesh["autoFailoverEnable"] = auto_failover_enable
    if def_gateway_enable is not None:
        mesh["defGatewayEnable"] = def_gateway_enable
    if gateway is not None:
        mesh["gateway"] = gateway
    if full_sector is not None:
        mesh["fullSector"] = full_sector
    return _dump(await _get_client().request("PATCH", "/mesh", body={"mesh": mesh}))


@mcp.tool()
async def get_site_remote_logging_setting() -> str:
    """Get site-wide remote syslog logging settings for the Home site."""
    return _dump(await _get_client().request("GET", "/remote-logging"))


@mcp.tool()
async def update_site_remote_logging_setting(
    enable: bool,
    host: Optional[str] = None,
    port: Optional[int] = None,
    more_client_log: Optional[bool] = None,
) -> str:
    """Update site-wide remote syslog server settings for the Home site."""
    remote_log: dict[str, Any] = {"enable": enable}
    if host is not None:
        remote_log["host"] = host
    if port is not None:
        remote_log["port"] = port
    if more_client_log is not None:
        remote_log["moreClientLog"] = more_client_log
    return _dump(await _get_client().request("PATCH", "/remote-logging", body={"remoteLog": remote_log}))


# =============================================================================
# Devices (Site-wide Inventory & Lifecycle Actions)
# =============================================================================


@mcp.tool()
async def list_devices(
    page: int = 1,
    page_size: int = 100,
    search_key: Optional[str] = None,
    sort_name: Optional[str] = None,
    sort_status: Optional[str] = None,
    sort_ip: Optional[str] = None,
    tag_filter: Optional[str] = None,
) -> str:
    """List adopted switches and Wi-Fi access points in the Home site with model, MAC, IP, status, firmware, CPU/memory, and uptime. Sort values are 'asc' or 'desc'."""
    return _dump(
        await _get_client().request(
            "GET",
            "/devices",
            params={
                "page": page,
                "pageSize": page_size,
                "searchKey": search_key,
                "sorts.name": sort_name,
                "sorts.status": sort_status,
                "sorts.ip": sort_ip,
                "filters.tag": tag_filter,
            },
        )
    )


@mcp.tool()
async def get_device_timeline(
    device_mac: str,
    start: Optional[int] = None,
    end: Optional[int] = None,
) -> str:
    """Get a switch or AP's online/offline connection timeline in the Home site. start and end are Unix epoch timestamps in seconds (defaults to the last 24 hours)."""
    now = int(time.time())
    end_ts = end if end is not None else now
    start_ts = start if start is not None else end_ts - 86400
    mac = _normalize_mac(device_mac)
    return _dump(
        await _get_client().request(
            "GET",
            f"/devices/{mac}/timeline",
            params={"start": start_ts, "end": end_ts},
        )
    )


@mcp.tool()
async def reboot_device(device_mac: str) -> str:
    """Reboot a switch or Wi-Fi access point in the Home site by MAC address."""
    mac = _normalize_mac(device_mac)
    return _dump(await _get_client().request("POST", f"/devices/{mac}/reboot"))


@mcp.tool()
async def locate_device(
    device_mac: str,
    locate_enable: bool = True,
    port_list: Optional[list[int]] = None,
) -> str:
    """Enable or disable LED blinking to physically locate a switch or AP (and optionally specific switch ports) in the Home site."""
    mac = _normalize_mac(device_mac)
    body: dict[str, Any] = {"locateEnable": locate_enable}
    if port_list is not None:
        body["portList"] = port_list
    return _dump(await _get_client().request("POST", f"/devices/{mac}/locate", body=body))


@mcp.tool()
async def force_provision_device(device_mac: str) -> str:
    """Force re-provisioning of a switch or AP in the Home site by MAC address."""
    mac = _normalize_mac(device_mac)
    return _dump(await _get_client().request("POST", f"/devices/{mac}/force-provision"))


# =============================================================================
# Switches (Standard & Agile Series ES, Ports, VLANs & Diagnostics)
# =============================================================================


@mcp.tool()
async def get_switch_info(switch_mac: str) -> str:
    """Get detailed status and port list for a switch (works transparently for both standard Omada switches and Agile Series ES switches)."""
    mac = _normalize_mac(switch_mac)
    return _dump(await _get_client().request_switch("GET", f"/switches/{mac}", f"/switches/es/{mac}"))


@mcp.tool()
async def get_switch_general_config(switch_mac: str) -> str:
    """Get general configuration (name, LED, jumbo frames, location, tags) for a switch (standard or Agile Series ES)."""
    mac = _normalize_mac(switch_mac)
    return _dump(
        await _get_client().request_switch(
            "GET",
            f"/switches/{mac}/general-config",
            f"/switches/es/{mac}/general-config",
        )
    )


@mcp.tool()
async def update_switch_general_config(switch_mac: str, config: dict[str, Any]) -> str:
    """Update general configuration for a switch (standard or Agile Series ES). Call get_switch_general_config first to inspect valid keys (e.g., name, ledSetting, jumbo/jumboEnable, location, tagIds)."""
    mac = _normalize_mac(switch_mac)
    return _dump(
        await _get_client().request_switch(
            "PATCH",
            f"/switches/{mac}/general-config",
            f"/switches/es/{mac}/general-config",
            body=config,
        )
    )


@mcp.tool()
async def get_switch_networks(
    switch_mac: str,
    page: int = 1,
    page_size: int = 100,
) -> str:
    """Get VLAN/network allocations on a switch (VLAN interfaces on standard switches; native/tagged/untagged port-VLAN overview on Agile Series ES switches)."""
    mac = _normalize_mac(switch_mac)
    return _dump(
        await _get_client().request_switch(
            "GET",
            f"/switches/{mac}/networks",
            f"/switches/es/{mac}/network-overview",
            params={"page": page, "pageSize": page_size},
            es_params=None,
        )
    )


@mcp.tool()
async def get_switch_port_lag_networks(
    switch_mac: str,
    page: int = 1,
    page_size: int = 100,
) -> str:
    """Get detailed VLAN membership across a switch's ports and LAGs (which ports/LAGs carry each VLAN)."""
    mac = _normalize_mac(switch_mac)
    return _dump(
        await _get_client().request(
            "GET",
            f"/switches/{mac}/networks-detail",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def list_switches_ports_overview(page: int = 1, page_size: int = 100) -> str:
    """Get a site-wide overview of all switch ports (link status, speed, duplex, assigned profile/VLAN, PoE status)."""
    return _dump(
        await _get_client().request(
            "GET",
            "/switches/ports/overview",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def list_switches_ports_poe(page: int = 1, page_size: int = 100) -> str:
    """Get PoE status, class, power draw (watts), and PoE mode for switch ports across the Home site."""
    return _dump(
        await _get_client().request(
            "GET",
            "/switches/ports/poe-info",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def list_switches_ports_counters(page: int = 1, page_size: int = 100) -> str:
    """Get RX/TX byte, packet, drop, and error counters for switch ports across the Home site."""
    return _dump(
        await _get_client().request(
            "GET",
            "/switches/ports/counters",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def get_switch_lldp_neighbors(
    switch_mac: str,
    page: int = 1,
    page_size: int = 100,
    search_key: Optional[str] = None,
    sort_port_id: Optional[str] = None,
) -> str:
    """Get the LLDP neighbor table for a switch (connected devices discovered per port)."""
    mac = _normalize_mac(switch_mac)
    return _dump(
        await _get_client().request(
            "GET",
            f"/switches/{mac}/lldp-neighbors",
            params={
                "page": page,
                "pageSize": page_size,
                "searchKey": search_key,
                "sorts.portId": sort_port_id,
            },
        )
    )


@mcp.tool()
async def get_switch_ddm_info(switch_mac: str) -> str:
    """Get SFP/SFP+ optical transceiver DDM diagnostics (temperature, voltage, bias current, TX/RX optical power) for a switch."""
    mac = _normalize_mac(switch_mac)
    return _dump(await _get_client().request("GET", f"/switches/{mac}/ddm/info"))


@mcp.tool()
async def set_switch_port_name(switch_mac: str, port: str, name: str) -> str:
    """Set the display name/label for a specific switch port (e.g., port='1')."""
    mac = _normalize_mac(switch_mac)
    safe_port = _validate_path_segment(port, "port")
    return _dump(
        await _get_client().request(
            "PUT",
            f"/switches/{mac}/ports/{safe_port}/name",
            body={"name": name},
        )
    )


@mcp.tool()
async def set_switch_port_profile(switch_mac: str, port: str, profile_id: str) -> str:
    """Assign a LAN/VLAN port profile to a switch port. Call list_lan_profiles first to find profile_id."""
    mac = _normalize_mac(switch_mac)
    safe_port = _validate_path_segment(port, "port")
    return _dump(
        await _get_client().request(
            "PUT",
            f"/switches/{mac}/ports/{safe_port}/profile",
            body={"profileId": profile_id},
        )
    )


@mcp.tool()
async def set_switch_port_poe_mode(switch_mac: str, port: str, poe_mode: int) -> str:
    """Set PoE mode for a switch port. poe_mode: 1 = on (802.3at/af), 0 = off."""
    mac = _normalize_mac(switch_mac)
    safe_port = _validate_path_segment(port, "port")
    return _dump(
        await _get_client().request(
            "PUT",
            f"/switches/{mac}/ports/{safe_port}/poe-mode",
            body={"poeMode": poe_mode},
        )
    )


@mcp.tool()
async def set_switch_port_status(switch_mac: str, port: str, status: int) -> str:
    """Enable or disable a switch port. status: 1 = on (enabled), 0 = off (disabled)."""
    mac = _normalize_mac(switch_mac)
    safe_port = _validate_path_segment(port, "port")
    return _dump(
        await _get_client().request(
            "PUT",
            f"/switches/{mac}/ports/{safe_port}/status",
            body={"status": status},
        )
    )


@mcp.tool()
async def update_switch_port(switch_mac: str, port: str, config: dict[str, Any]) -> str:
    """Modify full switch port settings (PATCH /switches/{switchMac}/ports/{port}), including profileId, profileOverrideEnable, profileVlanOverrideEnable, nativeNetworkId, networkTagsSetting (0=Allow All, 1=Block All, 2=Custom), tagNetworkIds, untagNetworkIds, poe, disable, linkSpeed, duplex, spanningTreeEnable, portIsolationEnable, and LAG settings."""
    mac = _normalize_mac(switch_mac)
    safe_port = _validate_path_segment(port, "port")
    return _dump(
        await _get_client().request(
            "PATCH",
            f"/switches/{mac}/ports/{safe_port}",
            body=config,
        )
    )


@mcp.tool()
async def recover_switch_port_poe(switch_mac: str, ports: list[int]) -> str:
    """Power-cycle PoE on one or more switch ports (e.g., ports=[1, 2]) to restart attached PoE devices."""
    mac = _normalize_mac(switch_mac)
    return _dump(
        await _get_client().request(
            "POST",
            f"/switches/{mac}/multi-ports/poe-recovery",
            body={"ports": ports},
        )
    )


# =============================================================================
# Wi-Fi Access Points (Status, Radios, Config & Diagnostics)
# =============================================================================


@mcp.tool()
async def get_ap_info(ap_mac: str) -> str:
    """Get detailed status and overview for a Wi-Fi access point (IP, model, firmware, WLAN group, CPU/memory, clients, radios)."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}"))


@mcp.tool()
async def get_ap_general_config(ap_mac: str) -> str:
    """Get general configuration for a Wi-Fi access point (name, LED setting, location, tags, hardware reset toggle)."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/general-config"))


@mcp.tool()
async def update_ap_general_config(ap_mac: str, config: dict[str, Any]) -> str:
    """Update general configuration for a Wi-Fi access point. Call get_ap_general_config first to inspect valid keys."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("PATCH", f"/aps/{mac}/general-config", body=config))


@mcp.tool()
async def get_ap_radios(ap_mac: str) -> str:
    """Get live radio telemetry for a Wi-Fi access point (2.4GHz/5GHz/6GHz channel, width, TX power, channel utilization, client counts)."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/radios"))


@mcp.tool()
async def get_ap_radio_config(ap_mac: str) -> str:
    """Get configured radio settings for a Wi-Fi access point (radioSetting2g, radioSetting5g, radioSetting6g: channel, width, txPower, mode)."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/radio-config"))


@mcp.tool()
async def update_ap_radio_config(ap_mac: str, config: dict[str, Any]) -> str:
    """Update radio configuration for a Wi-Fi access point. Call get_ap_radio_config first and pass updated radioSetting2g/radioSetting5g/radioSetting6g objects."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("PATCH", f"/aps/{mac}/radio-config", body=config))


@mcp.tool()
async def get_ap_available_channels(ap_mac: str) -> str:
    """Get the list of supported/allowed Wi-Fi channels per band for a specific access point."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/available-channel"))


@mcp.tool()
async def get_ap_wlan_overrides(ap_mac: str) -> str:
    """Get per-AP SSID/WLAN override configuration (enabled/disabled SSIDs, VLAN overrides, per-AP SSID names)."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/override", api_version="v2"))


@mcp.tool()
async def update_ap_wlan_overrides(ap_mac: str, ssid_overrides: list[dict[str, Any]]) -> str:
    """Update per-AP SSID/WLAN overrides (PATCH /v2/aps/{apMac}/override). Call get_ap_wlan_overrides first to inspect item structure."""
    mac = _normalize_mac(ap_mac)
    return _dump(
        await _get_client().request(
            "PATCH",
            f"/aps/{mac}/override",
            api_version="v2",
            body={"ssidOverrides": ssid_overrides},
        )
    )


@mcp.tool()
async def get_ap_vlan_config(ap_mac: str) -> str:
    """Get management VLAN and VoIP VLAN settings for a Wi-Fi access point."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/vlan", api_version="v2"))


@mcp.tool()
async def update_ap_vlan_config(ap_mac: str, config: dict[str, Any]) -> str:
    """Update management VLAN / VoIP VLAN settings for a Wi-Fi access point (PUT /v2/aps/{apMac}/vlan). Call get_ap_vlan_config first."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("PUT", f"/aps/{mac}/vlan", api_version="v2", body=config))


@mcp.tool()
async def get_ap_wired_uplink(ap_mac: str) -> str:
    """Get wired uplink details (connected switch, port, link speed, duplex, PoE) for a Wi-Fi access point."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/wired-uplink"))


@mcp.tool()
async def start_ap_rf_scan(
    ap_mac: str,
    radio_id_list: Optional[list[int]] = None,
) -> str:
    """Start an RF spectrum scan on a Wi-Fi access point (may briefly disrupt clients). radio_id_list values: 0=2.4GHz, 1=5GHz, 2=5GHz-2, 3=6GHz (omit for all bands)."""
    mac = _normalize_mac(ap_mac)
    body: dict[str, Any] = {}
    if radio_id_list is not None:
        body["radioIdList"] = radio_id_list
    return _dump(await _get_client().request("POST", f"/aps/{mac}/start-rf-scan", api_version="v2", body=body))


@mcp.tool()
async def get_ap_rf_scan_result(ap_mac: str) -> str:
    """Get the latest RF spectrum scan results (channel interference/utilization) for a Wi-Fi access point."""
    mac = _normalize_mac(ap_mac)
    return _dump(await _get_client().request("GET", f"/aps/{mac}/rf-scan-result", api_version="v2"))


@mcp.tool()
async def switch_ap_wlan_group(ap_mac: str, wlan_group_id: str) -> str:
    """Assign a Wi-Fi access point to a different WLAN group. Call list_wlan_groups first to find wlan_group_id."""
    mac = _normalize_mac(ap_mac)
    return _dump(
        await _get_client().request(
            "PATCH",
            f"/aps/{mac}/wlan-group",
            body={"wlanGroupId": wlan_group_id},
        )
    )


# =============================================================================
# VLANs & Switch Port Profiles (Wired Networks)
# =============================================================================


@mcp.tool()
async def list_lan_networks(page: int = 1, page_size: int = 100) -> str:
    """List all VLANs / LAN networks configured in the Home site (id, name, vlan ID, purpose, IGMP snooping, etc.)."""
    return _dump(
        await _get_client().request(
            "GET",
            "/lan-networks",
            api_version="v2",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def get_lan_network(network_id: str) -> str:
    """Get full configuration details for a single VLAN / LAN network by network_id."""
    safe_network_id = _validate_path_segment(network_id, "network_id")
    return _dump(await _get_client().request("GET", f"/lan-networks/{safe_network_id}"))


@mcp.tool()
async def create_vlans(
    name: str,
    vlans: str,
    igmp_snoop_enable: bool = False,
    application: int = 1,
    dhcp_l2_relay_enable: Optional[bool] = None,
    mld_snoop_enable: Optional[bool] = None,
) -> str:
    """Create one or more VLANs in the Home site (e.g., vlans='30' or '30, 40-45'). application: 1 = Switch (default, no Omada gateway), 0 = Gateway and Switch."""
    body: dict[str, Any] = {
        "name": name,
        "vlans": vlans,
        "igmpSnoopEnable": igmp_snoop_enable,
        "application": application,
    }
    if dhcp_l2_relay_enable is not None:
        body["dhcpL2RelayEnable"] = dhcp_l2_relay_enable
    if mld_snoop_enable is not None:
        body["mldSnoopEnable"] = mld_snoop_enable
    return _dump(await _get_client().request("POST", "/lan-vlans", body=body))


@mcp.tool()
async def update_lan_network(network_id: str, config: dict[str, Any]) -> str:
    """Modify an existing VLAN / LAN network (PATCH /v2/lan-networks/{networkId}). Call get_lan_network first; required keys include 'name', 'purpose' (0=VLAN, 1=interface), and 'igmpSnoopEnable'."""
    safe_network_id = _validate_path_segment(network_id, "network_id")
    return _dump(
        await _get_client().request(
            "PATCH",
            f"/lan-networks/{safe_network_id}",
            api_version="v2",
            body=config,
        )
    )


@mcp.tool()
async def delete_lan_network(network_id: str) -> str:
    """Delete a VLAN / LAN network by network_id. Default LAN cannot be deleted."""
    safe_network_id = _validate_path_segment(network_id, "network_id")
    return _dump(await _get_client().request("DELETE", f"/lan-networks/{safe_network_id}"))


@mcp.tool()
async def get_vlan_affected_ports(
    network_id: str,
    vlan: int,
    page: int = 1,
    page_size: int = 100,
) -> str:
    """List all switch ports in the Home site that carry a specific VLAN (by network_id and numeric vlan ID)."""
    safe_network_id = _validate_path_segment(network_id, "network_id")
    safe_vlan = _validate_vlan(vlan)
    return _dump(
        await _get_client().request(
            "GET",
            f"/networks/{safe_network_id}/vlan/{safe_vlan}/ports",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def list_lan_profiles(page: int = 1, page_size: int = 100) -> str:
    """List all switch port LAN/VLAN profiles in the Home site (profileId, name, nativeNetworkId, tagged/untagged networks, PoE, STP, isolation)."""
    return _dump(
        await _get_client().request(
            "GET",
            "/lan-profiles",
            api_version="v2",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def create_lan_profile(config: dict[str, Any]) -> str:
    """Create a new switch port LAN/VLAN profile (POST /v2/lan-profiles). Call list_lan_profiles first to mirror an existing profile; required fields: name, poe (0=on,1=off,2=keep), dot1x (0/1/2), portIsolationEnable, lldpMedEnable, bandWidthCtrlType, spanningTreeEnable, loopbackDetectEnable."""
    return _dump(await _get_client().request("POST", "/lan-profiles", api_version="v2", body=config))


@mcp.tool()
async def update_lan_profile(profile_id: str, config: dict[str, Any]) -> str:
    """Modify an existing switch port LAN/VLAN profile (PATCH /v2/lan-profiles/{profileId}). Call list_lan_profiles first and preserve required fields."""
    safe_profile_id = _validate_path_segment(profile_id, "profile_id")
    return _dump(
        await _get_client().request(
            "PATCH",
            f"/lan-profiles/{safe_profile_id}",
            api_version="v2",
            body=config,
        )
    )


@mcp.tool()
async def delete_lan_profile(profile_id: str) -> str:
    """Delete a switch port LAN/VLAN profile by profile_id."""
    safe_profile_id = _validate_path_segment(profile_id, "profile_id")
    return _dump(await _get_client().request("DELETE", f"/lan-profiles/{safe_profile_id}", api_version="v2"))


# =============================================================================
# Wireless Networks (WLAN Groups & SSIDs)
# =============================================================================


@mcp.tool()
async def list_wlan_groups() -> str:
    """List all WLAN groups in the Home site (returns wlanId, name, primary flag)."""
    return _dump(await _get_client().request("GET", "/wireless-network/wlans"))


@mcp.tool()
async def list_ssids(wlan_id: str, page: int = 1, page_size: int = 100) -> str:
    """List all SSIDs inside a WLAN group (returns ssidId, name, bands, security, VLAN, guest status, broadcast)."""
    safe_wlan_id = _validate_path_segment(wlan_id, "wlan_id")
    return _dump(
        await _get_client().request(
            "GET",
            f"/wireless-network/wlans/{safe_wlan_id}/ssids",
            params={"page": page, "pageSize": page_size},
        )
    )


@mcp.tool()
async def get_ssid_detail(wlan_id: str, ssid_id: str) -> str:
    """Get full configuration details for a specific SSID (bands, VLAN binding, security/PSK settings, 802.11r, PMF, rate limits, schedule)."""
    safe_wlan_id = _validate_path_segment(wlan_id, "wlan_id")
    safe_ssid_id = _validate_path_segment(ssid_id, "ssid_id")
    return _dump(await _get_client().request("GET", f"/wireless-network/wlans/{safe_wlan_id}/ssids/{safe_ssid_id}"))


@mcp.tool()
async def create_ssid(wlan_id: str, config: dict[str, Any]) -> str:
    """Create a new SSID in a WLAN group (POST /wireless-network/wlans/{wlanId}/ssids). Call get_ssid_detail on an existing SSID to inspect required keys (name, deviceType, band bitmask, guestNetEnable, security, broadcast, vlanEnable, mloEnable, pmfMode, enable11r, hidePwd, pskSetting/vlanSetting)."""
    safe_wlan_id = _validate_path_segment(wlan_id, "wlan_id")
    return _dump(
        await _get_client().request(
            "POST",
            f"/wireless-network/wlans/{safe_wlan_id}/ssids",
            body=config,
        )
    )


@mcp.tool()
async def update_ssid_basic_config(wlan_id: str, ssid_id: str, config: dict[str, Any]) -> str:
    """Update an SSID's basic configuration including name, bands, VLAN ID/setting, security, broadcast, PMF, and 802.11r. Call get_ssid_detail first and preserve required fields (name, band, guestNetEnable, security, broadcast, vlanEnable, mloEnable, pmfMode, enable11r)."""
    safe_wlan_id = _validate_path_segment(wlan_id, "wlan_id")
    safe_ssid_id = _validate_path_segment(ssid_id, "ssid_id")
    return _dump(
        await _get_client().request(
            "PATCH",
            f"/wireless-network/wlans/{safe_wlan_id}/ssids/{safe_ssid_id}/update-basic-config",
            body=config,
        )
    )


@mcp.tool()
async def delete_ssid(wlan_id: str, ssid_id: str) -> str:
    """Delete an SSID from a WLAN group."""
    safe_wlan_id = _validate_path_segment(wlan_id, "wlan_id")
    safe_ssid_id = _validate_path_segment(ssid_id, "ssid_id")
    return _dump(await _get_client().request("DELETE", f"/wireless-network/wlans/{safe_wlan_id}/ssids/{safe_ssid_id}"))


# =============================================================================
# Connected Clients
# =============================================================================


@mcp.tool()
async def list_active_clients(
    page: int = 1,
    page_size: int = 100,
    search_key: Optional[str] = None,
    wireless: Optional[bool] = None,
    ap_mac: Optional[str] = None,
    switch_mac: Optional[str] = None,
    radio_id: Optional[int] = None,
    sort_name: Optional[str] = None,
    sort_mac: Optional[str] = None,
    sort_ip: Optional[str] = None,
) -> str:
    """List currently connected wired and wireless clients in the Home site (MAC, IP, name, switch/port or AP/SSID, VLAN/network, RSSI, traffic). Filter by wireless=true/false, ap_mac, switch_mac, radio_id (0=2.4G,1=5G,2=5G2,3=6G), or search_key."""
    params: dict[str, Any] = {
        "page": page,
        "pageSize": page_size,
        "searchKey": search_key,
        "filters.wireless": str(wireless).lower() if wireless is not None else None,
        "filters.apMac": _normalize_mac(ap_mac) if ap_mac else None,
        "filters.switchMac": _normalize_mac(switch_mac) if switch_mac else None,
        "filters.radioId": str(radio_id) if radio_id is not None else None,
        "sorts.name": sort_name,
        "sorts.mac": sort_mac,
        "sorts.ip": sort_ip,
    }
    return _dump(await _get_client().request("GET", "/clients", params=params))


@mcp.tool()
async def get_client_detail(client_mac: str) -> str:
    """Get detailed live status and connection info for a single client by MAC address."""
    mac = _normalize_mac(client_mac)
    return _dump(await _get_client().request("GET", f"/clients/{mac}"))


@mcp.tool()
async def set_client_name(client_mac: str, name: str) -> str:
    """Set the friendly display name for a client in the Home site."""
    mac = _normalize_mac(client_mac)
    return _dump(await _get_client().request("PATCH", f"/clients/{mac}/name", body={"name": name}))


@mcp.tool()
async def reconnect_client(client_mac: str) -> str:
    """Force a wireless client to disconnect and reconnect (useful for roaming/steering troubleshooting)."""
    mac = _normalize_mac(client_mac)
    return _dump(await _get_client().request("POST", f"/clients/{mac}/reconnect"))


@mcp.tool()
async def block_client(client_mac: str) -> str:
    """Block a client by MAC address in the Home site."""
    mac = _normalize_mac(client_mac)
    return _dump(await _get_client().request("POST", f"/clients/{mac}/block"))


@mcp.tool()
async def unblock_client(client_mac: str) -> str:
    """Unblock a previously blocked client by MAC address in the Home site."""
    mac = _normalize_mac(client_mac)
    return _dump(await _get_client().request("POST", f"/clients/{mac}/unblock"))


if __name__ == "__main__":
    uvicorn.run(create_app(), host="0.0.0.0", port=OMADA_MCP_PORT)
