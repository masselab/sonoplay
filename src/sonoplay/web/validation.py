import re

from fastapi import HTTPException

from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice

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


def is_valid_device_uuid(uuid: str | None) -> bool:
    return uuid is not None and DEVICE_ID_PATTERN.match(uuid) is not None


def require_valid_uuid(uuid: str | None) -> None:
    if not is_valid_device_uuid(uuid):
        raise HTTPException(status_code=400, detail="Invalid UUID format")


async def device_or_404(uuid: str) -> DlnaDevice | VirtualDlnaDevice:
    device = await get_device_by_uuid(uuid)
    if device is None:
        raise HTTPException(404, f"device not found {uuid}")
    return device
