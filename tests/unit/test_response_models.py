from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from plex_factories import make_plex_lib, make_plex_server

from sonoplay.core.ids import DeviceId, PinId
from sonoplay.dlna.virtual.devices import GroupLampStatus, VirtualDeviceSummary
from sonoplay.dlna.virtual.store import CapabilitySnapshot, VolumeMeta
from sonoplay.plex.models import PlexTrack
from sonoplay.plex.now_playing import now_playing_track
from sonoplay.plex.pin_login import PlexTvPin
from sonoplay.settings.datastore import DeviceStatus
from sonoplay.web.schemas import (
    AUDIO_SLIDER_PRESETS,
    ApiDeviceEntry,
    ApiDevicesResponse,
    AudioSettingsResponse,
    LinkStatusResponse,
)

TRACK = PlexTrack.model_validate({"key": "/library/metadata/8", "ratingKey": "8", "playQueueItemID": 12})
PIN = PlexTvPin(id=PinId("42"), code="ABCD")


def _summary(ip: str | None, pin: PlexTvPin | None) -> VirtualDeviceSummary:
    return VirtualDeviceSummary(
        uuid=DeviceId("virtual-1"),
        name="Group",
        model="Group (Virtual Group)",
        ip=ip,
        status=GroupLampStatus.DEGRADED,
        status_label="Degraded",
        status_class="lamp-playing",
        members=(),
        member_count=0,
        missing_members=(DeviceId("RINCON_000E58123456"),),
        binded=pin is None,
        link_pin=pin,
        play_count=0,
        play_duration_ms=0,
        current_session_ms=0,
        elapsed_ms=0,
        current_track=None,
        artwork_urls=(),
        plex_client=None,
        capabilities=CapabilitySnapshot(
            services=(), volume=VolumeMeta(min=0, max=100, step=1), model="m", capabilities_hash="h", members=()
        ),
    )


def _entry(pin: PlexTvPin | None) -> ApiDeviceEntry:
    return ApiDeviceEntry(
        uuid=DeviceId("RINCON_000E58123456"),
        name="Kitchen",
        ip="10.0.0.5",
        model="Sonos One",
        binded=pin is None,
        status=DeviceStatus.ONLINE,
        play_count=0,
        play_duration_ms=0,
        current_session_ms=0,
        elapsed_ms=0,
        current_track=None,
        artwork_urls=(),
        plex_client=None,
        link_pin=pin,
    )


def test_now_playing_track_omits_the_web_url_until_a_server_is_known() -> None:
    offline = now_playing_track(TRACK, make_plex_lib()).model_dump(mode="json")
    online = now_playing_track(TRACK, make_plex_lib(make_plex_server())).model_dump(mode="json")

    assert "plex_web_url" not in offline
    assert offline["title"] is None and offline["ratingKey"] == "8" and offline["grandparentKey"] is None
    assert online["plex_web_url"].endswith("/details?key=/library/metadata/8")


def test_virtual_summary_renders_a_missing_ip_and_always_sends_the_pin_keys() -> None:
    unlinked = jsonable_encoder(_summary(None, PIN))
    linked = jsonable_encoder(_summary("10.0.0.2", None))

    assert (unlinked["ip"], unlinked["pin"], unlinked["pin_id"], unlinked["status"]) == (
        "virtual",
        "ABCD",
        "42",
        "degraded",
    )
    assert (linked["ip"], linked["pin"], linked["pin_id"]) == ("10.0.0.2", None, None)
    assert "link_pin" not in unlinked


def test_device_entry_sends_the_pin_only_when_the_device_is_not_linked() -> None:
    assert {"pin", "pin_id", "link_pin"}.isdisjoint(jsonable_encoder(_entry(None)))
    unlinked = jsonable_encoder(_entry(PIN))
    assert (unlinked["pin"], unlinked["pin_id"]) == ("ABCD", "42")


def test_link_status_omits_absent_fields() -> None:
    assert jsonable_encoder(LinkStatusResponse(status="linked", message="ok")) == {"status": "linked", "message": "ok"}
    assert jsonable_encoder(LinkStatusResponse(status="unlinked", pin="ABCD", pin_id=PinId("42"))) == {
        "status": "unlinked",
        "pin": "ABCD",
        "pin_id": "42",
    }


def test_audio_settings_response_carries_the_constant_presets() -> None:
    body = jsonable_encoder(AudioSettingsResponse(bitrate_kbps=None, sample_rate_hz=48000))

    assert body["presets"] == jsonable_encoder(AUDIO_SLIDER_PRESETS)
    assert body["presets"]["bitrate"][0] == {"value": 0, "label": "Disabled", "description": "No bitrate limit"}


def test_routes_serialize_the_models_with_the_same_wire_shape() -> None:
    app = FastAPI()

    @app.get("/devices")
    async def devices() -> ApiDevicesResponse:
        return ApiDevicesResponse(devices=(_entry(None), _entry(PIN)), total_devices=2)

    @app.get("/group")
    async def group() -> VirtualDeviceSummary:
        return _summary(None, None)

    client = TestClient(app)
    linked, unlinked = client.get("/devices").json()["devices"]
    assert "pin" not in linked and unlinked["pin_id"] == "42"
    assert client.get("/group").json()["ip"] == "virtual"
