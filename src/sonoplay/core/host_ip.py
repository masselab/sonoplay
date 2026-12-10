import logging
import socket

from starlette.requests import Request

from sonoplay.core.ids import ConnectionHost, HostIp, parse_routable_host_ip
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

ROUTE_PROBE_ADDRESS = ("8.8.8.8", 80)


def probe_routable_host_ip() -> HostIp | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(ROUTE_PROBE_ADDRESS)
            return parse_routable_host_ip(str(probe.getsockname()[0]))
    except OSError:
        return None


def _routable_ip_the_request_reached(request: Request) -> HostIp | None:
    client_host = request.client.host if request.client else ""
    return parse_routable_host_ip(request.url.hostname or "") or parse_routable_host_ip(client_host)


class HostIpSource:
    def __init__(self) -> None:
        self._runtime: HostIp | None = None

    def _known(self) -> HostIp | None:
        return self._runtime if settings.host_ip is None else settings.host_ip

    def detect(self) -> HostIp | None:
        return probe_routable_host_ip()

    def current(self) -> HostIp | None:
        known = self._known()
        if known is not None:
            return known
        detected = self.detect()
        if detected is not None:
            self._runtime = detected
            logger.info("detected local host ip %s", detected)
        return detected

    def learn_from_request(self, request: Request) -> bool:
        if self._known() is not None:
            return False
        learned = _routable_ip_the_request_reached(request)
        if learned is None:
            return False
        self._runtime = learned
        logger.info("guessed host ip %s", learned)
        return True

    def multicast_interface(self) -> HostIp | None:
        current = self.current()
        if current is not None and parse_routable_host_ip(current) is not None:
            return current
        return self.detect()

    def callback_host(self) -> ConnectionHost | None:
        return self.current() if settings.dlna_callback_host is None else settings.dlna_callback_host

    def plex_tv_connection_hosts(self) -> tuple[ConnectionHost, ...]:
        current = self.current()
        if current is None:
            return ()
        return tuple(dict.fromkeys((current, *settings.extra_connection_hosts)))

    def forget(self) -> None:
        self._runtime = None


host_ip_source = HostIpSource()
