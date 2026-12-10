import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from html import escape as xml_escape
import logging
import re
import time
from types import MappingProxyType

import aiohttp
from aiohttp import ClientConnectionError, ClientConnectorError

from sonoplay.core.host_ip import host_ip_source
from sonoplay.core.http import http_session
from sonoplay.core.ids import ConnectionHost, LocationUrl, Sid, TrackUri, location_host, parse_sid
from sonoplay.core.tasks import spawn_on
from sonoplay.dlna.device_events import announce_device_disconnected
from sonoplay.dlna.quirks import get_device_quirks
from sonoplay.dlna.renderer_replies import (
    ActionResponse,
    MissingResponseElement,
    PositionInfo,
    SoapReply,
    TransportInfo,
    UnreadableReply,
    UpnpFault,
    mute_from_soap,
    parse_soap_reply,
    play_allowed_from_soap,
    volume_from_soap,
)
from sonoplay.dlna.upnp_documents import (
    MISSING_IDENTITY_MESSAGE,
    DeviceDescription,
    NotARendererError,
    ServiceEndpoint,
    ServiceSpec,
    VolumeRange,
    parse_device_description,
    parse_service_spec,
)
from sonoplay.dlna.xml import escape_bare_ampersands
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

type ActionFieldValue = str | int
EMPTY_ACTION_DATA: Mapping[str, ActionFieldValue] = MappingProxyType({})


class _SubscribeToken:
    pass


@dataclass(frozen=True)
class NotSubscribed:
    pass


@dataclass(frozen=True)
class Subscribed:
    sid: Sid | None
    renew_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class SubscribeFailing:
    pass


type SubscriptionState = NotSubscribed | Subscribed | SubscribeFailing


ERROR_COUNT_TO_REMOVE = 20
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 0.5
WAIT_FOR_CAN_PLAY_POLL_INTERVAL_SECONDS = 0.25
SUBSCRIBE_RETRY_AFTER_CONNECTION_ERROR_SECONDS = 15
SUBSCRIBE_RETRY_AFTER_ERROR_SECONDS = 10
_SUBSCRIBE_LOOP_ERROR_KIND_AND_RETRY = {
    True: ("connection error", SUBSCRIBE_RETRY_AFTER_CONNECTION_ERROR_SECONDS),
    False: ("error", SUBSCRIBE_RETRY_AFTER_ERROR_SECONDS),
}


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
CURRENT_TRANSPORT_ACTIONS_QUERY = "GetCurrentTransportActions"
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
            return xml[: idx + len(closing_tag)]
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
        if any(existing.uuid == device.uuid for existing in devices):
            return False
        devices.append(device)
        return True


async def remove_device(uuid: str) -> bool:
    async with devices_lock:
        index = next((i for i, device in enumerate(devices) if device.uuid == uuid), None)
        if index is None:
            return False
        del devices[index]
        return True


def describe_control_failure(error: Exception) -> str:
    if isinstance(error, ServerErrorException):
        return f"server error {error.status}"
    kind = "timeout" if isinstance(error, TimeoutError) else "connection error"
    return f"{kind}: {error}"


class DlnaDeviceService:
    def __init__(self, endpoint: ServiceEndpoint, spec: ServiceSpec, device: "DlnaDevice") -> None:
        self.service_type = endpoint.service_type
        self.control_url = endpoint.control_url
        self.event_url = endpoint.event_url
        self.urn = self.service_type
        self.spec = spec
        self.device = device
        self.subscribe_loop_token: _SubscribeToken | None = None
        self.subscription: SubscriptionState = NotSubscribed()
        self._last_errors: dict[str, str] = {}

    @property
    def sid(self) -> Sid | None:
        return self.subscription.sid if isinstance(self.subscription, Subscribed) else None

    def payload_from_template(self, action: str, data: Mapping[str, ActionFieldValue]) -> str:
        fields = "".join(f"<{tag}>{xml_escape(str(value))}</{tag}>" for tag, value in data.items())
        return PAYLOAD_FMT.format(action=action, urn=self.urn, fields=fields)

    async def control(
        self,
        action: str,
        data: Mapping[str, ActionFieldValue],
        client: aiohttp.ClientSession | None = None,
    ) -> ActionResponse | None:
        if client is None:
            client = http_session()
        payload = self._payload_with_spec_defaults(action, data)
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

    def _payload_with_spec_defaults(self, action: str, data: Mapping[str, ActionFieldValue]) -> str:
        action_spec = self.spec.actions.get(action)
        if action_spec is None:
            raise Exception(f"No such action {action}, {self.service_type}")
        payload_data: dict[str, ActionFieldValue] = dict(data)
        for arg_name in action_spec.argument_names:
            if arg_name in DEFAULT_ACTION_DATA:
                payload_data.setdefault(arg_name, DEFAULT_ACTION_DATA[arg_name])
        return self.payload_from_template(action, payload_data)

    async def _post_control(self, action: str, payload: str, client: aiohttp.ClientSession) -> ActionResponse | None:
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
            status = response.status
            ok = response.ok
        sanitized = sanitize_soap_response(response_text)
        upnp_may_deliver_soap_fault = 500 <= status < 600
        if upnp_may_deliver_soap_fault:
            if self._logged_as_upnp_fault(action, parse_soap_reply(action, sanitized)):
                return None
            raise ServerErrorException(status, response_text)
        if not ok:
            raise Exception(f"service {self.control_url} {action} {status} {response_text}")
        if sanitized != response_text:
            logger.debug("dlna %s %s sanitized malformed XML response", self.device.name, action)
        return self._successful_reply(action, parse_soap_reply(action, sanitized))

    def _logged_as_upnp_fault(self, action: str, reply: SoapReply) -> bool:
        match reply:
            case UpnpFault(message=message):
                self._log_upnp_fault(action, message)
                return True
            case UnreadableReply(reason=reason):
                logger.debug("dlna %s %s HTTP 500 not parseable as SOAP Fault: %s", self.device.name, action, reason)
            case ActionResponse() | MissingResponseElement():
                pass
        return False

    def _log_upnp_fault(self, action: str, message: str) -> None:
        same_error_as_previous_poll = self._last_errors.get(action) == message
        self._last_errors[action] = message
        logger.log(
            logging.DEBUG if same_error_as_previous_poll else logging.WARNING,
            "dlna %s %s %s",
            self.device.name,
            action,
            message,
        )

    def _successful_reply(self, action: str, reply: SoapReply) -> ActionResponse | None:
        match reply:
            case UnreadableReply(reason=reason):
                logger.warning("dlna %s %s XML parse error: %s", self.device.name, action, reason)
                return None
            case UpnpFault(message=message, reported_in_error_description=True):
                logger.warning("dlna device control request error: %s", message)
                return None
            case ActionResponse():
                self._last_errors.pop(action, None)
                return reply
            case UpnpFault() | MissingResponseElement():
                self._last_errors.pop(action, None)
                logger.debug("dlna %s %s reply has no %sResponse element", self.device.name, action, action)
                return None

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

    def _mark_subscribed(self, sid: Sid | None, effective_timeout: int) -> None:
        now = datetime.now(UTC)
        self.subscription = Subscribed(
            sid=sid,
            renew_at=now + timedelta(seconds=(effective_timeout // 2)),
            expires_at=now + timedelta(seconds=effective_timeout),
        )

    def _throttled(self) -> bool:
        match self.subscription:
            case Subscribed(renew_at=renew_at):
                return datetime.now(UTC) < renew_at
            case NotSubscribed() | SubscribeFailing():
                return False

    async def subscribe(self, timeout_sec: int | None = None, force: bool = False) -> bool | None:
        effective_timeout = self.effective_subscribe_timeout(timeout_sec)
        callback_host = host_ip_source.callback_host()
        if callback_host is None:
            logger.warning("dlna subscribe no host ip")
            return False
        if not force and self._throttled():
            return None

        request_timeout = aiohttp.ClientTimeout(total=settings.http_timeout_dlna)
        logger.log(
            logging.INFO if isinstance(self.subscription, NotSubscribed) else logging.DEBUG,
            "sub dlna device %s %s",
            self.device.name,
            self.service_type,
        )

        match self.subscription:
            case Subscribed(sid=str() as sid) as current:
                if await self._renew(current, sid, effective_timeout, request_timeout):
                    return True
            case NotSubscribed() | Subscribed() | SubscribeFailing():
                pass
        return await self._subscribe_fresh(callback_host, effective_timeout, request_timeout)

    async def _renew(
        self, current: Subscribed, sid: Sid, effective_timeout: int, request_timeout: aiohttp.ClientTimeout
    ) -> bool:
        renew_headers = {
            "User-Agent": "SonoPlay/1.0",
            "SID": sid,
            "Timeout": f"Second-{effective_timeout}",
        }
        async with http_session().request(
            "SUBSCRIBE", self.event_url, headers=renew_headers, timeout=request_timeout
        ) as response:
            if response.ok:
                renewed_sid = parse_sid(response.headers.get("SID")) or sid
                self._mark_subscribed(renewed_sid, effective_timeout)
                logger.debug(
                    "%s renewed subscription (%s), expires in %ds", self.device.name, renewed_sid, effective_timeout
                )
                return True
            logger.debug(
                "dlna %s renew failed (HTTP %s), falling back to fresh subscribe", self.device.name, response.status
            )
            self.subscription = replace(current, sid=None)
        return False

    async def _subscribe_fresh(
        self, callback_host: ConnectionHost, effective_timeout: int, request_timeout: aiohttp.ClientTimeout
    ) -> bool:
        headers = {
            "Cache-Control": "no-cache",
            "User-Agent": "SonoPlay/1.0",
            "NT": "upnp:event",
            "Callback": f"<http://{callback_host}:{settings.http_port}/dlna/callback/{self.device.uuid}>",
            "Timeout": f"Second-{effective_timeout}",
        }
        async with http_session().request(
            "SUBSCRIBE", self.event_url, headers=headers, timeout=request_timeout
        ) as response:
            if response.ok:
                self._mark_subscribed(parse_sid(response.headers.get("SID")), effective_timeout)
                logger.debug("%s subscribed, expires in %ds", self.device.name, effective_timeout)
                return True
            logger.log(
                logging.DEBUG if isinstance(self.subscription, SubscribeFailing) else logging.WARNING,
                "dlna %s subscribe failed: HTTP %s",
                self.device.name,
                response.status,
            )
            self.subscription = SubscribeFailing()
        return False

    def stop(self) -> None:
        self.subscribe_loop_token = None
        match self.subscription:
            case Subscribed() as current:
                self.subscription = replace(current, sid=None)
            case NotSubscribed() | SubscribeFailing():
                pass


async def _fetch_service_spec(endpoint: ServiceEndpoint) -> ServiceSpec:
    async with http_session().get(endpoint.scpd_url) as response:
        response.raise_for_status()
        return parse_service_spec(await response.text())


class DlnaDevice:
    def __init__(
        self, location_url: LocationUrl, description: DeviceDescription, specs: Mapping[ServiceEndpoint, ServiceSpec]
    ) -> None:
        self.location_url = location_url
        self.description = description
        self.ip = location_host(location_url)
        self.uuid = description.udn
        self.name = settings.dlna_name_alias(self.uuid, description.friendly_name, self.ip)
        self.manufacturer = description.manufacturer
        self.model = description.model
        service_by_endpoint = {endpoint: DlnaDeviceService(endpoint, spec, self) for endpoint, spec in specs.items()}
        self.services = {
            service_type: service_by_endpoint[endpoint] for service_type, endpoint in description.services.items()
        }
        self.av_transport = service_by_endpoint[description.av_transport]
        self.rendering_control = service_by_endpoint[description.rendering_control]
        self.loop = asyncio.get_running_loop()
        self.repeat_error_count = 0

    @classmethod
    async def load(cls, location_url: LocationUrl) -> "DlnaDevice":
        async with http_session().get(location_url) as response:
            if not response.ok:
                raise NotARendererError(MISSING_IDENTITY_MESSAGE)
            xml = await response.text()
        description = parse_device_description(xml, location_url)
        endpoints = tuple(dict.fromkeys(description.services.values()))
        specs = await asyncio.gather(*(_fetch_service_spec(endpoint) for endpoint in endpoints))
        return cls(location_url, description, dict(zip(endpoints, specs, strict=True)))

    @property
    def volume_range(self) -> VolumeRange:
        return self.rendering_control.spec.volume_range

    @property
    def volume_min(self) -> int:
        return self.volume_range.minimum

    @property
    def volume_max(self) -> int:
        return self.volume_range.maximum

    @property
    def volume_step(self) -> int:
        return self.volume_range.step

    def count_connection_failure(self) -> None:
        self.repeat_error_count += 1
        if self.repeat_error_count >= ERROR_COUNT_TO_REMOVE:
            logger.warning("remove device %s due to %d connection errors", self.name, self.repeat_error_count)
            spawn_on(self.loop, self.remove_self(), name=f"remove {self.name}")

    def _find_service_by_action(self, action: str) -> DlnaDeviceService | None:
        return next((service for service in self.services.values() if action in service.spec.actions), None)

    async def action(
        self,
        action: str,
        data: Mapping[str, ActionFieldValue] = EMPTY_ACTION_DATA,
        client: aiohttp.ClientSession | None = None,
    ) -> ActionResponse | None:
        service = self._find_service_by_action(action)
        if service is None:
            raise Exception(f"action not found {action}")
        return await service.control(action, data, client=client)

    async def get_transport_info(self, client: aiohttp.ClientSession | None = None) -> TransportInfo | None:
        reply = await self.action("GetTransportInfo", client=client)
        return None if reply is None else TransportInfo.from_soap(reply.out_args)

    get_renderer_transport_info = get_transport_info

    async def get_position_info(self, client: aiohttp.ClientSession | None = None) -> PositionInfo | None:
        reply = await self.action("GetPositionInfo", client=client)
        return None if reply is None else PositionInfo.from_soap(reply.out_args)

    async def get_volume(self, client: aiohttp.ClientSession | None = None) -> int | None:
        reply = await self.action("GetVolume", client=client)
        return None if reply is None else volume_from_soap(reply.out_args)

    async def get_mute(self, client: aiohttp.ClientSession | None = None) -> bool | None:
        reply = await self.action("GetMute", client=client)
        return None if reply is None else mute_from_soap(reply.out_args)

    async def set_av_transport_uri(self, uri: TrackUri, metadata: str) -> None:
        await self.action("SetAVTransportURI", {"CurrentURI": uri, "CurrentURIMetaData": metadata})

    async def play(self) -> None:
        await self.action("Play")

    async def pause(self) -> None:
        await self.action("Pause")

    async def stop(self) -> None:
        await self.action("Stop")

    async def seek(self, target: str) -> None:
        await self.action("Seek", {"Target": target})

    async def set_volume(self, volume: int) -> None:
        await self.action("SetVolume", {"DesiredVolume": volume})

    async def wait_for_can_play(self, max_wait: float = 5.0) -> bool:
        avt_service = self.av_transport
        if CURRENT_TRANSPORT_ACTIONS_QUERY not in avt_service.spec.actions:
            return True

        end_time = time.monotonic() + max_wait

        while time.monotonic() < end_time:
            try:
                reply = await avt_service.control(CURRENT_TRANSPORT_ACTIONS_QUERY, {"InstanceID": 0})
                if reply is not None and play_allowed_from_soap(reply.out_args):
                    logger.debug("%s wait_for_can_play: ready", self.name)
                    return True
            except Exception as e:
                logger.debug("%s wait_for_can_play error: %s", self.name, e)

            await asyncio.sleep(WAIT_FOR_CAN_PLAY_POLL_INTERVAL_SECONDS)

        logger.debug("%s wait_for_can_play: timeout after %.1fs", self.name, max_wait)
        return False

    async def subscribe(self, timeout_sec: int | None = None, force: bool = False) -> bool | None:
        return await self.av_transport.subscribe(timeout_sec=timeout_sec, force=force)

    async def loop_subscribe(self, timeout_sec: int | None = None) -> None:
        service = self.av_transport
        if service.subscribe_loop_token is not None:
            return
        token = _SubscribeToken()
        service.subscribe_loop_token = token
        last_error: str | None = None

        while service.subscribe_loop_token is token:
            effective_timeout = service.effective_subscribe_timeout(timeout_sec)
            try:
                subscribed = await self.subscribe(timeout_sec=effective_timeout, force=True)
                if not subscribed:
                    await asyncio.sleep(min(effective_timeout, SUBSCRIBE_RETRY_AFTER_ERROR_SECONDS))
                    continue
                if last_error is not None:
                    logger.info("dlna %s subscribe loop recovered", self.name)
                    last_error = None
                await asyncio.sleep(effective_timeout // 2)
            except Exception as exc:
                kind, retry_after = _SUBSCRIBE_LOOP_ERROR_KIND_AND_RETRY[isinstance(exc, ClientConnectorError)]
                last_error = self._log_subscribe_loop_error(f"{kind}: {str(exc) or exc.__class__.__name__}", last_error)
                if service.subscribe_loop_token is not token:
                    break
                await asyncio.sleep(min(effective_timeout, retry_after))

    def _log_subscribe_loop_error(self, message: str, last_error: str | None) -> str:
        logger.log(
            logging.DEBUG if message == last_error else logging.WARNING, "dlna %s subscribe loop %s", self.name, message
        )
        return message

    def stop_subscribe(self) -> None:
        self.av_transport.stop()

    async def remove_self(self) -> None:
        async with devices_lock:
            index = next((i for i, device in enumerate(devices) if device is self), None)
            if index is None:
                return
            del devices[index]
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


async def get_physical_device_by_uuid(uuid: str) -> "DlnaDevice | None":
    async with devices_lock:
        return next((device for device in devices if device.uuid == uuid), None)
