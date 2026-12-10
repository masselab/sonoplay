from dataclasses import dataclass
import logging
import re
from typing import Protocol

from sonoplay.core.ids import DeviceId
from sonoplay.settings import settings
from sonoplay.settings.datastore import QuirkOverrides

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeviceQuirks:
    ignore_premature_stopped: bool
    wait_for_can_play: bool
    detect_end_by_elapsed: bool
    subscription_timeout: int
    control_timeout: float


class QuirkDeviceLike(Protocol):
    @property
    def uuid(self) -> DeviceId: ...
    @property
    def manufacturer(self) -> str: ...
    @property
    def model(self) -> str: ...


ANY_MODEL_PATTERN = r".*"
HEOS_MAX_SUBSCRIPTION_TIMEOUT_SECONDS = 540
SUBSCRIPTION_TIMEOUT_MIN_SECONDS = 60
SUBSCRIPTION_TIMEOUT_MAX_SECONDS = 3600
CONTROL_TIMEOUT_MIN_SECONDS = 1.0
CONTROL_TIMEOUT_MAX_SECONDS = 60.0

SONY_EMITS_STOPPED_RIGHT_AFTER_SET_AV_TRANSPORT_URI_LMS_UPNP_63_GO2TV_43 = QuirkOverrides(
    ignore_premature_stopped=True, wait_for_can_play=True
)
DENON_HEOS_LIMIT_SUBSCRIPTIONS_TO_NINE_MINUTES_PER_ASYNC_UPNP_CLIENT = QuirkOverrides(
    subscription_timeout=HEOS_MAX_SUBSCRIPTION_TIMEOUT_SECONDS, ignore_premature_stopped=True
)
MARANTZ_SHARES_DENON_PARENT_COMPANY_LIMITS = QuirkOverrides(
    subscription_timeout=HEOS_MAX_SUBSCRIPTION_TIMEOUT_SECONDS, ignore_premature_stopped=True
)
BOSE_SOUNDTOUCH_NEVER_REPORTS_TRACK_END_PER_LMS_UPNP_USERGUIDE = QuirkOverrides(detect_end_by_elapsed=True)

KNOWN_DEVICE_QUIRKS_BY_MANUFACTURER_AND_MODEL_REGEX: dict[tuple[str, str], QuirkOverrides] = {
    (r"sony", ANY_MODEL_PATTERN): SONY_EMITS_STOPPED_RIGHT_AFTER_SET_AV_TRANSPORT_URI_LMS_UPNP_63_GO2TV_43,
    (r"denon|heos", ANY_MODEL_PATTERN): DENON_HEOS_LIMIT_SUBSCRIPTIONS_TO_NINE_MINUTES_PER_ASYNC_UPNP_CLIENT,
    (r"marantz", ANY_MODEL_PATTERN): MARANTZ_SHARES_DENON_PARENT_COMPANY_LIMITS,
    (r"bose", r"soundtouch"): BOSE_SOUNDTOUCH_NEVER_REPORTS_TRACK_END_PER_LMS_UPNP_USERGUIDE,
}

_quirks_cache: dict[DeviceId, DeviceQuirks] = {}


def _matches_case_insensitive_regex(pattern: str, value: str) -> bool:
    return re.search(pattern, value, re.IGNORECASE) is not None


def _builtin_quirks(manufacturer: str, model: str) -> list[QuirkOverrides]:
    return [
        device_quirks
        for (mfr_pattern, model_pattern), device_quirks in KNOWN_DEVICE_QUIRKS_BY_MANUFACTURER_AND_MODEL_REGEX.items()
        if _matches_case_insensitive_regex(mfr_pattern, manufacturer)
        and _matches_case_insensitive_regex(model_pattern, model)
    ]


def _subscription_timeout(overridden: int | None) -> int:
    if overridden is None:
        return settings.dlna_subscribe_timeout
    return min(max(overridden, SUBSCRIPTION_TIMEOUT_MIN_SECONDS), SUBSCRIPTION_TIMEOUT_MAX_SECONDS)


def _control_timeout(overridden: float | None) -> float:
    if overridden is None:
        return settings.http_timeout_dlna
    return min(max(float(overridden), CONTROL_TIMEOUT_MIN_SECONDS), CONTROL_TIMEOUT_MAX_SECONDS)


def _resolve_quirks(device: QuirkDeviceLike) -> DeviceQuirks:
    user_quirks = settings.device_record(device.uuid).quirks
    for key in sorted(user_quirks.unknown_keys()):
        logger.warning("Unknown quirk '%s' ignored", key)
    merged = QuirkOverrides()
    for layer in [*_builtin_quirks(device.manufacturer, device.model), user_quirks]:
        merged = layer.layered_over(merged)
    return DeviceQuirks(
        ignore_premature_stopped=merged.ignore_premature_stopped,
        wait_for_can_play=merged.wait_for_can_play,
        detect_end_by_elapsed=merged.detect_end_by_elapsed,
        subscription_timeout=_subscription_timeout(merged.subscription_timeout),
        control_timeout=_control_timeout(merged.control_timeout),
    )


def get_device_quirks(device: QuirkDeviceLike) -> DeviceQuirks:
    if device.uuid not in _quirks_cache:
        _quirks_cache[device.uuid] = _resolve_quirks(device)
    return _quirks_cache[device.uuid]
