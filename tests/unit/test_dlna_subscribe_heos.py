from collections.abc import Iterator
from unittest.mock import patch

import aiohttp
from dotmap import DotMap
import pytest

from sonoplay.core import http
from sonoplay.dlna.dlna_device import UPNP_AVT_SERVICE_TYPE, DlnaDevice, DlnaDeviceService
from sonoplay.dlna.quirks import _quirks_cache
from sonoplay.settings import settings

HEOS_SUBSCRIPTION_TIMEOUT_HEADER = "Second-540"


class _FakeResponse:
    def __init__(self, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.ok = 200 <= status < 300
        self.headers: dict[str, str] = headers or {}

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object | None,
    ) -> None:
        return None


class _RecordedRequest:
    def __init__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: aiohttp.ClientTimeout | None,
    ) -> None:
        self.method = method
        self.url = url
        self.headers = headers
        self.timeout = timeout


class _FakeHttp:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[_RecordedRequest] = []

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> _FakeResponse:
        self.requests.append(
            _RecordedRequest(
                method=method,
                url=url,
                headers=dict(headers or {}),
                timeout=timeout,
            )
        )
        if not self._responses:
            raise AssertionError("Unexpected extra HTTP request")
        return self._responses.pop(0)


@pytest.fixture(autouse=True)
def _isolated_quirks_and_host(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _quirks_cache.clear()
    monkeypatch.setattr(settings, "host_ip", "192.168.1.10")
    yield
    _quirks_cache.clear()


def _install_fake_http(monkeypatch: pytest.MonkeyPatch, responses: list[_FakeResponse]) -> _FakeHttp:
    fake_http = _FakeHttp(responses)
    monkeypatch.setattr(http, "_session", fake_http)
    return fake_http


def _make_heos_device(uuid: str) -> tuple[DlnaDevice, DlnaDeviceService]:
    device = DlnaDevice("http://192.168.1.50:60006/upnp/desc/aios_device/aios_device.xml")
    device.uuid = uuid
    device.name = "Denon Home 150"
    device.manufacturer = "Denon"
    device.model = "Denon Home 150"
    device.info = DotMap()
    service = DlnaDeviceService(
        {
            "serviceType": UPNP_AVT_SERVICE_TYPE,
            "controlURL": "/upnp/control/AiosServicesDMR",
            "eventSubURL": "/upnp/event/AiosServicesDMR",
            "SCPDURL": "/upnp/scpd/AiosServicesDMR.xml",
        },
        device,
    )
    device.services[UPNP_AVT_SERVICE_TYPE] = service
    return device, service


@pytest.mark.asyncio
async def test_heos_uses_540s_subscription_timeout_and_passes_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device, _ = _make_heos_device("uuid:heos-540s")
    fake_http = _install_fake_http(monkeypatch, [_FakeResponse(200, {"SID": "uuid:sub-1"})])

    result = await device.subscribe()

    assert result is True
    assert len(fake_http.requests) == 1
    req = fake_http.requests[0]
    assert req.method == "SUBSCRIBE"
    assert req.headers["Timeout"] == HEOS_SUBSCRIPTION_TIMEOUT_HEADER
    assert req.headers["NT"] == "upnp:event"
    assert "Callback" in req.headers
    assert req.timeout == aiohttp.ClientTimeout(total=settings.http_timeout_dlna)


@pytest.mark.asyncio
async def test_loop_subscribe_renewals_not_skipped_by_jitter_and_sleep_half_quirk_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device, service = _make_heos_device("uuid:heos-loop-jitter")
    fake_http = _install_fake_http(
        monkeypatch,
        [
            _FakeResponse(200, {"SID": "uuid:sub-initial"}),
            _FakeResponse(200, {"SID": "uuid:sub-initial"}),
        ],
    )

    sleep_durations: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_durations.append(seconds)
        if len(sleep_durations) >= 2:
            device.stop_subscribe()

    with patch("sonoplay.dlna.dlna_device.asyncio.sleep", side_effect=fake_sleep):
        await device.loop_subscribe()

    assert len(fake_http.requests) == 2
    assert sleep_durations == [270, 270]
    assert fake_http.requests[0].headers["Timeout"] == HEOS_SUBSCRIPTION_TIMEOUT_HEADER
    assert fake_http.requests[1].headers["Timeout"] == HEOS_SUBSCRIPTION_TIMEOUT_HEADER
    assert service.sid is None


@pytest.mark.asyncio
async def test_sid_capture_renewal_and_412_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    device, service = _make_heos_device("uuid:heos-sid-412")
    fake_http = _install_fake_http(
        monkeypatch,
        [
            _FakeResponse(200, {"SID": "uuid:sid-1"}),
            _FakeResponse(200, {"SID": "uuid:sid-1"}),
            _FakeResponse(412, {}),
            _FakeResponse(200, {"SID": "uuid:sid-2"}),
        ],
    )
    initial_subscribe, sid_renewal, rejected_renewal, fresh_subscribe_after_412 = range(4)

    assert await device.subscribe(force=True) is True
    assert service.sid == "uuid:sid-1"
    assert fake_http.requests[initial_subscribe].headers["NT"] == "upnp:event"
    assert "Callback" in fake_http.requests[initial_subscribe].headers
    assert "SID" not in fake_http.requests[initial_subscribe].headers

    assert await device.subscribe(force=True) is True
    assert service.sid == "uuid:sid-1"
    assert fake_http.requests[sid_renewal].headers["SID"] == "uuid:sid-1"
    assert fake_http.requests[sid_renewal].headers["Timeout"] == HEOS_SUBSCRIPTION_TIMEOUT_HEADER
    assert "NT" not in fake_http.requests[sid_renewal].headers
    assert "Callback" not in fake_http.requests[sid_renewal].headers

    assert await device.subscribe(force=True) is True
    assert service.sid == "uuid:sid-2"
    assert fake_http.requests[rejected_renewal].headers["SID"] == "uuid:sid-1"
    assert fake_http.requests[fresh_subscribe_after_412].headers["NT"] == "upnp:event"
    assert "Callback" in fake_http.requests[fresh_subscribe_after_412].headers
    assert "SID" not in fake_http.requests[fresh_subscribe_after_412].headers
    assert fake_http.requests[fresh_subscribe_after_412].timeout == aiohttp.ClientTimeout(
        total=settings.http_timeout_dlna
    )
