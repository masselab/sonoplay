from ipaddress import IPv4Address, IPv6Address, ip_address
import re
from typing import Annotated, NewType
from urllib.parse import urlsplit

from pydantic import AfterValidator

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_STANDARD_OR_VIRTUAL_DEVICE_UUID = rf"(?:virtual-)?{_UUID}"
_SONOS_RINCON_ID = r"RINCON_[0-9A-F]{12,17}"
_UUID_PREFIXED_DEVICE_ID = rf"uuid:{_UUID}"
_OTHER_VENDOR_ALPHANUMERIC_DEVICE_ID = r"[A-Za-z0-9_-]{8,64}"
DEVICE_ID_PATTERN = re.compile(
    rf"^(?:{_STANDARD_OR_VIRTUAL_DEVICE_UUID}"
    rf"|{_SONOS_RINCON_ID}"
    rf"|{_UUID_PREFIXED_DEVICE_ID}"
    rf"|{_OTHER_VENDOR_ALPHANUMERIC_DEVICE_ID})$",
    re.IGNORECASE,
)
PIN_ID_PATTERN = r"^[0-9]+$"
PLEX_KEY_PATTERN = r"^/"
_HOSTNAME_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
HOSTNAME_PATTERN = re.compile(rf"^(?=.{{1,253}}\.?$)(?![0-9.]+$){_HOSTNAME_LABEL}(?:\.{_HOSTNAME_LABEL})*\.?$")

DeviceId = NewType("DeviceId", str)
ClientId = NewType("ClientId", str)
PlexToken = NewType("PlexToken", str)
PlexKey = NewType("PlexKey", str)
PinId = NewType("PinId", str)
HostIp = NewType("HostIp", str)
Hostname = NewType("Hostname", str)
LocationUrl = NewType("LocationUrl", str)
TrackUri = NewType("TrackUri", str)
Sid = NewType("Sid", str)


def parse_device_id(raw: str) -> DeviceId | None:
    return DeviceId(raw) if DEVICE_ID_PATTERN.match(raw) else None


def require_device_id(raw: str) -> DeviceId:
    device_id = parse_device_id(raw)
    if device_id is None:
        raise ValueError("Invalid UUID format")
    return device_id


type DeviceIdField = Annotated[DeviceId, AfterValidator(require_device_id)]


def parse_client_id(raw: str | None) -> ClientId | None:
    stripped = (raw or "").strip()
    return ClientId(stripped) if stripped else None


def _ip_or_none(raw: str) -> IPv4Address | IPv6Address | None:
    try:
        return ip_address(raw.strip())
    except ValueError:
        return None


def parse_host_ip(raw: str) -> HostIp | None:
    ip = _ip_or_none(raw)
    return None if ip is None or ip.is_unspecified else HostIp(str(ip))


def parse_routable_host_ip(raw: str) -> HostIp | None:
    ip = _ip_or_none(raw)
    return None if ip is None or ip.is_unspecified or ip.is_loopback else HostIp(str(ip))


type ConnectionHost = HostIp | Hostname


def parse_connection_host(raw: str) -> ConnectionHost | None:
    host_ip = parse_host_ip(raw)
    if host_ip is not None:
        return host_ip
    stripped = raw.strip()
    return Hostname(stripped) if HOSTNAME_PATTERN.match(stripped) else None


def parse_location_url(raw: str) -> LocationUrl | None:
    stripped = raw.strip()
    parts = urlsplit(stripped)
    return LocationUrl(stripped) if parts.scheme in ("http", "https") and parts.hostname else None


def location_host(location: LocationUrl) -> str:
    return urlsplit(location).hostname or ""


def parse_track_uri(raw: str | None) -> TrackUri | None:
    stripped = (raw or "").strip()
    return TrackUri(stripped) if stripped else None


def parse_sid(raw: str | None) -> Sid | None:
    stripped = (raw or "").strip()
    return Sid(stripped) if stripped else None


def parse_plex_token(raw: str | None) -> PlexToken | None:
    stripped = (raw or "").strip()
    return PlexToken(stripped) if stripped else None
