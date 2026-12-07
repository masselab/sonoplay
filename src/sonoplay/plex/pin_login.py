from datetime import UTC, datetime, timedelta
import logging
import time
from typing import TypedDict

import aiohttp

from sonoplay.core.http import http_session
from sonoplay.dlna.xml import parse_xml, text
from sonoplay.plex.headers import PlexDeviceLike, pms_header
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

PINS = "https://plex.tv/api/v2/pins"
CHECKPINS = "https://plex.tv/api/v2/pins/{pin_id}"


class PinCacheEntry(TypedDict):
    pin: str
    pin_id: str
    expires: datetime
    added: float


_pin_cache: dict[str, PinCacheEntry] = {}
PIN_CACHE_DURATION = timedelta(minutes=15)


def _as_aware_datetime(expires: datetime | str) -> datetime:
    parsed = datetime.fromisoformat(expires) if isinstance(expires, str) else expires
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def cleanup_expired_pins() -> int:
    now = datetime.now(UTC)
    expired_uuids = []

    for uuid, cached in _pin_cache.items():
        expires = cached.get("expires")
        if expires and _as_aware_datetime(expires) <= now:
            expired_uuids.append(uuid)

    for uuid in expired_uuids:
        del _pin_cache[uuid]

    return len(expired_uuids)


def _evict_least_recently_added() -> None:
    oldest_uuid = min(_pin_cache.items(), key=lambda entry: entry[1].get("added", 0))[0]
    del _pin_cache[oldest_uuid]


def evict_if_needed() -> int:
    max_size = settings.pin_cache_max_size
    if len(_pin_cache) < max_size:
        return 0

    removed = cleanup_expired_pins()
    if len(_pin_cache) >= max_size:
        _evict_least_recently_added()
        removed += 1

    return removed


def _cached_unexpired_pin(device_uuid: str, now: datetime) -> tuple[str, str] | None:
    cached = _pin_cache.get(device_uuid)
    if cached is not None and cached["expires"] > now:
        return cached["pin"], cached["pin_id"]
    return None


async def get_pin(device: PlexDeviceLike) -> tuple[str, str]:
    now = datetime.now(UTC)
    evict_if_needed()

    cached_pin = _cached_unexpired_pin(device.uuid, now)
    if cached_pin is not None:
        return cached_pin

    try:
        timeout = aiohttp.ClientTimeout(total=settings.http_timeout_plex_tv)
        async with http_session().post(PINS, headers=pms_header(device), timeout=timeout) as p:
            p.raise_for_status()
            pin = parse_xml(await p.text())
            pin_code = text(pin, "pin", "@code")
            pin_id = text(pin, "pin", "@id")
            if not pin_code or not pin_id:
                raise ValueError("plex.tv PIN reply has no code or id")

            _pin_cache[device.uuid] = {
                "pin": pin_code,
                "pin_id": pin_id,
                "expires": now + PIN_CACHE_DURATION,
                "added": time.time(),
            }

            return pin_code, pin_id
    except TimeoutError:
        logger.warning("Timeout getting PIN from plex.tv for %s", device.name)
        raise
    except Exception as e:
        logger.warning("Error getting PIN from plex.tv for %s: %s", device.name, e)
        raise


def clear_pin_cache(uuid: str) -> None:
    if uuid in _pin_cache:
        del _pin_cache[uuid]


async def check_pin(pin_id: str | int, device: PlexDeviceLike) -> str | None:
    try:
        timeout = aiohttp.ClientTimeout(total=settings.http_timeout_plex_tv)
        async with http_session().get(
            CHECKPINS.format(pin_id=pin_id), headers=pms_header(device), timeout=timeout
        ) as p:
            if p.status == 404:
                return None
            p.raise_for_status()
            return text(parse_xml(await p.text()), "pin", "@authToken") or None
    except TimeoutError:
        logger.warning("Timeout checking PIN with plex.tv for %s", device.name)
        return None
    except Exception as e:
        logger.warning("Error checking PIN with plex.tv for %s: %s", device.name, e)
        return None
