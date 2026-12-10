import logging

from sonoplay.core.ids import DeviceId
from sonoplay.dlna.dlna_device import DlnaDevice, get_physical_device_by_uuid
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.dlna.virtual.registry import get_virtual_device_by_uuid

logger = logging.getLogger(__name__)


async def _virtual_device_or_none_if_unreachable(uuid: DeviceId) -> VirtualDlnaDevice | None:
    try:
        return await get_virtual_device_by_uuid(uuid)
    except Exception:
        return None


async def get_device_by_uuid(uuid: DeviceId) -> DlnaDevice | VirtualDlnaDevice | None:
    device = await get_physical_device_by_uuid(uuid) or await _virtual_device_or_none_if_unreachable(uuid)
    if device is None:
        logger.debug("device uuid not found: %s", uuid)
    return device
