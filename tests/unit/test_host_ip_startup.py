from collections.abc import Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest
from starlette.datastructures import URL
from starlette.requests import Request

from sonoplay.core import host_ip
from sonoplay.core.host_ip import host_ip_source
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.settings import Settings, settings
from sonoplay.web import lifecycle

type FakeDlnaFactory = Callable[[str], MagicMock]

BRIDGE_IP = "172.21.0.4"
LAN_IP = "192.168.86.30"


class DiscoveryReachedError(Exception):
    pass


@pytest.fixture(autouse=True)
def bridge_with_extra_connection_host(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "host_ip", None)
    monkeypatch.setattr(settings, "extra_connection_hosts", (LAN_IP,))
    host_ip_source.forget()
    yield
    host_ip_source.forget()


@pytest.mark.asyncio
async def test_startup_detects_host_ip_before_discovery_lets_requests_in() -> None:
    host_ip_at_discovery: list[str | None] = []

    async def discover_then_stop_startup() -> None:
        host_ip_at_discovery.append(host_ip_source.current())
        raise DiscoveryReachedError

    with (
        patch.object(host_ip, "probe_routable_host_ip", return_value=BRIDGE_IP),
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
        (None, None, None),
    ],
)
def test_current_host_ip_keeps_configured_ip_and_detects_otherwise(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, detected: str | None, expected: str | None
) -> None:
    monkeypatch.setattr(settings, "host_ip", configured)
    with patch.object(host_ip, "probe_routable_host_ip", return_value=detected):
        assert host_ip_source.current() == expected
    assert settings.host_ip == configured


def test_detected_host_ip_is_kept_without_probing_again() -> None:
    with patch.object(host_ip, "probe_routable_host_ip", return_value=BRIDGE_IP) as probe:
        host_ip_source.current()
        assert host_ip_source.current() == BRIDGE_IP
    assert probe.call_count == 1


@pytest.mark.parametrize(
    ("configured_callback", "detected", "expected"),
    [(None, BRIDGE_IP, BRIDGE_IP), ("nas.lan", BRIDGE_IP, "nas.lan"), (None, None, None), ("nas.lan", None, "nas.lan")],
)
def test_callback_host_prefers_the_configured_host_over_the_host_ip(
    monkeypatch: pytest.MonkeyPatch, configured_callback: str | None, detected: str | None, expected: str | None
) -> None:
    monkeypatch.setattr(settings, "dlna_callback_host", configured_callback)
    with patch.object(host_ip, "probe_routable_host_ip", return_value=detected):
        assert host_ip_source.callback_host() == expected


@pytest.mark.parametrize(
    ("configured", "expected"),
    [("", ()), ("nas.lan, 10.0.0.9,nas.lan", ("nas.lan", "10.0.0.9")), ("bad host,10.0.0.9", ("10.0.0.9",))],
)
def test_extra_connection_hosts_are_parsed_once_and_deduplicated(configured: str, expected: tuple[str, ...]) -> None:
    assert Settings(extra_connection_hosts=configured).extra_connection_hosts == expected


@pytest.mark.parametrize(
    ("field", "configured", "expected"),
    [
        ("product", "  ", "SonoPlay"),
        ("product", "Player", "Player"),
        ("client_model", " ", None),
        ("client_profile", "", None),
        ("pms_address", " ", None),
        ("pms_address", "http://192.168.1.10", None),
        ("pms_address", "192.168.1.10:32400", None),
        ("pms_address", " 192.168.1.10 ", "192.168.1.10"),
        ("dlna_callback_host", "my_nas.lan", "my_nas.lan"),
        ("dlna_callback_host", "nas.example.com.", "nas.example.com."),
        ("dlna_callback_host", "not a host!", None),
        ("dlna_callback_host", " nas.lan ", "nas.lan"),
    ],
)
def test_blank_or_invalid_settings_resolve_to_their_default(field: str, configured: str, expected: str | None) -> None:
    assert getattr(Settings(**{field: configured}), field) == expected


@pytest.mark.parametrize(
    ("configured", "expected"),
    [("10.0.0.5", "10.0.0.5"), (" 10.0.0.5 ", "10.0.0.5"), ("0.0.0.0", None), ("my-host.lan", None), ("", None)],
)
def test_configured_host_ip_must_be_a_specific_ip(configured: str, expected: str | None) -> None:
    assert Settings(host_ip=configured).host_ip == expected


@pytest.mark.parametrize(
    ("url", "client", "expected"),
    [
        ("http://192.168.1.20:32488/", None, "192.168.1.20"),
        ("http://127.0.0.1:32488/", ("192.168.1.30", 5000), "192.168.1.30"),
        ("http://sonoplay.local:32488/", ("192.168.1.31", 5000), "192.168.1.31"),
        ("http://sonoplay.local:32488/", ("127.0.0.1", 5000), None),
        ("http://[::1]:32488/", None, None),
    ],
)
async def test_guess_host_ip_learns_only_a_routable_ip(
    monkeypatch: pytest.MonkeyPatch, url: str, client: tuple[str, int] | None, expected: str | None
) -> None:
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "query_string": b"",
            "headers": [(b"host", URL(url).netloc.encode())],
            "server": (URL(url).hostname, URL(url).port),
            "client": client,
        }
    )
    with patch.object(lifecycle, "list_virtual_devices", return_value=[]), patch.object(lifecycle, "devices", []):
        await lifecycle.guess_host_ip(request)

    with patch.object(host_ip, "probe_routable_host_ip", return_value=None):
        assert host_ip_source.current() == expected
    assert settings.host_ip is None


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
