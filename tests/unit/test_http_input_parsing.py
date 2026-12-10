from datetime import UTC, datetime
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest

from sonoplay.core.ids import (
    DeviceId,
    parse_client_id,
    parse_device_id,
    parse_host_ip,
    parse_location_url,
    parse_routable_host_ip,
)
from sonoplay.core.logging import LogLevel, parse_log_level
from sonoplay.dlna.virtual.registry import RenameVirtualDevice, ReplaceVirtualDeviceMembers
from sonoplay.settings import Settings
from sonoplay.settings.datastore import Onboarding
from sonoplay.web.routes.api import router as api_router
from sonoplay.web.routes.dlna import router as dlna_router
from sonoplay.web.routes.ui import ConfirmPin, LinkCommand, ShowLinkPage, link_command
from sonoplay.web.routes.ui import router as ui_router
from sonoplay.web.schemas import OnboardingStateUpdate, VirtualDeviceCreatePayload, VirtualDeviceUpdatePayload

RINCON = "RINCON_000E58123456789"


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(api_router)
    app.include_router(ui_router)
    app.include_router(dlna_router)
    return TestClient(app)


@pytest.mark.parametrize(
    ("raw", "valid"),
    [(RINCON, True), ("uuid:0f0e0d0c-0b0a-0908-0706-050403020100", True), ("bad id!", False), ("", False)],
)
def test_parse_device_id(raw: str, valid: bool) -> None:
    assert (parse_device_id(raw) == raw) is valid


@pytest.mark.parametrize(
    ("raw", "expected"), [("plexamp", "plexamp"), (" plexamp ", "plexamp"), ("  ", None), (None, None)]
)
def test_parse_client_id(raw: str | None, expected: str | None) -> None:
    assert parse_client_id(raw) == expected


@pytest.mark.parametrize(
    ("raw", "any_ip", "routable_ip"),
    [
        ("192.168.1.2", "192.168.1.2", "192.168.1.2"),
        ("127.0.0.1", "127.0.0.1", None),
        ("0.0.0.0", None, None),
        ("localhost", None, None),
    ],
)
def test_parse_host_ip(raw: str, any_ip: str | None, routable_ip: str | None) -> None:
    assert parse_host_ip(raw) == any_ip
    assert parse_routable_host_ip(raw) == routable_ip


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://192.168.1.9:1400/xml/device_description.xml", "http://192.168.1.9:1400/xml/device_description.xml"),
        ("ftp://192.168.1.9/desc.xml", None),
        ("192.168.1.9:1400/desc.xml", None),
        ("", None),
    ],
)
def test_parse_location_url(raw: str, expected: str | None) -> None:
    assert parse_location_url(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"), [(" debug ", LogLevel.DEBUG), ("ERROR", LogLevel.ERROR), ("loud", LogLevel.INFO)]
)
def test_parse_log_level(raw: str, expected: LogLevel) -> None:
    assert parse_log_level(raw) is expected


def test_settings_parse_env_values_once() -> None:
    parsed = Settings(log_level="warning", location_url="not a url", dlna_callback_host="  ")

    assert parsed.log_level is LogLevel.WARNING
    assert parsed.location_url is None
    assert parsed.dlna_callback_host is None


def test_virtual_device_members_are_deduplicated_in_order() -> None:
    payload = VirtualDeviceCreatePayload(name="Group", member_uuids=[RINCON, "RINCON_000E58AAAAAAAAA", RINCON])

    assert payload.member_uuids == (RINCON, "RINCON_000E58AAAAAAAAA")


@pytest.mark.parametrize(
    ("body", "command"),
    [
        ({"name": "Den"}, RenameVirtualDevice("Den")),
        ({"member_uuids": [RINCON]}, ReplaceVirtualDeviceMembers((RINCON,))),
        ({"name": "Den", "member_uuids": [RINCON]}, ReplaceVirtualDeviceMembers((RINCON,), "Den")),
        ({}, None),
        ({"name": None}, None),
    ],
)
def test_virtual_device_update_payload_becomes_one_command(
    body: dict[str, str | list[str] | None], command: RenameVirtualDevice | ReplaceVirtualDeviceMembers | None
) -> None:
    assert VirtualDeviceUpdatePayload.model_validate(body).command() == command


def test_virtual_device_update_without_changes_is_400(client: TestClient) -> None:
    response = client.put(f"/api/virtual-devices/virtual-{'0' * 8}-0000-0000-0000-{'0' * 12}", json={})

    assert response.status_code == 400
    assert response.json() == {"detail": {"message": "No changes supplied"}}


@pytest.mark.parametrize("method", ["put", "delete"])
def test_virtual_device_path_rejects_a_malformed_id(client: TestClient, method: str) -> None:
    response = client.request(method, "/api/virtual-devices/bad id!", json={"name": "Den"})

    assert response.status_code == 400


def test_onboarding_update_sets_completed_at_only_when_completed() -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)

    stored = Onboarding(steps={"kept": 1})

    def changed(update: OnboardingStateUpdate) -> dict[str, object]:
        return update.applied_to(stored, now).model_dump(exclude_unset=True)

    assert changed(OnboardingStateUpdate(completed=True)) == {
        "steps": {"kept": 1},
        "completed": True,
        "completed_at": now,
    }
    assert changed(OnboardingStateUpdate(completed=False, steps={"a": 1})) == {"completed": False, "steps": {"a": 1}}
    assert changed(OnboardingStateUpdate()) == {"steps": {"kept": 1}}


def test_link_form_rejects_a_pin_id_that_is_not_digits(client: TestClient) -> None:
    with patch("sonoplay.web.validation.get_device_by_uuid", AsyncMock(return_value=MagicMock())):
        response = client.post("/", data={"uuid": RINCON, "pin_id": "12&x=1"})

    assert response.status_code == 422


@pytest.mark.parametrize(("form_pin_id", "command_name"), [("42", "ConfirmPin"), ("", "ShowLinkPage")])
def test_link_form_reads_an_empty_pin_id_as_absent(form_pin_id: str, command_name: str) -> None:
    app = FastAPI()

    @app.post("/")
    async def command_type(command: Annotated[LinkCommand, Depends(link_command)]) -> str:
        return type(command).__name__

    device = MagicMock()
    device.name = "Kitchen"
    with patch("sonoplay.web.validation.get_device_by_uuid", AsyncMock(return_value=device)):
        response = TestClient(app).post("/", data={"uuid": RINCON, "name": "Kitchen", "pin_id": form_pin_id})

    assert response.json() == command_name


def test_link_form_rejects_a_malformed_uuid(client: TestClient) -> None:
    assert client.post("/", data={"uuid": "bad id!"}).status_code == 400


async def test_link_command_confirms_a_pin_and_shows_the_page_without_one() -> None:
    device = MagicMock()
    device.name = "Kitchen"
    with patch("sonoplay.web.validation.get_device_by_uuid", AsyncMock(return_value=device)):
        confirm = await link_command(device_id=DeviceId(RINCON), name="", pin_id="42", relink=False, check_status=False)
        page = await link_command(
            device_id=DeviceId(RINCON), name="Kitchen", pin_id=None, relink=False, check_status=False
        )

    assert confirm == ConfirmPin(device, "42")
    assert page == ShowLinkPage(device)


def test_dlna_callback_rejects_a_malformed_device_id(client: TestClient) -> None:
    assert client.request("NOTIFY", "/dlna/callback/bad id!", content=b"").status_code == 400
