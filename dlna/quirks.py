from collections.abc import Mapping
import logging
import re
from typing import TYPE_CHECKING, Protocol, TypedDict

if TYPE_CHECKING:
    from settings.datastore import JsonValue

logger = logging.getLogger(__name__)

type QuirkValue = bool | int | float | None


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
    uuid: str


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
    if not isinstance(value, str):
        return False
    try:
        return bool(re.search(pattern, value, re.IGNORECASE))
    except re.error:
        return False


def _get_builtin_quirks(manufacturer: str | None, model: str | None) -> DeviceQuirksInput:
    quirks: DeviceQuirksInput = {}
    for (mfr_pattern, model_pattern), device_quirks in KNOWN_DEVICE_QUIRKS_BY_MANUFACTURER_AND_MODEL_REGEX.items():
        manufacturer_matches = _matches_case_insensitive_regex(mfr_pattern, manufacturer)
        if manufacturer_matches and _matches_case_insensitive_regex(model_pattern, model):
            quirks.update(device_quirks)
    return quirks


def _get_user_quirks(uuid: str) -> Mapping[str, "JsonValue"]:
    from settings import settings
    data = settings.load_data()
    device_data = data.get(uuid, {})
    if not isinstance(device_data, Mapping):
        return {}
    quirks = device_data.get("quirks", {})
    return quirks if isinstance(quirks, Mapping) else {}


def _validate_quirks(quirks: Mapping[str, "JsonValue"] | DeviceQuirksInput) -> DeviceQuirksInput:
    validated: DeviceQuirksInput = {}
    for key, value in quirks.items():
        if key not in DEFAULT_QUIRKS:
            logger.warning("Unknown quirk '%s' ignored", key)
            continue
        if key == "subscription_timeout":
            if value is None:
                validated["subscription_timeout"] = None
            elif isinstance(value, (int, float, str)):
                try:
                    validated["subscription_timeout"] = min(
                        max(int(value), SUBSCRIPTION_TIMEOUT_MIN_SECONDS), SUBSCRIPTION_TIMEOUT_MAX_SECONDS
                    )
                except (TypeError, ValueError):
                    continue
            continue
        if key == "control_timeout":
            if value is None:
                validated["control_timeout"] = None
            elif isinstance(value, (int, float, str)):
                try:
                    validated["control_timeout"] = min(
                        max(float(value), CONTROL_TIMEOUT_MIN_SECONDS), CONTROL_TIMEOUT_MAX_SECONDS
                    )
                except (TypeError, ValueError):
                    continue
            continue
        if key == "ignore_premature_stopped":
            validated["ignore_premature_stopped"] = bool(value)
        elif key == "wait_for_can_play":
            validated["wait_for_can_play"] = bool(value)
        elif key == "detect_end_by_elapsed":
            validated["detect_end_by_elapsed"] = bool(value)
    return validated


def get_device_quirks(device: QuirkDeviceLike) -> DeviceQuirksDict:
    uuid = getattr(device, "uuid", None)
    if isinstance(uuid, str) and uuid and uuid in _quirks_cache:
        return _quirks_cache[uuid]

    quirks: DeviceQuirksDict = DEFAULT_QUIRKS.copy()

    manufacturer = getattr(device, "manufacturer", None)
    model = getattr(device, "model", None)
    builtin = _get_builtin_quirks(
        manufacturer if isinstance(manufacturer, str) else None,
        model if isinstance(model, str) else None,
    )
    quirks.update(_validate_quirks(builtin))

    if isinstance(uuid, str) and uuid:
        user_overrides = _get_user_quirks(uuid)
        quirks.update(_validate_quirks(user_overrides))
        _quirks_cache[uuid] = quirks

    return quirks


def clear_quirks_cache(uuid: str | None = None) -> None:
    if uuid:
        _quirks_cache.pop(uuid, None)
    else:
        _quirks_cache.clear()


def set_device_quirk(uuid: str, quirk: str, value: QuirkValue) -> None:
    from settings import settings
    if quirk not in DEFAULT_QUIRKS:
        raise ValueError(f"Unknown quirk: {quirk}")

    data = settings.load_data()
    device_data = data.get(uuid, {})
    raw_quirks = device_data.get("quirks")
    quirks: dict[str, JsonValue] = (
        {k: v for k, v in raw_quirks.items()}
        if isinstance(raw_quirks, Mapping)
        else {}
    )
    quirks[quirk] = value
    device_data["quirks"] = quirks
    data[uuid] = device_data
    settings.save_data(data)
    clear_quirks_cache(uuid)
