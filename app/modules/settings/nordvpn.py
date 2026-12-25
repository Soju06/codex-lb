from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from typing import Any

import httpx

from app.core.upstream_proxy.types import ResolvedProxyEndpoint
from app.modules.settings.schemas import (
    NordVpnCatalogResponse,
    NordVpnCountryResponse,
    NordVpnServerResponse,
    NordVpnTestResponse,
)

NORDVPN_PROXY_SCHEME = "https"
NORDVPN_PROXY_PORT = 89
NORDVPN_PROXY_HOST_SUFFIX = ".proxy.nordvpn.com"
NORDVPN_PROXY_SSL_TECHNOLOGY_ID = 21
NORDVPN_CATALOG_URL = "https://api.nordvpn.com/v2/servers?limit=10000"
NORDVPN_TEST_URL = "https://api.ipify.org?format=json"
CATALOG_REQUEST_TIMEOUT_SECONDS = 25.0
PROBE_REQUEST_TIMEOUT_SECONDS = 15.0

logger = logging.getLogger(__name__)
_CONNECT_AUTH_ERROR_PATTERN = re.compile(r"^(?:401|403|407)(?:\b|$)")


def _proxy_error_is_auth_failure(exc: httpx.ProxyError) -> bool:
    candidates = [str(exc)]
    if exc.__cause__ is not None:
        candidates.append(str(exc.__cause__))
    return any(_CONNECT_AUTH_ERROR_PATTERN.match(text.strip()) for text in candidates if text)


class NordVpnCatalogUnavailableError(RuntimeError):
    """The public NordVPN server catalog could not be loaded or parsed."""


class NordVpnProxyAuthError(RuntimeError):
    """The NordVPN proxy rejected the supplied service credentials."""


class NordVpnProxyUnreachableError(RuntimeError):
    """The NordVPN proxy could not complete the credential-free probe."""


def _catalog_unavailable() -> NordVpnCatalogUnavailableError:
    return NordVpnCatalogUnavailableError("NordVPN server catalog is unavailable")


def _string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _identifier(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    return _string(value)


def _load(value: Any) -> int:
    parsed: float | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            parsed = None
    if parsed is None or parsed != parsed:
        return 0
    return int(round(max(0.0, min(100.0, parsed))))


def _clean_label(value: str | None, max_chars: int) -> str | None:
    if value is None:
        return None
    cleaned = "".join(character for character in value if character.isprintable()).strip()
    cleaned = cleaned[:max_chars].strip()
    return cleaned or None


def _country_code(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().upper()
    if len(cleaned) == 2 and cleaned.isascii() and cleaned.isalpha():
        return cleaned
    return None


def _flag_emoji(country_code: str) -> str:
    return "".join(chr(0x1F1E6 + ord(character) - ord("A")) for character in country_code)


def normalize_proxy_host(raw: str) -> str | None:
    """Return a normalized NordVPN proxy hostname or None for any other host.

    Only NordVPN's own ``*.proxy.nordvpn.com`` hostnames are accepted so the
    dashboard routes cannot be asked to dial an arbitrary endpoint.
    """

    host = raw.strip().lower()
    if not host or len(host) > 253 or not host.endswith(NORDVPN_PROXY_HOST_SUFFIX):
        return None
    if host.startswith(".") or ".." in host:
        return None
    if not all(
        label
        and len(label) <= 63
        and label[0].isascii()
        and label[0].isalnum()
        and label[-1].isascii()
        and label[-1].isalnum()
        and all(character.isascii() and (character.isalnum() or character == "-") for character in label)
        for label in host.split(".")
    ):
        return None
    prefix = host.removesuffix(NORDVPN_PROXY_HOST_SUFFIX)
    if not prefix or len(prefix) > 64:
        return None
    return host


def short_proxy_server(proxy_host: str) -> str:
    return proxy_host.removesuffix(NORDVPN_PROXY_HOST_SUFFIX)


def proxy_display_name(country_code: str | None, city: str | None, proxy_host: str) -> str:
    parts: list[str] = []
    code = _country_code(country_code)
    city_label = _clean_label(city, 48)
    if code is not None:
        parts.append(_flag_emoji(code))
        location = code
        if city_label is not None:
            location = f"{location} · {city_label}"
        parts.append(location)
    elif city_label is not None:
        parts.append(city_label)
    parts.append(f"NordVPN {short_proxy_server(proxy_host)}")
    return " · ".join(parts)[:128]


def unique_proxy_name(base: str, taken: set[str]) -> str:
    candidate = base[:128]
    suffix = 2
    while candidate.casefold() in taken:
        suffix_text = f" {suffix}"
        candidate = f"{base[: 128 - len(suffix_text)]}{suffix_text}"
        suffix += 1
    taken.add(candidate.casefold())
    return candidate


def parse_catalog(raw: str) -> NordVpnCatalogResponse:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise _catalog_unavailable() from exc
    if not isinstance(payload, dict):
        raise _catalog_unavailable()
    locations_raw = payload.get("locations")
    servers_raw = payload.get("servers")
    if not isinstance(locations_raw, list) or not isinstance(servers_raw, list):
        raise _catalog_unavailable()

    location_map: dict[int, tuple[str, str, str | None]] = {}
    for location in locations_raw:
        if not isinstance(location, dict):
            continue
        location_id = _int(location.get("id"))
        country = location.get("country")
        if location_id is None or not isinstance(country, dict):
            continue
        country_name = _string(country.get("name"))
        country_code = _string(country.get("code"))
        if country_name is None or country_code is None:
            continue
        city = location.get("city")
        city_name = _string(city.get("name")) if isinstance(city, dict) else None
        location_map[location_id] = (country_name, country_code.upper(), city_name)

    countries: dict[str, tuple[str, list[NordVpnServerResponse]]] = {}
    seen_hosts: set[str] = set()
    for server in servers_raw:
        if not isinstance(server, dict):
            continue
        status = _string(server.get("status"))
        if status is not None and status.lower() != "online":
            continue

        location_ids = server.get("location_ids")
        resolved_location: tuple[str, str, str | None] | None = None
        if isinstance(location_ids, list):
            for raw_location_id in location_ids:
                location_id = _int(raw_location_id)
                if location_id is not None and location_id in location_map:
                    resolved_location = location_map[location_id]
                    break
        if resolved_location is None:
            continue
        country_name, country_code, city_name = resolved_location

        proxy_host: str | None = None
        technologies = server.get("technologies")
        if isinstance(technologies, list):
            for technology in technologies:
                if not isinstance(technology, dict):
                    continue
                if _int(technology.get("id")) != NORDVPN_PROXY_SSL_TECHNOLOGY_ID:
                    continue
                technology_status = _string(technology.get("status"))
                if technology_status is not None and technology_status.lower() != "online":
                    continue
                metadata = technology.get("metadata")
                if not isinstance(metadata, list):
                    continue
                for entry in metadata:
                    if not isinstance(entry, dict) or entry.get("name") != "proxy_hostname":
                        continue
                    raw_host = _string(entry.get("value"))
                    candidate = normalize_proxy_host(raw_host) if raw_host is not None else None
                    if candidate is not None:
                        proxy_host = candidate
                        break
                if proxy_host is not None:
                    break
        if proxy_host is None or proxy_host in seen_hosts:
            continue
        seen_hosts.add(proxy_host)

        server_short = short_proxy_server(proxy_host)
        server_id = _identifier(server.get("id")) or server_short
        server_name = _string(server.get("name")) or server_short
        hostname = _string(server.get("hostname")) or server_short
        entry = NordVpnServerResponse(
            id=server_id,
            name=server_name,
            server=server_short,
            hostname=hostname,
            proxy_host=proxy_host,
            country_code=country_code,
            country=country_name,
            city=city_name,
            load=_load(server.get("load")),
        )
        if country_code not in countries:
            countries[country_code] = (country_name, [])
        countries[country_code][1].append(entry)

    responses = [
        NordVpnCountryResponse(
            code=code,
            name=name,
            server_count=len(servers),
            servers=sorted(servers, key=lambda item: (item.load, item.server, item.proxy_host)),
        )
        for code, (name, servers) in countries.items()
        if servers
    ]
    if not responses:
        raise _catalog_unavailable()
    responses.sort(key=lambda country: (country.name.casefold(), country.code))
    return NordVpnCatalogResponse(
        countries=responses,
        total_servers=sum(country.server_count for country in responses),
    )


async def fetch_nordvpn_catalog() -> NordVpnCatalogResponse:
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(CATALOG_REQUEST_TIMEOUT_SECONDS),
            follow_redirects=False,
        ) as client:
            response = await client.get(NORDVPN_CATALOG_URL, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        logger.warning("NordVPN catalog request failed error=%s", type(exc).__name__)
        raise _catalog_unavailable() from exc
    if response.status_code < 200 or response.status_code >= 300:
        logger.warning("NordVPN catalog request failed status=%s", response.status_code)
        raise _catalog_unavailable()
    return parse_catalog(response.text)


def lowest_load_server(catalog: NordVpnCatalogResponse) -> NordVpnServerResponse | None:
    servers = [server for country in catalog.countries for server in country.servers]
    if not servers:
        return None
    return min(servers, key=lambda server: (server.load, server.proxy_host))


async def probe_nordvpn_proxy(server_host: str, username: str, password: str) -> NordVpnTestResponse:
    host = normalize_proxy_host(server_host)
    if host is None:
        raise NordVpnProxyUnreachableError("invalid NordVPN proxy host")
    endpoint = ResolvedProxyEndpoint(
        id="nordvpn-probe",
        scheme=NORDVPN_PROXY_SCHEME,
        host=host,
        port=NORDVPN_PROXY_PORT,
        username=username,
        password=password,
    )
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(
            proxy=endpoint.proxy_url,
            timeout=httpx.Timeout(PROBE_REQUEST_TIMEOUT_SECONDS),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.get(NORDVPN_TEST_URL, headers={"Accept": "application/json"})
    except httpx.ProxyError as exc:
        if _proxy_error_is_auth_failure(exc):
            raise NordVpnProxyAuthError("NordVPN proxy authentication failed") from exc
        logger.warning("NordVPN proxy probe failed host=%s error=%s", host, type(exc).__name__)
        raise NordVpnProxyUnreachableError("NordVPN proxy probe failed") from exc
    except httpx.HTTPError as exc:
        logger.warning("NordVPN proxy probe failed host=%s error=%s", host, type(exc).__name__)
        raise NordVpnProxyUnreachableError("NordVPN proxy probe failed") from exc
    if response.status_code in {401, 403, 407}:
        raise NordVpnProxyAuthError("NordVPN proxy authentication failed")
    if response.status_code < 200 or response.status_code >= 300:
        logger.warning("NordVPN proxy probe failed host=%s status=%s", host, response.status_code)
        raise NordVpnProxyUnreachableError("NordVPN proxy probe failed")
    try:
        payload = response.json()
    except ValueError as exc:
        raise NordVpnProxyUnreachableError("NordVPN proxy probe returned invalid JSON") from exc
    raw_ip = payload.get("ip") if isinstance(payload, dict) else None
    try:
        ip = str(ipaddress.ip_address(raw_ip.strip())) if isinstance(raw_ip, str) else None
    except ValueError:
        ip = None
    if ip is None:
        raise NordVpnProxyUnreachableError("NordVPN proxy probe returned no exit IP")
    elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
    return NordVpnTestResponse(server=short_proxy_server(host), ip=ip, elapsed_ms=elapsed_ms)
