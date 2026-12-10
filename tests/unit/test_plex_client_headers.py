from types import SimpleNamespace

from plex_factories import make_plex_lib, make_plex_server
import pytest

from sonoplay.plex.headers import (
    plex_server_response_headers,
    pms_header,
    subscriber_send_headers,
    unknown_target_response_headers,
)
from sonoplay.plex.plex_lib import PlexLib
from sonoplay.settings import settings

IDENTITY_HEADERS = ("X-Plex-Product", "X-Plex-Device", "X-Plex-Device-Name", "X-Plex-Model", "X-Plex-Platform")
SPEAKER = SimpleNamespace(uuid="dev-1", name="Kitchen", model="Sonos One")


def test_pms_and_request_headers_send_the_same_identity_for_a_device() -> None:
    lib = PlexLib(SPEAKER)
    request = lib.request_headers()
    pms = pms_header(SPEAKER)
    assert {name: request[name] for name in IDENTITY_HEADERS} == {name: pms[name] for name in IDENTITY_HEADERS}
    assert pms["X-Plex-Model"] == pms["X-Plex-Device"] == "Sonos One"
    assert pms["X-Plex-Device-Name"] == "Kitchen"


def test_client_overrides_replace_the_device_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "client_model", "Custom Model")
    monkeypatch.setattr(settings, "client_device", "Custom Device")
    headers = pms_header(SPEAKER)
    assert (headers["X-Plex-Model"], headers["X-Plex-Device"]) == ("Custom Model", "Custom Device")


@pytest.mark.parametrize(("profile", "expected"), [(None, None), ("Generic", "Generic")])
def test_client_profile_header_is_sent_only_when_configured(
    monkeypatch: pytest.MonkeyPatch, profile: str | None, expected: str | None
) -> None:
    monkeypatch.setattr(settings, "client_profile", profile)
    for headers in (pms_header(SPEAKER), plex_server_response_headers(SPEAKER), subscriber_send_headers(SPEAKER)):
        assert headers.get("X-Plex-Client-Profile-Name") == expected


def test_accept_header_is_sent_only_for_json_requests() -> None:
    lib = PlexLib(SPEAKER)
    assert "Accept" not in lib.request_headers()
    assert lib.request_headers(accept_json=True)["Accept"] == "application/json"


@pytest.mark.parametrize(
    ("pms_address", "expected"),
    [(None, "https://192.168.1.50:32400/library"), ("10.0.0.7", "http://10.0.0.7:32400/library")],
)
def test_server_base_url_is_resolved_when_the_server_connects(
    monkeypatch: pytest.MonkeyPatch, pms_address: str | None, expected: str
) -> None:
    monkeypatch.setattr(settings, "pms_address", pms_address)
    lib = make_plex_lib(make_plex_server(protocol="https"))
    monkeypatch.setattr(settings, "pms_address", "ignored-after-connect")
    assert lib.build_url("/library", token=False) == expected


def test_an_unknown_target_gets_the_same_connection_headers_as_a_known_device() -> None:
    known = plex_server_response_headers(SPEAKER)
    unknown = unknown_target_response_headers(SPEAKER.uuid)

    assert unknown == {name: known[name] for name in unknown}
    assert set(unknown) == {"Accept", "Connection", "Accept-Language", "X-Plex-Client-Identifier"}
