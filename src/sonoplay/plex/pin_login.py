from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import time
from typing import Annotated

import aiohttp
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from sonoplay.core.http import http_session
from sonoplay.core.ids import PIN_ID_PATTERN, DeviceId, PinId, PlexToken, parse_plex_token
from sonoplay.dlna.xml import element, parse_xml
from sonoplay.plex.headers import PlexDeviceLike, pms_header
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

PINS = "https://plex.tv/api/v2/pins"
CHECKPINS = "https://plex.tv/api/v2/pins/{pin_id}"


class PlexTvPin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True, validate_by_name=True, validate_by_alias=True)

    id: Annotated[PinId, Field(alias="@id", pattern=PIN_ID_PATTERN)]
    code: Annotated[str, Field(alias="@code", min_length=1)]
    auth_token: Annotated[PlexToken | None, Field(alias="@authToken"), AfterValidator(parse_plex_token)] = None


def parse_plex_tv_pin(xml: str) -> PlexTvPin:
    return PlexTvPin.model_validate(element(parse_xml(xml), "pin"))


@dataclass(frozen=True)
class PinCacheEntry:
    pin: PlexTvPin
    expires: datetime
    added: float


_pin_cache: dict[DeviceId, PinCacheEntry] = {}
PIN_CACHE_DURATION = timedelta(minutes=15)


def cleanup_expired_pins() -> int:
    now = datetime.now(UTC)
    expired_uuids = [uuid for uuid, cached in _pin_cache.items() if cached.expires <= now]
    for uuid in expired_uuids:
        del _pin_cache[uuid]

    return len(expired_uuids)


def _evict_least_recently_added() -> None:
    oldest_uuid = min(_pin_cache.items(), key=lambda entry: entry[1].added)[0]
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


def _cached_unexpired_pin(device_uuid: DeviceId, now: datetime) -> PlexTvPin | None:
    cached = _pin_cache.get(device_uuid)
    if cached is not None and cached.expires > now:
        return cached.pin
    return None


async def get_pin(device: PlexDeviceLike) -> PlexTvPin:
    now = datetime.now(UTC)
    cached_pin = _cached_unexpired_pin(device.uuid, now)
    if cached_pin is not None:
        return cached_pin
    evict_if_needed()

    try:
        timeout = aiohttp.ClientTimeout(total=settings.http_timeout_plex_tv)
        async with http_session().post(PINS, headers=pms_header(device), timeout=timeout) as p:
            p.raise_for_status()
            pin = parse_plex_tv_pin(await p.text())
            _pin_cache[device.uuid] = PinCacheEntry(pin=pin, expires=now + PIN_CACHE_DURATION, added=time.time())
            return pin
    except TimeoutError:
        logger.warning("Timeout getting PIN from plex.tv for %s", device.name)
        raise
    except Exception as e:
        logger.warning("Error getting PIN from plex.tv for %s: %s", device.name, e)
        raise


def clear_pin_cache(uuid: DeviceId) -> None:
    _pin_cache.pop(uuid, None)


async def check_pin(pin_id: PinId, device: PlexDeviceLike) -> PlexToken | None:
    try:
        timeout = aiohttp.ClientTimeout(total=settings.http_timeout_plex_tv)
        async with http_session().get(
            CHECKPINS.format(pin_id=pin_id), headers=pms_header(device), timeout=timeout
        ) as p:
            if p.status == 404:
                return None
            p.raise_for_status()
            return parse_plex_tv_pin(await p.text()).auth_token
    except TimeoutError:
        logger.warning("Timeout checking PIN with plex.tv for %s", device.name)
        return None
    except Exception as e:
        logger.warning("Error checking PIN with plex.tv for %s: %s", device.name, e)
        return None
