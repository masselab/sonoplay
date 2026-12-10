from dataclasses import dataclass
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from pydantic import StringConstraints

from sonoplay.core.http import http_session
from sonoplay.core.ids import PIN_ID_PATTERN, PinId
from sonoplay.dlna.dlna_device import (
    DlnaDevice,
    devices,
)
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.dlna.virtual.registry import (
    list_virtual_devices,
)
from sonoplay.plex import pin_login
from sonoplay.plex.adapters import PlexDlnaAdapter, adapter_by_device
from sonoplay.settings import settings
from sonoplay.web.lifecycle import guess_host_ip
from sonoplay.web.schemas import DisconnectResponse, PlexStatusResponse
from sonoplay.web.templating import templates
from sonoplay.web.validation import Device, device_for_raw_id

router = APIRouter()

logger = logging.getLogger(__name__)


PLEX_TV_TOKEN_REVOKED_STATUSES = (401, 403, 404)


def _assumed_linked_unverified() -> dict[str, str]:
    return {"status": "linked", "message": "Device appears linked (unable to verify with plex.tv)"}


@router.get("/api/plex-status")
async def plex_status() -> PlexStatusResponse:
    for d in devices:
        adapter = await adapter_by_device(d)
        if adapter.plex_bind_token is not None:
            return PlexStatusResponse(connected=True)

    return PlexStatusResponse(
        connected=any(settings.get_token_for_uuid(vd.uuid) is not None for vd in list_virtual_devices())
    )


def _set_plex_token(adapter: PlexDlnaAdapter, token: str | None) -> None:
    settings.set_token_for_uuid(adapter.dlna.uuid, token)
    adapter.plex_bind_token = token
    pin_login.clear_pin_cache(adapter.dlna.uuid)


@router.post("/api/plex-disconnect")
async def api_plex_disconnect() -> DisconnectResponse:
    unlinked = 0
    for d in devices:
        adapter = await adapter_by_device(d)
        if adapter.plex_bind_token is not None:
            _set_plex_token(adapter, None)
            unlinked += 1
            logger.info("Device unlinked from Plex: %s (%s)", d.name, d.uuid)
    for vd in list_virtual_devices():
        if settings.get_token_for_uuid(vd.uuid) is not None:
            settings.set_token_for_uuid(vd.uuid, None)
            pin_login.clear_pin_cache(vd.uuid)
            adapter = await adapter_by_device(vd)
            adapter.plex_bind_token = None
            unlinked += 1
            logger.info("Virtual device unlinked from Plex: %s (%s)", vd.name, vd.uuid)
    return DisconnectResponse(success=True, devices_unlinked=unlinked)


async def _page(request: Request, template: str, active_page: str) -> Response:
    await guess_host_ip(request)
    return templates.TemplateResponse(
        request, template, {"onboarding_enabled": settings.enable_onboarding_wizard, "active_page": active_page}
    )


@router.get("/")
async def link_page(request: Request) -> Response:
    return await _page(request, "discovered_devices.html", "devices")


@router.get("/virtual-devices")
async def virtual_devices_page(request: Request) -> Response:
    return await _page(request, "virtual_devices.html", "groups")


async def _verify_link_with_plex_tv(
    device: DlnaDevice | VirtualDlnaDevice,
    adapter: PlexDlnaAdapter,
) -> dict[str, str] | None:
    if not adapter.plex_bind_token:
        return None
    try:
        async with http_session().get(
            f"https://plex.tv/devices/{device.uuid}", headers={"X-Plex-Token": adapter.plex_bind_token}
        ) as response:
            if response.status == 200:
                return {"status": "linked", "message": "Device is currently linked"}
            if response.status in PLEX_TV_TOKEN_REVOKED_STATUSES:
                _set_plex_token(adapter, None)
                return None
            return _assumed_linked_unverified()
    except Exception as e:
        logger.warning("Error verifying device link with plex.tv: %s", e)
        return _assumed_linked_unverified()


async def _store_plex_token(adapter: PlexDlnaAdapter, token: str | None) -> None:
    _set_plex_token(adapter, token)
    await adapter.update_plex_tv_connection()


@dataclass(frozen=True)
class CheckLinkStatus:
    device: Device


@dataclass(frozen=True)
class Relink:
    device: Device


@dataclass(frozen=True)
class ConfirmPin:
    device: Device
    pin_id: PinId


@dataclass(frozen=True)
class Rename:
    device: Device
    name: str


@dataclass(frozen=True)
class ShowLinkPage:
    device: Device


type LinkCommand = CheckLinkStatus | Relink | ConfirmPin | Rename | ShowLinkPage


async def link_command(
    uuid: Annotated[str, Form()],
    name: Annotated[str, Form(), StringConstraints(strip_whitespace=True)] = "",
    pin_id: Annotated[PinId | None, Form(pattern=PIN_ID_PATTERN)] = None,
    relink: Annotated[bool, Form()] = False,
    check_status: Annotated[bool, Form()] = False,
) -> LinkCommand:
    device = await device_for_raw_id(uuid)
    if check_status:
        return CheckLinkStatus(device)
    if relink:
        return Relink(device)
    if pin_id is not None:
        return ConfirmPin(device, pin_id)
    if name and name != device.name:
        return Rename(device, name)
    return ShowLinkPage(device)


async def _not_linked_with_new_pin(device: Device) -> dict[str, str]:
    pin, new_pin_id = await pin_login.get_pin(device)
    return {"status": "not_linked", "pin": pin, "pin_id": new_pin_id, "message": "Device is not linked"}


@router.post("/", response_model=None)
async def link_device(
    request: Request, command: Annotated[LinkCommand, Depends(link_command)]
) -> dict[str, str] | Response:
    adapter = await adapter_by_device(command.device)
    match command:
        case CheckLinkStatus(device=device):
            link_status = await _verify_link_with_plex_tv(device, adapter)
            return link_status if link_status is not None else await _not_linked_with_new_pin(device)
        case Relink(device=device):
            await _store_plex_token(adapter, None)
            pin, new_pin_id = await pin_login.get_pin(device)
            logger.info("Device unlinked from Plex: %s (%s)", device.name, device.uuid)
            return {"status": "unlinked", "pin": pin, "pin_id": new_pin_id}
        case ConfirmPin(device=device, pin_id=pin_id):
            token = await pin_login.check_pin(pin_id, device)
            if token:
                await _store_plex_token(adapter, token)
                logger.info("Device linked to Plex: %s (%s)", device.name, device.uuid)
                return {"status": "linked", "message": "Device successfully linked"}
            pin, _ = await pin_login.get_pin(device)
            return {
                "status": "not_linked",
                "pin": pin,
                "pin_id": pin_id,
                "message": "Device not yet authenticated at plex.tv/link",
            }
        case Rename(device=device, name=name):
            device.name = name
            settings.save_dlna_name_alias(device.uuid, name)
            await adapter.update_plex_tv_connection()
            return await link_page(request)
        case ShowLinkPage():
            return await link_page(request)
