import asyncio
from collections import OrderedDict
import logging
import time
from typing import override

import aiohttp
from fastapi import Request

from sonoplay.core.http import close_http_session, http_session, open_http_session
from sonoplay.core.logging import apply_log_level
from sonoplay.core.tasks import cancel_background_tasks, spawn
from sonoplay.dlna.discover import DlnaDiscover, ensure_host_ip
from sonoplay.dlna.dlna_device import (
    DlnaDevice,
    NotARendererError,
    add_device,
    devices,
    get_device_data,
)
from sonoplay.dlna.virtual.registry import (
    list_virtual_devices,
    load_virtual_devices,
)
from sonoplay.plex.adapters import adapter_by_device
from sonoplay.plex.gdm import PlexGDM
from sonoplay.plex.subscribe import sub_man
from sonoplay.settings import settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)


_startup_time: float = 0.0


def uptime_seconds() -> int:
    return int(time.time() - _startup_time) if _startup_time else 0


_DISCOVERY_ERROR_LIMIT = 128


_DISCOVERY_ERROR_TTL = 600


_discovery_errors: OrderedDict[str, tuple[int, float]] = OrderedDict()


def _log_rejected_device_once_per_ttl(location_url: str, exc: Exception) -> None:
    message = str(exc) or exc.__class__.__name__
    signature = hash((type(exc), message))
    now = time.monotonic()
    previous_signature, last_logged = _discovery_errors.get(location_url, (None, 0))
    same_rejection_logged_on_recent_ssdp_announcement = (
        previous_signature == signature and now - last_logged < _DISCOVERY_ERROR_TTL
    )
    if not same_rejection_logged_on_recent_ssdp_announcement:
        not_a_renderer = isinstance(exc, NotARendererError)
        logger.log(
            logging.INFO if not_a_renderer else logging.WARNING,
            "ignoring UPnP device at %s: %s" if not_a_renderer else "failed to init dlna device from %s: %s",
            location_url,
            message,
        )
        last_logged = now
    _discovery_errors[location_url] = (signature, last_logged)
    _discovery_errors.move_to_end(location_url)
    if len(_discovery_errors) > _DISCOVERY_ERROR_LIMIT:
        _discovery_errors.popitem(last=False)


async def on_new_dlna_device(location_url: str) -> None:
    logger.debug("got new dlna device location url %s", location_url)
    if any(known.location_url == location_url for known in devices):
        return
    device = DlnaDevice(location_url)
    try:
        await device.get_data()
    except Exception as exc:
        _log_rejected_device_once_per_ttl(location_url, exc)
        return
    _discovery_errors.pop(location_url, None)
    known = next((existing for existing in devices if existing.uuid == device.uuid), None)
    if known is not None:
        if await _answers_at_its_location(known):
            logger.debug("ignoring second location %s for %s at %s", location_url, known.name, known.location_url)
            return
        logger.info("dlna device %s moved from %s to %s", device.name, known.location_url, location_url)
        await known.remove_self()
    if not await add_device(device):
        logger.debug("dlna device %s was registered concurrently from another location", device.name)
        return
    logger.info("got new dlna device from %s", device.name)
    spawn(device.loop_subscribe(), name=f"dlna sub {device.name}")
    adapter = await adapter_by_device(device)
    settings.mark_device_status(device.uuid, DeviceStatus.ONLINE)
    adapter.start_plex_tv_notify()
    previous_gdm = _gdm_by_uuid.pop(device.uuid, None)
    if previous_gdm is not None:
        previous_gdm.stop()
    gdm = PlexGDM(device)
    gdm.run()
    _gdm_by_uuid[device.uuid] = gdm


_gdm_by_uuid: dict[str, PlexGDM] = {}
_LOCATION_PROBE_TIMEOUT = aiohttp.ClientTimeout(total=3)


async def _answers_at_its_location(device: DlnaDevice) -> bool:
    try:
        async with http_session().get(device.location_url, timeout=_LOCATION_PROBE_TIMEOUT) as response:
            return response.ok
    except (aiohttp.ClientError, TimeoutError):
        return False


dlna_discover = DlnaDiscover(on_new_dlna_device)


def _is_loopback(host: str) -> bool:
    return host.startswith("127.") or host == "0.0.0.0"


async def guess_host_ip(request: Request) -> None:
    if settings.host_ip not in (None, "0.0.0.0"):
        return
    host = request.url.hostname or ""
    if _is_loopback(host):
        host = request.client.host if request.client else ""
        if not host or _is_loopback(host):
            return
    settings.host_ip = host
    logger.info("guessed host ip %s", settings.host_ip)
    for device in [*devices, *list_virtual_devices()]:
        adapter = await adapter_by_device(device)
        spawn(adapter.update_plex_tv_connection(), name=f"plex.tv connection {device.name}")


def apply_stored_audio_settings() -> None:
    stored = settings.datastore.get_audio_settings()
    object.__setattr__(settings, "audio_transcode_threshold_kbps", stored["bitrate_kbps"] or None)
    object.__setattr__(settings, "audio_transcode_max_sample_rate_hz", stored["sample_rate_hz"] or None)
    logger.info(
        "audio settings loaded: bitrate=%s kbps, sample_rate=%s Hz", stored["bitrate_kbps"], stored["sample_rate_hz"]
    )


async def on_startup() -> None:
    apply_log_level(settings.log_level)
    logging.getLogger("uvicorn.access").addFilter(SuppressNoisyHTTPLogsFilter())
    apply_stored_audio_settings()
    timeout = aiohttp.ClientTimeout(total=settings.http_timeout_default, connect=settings.http_timeout_connect)
    open_http_session(timeout)
    ensure_host_ip()
    await dlna_discover.discover()
    spawn(sub_man.start(), name="plex subscriber notify")
    await sub_man.start_cleanup_task()
    await get_device_data()
    await load_virtual_devices()
    global _startup_time
    _startup_time = time.time()


async def on_shutdown() -> None:
    await sub_man.stop_cleanup_task()
    sub_man.stop()
    for gdm in _gdm_by_uuid.values():
        try:
            gdm.stop()
        except Exception:
            logger.debug("Error stopping GDM instance", exc_info=True)
    _gdm_by_uuid.clear()
    stop_tasks = []
    for device in devices:
        adapter = await adapter_by_device(device)
        if adapter.queue is not None:
            stop_tasks.append(adapter.stop())
        stop_tasks.append(device.remove_self())
    for result in await asyncio.gather(*stop_tasks, return_exceptions=True):
        if isinstance(result, Exception):
            logger.warning("error while stopping a device at shutdown: %r", result)
    await cancel_background_tasks()
    await close_http_session()


class SuppressNoisyHTTPLogsFilter(logging.Filter):
    _QUIET_GET_PATHS = {"/api/devices", "/player/timeline/poll", "/health", "/resources"}

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        _, method, target, _, status = args
        request_failed = not isinstance(status, int) or status >= 400
        if request_failed:
            return True
        path = str(target).split("?", 1)[0]
        if method == "GET" and path in self._QUIET_GET_PATHS:
            return False
        return not (method == "NOTIFY" and path.startswith("/dlna/callback/"))
