import asyncio
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from html import escape as xml_escape
import logging
import re
import time
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import ClientConnectionError, ClientConnectorError

from sonoplay.core.http import http_session
from sonoplay.core.tasks import spawn_on
from sonoplay.dlna.device_events import announce_device_disconnected
from sonoplay.dlna.discover import ensure_host_ip
from sonoplay.dlna.quirks import get_device_quirks
from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo, mute_from_soap, volume_from_soap
from sonoplay.dlna.xml import (
    UPNP_AVT_SERVICE_TYPE,
    UPNP_RC_SERVICE_TYPE,
    XmlElement,
    XmlValue,
    element,
    elements,
    escape_bare_ampersands,
    extract_value,
    parse_xml,
    text,
)
from sonoplay.plex.adapters import adapters, remove_adapter
from sonoplay.settings import settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)

PAYLOAD_FMT = (
    '<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:{action} xmlns:u="{urn}">'
    "{fields}</u:{action}></s:Body></s:Envelope>"
)


DEFAULT_ACTION_DATA: dict[str, str | int] = {
    "InstanceID": 0,
    "Channel": "Master",
    "CurrentURIMetaData": "",
    "NextURIMetaData": "",
    "Unit": "REL_TIME",
    "Speed": 1,
}

type ActionFieldValue = str | int | float | bool | None


class _SubscribeToken:
    pass


ERROR_COUNT_TO_REMOVE = 20
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 0.5
WAIT_FOR_CAN_PLAY_POLL_INTERVAL_SECONDS = 0.25
SUBSCRIBE_RETRY_AFTER_CONNECTION_ERROR_SECONDS = 15
SUBSCRIBE_RETRY_AFTER_ERROR_SECONDS = 10


class NotARendererError(Exception):
    pass


class ServerErrorException(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status}: {(body or '')[:100]}")


_ILLEGAL_XML_1_0_CHARS_PER_SPEC_SECTION_2_2_AND_SOCO_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufdd0-\ufdef\ufffe\uffff]"
)
_FIRST_ELEMENT_OPENING_RE = re.compile(r"(<\w+)(\s)")
DLNA_DEVICE_NAMESPACE = "urn:schemas-dlna-org:device-1-0"
BELKIN_WEMO_NONSTANDARD_DEVICE_NAMESPACE = "urn:Belkin:device-1-0"
UPNP_DEVICE_NAMESPACE = "urn:schemas-upnp-org:device-1-0"
ROOT_CLOSING_TAGS = ("</s:Envelope>", "</root>")
SERVICE_TYPE_BY_LOWERCASE_PREFIX = {
    "urn:schemas-upnp-org:service:avtransport:": UPNP_AVT_SERVICE_TYPE,
    "urn:schemas-upnp-org:service:renderingcontrol:": UPNP_RC_SERVICE_TYPE,
}
RETRYABLE_CONTROL_ERRORS = (TimeoutError, ClientConnectionError)


def _strip_http_headers_prepended_by_windows_upnp(xml: str) -> str:
    xml_start = xml.find("<?xml")
    if xml_start > 0:
        return xml[xml_start:]
    return xml


def _strip_illegal_xml_chars_sent_by_sonos_and_others(xml: str) -> str:
    return _ILLEGAL_XML_1_0_CHARS_PER_SPEC_SECTION_2_2_AND_SOCO_RE.sub("", xml)


def _fix_oppo_ampersand_envelope_prefix(xml: str) -> str:
    xml = xml.replace("xmlns:&=", "xmlns:s=")
    xml = xml.replace("<&", "<s:")
    return xml.replace("</&", "</s:")


def _declare_dlna_namespace_if_used_but_missing(xml: str) -> str:
    if "dlna:" in xml and "xmlns:dlna" not in xml:
        return _FIRST_ELEMENT_OPENING_RE.sub(rf'\1 xmlns:dlna="{DLNA_DEVICE_NAMESPACE}"\2', xml, count=1)
    return xml


def _replace_belkin_wemo_nonstandard_namespace(xml: str) -> str:
    return xml.replace(BELKIN_WEMO_NONSTANDARD_DEVICE_NAMESPACE, UPNP_DEVICE_NAMESPACE)


def _truncate_garbage_after_root_closing_tag(xml: str) -> str:
    for closing_tag in ROOT_CLOSING_TAGS:
        idx = xml.find(closing_tag)
        if idx != -1:
            end_idx = idx + len(closing_tag)
            if end_idx < len(xml):
                xml = xml[:end_idx]
            break
    return xml


def _escape_bare_ampersands_left_by_yamaha_once_oppo_prefix_is_fixed(xml: str) -> str:
    return escape_bare_ampersands(xml)


def sanitize_soap_response(xml: str) -> str:
    if not xml:
        return xml
    xml = _strip_http_headers_prepended_by_windows_upnp(xml)
    xml = _strip_illegal_xml_chars_sent_by_sonos_and_others(xml)
    xml = _fix_oppo_ampersand_envelope_prefix(xml)
    xml = _declare_dlna_namespace_if_used_but_missing(xml)
    xml = _replace_belkin_wemo_nonstandard_namespace(xml)
    xml = _truncate_garbage_after_root_closing_tag(xml)
    return _escape_bare_ampersands_left_by_yamaha_once_oppo_prefix_is_fixed(xml)


devices: list["DlnaDevice"] = []
devices_lock = asyncio.Lock()


async def add_device(device: "DlnaDevice") -> bool:
    async with devices_lock:
        for existing in devices:
            if existing.uuid == device.uuid:
                return False
        devices.append(device)
        return True


async def remove_device(uuid: str) -> bool:
    async with devices_lock:
        for i, device in enumerate(devices):
            if device.uuid == uuid:
                devices.pop(i)
                return True
        return False


def as_text(value: XmlValue, default: str | int | float | bool = "") -> str:
    extracted = extract_value(value)
    return extracted if extracted is not None else str(default)


def normalized_service_type(service_type: str) -> str:
    lowered = service_type.lower()
    for prefix, normalized in SERVICE_TYPE_BY_LOWERCASE_PREFIX.items():
        if lowered.startswith(prefix):
            return normalized
    return service_type


def device_tree(device_section: XmlElement) -> Iterator[XmlElement]:
    yield device_section
    for child in elements(device_section.get("deviceList"), "device"):
        yield from device_tree(child)


def describe_control_failure(error: Exception) -> str:
    if isinstance(error, ServerErrorException):
        return f"server error {error.status}"
    kind = "timeout" if isinstance(error, TimeoutError) else "connection error"
    return f"{kind}: {error}"


class DlnaDeviceService:
    def __init__(self, service_dict: Mapping[str, XmlValue], device: "DlnaDevice") -> None:
        self.service_type = as_text(service_dict.get("serviceType"))
        control_url = as_text(service_dict.get("controlURL"))
        event_url = as_text(service_dict.get("eventSubURL"))
        spec_url = as_text(service_dict.get("SCPDURL"))
        self.control_url = urljoin(device.location_url, control_url)
        self.event_url = urljoin(device.location_url, event_url)
        self.spec_url = urljoin(device.location_url, spec_url)
        self.urn = self.service_type
        self.device = device
        self.subscribed = False
        self.subscribe_loop_token: _SubscribeToken | None = None
        self._spec_info: XmlElement | None = None
        self.next_subscribe_call_time: datetime | None = None
        self._subscription_expiry: datetime | None = None
        self._resubscribe_margin_seconds = 30
        self.sid: str | None = None
        self._last_errors: dict[str, str] = {}
        self._subscribe_failing = False

    def payload_from_template(self, action: str, data: Mapping[str, ActionFieldValue]) -> str:
        fields = ""
        for tag, value in data.items():
            escaped_value = xml_escape("" if value is None else str(value))
            fields += f"<{tag}>{escaped_value}</{tag}>"
        payload = PAYLOAD_FMT.format(action=action, urn=self.urn, fields=fields)
        return payload

    def _handled_as_upnp_soap_fault(self, response_text: str, action: str) -> bool:
        if not response_text or not response_text.strip():
            return False

        try:
            sanitized = sanitize_soap_response(response_text)
            info = parse_xml(sanitized)

            fault = element(info, "Envelope", "Body", "Fault")
            if fault:
                error_code = text(fault, "detail", "UPnPError", "errorCode")
                error_desc = text(fault, "detail", "UPnPError", "errorDescription")
                faultstring = text(fault, "faultstring")

                if error_desc or error_code:
                    message = f"UPnP error {error_code}: {error_desc}"
                elif faultstring:
                    message = f"SOAP Fault: {faultstring}"
                else:
                    message = "SOAP Fault (no details)"
                same_error_as_previous_poll = self._last_errors.get(action) == message
                self._last_errors[action] = message
                logger.log(
                    logging.DEBUG if same_error_as_previous_poll else logging.WARNING,
                    "dlna %s %s %s",
                    self.device.name,
                    action,
                    message,
                )

                return True
        except Exception as e:
            logger.debug("dlna %s %s HTTP 500 not parseable as SOAP Fault: %s", self.device.name, action, str(e))

        return False

    async def control(
        self,
        action: str,
        data: Mapping[str, ActionFieldValue],
        client: aiohttp.ClientSession | None = None,
    ) -> XmlElement | None:
        if client is None:
            client = http_session()
        payload = await self._payload_with_spec_defaults(action, data, client)
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return await self._post_control(action, payload, client)
            except (*RETRYABLE_CONTROL_ERRORS, ServerErrorException) as e:
                if attempt == MAX_RETRIES:
                    self._give_up_control(action, e)
                    raise
                logger.debug(
                    "dlna %s %s %s (attempt %d/%d), retrying",
                    self.device.name,
                    action,
                    describe_control_failure(e),
                    attempt,
                    MAX_RETRIES,
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
            except Exception as e:
                logger.error(
                    "dlna %s %s control error %s: %s",
                    self.device.name,
                    action,
                    e.__class__.__name__,
                    str(e),
                    exc_info="different loop" in str(e),
                )
                raise
        return None

    async def _payload_with_spec_defaults(
        self, action: str, data: Mapping[str, ActionFieldValue], client: aiohttp.ClientSession
    ) -> str:
        action_spec = await self.get_action_spec(action, client=client)
        if action_spec is None:
            raise Exception(f"No such action {action}, {self.service_type}")
        payload_data: dict[str, ActionFieldValue] = dict(data)
        for argument in elements(element(action_spec, "argumentList"), "argument"):
            arg_name = as_text(argument.get("name"))
            if arg_name in DEFAULT_ACTION_DATA:
                payload_data.setdefault(arg_name, DEFAULT_ACTION_DATA[arg_name])
        return self.payload_from_template(action, payload_data)

    async def _post_control(self, action: str, payload: str, client: aiohttp.ClientSession) -> XmlElement | None:
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{self.urn}#{action}"',
            "User-Agent": "SonoPlay/1.0",
        }
        async with client.post(
            self.control_url,
            data=payload.encode("utf8"),
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=settings.http_timeout_dlna),
        ) as response:
            if response.ok:
                self.device.repeat_error_count = 0
            response_text = await response.text()
            upnp_may_deliver_soap_fault = 500 <= response.status < 600
            if upnp_may_deliver_soap_fault:
                if self._handled_as_upnp_soap_fault(response_text, action):
                    return None
                raise ServerErrorException(response.status, response_text)
            if not response.ok:
                raise Exception(f"service {self.control_url} {action} {response.status} {response_text}")
        return self._reply_body(action, response_text)

    def _reply_body(self, action: str, response_text: str) -> XmlElement | None:
        sanitized = sanitize_soap_response(response_text)
        if sanitized != response_text:
            logger.debug("dlna %s %s sanitized malformed XML response", self.device.name, action)
        try:
            info = parse_xml(sanitized)
        except Exception as parse_error:
            logger.warning("dlna %s %s XML parse error: %s", self.device.name, action, str(parse_error))
            return None
        if text(info, "Envelope", "Body", "Fault", "detail", "UPnPError", "errorDescription") is not None:
            logger.warning("dlna device control request error: %s", info)
            return None
        self._last_errors.pop(action, None)
        response_name = f"{action}Response"
        body = element(info, "Envelope", "Body")
        if body is None or response_name not in body:
            logger.debug("dlna %s %s reply has no %s element", self.device.name, action, response_name)
            return None
        return element(body, response_name) or {}

    def _give_up_control(self, action: str, error: Exception) -> None:
        if isinstance(error, ServerErrorException):
            logger.warning(
                "dlna %s %s server error %d after %d attempts", self.device.name, action, error.status, MAX_RETRIES
            )
            return
        logger.warning(
            "dlna %s %s connection failed after %d attempts: %s", self.device.name, action, MAX_RETRIES, str(error)
        )
        self.device.count_connection_failure()

    def effective_subscribe_timeout(self, timeout_sec: int | None = None) -> int:
        if timeout_sec is not None:
            return timeout_sec
        quirks = get_device_quirks(self.device)
        return quirks.get("subscription_timeout") or settings.dlna_subscribe_timeout

    def _mark_subscribed(self, sid: str | None, effective_timeout: int) -> None:
        self.sid = sid
        now = datetime.now(UTC)
        self.next_subscribe_call_time = now + timedelta(seconds=(effective_timeout // 2))
        self._subscription_expiry = now + timedelta(seconds=effective_timeout)
        self._subscribe_failing = False

    async def subscribe(self, timeout_sec: int | None = None, force: bool = False) -> bool | None:
        effective_timeout = self.effective_subscribe_timeout(timeout_sec)
        host_ip = ensure_host_ip()
        if host_ip is None:
            logger.warning("dlna subscribe no host ip")
            return False
        if not force and self.next_subscribe_call_time is not None:
            if datetime.now(UTC) < self.next_subscribe_call_time:
                return None

        request_timeout = aiohttp.ClientTimeout(total=settings.http_timeout_dlna)
        is_renewal_or_still_failing = self._subscription_expiry is not None or self._subscribe_failing
        logger.log(
            logging.DEBUG if is_renewal_or_still_failing else logging.INFO,
            "sub dlna device %s %s",
            self.device.name,
            self.service_type,
        )

        if self.sid is not None:
            renew_headers = {
                "User-Agent": "SonoPlay/1.0",
                "SID": self.sid,
                "Timeout": f"Second-{effective_timeout}",
            }
            async with http_session().request(
                "SUBSCRIBE", self.event_url, headers=renew_headers, timeout=request_timeout
            ) as response:
                if response.ok:
                    self._mark_subscribed(response.headers.get("SID") or self.sid, effective_timeout)
                    logger.debug(
                        "%s renewed subscription (%s), expires in %ds", self.device.name, self.sid, effective_timeout
                    )
                    return True
                logger.debug(
                    "dlna %s renew failed (HTTP %s), falling back to fresh subscribe", self.device.name, response.status
                )
                self.sid = None

        callback_host = settings.dlna_callback_host or host_ip
        headers = {
            "Cache-Control": "no-cache",
            "User-Agent": "SonoPlay/1.0",
            "NT": "upnp:event",
            "Callback": "<http://"
            + callback_host
            + ":"
            + str(settings.http_port)
            + "/dlna/callback/"
            + self.device.uuid
            + ">",
            "Timeout": f"Second-{effective_timeout}",
        }
        async with http_session().request(
            "SUBSCRIBE", self.event_url, headers=headers, timeout=request_timeout
        ) as response:
            if response.ok:
                self._mark_subscribed(response.headers.get("SID"), effective_timeout)
                logger.debug("%s subscribed, expires in %ds", self.device.name, effective_timeout)
                return True
            logger.log(
                logging.DEBUG if self._subscribe_failing else logging.WARNING,
                "dlna %s subscribe failed: HTTP %s",
                self.device.name,
                response.status,
            )
            self._subscribe_failing = True
        return False

    async def get_spec(self, client: aiohttp.ClientSession | None = None) -> XmlElement:
        if self._spec_info is not None:
            return self._spec_info
        if client is None:
            client = http_session()
        async with client.get(self.spec_url) as response:
            response.raise_for_status()
            xml = re.sub(' xmlns="[^"]+"', "", await response.text(), count=1)
            info = parse_xml(xml)
            self._spec_info = info
        return info

    async def get_actions(self, client: aiohttp.ClientSession | None = None) -> list[XmlElement]:
        spec = await self.get_spec(client=client)
        return elements(element(spec, "scpd", "actionList"), "action")

    async def get_action_spec(self, action_name: str, client: aiohttp.ClientSession | None = None) -> XmlElement | None:
        for action in await self.get_actions(client=client):
            if as_text(action.get("name")) == action_name:
                return action
        return None

    async def get_state_variables(self) -> list[XmlElement]:
        spec = await self.get_spec()
        return elements(element(spec, "scpd", "serviceStateTable"), "stateVariable")


class DlnaDevice:
    def __init__(self, location_url: str) -> None:
        self.location_url = location_url
        self.name: str = ""
        self.manufacturer: str = ""
        self.model: str = ""
        self.ip: str = ""
        self.info: XmlElement | None = None
        self.services: dict[str, DlnaDeviceService] = {}
        self.volume_max: int = 100
        self.volume_min: int = 0
        self.volume_step: int = 1
        self.uuid: str = ""
        self.loop = asyncio.get_running_loop()
        self.repeat_error_count = 0

    async def get_data(self) -> None:
        if self.info is not None:
            return
        self.info = await self._fetch_description()
        device_info = element(self.info, "device")
        if device_info is not None:
            self._read_description(device_info)
        if not self.name or not self.uuid:
            raise NotARendererError("no friendlyName or UDN in device description")
        missing = [s for s in (UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE) if s not in self.services]
        if missing:
            raise NotARendererError(f"{self.name} is not a media renderer (missing {', '.join(missing)})")
        self.ip = urlparse(self.location_url).hostname or ""
        self.name = settings.dlna_name_alias(self.uuid, self.name, self.ip)
        await self.get_volume_info()
        await asyncio.gather(*[s.get_spec() for s in self.services.values()])

    async def _fetch_description(self) -> XmlElement | None:
        async with http_session().get(self.location_url) as response:
            if not response.ok:
                return None
            xml = re.sub(' xmlns="[^"]+"', "", await response.text(), count=1)
        return element(parse_xml(xml), "root")

    def _read_description(self, device_info: XmlElement) -> None:
        self.name = as_text(device_info.get("friendlyName"))
        self.manufacturer = as_text(device_info.get("manufacturer"))
        self.model = as_text(device_info.get("modelDescription"), settings.product)
        self.uuid = as_text(device_info.get("UDN")).removeprefix("uuid:")
        renderer_name = self._register_services(device_info)
        if renderer_name and renderer_name.lower() != self.name.lower():
            self.name = renderer_name

    def _register_services(self, device_info: XmlElement) -> str | None:
        self.services = {}
        renderer_name: str | None = None
        for section in device_tree(device_info):
            for service in elements(section.get("serviceList"), "service"):
                service_type = as_text(service.get("serviceType"))
                if not service_type:
                    continue
                normalized_type = normalized_service_type(service_type)
                if normalized_type == UPNP_AVT_SERVICE_TYPE and renderer_name is None:
                    renderer_name = as_text(section.get("friendlyName")) or None
                if normalized_type not in self.services:
                    self.services[normalized_type] = DlnaDeviceService(service, self)
        return renderer_name

    def count_connection_failure(self) -> None:
        self.repeat_error_count += 1
        if self.repeat_error_count >= ERROR_COUNT_TO_REMOVE:
            logger.warning("remove device %s due to %d connection errors", self.name, self.repeat_error_count)
            spawn_on(self.loop, self.remove_self(), name=f"remove {self.name}")

    async def _find_service_by_action(self, action: str) -> DlnaDeviceService | None:
        await self.get_data()
        for service in self.services.values():
            a = await service.get_action_spec(action)
            if a is not None:
                return service
        return None

    async def action(
        self,
        action: str,
        data: Mapping[str, ActionFieldValue] | None = None,
        service_type: str | None = None,
        client: aiohttp.ClientSession | None = None,
    ) -> XmlElement | None:
        await self.get_data()
        service = None
        if service_type is not None:
            service = self._get_service(service_type)
            if service is None:
                raise Exception(f"service type not found {service_type}")
        else:
            service = await self._find_service_by_action(action)
            if service is None:
                raise Exception(f"action not found {action}")
        return await service.control(action, data or {}, client=client)

    async def get_transport_info(self, client: aiohttp.ClientSession | None = None) -> TransportInfo | None:
        body = await self.action("GetTransportInfo", client=client)
        return TransportInfo.from_soap(body) if body is not None else None

    get_renderer_transport_info = get_transport_info

    async def get_position_info(self, client: aiohttp.ClientSession | None = None) -> PositionInfo | None:
        body = await self.action("GetPositionInfo", client=client)
        return PositionInfo.from_soap(body) if body is not None else None

    async def get_volume(self, client: aiohttp.ClientSession | None = None) -> int | None:
        body = await self.action("GetVolume", client=client)
        return volume_from_soap(body) if body is not None else None

    async def get_mute(self, client: aiohttp.ClientSession | None = None) -> bool | None:
        body = await self.action("GetMute", client=client)
        return mute_from_soap(body) if body is not None else None

    async def set_av_transport_uri(self, uri: str, metadata: str, client: aiohttp.ClientSession | None = None) -> None:
        await self.action("SetAVTransportURI", {"CurrentURI": uri, "CurrentURIMetaData": metadata}, client=client)

    async def play(self, client: aiohttp.ClientSession | None = None) -> None:
        await self.action("Play", client=client)

    async def pause(self, client: aiohttp.ClientSession | None = None) -> None:
        await self.action("Pause", client=client)

    async def stop(self, client: aiohttp.ClientSession | None = None) -> None:
        await self.action("Stop", client=client)

    async def seek(self, target: str, client: aiohttp.ClientSession | None = None) -> None:
        await self.action("Seek", {"Target": target}, client=client)

    async def set_volume(self, volume: int, client: aiohttp.ClientSession | None = None) -> None:
        await self.action("SetVolume", {"DesiredVolume": volume}, client=client)

    def _get_service(self, service_type: str) -> DlnaDeviceService | None:
        return self.services.get(service_type)

    async def wait_for_can_play(self, client: aiohttp.ClientSession | None = None, max_wait: float = 5.0) -> bool:
        await self.get_data()
        avt_service = self._get_service(UPNP_AVT_SERVICE_TYPE)
        if avt_service is None or not await self._supports_transport_actions_query(avt_service):
            return True

        end_time = time.monotonic() + max_wait

        while time.monotonic() < end_time:
            try:
                result = await avt_service.control("GetCurrentTransportActions", {"InstanceID": 0}, client=client)
                if result:
                    actions = result.get("Actions", "") or ""
                    if "Play" in actions:
                        logger.debug("%s wait_for_can_play: ready", self.name)
                        return True
            except Exception as e:
                logger.debug("%s wait_for_can_play error: %s", self.name, e)

            await asyncio.sleep(WAIT_FOR_CAN_PLAY_POLL_INTERVAL_SECONDS)

        logger.debug("%s wait_for_can_play: timeout after %.1fs", self.name, max_wait)
        return False

    @staticmethod
    async def _supports_transport_actions_query(avt_service: DlnaDeviceService) -> bool:
        try:
            return await avt_service.get_action_spec("GetCurrentTransportActions") is not None
        except Exception:
            return False

    async def subscribe(
        self,
        service_type: str = UPNP_AVT_SERVICE_TYPE,
        timeout_sec: int | None = None,
        force: bool = False,
    ) -> bool | None:
        await self.get_data()
        service = self._get_service(service_type)
        if service is None:
            return False
        return await service.subscribe(timeout_sec=timeout_sec, force=force)

    async def loop_subscribe(
        self,
        service_type: str = UPNP_AVT_SERVICE_TYPE,
        timeout_sec: int | None = None,
    ) -> None:
        service = self._get_service(service_type)
        if service is None or service.subscribed:
            return
        service.subscribed = True
        token = _SubscribeToken()
        service.subscribe_loop_token = token
        last_error: str | None = None

        def log_error(kind: str, exc: Exception) -> None:
            nonlocal last_error
            message = f"{kind}: {str(exc) or exc.__class__.__name__}"
            logger.log(
                logging.DEBUG if message == last_error else logging.WARNING,
                "dlna %s subscribe loop %s",
                self.name,
                message,
            )
            last_error = message

        while service.subscribed and service.subscribe_loop_token is token:
            effective_timeout = service.effective_subscribe_timeout(timeout_sec)
            try:
                subscribed = await self.subscribe(
                    service_type=service_type,
                    timeout_sec=effective_timeout,
                    force=True,
                )
                if not subscribed:
                    await asyncio.sleep(min(effective_timeout, SUBSCRIBE_RETRY_AFTER_ERROR_SECONDS))
                    continue
                if last_error is not None:
                    logger.info("dlna %s subscribe loop recovered", self.name)
                    last_error = None
                await asyncio.sleep(effective_timeout // 2)
            except ClientConnectorError as exc:
                log_error("connection error", exc)
                if not service.subscribed:
                    break
                await asyncio.sleep(min(effective_timeout, SUBSCRIBE_RETRY_AFTER_CONNECTION_ERROR_SECONDS))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_error("error", exc)
                if not service.subscribed:
                    break
                await asyncio.sleep(min(effective_timeout, SUBSCRIBE_RETRY_AFTER_ERROR_SECONDS))

    def stop_subscribe(self, service_type: str = UPNP_AVT_SERVICE_TYPE) -> None:
        service = self._get_service(service_type)
        if service:
            service.subscribed = False
            service.sid = None

    async def get_volume_info(self) -> None:
        await self.get_data()
        self.volume_min = 0
        self.volume_max = 100
        self.volume_step = 1
        service = self._get_service(UPNP_RC_SERVICE_TYPE)
        if service is None:
            return
        try:
            for variable in await service.get_state_variables():
                if as_text(variable.get("name")) == "Volume":
                    allowed_range = element(variable, "allowedValueRange")
                    if not allowed_range:
                        continue
                    self.volume_min = int(as_text(allowed_range.get("minimum"), 0))
                    self.volume_max = int(as_text(allowed_range.get("maximum"), 100))
                    self.volume_step = int(as_text(allowed_range.get("step"), 1))
                    break
        except Exception:
            logger.exception("Unexpected error parsing volume range")

    async def remove_self(self) -> None:
        async with devices_lock:
            for index, device in enumerate(devices):
                if device is self:
                    del devices[index]
                    break
            else:
                return
        self.stop_subscribe()
        adapter = adapters.get(self.uuid)
        if adapter is not None and adapter.dlna is self:
            await remove_adapter(adapter)
        settings.mark_device_status(self.uuid, DeviceStatus.OFFLINE)
        await announce_device_disconnected(self)

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return " ".join(["DLNA Device", self.name, self.ip])

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DlnaDevice):
            return NotImplemented
        return self.uuid == other.uuid


async def get_device_data() -> None:
    async with devices_lock:
        device_list = list(devices)
    await asyncio.gather(*[device.get_data() for device in device_list])


async def get_physical_device_by_uuid(uuid: str) -> "DlnaDevice | None":
    async with devices_lock:
        for device in devices:
            if device.uuid == uuid:
                break
        else:
            device = None

    if device is not None:
        await device.get_data()
    return device
