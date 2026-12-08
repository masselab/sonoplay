from collections.abc import Callable, Mapping
import logging
import re
from typing import Protocol, TypedDict

from sonoplay.settings import settings
from sonoplay.settings.datastore import JsonValue

logger = logging.getLogger(__name__)


class DeviceQuirksDict(TypedDict):
    ignore_premature_stopped: bool
    wait_for_can_play: bool
    subscription_timeout: int | None
    detect_end_by_elapsed: bool
    control_timeout: float | None


class DeviceQuirksInput(TypedDict, total=False):
    ignore_premature_stopped: bool
    wait_for_can_play: bool
    subscription_timeout: int | None
    detect_end_by_elapsed: bool
    control_timeout: float | None


class QuirkDeviceLike(Protocol):
    @property
    def uuid(self) -> str: ...
    @property
    def manufacturer(self) -> str: ...
    @property
    def model(self) -> str: ...


DEFAULT_QUIRKS: DeviceQuirksDict = {
    "ignore_premature_stopped": True,
    "wait_for_can_play": False,
    "subscription_timeout": None,
    "detect_end_by_elapsed": False,
    "control_timeout": None,
}

ANY_MODEL_PATTERN = r".*"
HEOS_MAX_SUBSCRIPTION_TIMEOUT_SECONDS = 540

SONY_EMITS_STOPPED_RIGHT_AFTER_SET_AV_TRANSPORT_URI_LMS_UPNP_63_GO2TV_43: DeviceQuirksInput = {
    "ignore_premature_stopped": True,
    "wait_for_can_play": True,
}
DENON_HEOS_LIMIT_SUBSCRIPTIONS_TO_NINE_MINUTES_PER_ASYNC_UPNP_CLIENT: DeviceQuirksInput = {
    "subscription_timeout": HEOS_MAX_SUBSCRIPTION_TIMEOUT_SECONDS,
    "ignore_premature_stopped": True,
}
MARANTZ_SHARES_DENON_PARENT_COMPANY_LIMITS: DeviceQuirksInput = {
    "subscription_timeout": HEOS_MAX_SUBSCRIPTION_TIMEOUT_SECONDS,
    "ignore_premature_stopped": True,
}
BOSE_SOUNDTOUCH_NEVER_REPORTS_TRACK_END_PER_LMS_UPNP_USERGUIDE: DeviceQuirksInput = {
    "detect_end_by_elapsed": True,
}

KNOWN_DEVICE_QUIRKS_BY_MANUFACTURER_AND_MODEL_REGEX: dict[tuple[str, str], DeviceQuirksInput] = {
    (r"sony", ANY_MODEL_PATTERN): SONY_EMITS_STOPPED_RIGHT_AFTER_SET_AV_TRANSPORT_URI_LMS_UPNP_63_GO2TV_43,
    (r"denon|heos", ANY_MODEL_PATTERN): DENON_HEOS_LIMIT_SUBSCRIPTIONS_TO_NINE_MINUTES_PER_ASYNC_UPNP_CLIENT,
    (r"marantz", ANY_MODEL_PATTERN): MARANTZ_SHARES_DENON_PARENT_COMPANY_LIMITS,
    (r"bose", r"soundtouch"): BOSE_SOUNDTOUCH_NEVER_REPORTS_TRACK_END_PER_LMS_UPNP_USERGUIDE,
}

SUBSCRIPTION_TIMEOUT_MIN_SECONDS = 60
SUBSCRIPTION_TIMEOUT_MAX_SECONDS = 3600
CONTROL_TIMEOUT_MIN_SECONDS = 1.0
CONTROL_TIMEOUT_MAX_SECONDS = 60.0

_quirks_cache: dict[str, DeviceQuirksDict] = {}


def _matches_case_insensitive_regex(pattern: str, value: str | None) -> bool:
    return isinstance(value, str) and re.search(pattern, value, re.IGNORECASE) is not None


def _get_builtin_quirks(manufacturer: str | None, model: str | None) -> DeviceQuirksInput:
    quirks: DeviceQuirksInput = {}
    for (mfr_pattern, model_pattern), device_quirks in KNOWN_DEVICE_QUIRKS_BY_MANUFACTURER_AND_MODEL_REGEX.items():
        manufacturer_matches = _matches_case_insensitive_regex(mfr_pattern, manufacturer)
        if manufacturer_matches and _matches_case_insensitive_regex(model_pattern, model):
            quirks.update(device_quirks)
    return quirks


def _get_user_quirks(uuid: str) -> Mapping[str, "JsonValue"]:
    data = settings.load_data()
    device_data = data.get(uuid, {})
    if not isinstance(device_data, Mapping):
        return {}
    quirks = device_data.get("quirks", {})
    return quirks if isinstance(quirks, Mapping) else {}


class _UnusableQuirkValueError(ValueError):
    pass


def _clamped[N: (int, float)](
    value: "JsonValue", to_number: Callable[[int | float | str], N], low: N, high: N
) -> N | None:
    if value is None:
        return None
    if not isinstance(value, (int, float, str)):
        raise _UnusableQuirkValueError(value)
    return min(max(to_number(value), low), high)


def _subscription_timeout(value: "JsonValue") -> DeviceQuirksInput:
    return {
        "subscription_timeout": _clamped(value, int, SUBSCRIPTION_TIMEOUT_MIN_SECONDS, SUBSCRIPTION_TIMEOUT_MAX_SECONDS)
    }


def _control_timeout(value: "JsonValue") -> DeviceQuirksInput:
    return {"control_timeout": _clamped(value, float, CONTROL_TIMEOUT_MIN_SECONDS, CONTROL_TIMEOUT_MAX_SECONDS)}


def _ignore_premature_stopped(value: "JsonValue") -> DeviceQuirksInput:
    return {"ignore_premature_stopped": bool(value)}


def _wait_for_can_play(value: "JsonValue") -> DeviceQuirksInput:
    return {"wait_for_can_play": bool(value)}


def _detect_end_by_elapsed(value: "JsonValue") -> DeviceQuirksInput:
    return {"detect_end_by_elapsed": bool(value)}


_QUIRK_VALIDATORS: dict[str, Callable[["JsonValue"], DeviceQuirksInput]] = {
    "ignore_premature_stopped": _ignore_premature_stopped,
    "wait_for_can_play": _wait_for_can_play,
    "subscription_timeout": _subscription_timeout,
    "detect_end_by_elapsed": _detect_end_by_elapsed,
    "control_timeout": _control_timeout,
}


def _validate_quirks(quirks: Mapping[str, "JsonValue"]) -> DeviceQuirksInput:
    validated: DeviceQuirksInput = {}
    for key, value in quirks.items():
        validator = _QUIRK_VALIDATORS.get(key)
        if validator is None:
            logger.warning("Unknown quirk '%s' ignored", key)
            continue
        try:
            validated.update(validator(value))
        except (TypeError, ValueError):
            continue
    return validated


def get_device_quirks(device: QuirkDeviceLike) -> DeviceQuirksDict:
    uuid = device.uuid
    if uuid and uuid in _quirks_cache:
        return _quirks_cache[uuid]

    quirks: DeviceQuirksDict = DEFAULT_QUIRKS.copy()
    quirks.update(_get_builtin_quirks(device.manufacturer, device.model))
    if uuid:
        quirks.update(_validate_quirks(_get_user_quirks(uuid)))
        _quirks_cache[uuid] = quirks

    return quirks


def clear_quirks_cache(uuid: str | None = None) -> None:
    if uuid:
        _quirks_cache.pop(uuid, None)
    else:
        _quirks_cache.clear()
