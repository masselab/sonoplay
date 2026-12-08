from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest

from sonoplay.dlna import discover
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.settings import settings
from sonoplay.web import lifecycle

type FakeDlnaFactory = Callable[[str], MagicMock]

BRIDGE_IP = "172.21.0.4"
LAN_IP = "192.168.86.30"


class DiscoveryReachedError(Exception):
    pass


@pytest.fixture(autouse=True)
def bridge_with_extra_connection_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "host_ip", None)
    monkeypatch.setattr(settings, "extra_connection_host", LAN_IP)


@pytest.mark.asyncio
async def test_startup_detects_host_ip_before_discovery_lets_requests_in() -> None:
    host_ip_at_discovery: list[str | None] = []

    async def discover_then_stop_startup() -> None:
        host_ip_at_discovery.append(settings.host_ip)
        raise DiscoveryReachedError

    with (
        patch.object(discover, "guess_local_ip", return_value=BRIDGE_IP),
        patch.object(lifecycle.dlna_discover, "discover", side_effect=discover_then_stop_startup),
        patch.object(lifecycle, "apply_stored_audio_settings"),
        patch.object(lifecycle, "open_http_session"),
        pytest.raises(DiscoveryReachedError),
    ):
        await lifecycle.on_startup()

    assert host_ip_at_discovery == [BRIDGE_IP]


@pytest.mark.parametrize(
    ("configured", "detected", "expected"),
    [
        (None, BRIDGE_IP, BRIDGE_IP),
        ("10.0.0.5", BRIDGE_IP, "10.0.0.5"),
        (None, "0.0.0.0", None),
        ("0.0.0.0", "0.0.0.0", None),
    ],
)
def test_ensure_host_ip_keeps_configured_ip_and_detects_otherwise(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, detected: str, expected: str | None
) -> None:
    monkeypatch.setattr(settings, "host_ip", configured)
    with patch.object(discover, "guess_local_ip", return_value=detected):
        assert discover.ensure_host_ip() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_ip", "expected_uris"),
    [
        (BRIDGE_IP, [f"http://{BRIDGE_IP}:32488", f"http://{LAN_IP}:32488"]),
        (LAN_IP, [f"http://{LAN_IP}:32488"]),
    ],
)
async def test_plex_tv_connection_lists_each_uri_once(
    monkeypatch: pytest.MonkeyPatch,
    make_fake_dlna: FakeDlnaFactory,
    uninitialized_adapter: PlexDlnaAdapter,
    host_ip: str,
    expected_uris: list[str],
) -> None:
    monkeypatch.setattr(settings, "host_ip", host_ip)
    monkeypatch.setattr(settings, "http_port", 32488)
    adapter = uninitialized_adapter
    adapter.dlna = make_fake_dlna("dev-1")
    adapter.plex_bind_token = "token"
    session = MagicMock()
    session.put.return_value.__aenter__.return_value.ok = True

    with (
        patch("sonoplay.plex.adapters.http_session", return_value=session),
        patch("sonoplay.plex.adapters.pms_header", return_value={}),
    ):
        await adapter.update_plex_tv_connection()

    assert [uri for _, uri in session.put.call_args.kwargs["data"]] == expected_uris
