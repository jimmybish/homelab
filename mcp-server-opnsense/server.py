"""OPNsense 26.7 MCP Server — tools wrapping the OPNsense REST API.

Covers:
- Dnsmasq DNS & DHCP (leases, reservations/static hosts, ranges, domain overrides, options, tags, reconfigure)
- Unbound DNS (host overrides, host aliases, status, reconfigure)
- Firewall Filter Rules (read-only on WAN/floating rules; read-write on internal/inter-VLAN interfaces)
- Firewall NAT & Aliases (strictly read-only)
- Interfaces overview & firmware status (read-only)
- Diagnostics (all read endpoints + safe active probes: DNS diagnostics, port probe, traceroute, ping, packet capture;
  destructive state kills, ARP flushes, and route deletions are intentionally omitted)

Security:
- Binds to loopback (127.0.0.1:8854) by default and requires fail-closed Bearer token auth (OPNSENSE_MCP_AUTH_TOKEN).
- Enforces strict path-segment validation against traversal and URL delimiter injection.
- Hard-blocks firewall filter mutations that target WAN, floating/empty, or negated (`interfacenot`) interfaces.
"""

import hmac
import json
import os
import posixpath
import re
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


OPNSENSE_BASE_URL = os.environ.get("OPNSENSE_BASE_URL", "https://192.168.0.1").rstrip("/")
OPNSENSE_VERIFY_SSL = os.environ.get("OPNSENSE_VERIFY_SSL", "false").lower() in ("true", "1", "yes")
OPNSENSE_MCP_HOST = os.environ.get("OPNSENSE_MCP_HOST", "127.0.0.1")
OPNSENSE_MCP_PORT = int(os.environ.get("OPNSENSE_MCP_PORT", "8854"))

_DEFAULT_WRITABLE_INTERFACES = {"lan", "opt1", "opt2", "opt3", "opt4", "opt5"}
_NEVER_WRITABLE_INTERFACES = {"wan", "__floating", "__any", "floating", "any"}
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._:-]+$")

mcp = FastMCP("OPNsense", host=OPNSENSE_MCP_HOST, port=OPNSENSE_MCP_PORT)


def _writable_interfaces() -> set[str]:
    configured = os.environ.get("OPNSENSE_WRITABLE_INTERFACES", "").strip()
    if configured:
        allowed = {item.strip().lower() for item in configured.split(",") if item.strip()}
    else:
        allowed = set(_DEFAULT_WRITABLE_INTERFACES)
    return allowed - _NEVER_WRITABLE_INTERFACES


def _search_body(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> dict[str, Any]:
    """Build OPNsense searchRecordsetBase POST JSON payload."""
    body: dict[str, Any] = {"current": current, "rowCount": row_count}
    if search_phrase:
        body["searchPhrase"] = search_phrase
    return body


def _validate_path_segment(value: str, name: str) -> str:
    """Validate a single URL path segment against traversal, encoding, and delimiter injection."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid {name}: must be a non-empty string")
    if value in (".", "..") or ".." in value or not _SAFE_SEGMENT_RE.fullmatch(value):
        raise ValueError(f"Invalid {name}: contains disallowed characters or traversal sequence")
    return value


def _build_api_url(api_path: str) -> str:
    """Validate an OPNsense API path and guarantee it remains strictly under /api/."""
    if not isinstance(api_path, str) or not api_path.startswith("/api/"):
        raise ValueError("Invalid api_path: must start with '/api/'")
    if any(ch in api_path for ch in ("?", "#", "\\", "%")) or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in api_path
    ):
        raise ValueError("Invalid api_path: contains disallowed URL delimiters or control characters")

    segments = api_path.lstrip("/").split("/")
    if len(segments) < 2 or segments[0] != "api":
        raise ValueError("Invalid api_path: must stay under '/api/'")
    for seg in segments[1:]:
        _validate_path_segment(seg, "api_path segment")

    url = "/" + "/".join(segments)
    normalized = posixpath.normpath(url)
    if normalized != url or not normalized.startswith("/api/"):
        raise ValueError("Invalid api_path: resolved path escapes '/api/'")
    return url


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _extract_rule_interfaces(raw_interface: Any) -> list[str]:
    """Extract normalized interface names from flat strings, lists, or OPNsense option-template dicts."""
    if raw_interface is None:
        return []
    if isinstance(raw_interface, dict):
        selected: list[str] = []
        for key, meta in raw_interface.items():
            if isinstance(meta, dict):
                if _is_truthy_flag(meta.get("selected")):
                    if key.strip():
                        selected.append(key.strip().lower())
            elif _is_truthy_flag(meta) and str(key).strip():
                selected.append(str(key).strip().lower())
        return selected
    if isinstance(raw_interface, (list, tuple, set)):
        out: list[str] = []
        for item in raw_interface:
            for part in str(item).split(","):
                if part.strip():
                    out.append(part.strip().lower())
        return out
    return [part.strip().lower() for part in str(raw_interface).split(",") if part.strip()]


def _unwrap_envelope(payload: dict[str, Any], key: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Expected dict payload for '{key}'")
    inner = payload.get(key)
    if isinstance(inner, dict) and len(payload) == 1:
        return inner
    return payload


def _assert_rule_writable(rule: dict[str, Any], context: str = "rule") -> None:
    """Enforce read-only protection on WAN, floating, and interface-negated firewall rules."""
    if not isinstance(rule, dict):
        raise PermissionError(f"Blocked {context}: rule payload is missing or not a dictionary")

    if _is_truthy_flag(rule.get("interfacenot")):
        raise PermissionError(
            f"Blocked {context}: interface-negated rules (interfacenot=1) can apply to WAN and are read-only."
        )

    interfaces = _extract_rule_interfaces(rule.get("interface"))
    if not interfaces:
        raise PermissionError(
            f"Blocked {context}: floating/unscoped rules (empty interface) can apply to WAN and are read-only."
        )

    writable = _writable_interfaces()
    disallowed = sorted(iface for iface in interfaces if iface not in writable)
    if disallowed:
        raise PermissionError(
            f"Blocked {context}: interface(s) {', '.join(disallowed)} are not in the approved writable "
            f"internal interface allowlist ({', '.join(sorted(writable))}). "
            "WAN, floating, interface groups, and unknown interface IDs are read-only."
        )


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2)


class _BearerAuthMiddleware:
    """Pure-ASGI Bearer token guard comparing raw header bytes with hmac.compare_digest."""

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
    token = auth_token if auth_token is not None else _secret("OPNSENSE_MCP_AUTH_TOKEN")
    token = token.strip()
    if not token:
        raise RuntimeError("OPNSENSE_MCP_AUTH_TOKEN (or its _FILE variant) is required")
    return _BearerAuthMiddleware(mcp.streamable_http_app(), token)


class OPNsenseClient:
    """Async OPNsense 26.7 REST API client using HTTP Basic Auth."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_secret: str,
        verify_ssl: bool = False,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.verify_ssl = verify_ssl
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "OPNsenseClient":
        api_key = _secret("OPNSENSE_API_KEY")
        api_secret = _secret("OPNSENSE_API_SECRET")
        if not api_key or not api_secret:
            raise RuntimeError("OPNSENSE_API_KEY and OPNSENSE_API_SECRET (or their _FILE variants) are required")
        return cls(
            base_url=os.environ.get("OPNSENSE_BASE_URL", OPNSENSE_BASE_URL),
            api_key=api_key,
            api_secret=api_secret,
            verify_ssl=os.environ.get("OPNSENSE_VERIFY_SSL", str(OPNSENSE_VERIFY_SSL)).lower()
            in ("true", "1", "yes"),
        )

    def _http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            auth=httpx.BasicAuth(self.api_key, self.api_secret),
            verify=self.verify_ssl,
            timeout=self.timeout,
        )

    async def get(self, api_path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """Send an authenticated GET without Content-Type: application/json (OPNsense 400s if set on GET)."""
        url = _build_api_url(api_path)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        async with self._http_client() as http:
            resp = await http.get(
                url,
                headers={"Accept": "application/json"},
                params=clean_params or None,
            )
            return self._parse_response(resp, url)

    async def post(
        self,
        api_path: str,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Send an authenticated POST with a JSON body."""
        url = _build_api_url(api_path)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        async with self._http_client() as http:
            resp = await http.post(
                url,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                params=clean_params or None,
                json=body if body is not None else {},
            )
            return self._parse_response(resp, url)

    def _parse_response(self, resp: httpx.Response, url: str) -> Any:
        if resp.status_code == 401:
            raise RuntimeError(
                f"OPNsense API 401 Unauthorized on {url}: check OPNSENSE_API_KEY and OPNSENSE_API_SECRET."
            )
        if resp.status_code == 403:
            raise RuntimeError(
                f"OPNsense API 403 Forbidden on {url}: the API user lacks the OPNsense ACL privilege for this route."
            )
        if resp.status_code == 404:
            raise RuntimeError(f"OPNsense API 404 Not Found on {url}.")
        resp.raise_for_status()
        if not resp.content:
            return {"status": "ok", "statusCode": resp.status_code}
        try:
            return resp.json()
        except ValueError:
            return {"status": "ok", "statusCode": resp.status_code, "raw": resp.text}

    async def assert_existing_filter_rule_writable(self, uuid: str) -> dict[str, Any]:
        """Fetch an existing filter rule by UUID and fail closed if missing, automatic, or on a read-only interface."""
        safe_uuid = _validate_path_segment(uuid, "uuid")
        data = await self.get(f"/api/firewall/filter/get_rule/{safe_uuid}")
        if not isinstance(data, dict) or not isinstance(data.get("rule"), dict):
            raise PermissionError(
                f"Blocked mutation on rule '{safe_uuid}': rule not found as a mutable user rule "
                "(automatic/system rules are read-only)."
            )
        _assert_rule_writable(data["rule"], context=f"existing rule {safe_uuid}")
        return data["rule"]


_client: Optional[OPNsenseClient] = None


def _get_client() -> OPNsenseClient:
    global _client
    if _client is None:
        _client = OPNsenseClient.from_env()
    return _client


# =============================================================================
# Dnsmasq — DHCP Leases, Static Reservations, DNS Hosts & Domain Overrides
# =============================================================================


@mcp.tool()
async def get_dnsmasq_status() -> str:
    """Get Dnsmasq service running status on OPNsense."""
    return _dump(await _get_client().get("/api/dnsmasq/service/status"))


@mcp.tool()
async def get_dnsmasq_settings() -> str:
    """Get full Dnsmasq configuration model (general settings, interfaces, DHCP/DNS toggles)."""
    return _dump(await _get_client().get("/api/dnsmasq/settings/get"))


@mcp.tool()
async def search_dnsmasq_leases(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """List active Dnsmasq DHCP leases (address, hostname, hwaddr, if_descr, is_reserved, expire). Set row_count=-1 for all leases."""
    return _dump(
        await _get_client().post(
            "/api/dnsmasq/leases/search",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def search_dnsmasq_hosts(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """Search Dnsmasq static hosts / DHCP reservations (uuid, host, domain, ip, hwaddr, cnames, lease_time, descr). Rows with hwaddr+ip act as DHCP reservations."""
    return _dump(
        await _get_client().post(
            "/api/dnsmasq/settings/search_host",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_dnsmasq_host(uuid: Optional[str] = None) -> str:
    """Get a single Dnsmasq static host / DHCP reservation by UUID (or omit uuid to inspect the blank field schema)."""
    path = f"/api/dnsmasq/settings/get_host/{_validate_path_segment(uuid, 'uuid')}" if uuid else "/api/dnsmasq/settings/get_host"
    return _dump(await _get_client().get(path))


@mcp.tool()
async def add_dnsmasq_host(
    host: str,
    ip: str,
    domain: Optional[str] = None,
    hwaddr: Optional[str] = None,
    cnames: Optional[str] = None,
    lease_time: Optional[str] = None,
    descr: Optional[str] = None,
    local: Optional[str] = None,
    ignore: Optional[str] = None,
    comments: Optional[str] = None,
) -> str:
    """Create a Dnsmasq static DNS host and/or DHCP reservation (supply hwaddr MAC for a DHCP reservation; ip can be comma-separated). Call reconfigure_dnsmasq afterwards to apply."""
    payload: dict[str, Any] = {"host": host, "ip": ip}
    for key, val in (
        ("domain", domain),
        ("hwaddr", hwaddr),
        ("cnames", cnames),
        ("lease_time", lease_time),
        ("descr", descr),
        ("local", local),
        ("ignore", ignore),
        ("comments", comments),
    ):
        if val is not None:
            payload[key] = val
    return _dump(await _get_client().post("/api/dnsmasq/settings/add_host", {"host": payload}))


@mcp.tool()
async def update_dnsmasq_host(uuid: str, config: dict[str, Any]) -> str:
    """Update an existing Dnsmasq static host / DHCP reservation by UUID. Pass fields (host, domain, ip, hwaddr, cnames, lease_time, descr, etc.); automatically wrapped in {'host': ...}. Call reconfigure_dnsmasq afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    inner = _unwrap_envelope(config, "host")
    return _dump(await _get_client().post(f"/api/dnsmasq/settings/set_host/{safe_uuid}", {"host": inner}))


@mcp.tool()
async def delete_dnsmasq_host(uuid: str) -> str:
    """Delete a Dnsmasq static host / DHCP reservation by UUID. Call reconfigure_dnsmasq afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    return _dump(await _get_client().post(f"/api/dnsmasq/settings/del_host/{safe_uuid}"))


@mcp.tool()
async def search_dnsmasq_ranges(
    current: int = 1,
    row_count: int = 100,
    search_phrase: Optional[str] = None,
) -> str:
    """List Dnsmasq DHCP address ranges per interface/VLAN (interface, start_addr, end_addr, lease_time, mode)."""
    return _dump(
        await _get_client().post(
            "/api/dnsmasq/settings/search_range",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def search_dnsmasq_domains(
    current: int = 1,
    row_count: int = 100,
    search_phrase: Optional[str] = None,
) -> str:
    """List Dnsmasq DNS domain overrides (forwarders for specific domains)."""
    return _dump(
        await _get_client().post(
            "/api/dnsmasq/settings/search_domain",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_dnsmasq_domain(uuid: Optional[str] = None) -> str:
    """Get a Dnsmasq domain override by UUID (or omit uuid to inspect the blank schema)."""
    path = (
        f"/api/dnsmasq/settings/get_domain/{_validate_path_segment(uuid, 'uuid')}"
        if uuid
        else "/api/dnsmasq/settings/get_domain"
    )
    return _dump(await _get_client().get(path))


@mcp.tool()
async def add_dnsmasq_domain(
    domain: str,
    ip: str,
    port: Optional[str] = None,
    srcip: Optional[str] = None,
    descr: Optional[str] = None,
) -> str:
    """Add a Dnsmasq DNS domain override forwarding queries for domain to ip[:port]. Call reconfigure_dnsmasq afterwards to apply."""
    payload: dict[str, Any] = {"domain": domain, "ip": ip}
    for key, val in (("port", port), ("srcip", srcip), ("descr", descr)):
        if val is not None:
            payload[key] = val
    return _dump(await _get_client().post("/api/dnsmasq/settings/add_domain", {"domainoverride": payload}))


@mcp.tool()
async def update_dnsmasq_domain(uuid: str, config: dict[str, Any]) -> str:
    """Update a Dnsmasq DNS domain override by UUID. Call reconfigure_dnsmasq afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    inner = _unwrap_envelope(config, "domainoverride")
    return _dump(
        await _get_client().post(f"/api/dnsmasq/settings/set_domain/{safe_uuid}", {"domainoverride": inner})
    )


@mcp.tool()
async def delete_dnsmasq_domain(uuid: str) -> str:
    """Delete a Dnsmasq DNS domain override by UUID. Call reconfigure_dnsmasq afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    return _dump(await _get_client().post(f"/api/dnsmasq/settings/del_domain/{safe_uuid}"))


@mcp.tool()
async def search_dnsmasq_options(current: int = 1, row_count: int = 100) -> str:
    """List Dnsmasq custom DHCP options configured per interface/tag."""
    return _dump(
        await _get_client().post(
            "/api/dnsmasq/settings/search_option",
            _search_body(current, row_count),
        )
    )


@mcp.tool()
async def search_dnsmasq_tags(current: int = 1, row_count: int = 100) -> str:
    """List Dnsmasq DHCP tags."""
    return _dump(
        await _get_client().post(
            "/api/dnsmasq/settings/search_tag",
            _search_body(current, row_count),
        )
    )


@mcp.tool()
async def reconfigure_dnsmasq() -> str:
    """Apply and reload staged Dnsmasq DNS/DHCP configuration changes."""
    return _dump(await _get_client().post("/api/dnsmasq/service/reconfigure"))


# =============================================================================
# Unbound — DNS Host Overrides & Aliases
# =============================================================================


@mcp.tool()
async def get_unbound_status() -> str:
    """Get Unbound DNS service running status."""
    return _dump(await _get_client().get("/api/unbound/service/status"))


@mcp.tool()
async def search_unbound_host_overrides(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """Search Unbound DNS host overrides (uuid, hostname, domain, rr, server, enabled, description, aliases)."""
    return _dump(
        await _get_client().post(
            "/api/unbound/settings/search_host_override",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_unbound_host_override(uuid: Optional[str] = None) -> str:
    """Get a single Unbound host override by UUID (or omit uuid to inspect the blank field schema)."""
    path = (
        f"/api/unbound/settings/get_host_override/{_validate_path_segment(uuid, 'uuid')}"
        if uuid
        else "/api/unbound/settings/get_host_override"
    )
    return _dump(await _get_client().get(path))


@mcp.tool()
async def add_unbound_host_override(
    hostname: str,
    domain: str,
    server: str,
    rr: str = "A",
    enabled: str = "1",
    addptr: str = "1",
    description: Optional[str] = None,
    ttl: Optional[str] = None,
    txtdata: Optional[str] = None,
    mx: Optional[str] = None,
    mxprio: Optional[str] = None,
) -> str:
    """Create an Unbound DNS host override (A/AAAA/MX/TXT). Call reconfigure_unbound afterwards to apply."""
    payload: dict[str, Any] = {
        "hostname": hostname,
        "domain": domain,
        "rr": rr,
        "server": server,
        "enabled": enabled,
        "addptr": addptr,
    }
    for key, val in (
        ("description", description),
        ("ttl", ttl),
        ("txtdata", txtdata),
        ("mx", mx),
        ("mxprio", mxprio),
    ):
        if val is not None:
            payload[key] = val
    return _dump(await _get_client().post("/api/unbound/settings/add_host_override", {"host": payload}))


@mcp.tool()
async def update_unbound_host_override(uuid: str, config: dict[str, Any]) -> str:
    """Update an existing Unbound host override by UUID. Call reconfigure_unbound afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    inner = _unwrap_envelope(config, "host")
    return _dump(await _get_client().post(f"/api/unbound/settings/set_host_override/{safe_uuid}", {"host": inner}))


@mcp.tool()
async def delete_unbound_host_override(uuid: str) -> str:
    """Delete an Unbound host override by UUID. Call reconfigure_unbound afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    return _dump(await _get_client().post(f"/api/unbound/settings/del_host_override/{safe_uuid}"))


@mcp.tool()
async def search_unbound_host_aliases(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """Search Unbound DNS host aliases (CNAME-style aliases linked to host overrides)."""
    return _dump(
        await _get_client().post(
            "/api/unbound/settings/search_host_alias",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_unbound_host_alias(uuid: Optional[str] = None) -> str:
    """Get a single Unbound host alias by UUID (or omit uuid to inspect the blank field schema)."""
    path = (
        f"/api/unbound/settings/get_host_alias/{_validate_path_segment(uuid, 'uuid')}"
        if uuid
        else "/api/unbound/settings/get_host_alias"
    )
    return _dump(await _get_client().get(path))


@mcp.tool()
async def add_unbound_host_alias(
    host_uuid: str,
    hostname: str,
    domain: str,
    enabled: str = "1",
    description: Optional[str] = None,
) -> str:
    """Add an Unbound DNS alias pointing to an existing host override UUID. Call reconfigure_unbound afterwards to apply."""
    payload: dict[str, Any] = {
        "host": host_uuid,
        "hostname": hostname,
        "domain": domain,
        "enabled": enabled,
    }
    if description is not None:
        payload["description"] = description
    return _dump(await _get_client().post("/api/unbound/settings/add_host_alias", {"alias": payload}))


@mcp.tool()
async def update_unbound_host_alias(uuid: str, config: dict[str, Any]) -> str:
    """Update an existing Unbound host alias by UUID. Call reconfigure_unbound afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    inner = _unwrap_envelope(config, "alias")
    return _dump(await _get_client().post(f"/api/unbound/settings/set_host_alias/{safe_uuid}", {"alias": inner}))


@mcp.tool()
async def delete_unbound_host_alias(uuid: str) -> str:
    """Delete an Unbound host alias by UUID. Call reconfigure_unbound afterwards to apply."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    return _dump(await _get_client().post(f"/api/unbound/settings/del_host_alias/{safe_uuid}"))


@mcp.tool()
async def reconfigure_unbound() -> str:
    """Apply and reload staged Unbound DNS configuration changes."""
    return _dump(await _get_client().post("/api/unbound/service/reconfigure"))


# =============================================================================
# Firewall Filter Rules (WAN Read-Only, Inter-VLAN Read-Write)
# =============================================================================


@mcp.tool()
async def get_firewall_interfaces() -> str:
    """List OPNsense firewall interface identifiers and labels (e.g., wan, lan, opt3=IoT, opt4=Servers, opt5=Cameras, __floating)."""
    return _dump(await _get_client().get("/api/firewall/filter/get_interface_list"))


@mcp.tool()
async def search_firewall_rules(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
    interface: Optional[str] = None,
) -> str:
    """List firewall filter rules across all interfaces (including WAN and floating) with flat fields: uuid, interface, action, direction, ipprotocol, protocol, source_net, destination_net, destination_port, description, enabled."""
    return _dump(
        await _get_client().post(
            "/api/firewall/filter/search_rule",
            _search_body(current, row_count, search_phrase),
            params={"interface": interface} if interface is not None else None,
        )
    )


@mcp.tool()
async def get_firewall_rule(uuid: Optional[str] = None) -> str:
    """Get a single firewall filter rule by UUID (or omit uuid to inspect the blank option-template schema)."""
    path = (
        f"/api/firewall/filter/get_rule/{_validate_path_segment(uuid, 'uuid')}"
        if uuid
        else "/api/firewall/filter/get_rule"
    )
    return _dump(await _get_client().get(path))


@mcp.tool()
async def get_firewall_rule_stats() -> str:
    """Get live packet/byte evaluation hit counts per firewall rule."""
    return _dump(await _get_client().get("/api/firewall/filter_util/rule_stats"))


@mcp.tool()
async def search_firewall_categories(current: int = 1, row_count: int = 100) -> str:
    """List firewall rule categories (read-only)."""
    return _dump(
        await _get_client().post(
            "/api/firewall/category/search_item",
            _search_body(current, row_count),
        )
    )


@mcp.tool()
async def search_firewall_groups(current: int = 1, row_count: int = 100) -> str:
    """List firewall interface groups (read-only)."""
    return _dump(
        await _get_client().post(
            "/api/firewall/group/search_item",
            _search_body(current, row_count),
        )
    )


@mcp.tool()
async def add_firewall_rule(rule: dict[str, Any]) -> str:
    """Create an internal/inter-VLAN firewall filter rule (e.g., interface='lan', 'opt3', 'opt4', 'opt5'). Hard-blocked for WAN, floating/empty, or interfacenot rules. Pass flat rule fields (interface, action, direction, ipprotocol, protocol, source_net, destination_net, destination_port, description, enabled, log, sequence); call apply_firewall_rules afterwards."""
    inner = _unwrap_envelope(rule, "rule")
    _assert_rule_writable(inner, context="add_firewall_rule")
    return _dump(await _get_client().post("/api/firewall/filter/add_rule", {"rule": inner}))


@mcp.tool()
async def update_firewall_rule(uuid: str, rule: dict[str, Any]) -> str:
    """Update an existing internal/inter-VLAN firewall filter rule by UUID. Verifies BOTH the existing rule and the updated payload do not touch WAN, floating, or interfacenot rules. Call apply_firewall_rules afterwards."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    inner = _unwrap_envelope(rule, "rule")
    _assert_rule_writable(inner, context=f"update_firewall_rule({safe_uuid}) payload")
    await _get_client().assert_existing_filter_rule_writable(safe_uuid)
    return _dump(await _get_client().post(f"/api/firewall/filter/set_rule/{safe_uuid}", {"rule": inner}))


@mcp.tool()
async def delete_firewall_rule(uuid: str) -> str:
    """Delete an existing internal/inter-VLAN firewall filter rule by UUID. Hard-blocked for WAN, floating, or automatic rules. Call apply_firewall_rules afterwards."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    await _get_client().assert_existing_filter_rule_writable(safe_uuid)
    return _dump(await _get_client().post(f"/api/firewall/filter/del_rule/{safe_uuid}"))


@mcp.tool()
async def toggle_firewall_rule(uuid: str, enabled: Optional[int] = None) -> str:
    """Enable or disable an existing internal/inter-VLAN firewall filter rule (enabled=1 or 0, or omit to toggle). Hard-blocked for WAN/floating rules. Call apply_firewall_rules afterwards."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    await _get_client().assert_existing_filter_rule_writable(safe_uuid)
    if enabled is not None:
        if enabled not in (0, 1):
            raise ValueError("enabled must be 0 or 1")
        path = f"/api/firewall/filter/toggle_rule/{safe_uuid}/{enabled}"
    else:
        path = f"/api/firewall/filter/toggle_rule/{safe_uuid}"
    return _dump(await _get_client().post(path))


@mcp.tool()
async def move_firewall_rule_before(selected_uuid: str, target_uuid: str) -> str:
    """Reorder an internal/inter-VLAN firewall filter rule before another internal rule. Hard-blocked if either rule touches WAN or floating interfaces. Call apply_firewall_rules afterwards."""
    safe_selected = _validate_path_segment(selected_uuid, "selected_uuid")
    safe_target = _validate_path_segment(target_uuid, "target_uuid")
    await _get_client().assert_existing_filter_rule_writable(safe_selected)
    await _get_client().assert_existing_filter_rule_writable(safe_target)
    return _dump(
        await _get_client().post(f"/api/firewall/filter/move_rule_before/{safe_selected}/{safe_target}")
    )


@mcp.tool()
async def apply_firewall_rules() -> str:
    """Apply staged firewall filter rule changes. Note: if OPNsense returns status='error', config is saved but live reload failed — the owner may need to click Apply Changes in the OPNsense Web UI."""
    return _dump(await _get_client().post("/api/firewall/filter/apply"))


# =============================================================================
# Firewall NAT & Aliases (Strictly Read-Only)
# =============================================================================


@mcp.tool()
async def search_dnat_rules(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """List Destination NAT (port forward) rules (read-only). Rows include dotted fields like destination.network, destination.port, target, local-port, natreflection, pass, disabled, descr."""
    return _dump(
        await _get_client().post(
            "/api/firewall/d_nat/search_rule",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_dnat_rule(uuid: str) -> str:
    """Get full details for a single Destination NAT (port forward) rule by UUID (read-only)."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    return _dump(await _get_client().get(f"/api/firewall/d_nat/get_rule/{safe_uuid}"))


@mcp.tool()
async def search_source_nat_rules(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """List Outbound / Source NAT rules including automatic masquerade rules (read-only)."""
    return _dump(
        await _get_client().post(
            "/api/firewall/source_nat/search_rule",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def search_one_to_one_rules(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """List 1:1 NAT rules (read-only)."""
    return _dump(
        await _get_client().post(
            "/api/firewall/one_to_one/search_rule",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def search_firewall_aliases(
    current: int = 1,
    row_count: int = 200,
    search_phrase: Optional[str] = None,
) -> str:
    """Search configured firewall aliases (read-only)."""
    return _dump(
        await _get_client().post(
            "/api/firewall/alias/search_item",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_firewall_alias(uuid: str) -> str:
    """Get full details for a single firewall alias by UUID (read-only)."""
    safe_uuid = _validate_path_segment(uuid, "uuid")
    return _dump(await _get_client().get(f"/api/firewall/alias/get_item/{safe_uuid}"))


@mcp.tool()
async def list_firewall_alias_names() -> str:
    """List active PF alias table names currently loaded in the firewall (read-only)."""
    return _dump(await _get_client().get("/api/firewall/alias_util/aliases"))


@mcp.tool()
async def list_firewall_alias_entries(alias: str) -> str:
    """List live resolved IP/CIDR entries currently populated inside a PF alias table (read-only)."""
    safe_alias = _validate_path_segment(alias, "alias")
    return _dump(await _get_client().get(f"/api/firewall/alias_util/list/{safe_alias}"))


# =============================================================================
# Interfaces Overview & Firmware Status (Read-Only)
# =============================================================================


@mcp.tool()
async def get_interfaces_overview() -> str:
    """Get comprehensive live interface overview (device, VLAN tag, IPv4/IPv6 addresses, link status, MTU, MAC, gateways, routes)."""
    return _dump(await _get_client().get("/api/interfaces/overview/export"))


@mcp.tool()
async def get_firmware_status() -> str:
    """Get OPNsense firmware version, product metadata, and update status."""
    return _dump(await _get_client().get("/api/core/firmware/status"))


# =============================================================================
# Diagnostics — Firewall States, Logs, Stats & Rule IDs
# =============================================================================


@mcp.tool()
async def query_firewall_states(
    current: int = 1,
    row_count: int = 100,
    search_phrase: Optional[str] = None,
    rule_id: Optional[str] = None,
) -> str:
    """Query active PF firewall state table entries (interface, direction, proto, src/dst addr:port, state, packets, bytes, rule)."""
    body: dict[str, Any] = {"current": current, "rowCount": row_count}
    if search_phrase:
        body["searchPhrase"] = search_phrase
    if rule_id:
        body["ruleid"] = rule_id
    return _dump(await _get_client().post("/api/diagnostics/firewall/query_states", body))


@mcp.tool()
async def get_firewall_pf_statistics(section: Optional[str] = None) -> str:
    """Get PF engine statistics. Optional section: 'info', 'memory', 'timeouts', or 'interfaces'."""
    path = (
        f"/api/diagnostics/firewall/pf_statistics/{_validate_path_segment(section, 'section')}"
        if section
        else "/api/diagnostics/firewall/pf_statistics"
    )
    return _dump(await _get_client().get(path))


@mcp.tool()
async def get_firewall_log(limit: int = 100, digest: Optional[str] = None) -> str:
    """Fetch recent live PF firewall filter log entries (action, interface, src, dst, srcport, dstport, proto, label, rid)."""
    return _dump(
        await _get_client().get(
            "/api/diagnostics/firewall/log",
            {"limit": limit, "digest": digest},
        )
    )


@mcp.tool()
async def get_firewall_log_filters() -> str:
    """Get available filter options (actions, interface names, directions) for firewall log queries."""
    return _dump(await _get_client().get("/api/diagnostics/firewall/log_filters"))


@mcp.tool()
async def list_firewall_rule_ids() -> str:
    """Map PF rule IDs (rid hashes seen in firewall logs/states) to human-readable rule descriptions."""
    return _dump(await _get_client().get("/api/diagnostics/firewall/list_rule_ids"))


@mcp.tool()
async def get_firewall_stats(group_by: Optional[str] = None, limit: Optional[int] = None) -> str:
    """Get aggregated firewall log statistics (hits grouped by interface, action, src/dst, etc.)."""
    return _dump(
        await _get_client().get(
            "/api/diagnostics/firewall/stats",
            {"group_by": group_by, "limit": limit},
        )
    )


# =============================================================================
# Diagnostics — DNS, Port Probe, Traceroute, Ping & Packet Capture (Safe Probes)
# =============================================================================


@mcp.tool()
async def reverse_dns_lookup(address: str) -> str:
    """Perform a reverse DNS (PTR) lookup from OPNsense for an IP address."""
    return _dump(await _get_client().get("/api/diagnostics/dns/reverse_lookup", {"address": address}))


@mcp.tool()
async def get_dns_diagnostics() -> str:
    """Get current OPNsense DNS diagnostics form/defaults."""
    return _dump(await _get_client().get("/api/diagnostics/dns_diagnostics/get"))


@mcp.tool()
async def run_dns_diagnostics(hostname: str, server: Optional[str] = None) -> str:
    """Run a DNS lookup diagnostic directly from OPNsense against its configured resolvers (or a specific server IP)."""
    settings: dict[str, Any] = {"hostname": hostname}
    if server is not None:
        settings["server"] = server
    return _dump(await _get_client().post("/api/diagnostics/dns_diagnostics/set", {"dns": {"settings": settings}}))


@mcp.tool()
async def get_port_probe() -> str:
    """Get OPNsense TCP port probe diagnostics defaults."""
    return _dump(await _get_client().get("/api/diagnostics/portprobe/get"))


@mcp.tool()
async def run_port_probe(
    hostname: str,
    port: str,
    ipproto: str = "inet",
    source_address: Optional[str] = None,
    source_port: Optional[str] = None,
    showtext: str = "0",
) -> str:
    """Run a TCP port connectivity probe from OPNsense to hostname:port (ipproto: 'inet' or 'inet6')."""
    settings: dict[str, Any] = {
        "hostname": hostname,
        "port": str(port),
        "ipproto": ipproto,
        "showtext": showtext,
    }
    if source_address is not None:
        settings["source_address"] = source_address
    if source_port is not None:
        settings["source_port"] = str(source_port)
    return _dump(await _get_client().post("/api/diagnostics/portprobe/set", {"portprobe": {"settings": settings}}))


@mcp.tool()
async def get_traceroute() -> str:
    """Get OPNsense traceroute diagnostics defaults."""
    return _dump(await _get_client().get("/api/diagnostics/traceroute/get"))


@mcp.tool()
async def run_traceroute(
    hostname: str,
    ipproto: str = "inet",
    protocol: str = "icmp",
    source_address: Optional[str] = None,
) -> str:
    """Run a traceroute from OPNsense to hostname (ipproto: 'inet'/'inet6', protocol: 'icmp'/'udp')."""
    settings: dict[str, Any] = {
        "hostname": hostname,
        "ipproto": ipproto,
        "protocol": protocol,
    }
    if source_address is not None:
        settings["source_address"] = source_address
    return _dump(
        await _get_client().post("/api/diagnostics/traceroute/set", {"traceroute": {"settings": settings}})
    )


@mcp.tool()
async def search_ping_jobs(
    current: int = 1,
    row_count: int = 50,
    search_phrase: Optional[str] = None,
) -> str:
    """List OPNsense diagnostic ping jobs and their results (id, hostname, status, loss, rtt)."""
    return _dump(
        await _get_client().post(
            "/api/diagnostics/ping/search_jobs",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def create_ping_job(
    hostname: str,
    fam: str = "ip",
    source_address: Optional[str] = None,
    packetsize: Optional[str] = None,
    interval: Optional[str] = None,
    description: Optional[str] = None,
) -> str:
    """Create a diagnostic ping job on OPNsense (fam: 'ip' or 'ip6'). Start it with start_ping_job and clean up with remove_ping_job."""
    settings: dict[str, Any] = {"hostname": hostname, "fam": fam}
    for key, val in (
        ("source_address", source_address),
        ("packetsize", packetsize),
        ("interval", interval),
        ("description", description),
    ):
        if val is not None:
            settings[key] = val
    return _dump(await _get_client().post("/api/diagnostics/ping/set", {"ping": {"settings": settings}}))


@mcp.tool()
async def start_ping_job(job_id: str) -> str:
    """Start a created OPNsense diagnostic ping job by job_id."""
    safe_id = _validate_path_segment(job_id, "job_id")
    return _dump(await _get_client().post(f"/api/diagnostics/ping/start/{safe_id}"))


@mcp.tool()
async def stop_ping_job(job_id: str) -> str:
    """Stop a running OPNsense diagnostic ping job by job_id."""
    safe_id = _validate_path_segment(job_id, "job_id")
    return _dump(await _get_client().post(f"/api/diagnostics/ping/stop/{safe_id}"))


@mcp.tool()
async def remove_ping_job(job_id: str) -> str:
    """Remove a finished OPNsense diagnostic ping job by job_id."""
    safe_id = _validate_path_segment(job_id, "job_id")
    return _dump(await _get_client().post(f"/api/diagnostics/ping/remove/{safe_id}"))


@mcp.tool()
async def search_packet_capture_jobs(
    current: int = 1,
    row_count: int = 50,
    search_phrase: Optional[str] = None,
) -> str:
    """List OPNsense packet capture diagnostic jobs."""
    return _dump(
        await _get_client().post(
            "/api/diagnostics/packet_capture/search_jobs",
            _search_body(current, row_count, search_phrase),
        )
    )


@mcp.tool()
async def get_packet_capture_defaults() -> str:
    """Get packet capture settings schema and selectable physical/VLAN interfaces."""
    return _dump(await _get_client().get("/api/diagnostics/packet_capture/get"))


@mcp.tool()
async def create_packet_capture_job(settings: dict[str, Any]) -> str:
    """Create a packet capture job on OPNsense. Call get_packet_capture_defaults first to inspect selectable interfaces and fields (interface, host, port, protocol, count, length, description)."""
    inner = _unwrap_envelope(settings, "settings")
    if "packetcapture" in settings and isinstance(settings["packetcapture"], dict):
        body = settings
    else:
        body = {"packetcapture": {"settings": inner}}
    return _dump(await _get_client().post("/api/diagnostics/packet_capture/set", body))


@mcp.tool()
async def start_packet_capture_job(job_id: str) -> str:
    """Start an OPNsense packet capture job by job_id."""
    safe_id = _validate_path_segment(job_id, "job_id")
    return _dump(await _get_client().post(f"/api/diagnostics/packet_capture/start/{safe_id}"))


@mcp.tool()
async def stop_packet_capture_job(job_id: str) -> str:
    """Stop a running OPNsense packet capture job by job_id."""
    safe_id = _validate_path_segment(job_id, "job_id")
    return _dump(await _get_client().post(f"/api/diagnostics/packet_capture/stop/{safe_id}"))


@mcp.tool()
async def view_packet_capture(job_id: str, detail: str = "normal") -> str:
    """View decoded packet capture output for a job_id (detail: 'normal', 'medium', or 'high')."""
    safe_id = _validate_path_segment(job_id, "job_id")
    safe_detail = _validate_path_segment(detail, "detail")
    return _dump(await _get_client().get(f"/api/diagnostics/packet_capture/view/{safe_id}/{safe_detail}"))


@mcp.tool()
async def remove_packet_capture_job(job_id: str) -> str:
    """Remove an OPNsense packet capture job by job_id."""
    safe_id = _validate_path_segment(job_id, "job_id")
    return _dump(await _get_client().post(f"/api/diagnostics/packet_capture/remove/{safe_id}"))


@mcp.tool()
async def get_packet_capture_mac_info(mac_addr: str) -> str:
    """Look up OUI vendor information for a MAC address via OPNsense packet capture diagnostics."""
    safe_mac = _validate_path_segment(mac_addr, "mac_addr")
    return _dump(await _get_client().get(f"/api/diagnostics/packet_capture/mac_info/{safe_mac}"))


# =============================================================================
# Diagnostics — Traffic, Activity, Netflow, Network Insight & System Health
# =============================================================================


@mcp.tool()
async def get_interface_traffic() -> str:
    """Get live per-interface throughput counters (in/out bytes and packets)."""
    return _dump(await _get_client().get("/api/diagnostics/traffic/interface"))


@mcp.tool()
async def get_system_activity() -> str:
    """Get live OPNsense top process/CPU/thread activity snapshot."""
    return _dump(await _get_client().get("/api/diagnostics/activity/get_activity"))


@mcp.tool()
async def get_netflow_status() -> str:
    """Get NetFlow collector service status."""
    return _dump(await _get_client().get("/api/diagnostics/netflow/status"))


@mcp.tool()
async def get_netflow_config() -> str:
    """Get NetFlow capture configuration (captured interfaces, destinations, active timeouts)."""
    return _dump(await _get_client().get("/api/diagnostics/netflow/getconfig"))


@mcp.tool()
async def get_netflow_cache_stats() -> str:
    """Get NetFlow cache statistics."""
    return _dump(await _get_client().get("/api/diagnostics/netflow/cache_stats"))


@mcp.tool()
async def get_networkinsight_interfaces() -> str:
    """List interfaces tracked by OPNsense Network Insight."""
    return _dump(await _get_client().get("/api/diagnostics/networkinsight/get_interfaces"))


@mcp.tool()
async def get_networkinsight_metadata() -> str:
    """Get Network Insight aggregators, resolutions, and last sync timestamp."""
    return _dump(await _get_client().get("/api/diagnostics/networkinsight/get_metadata"))


@mcp.tool()
async def get_networkinsight_top(
    provider: str,
    from_date: int,
    to_date: int,
    field: str,
    measure: str = "octets",
    max_hits: int = 25,
) -> str:
    """Query top talkers/ports from Network Insight (e.g., provider='FlowSourceAddrTotals', field='src_addr', measure='octets'). Dates are Unix epoch seconds."""
    p = _validate_path_segment(provider, "provider")
    f = _validate_path_segment(field, "field")
    m = _validate_path_segment(measure, "measure")
    return _dump(
        await _get_client().get(
            f"/api/diagnostics/networkinsight/top/{p}/{int(from_date)}/{int(to_date)}/{f}/{m}/{int(max_hits)}"
        )
    )


@mcp.tool()
async def get_systemhealth_rrd_list() -> str:
    """List available System Health RRD metric archives on OPNsense."""
    return _dump(await _get_client().get("/api/diagnostics/systemhealth/get_rrd_list"))


@mcp.tool()
async def get_systemhealth_data(rrd: str, detail: int = -1) -> str:
    """Fetch System Health RRD time-series data for a given archive name from get_systemhealth_rrd_list."""
    safe_rrd = _validate_path_segment(rrd, "rrd")
    return _dump(
        await _get_client().get(f"/api/diagnostics/systemhealth/get_system_health/{safe_rrd}/{int(detail)}")
    )


# =============================================================================
# Diagnostics — Interface Tables & System Diagnostics (require matching OPNsense ACLs)
# =============================================================================


@mcp.tool()
async def get_arp_table() -> str:
    """Get OPNsense IPv4 ARP neighbor table (requires Diagnostics: ARP Table ACL on the OPNsense API user)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_arp"))


@mcp.tool()
async def get_ndp_table() -> str:
    """Get OPNsense IPv6 NDP neighbor table (requires Diagnostics: NDP Table ACL on the OPNsense API user)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_ndp"))


@mcp.tool()
async def get_routing_table() -> str:
    """Get OPNsense kernel routing table (requires Diagnostics: Routing tables ACL on the OPNsense API user)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_routes"))


@mcp.tool()
async def get_interface_names() -> str:
    """Map OPNsense internal interface keys to friendly display names (requires Diagnostics: Interface ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_interface_names"))


@mcp.tool()
async def get_interface_statistics() -> str:
    """Get detailed low-level interface packet/error/drop statistics (requires Diagnostics: Interface ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_interface_statistics"))


@mcp.tool()
async def get_protocol_statistics() -> str:
    """Get kernel IP/TCP/UDP/ICMP protocol stack statistics (requires Diagnostics: Interface ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_protocol_statistics"))


@mcp.tool()
async def get_socket_statistics() -> str:
    """Get active router listening and established sockets (requires Diagnostics: Sockets ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_socket_statistics"))


@mcp.tool()
async def get_memory_statistics() -> str:
    """Get kernel network mbuf/allocator statistics (requires Diagnostics: Interface ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_memory_statistics"))


@mcp.tool()
async def get_bpf_statistics() -> str:
    """Get BPF packet filter statistics (requires Diagnostics: Interface ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_bpf_statistics"))


@mcp.tool()
async def get_netisr_statistics() -> str:
    """Get FreeBSD netisr queue/dispatch statistics (requires Diagnostics: Interface ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/interface/get_netisr_statistics"))


@mcp.tool()
async def get_system_information() -> str:
    """Get OPNsense system information (requires Diagnostics/System ACL on the OPNsense API user)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_information"))


@mcp.tool()
async def get_system_resources() -> str:
    """Get OPNsense CPU/RAM resource utilization (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_resources"))


@mcp.tool()
async def get_system_time() -> str:
    """Get OPNsense current system clock and uptime (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_time"))


@mcp.tool()
async def get_system_memory() -> str:
    """Get OPNsense memory breakdown (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/memory"))


@mcp.tool()
async def get_system_disk() -> str:
    """Get OPNsense disk usage (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_disk"))


@mcp.tool()
async def get_system_swap() -> str:
    """Get OPNsense swap utilization (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_swap"))


@mcp.tool()
async def get_system_temperature() -> str:
    """Get OPNsense hardware temperature sensors (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_temperature"))


@mcp.tool()
async def get_system_mbuf() -> str:
    """Get OPNsense kernel mbuf usage (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/system/system_mbuf"))


@mcp.tool()
async def get_cpu_type() -> str:
    """Get OPNsense CPU model and core count (requires Diagnostics/System ACL)."""
    return _dump(await _get_client().get("/api/diagnostics/cpu_usage/get_c_p_u_type"))


if __name__ == "__main__":
    uvicorn.run(create_app(), host=OPNSENSE_MCP_HOST, port=OPNSENSE_MCP_PORT)
