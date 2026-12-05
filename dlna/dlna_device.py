# SPDX-License-Identifier: GPL-3.0-or-later
#
# Original work Copyright (C) 2021 songchenwen
# Modified work Copyright (C) 2025 plexdlnaplayer-enhanced contributors
#
# This file is part of plexdlnaplayer-enhanced, a fork of plexdlnaplayer.
# Original project: https://github.com/songchenwen/plexdlnaplayer
#
# Modifications from original:
#   - Added graceful error handling for missing DLNA attributes
#   - Enhanced HTTP timeout handling for unresponsive devices
#   - Added device status tracking and statistics
#   - Improved XML escaping for metadata
#   - Added local IP detection for multi-homed hosts
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from html import escape as xml_escape
import logging
import re
import time
import traceback
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import ClientConnectionError, ClientConnectorError
from dotmap import DotMap

if TYPE_CHECKING:
    from dlna.virtual.devices import VirtualDlnaDevice

from dlna.discover import guess_local_ip
from plex.adapters import remove_adapter
from settings import settings
from utils import (
    UPNP_AVT_SERVICE_TYPE,
    UPNP_RC_SERVICE_TYPE,
    XmlValue,
    escape_bare_ampersands,
    extract_value,
    g,
    xml2dict,
)

logger = logging.getLogger(__name__)

PAYLOAD_FMT = '<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" ' \
              's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:{action} xmlns:u="{urn}">' \
              '{fields}</u:{action}></s:Body></s:Envelope>'


DEFAULT_ACTION_DATA: dict[str, str | int] = {
    "InstanceID": 0,
    "Channel": "Master",
    "CurrentURIMetaData": "",
    "NextURIMetaData": "",
    "Unit": "REL_TIME",
    "Speed": 1
}

type ActionFieldValue = str | int | float | bool | None
type ActionDataInput = Mapping[str, ActionFieldValue] | ActionFieldValue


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
    '[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f'
    '\ud800-\udfff\ufdd0-\ufdef\ufffe\uffff]'
)
_FIRST_ELEMENT_OPENING_RE = re.compile(r'(<\w+)(\s)')
DLNA_DEVICE_NAMESPACE = "urn:schemas-dlna-org:device-1-0"
BELKIN_WEMO_NONSTANDARD_DEVICE_NAMESPACE = 'urn:Belkin:device-1-0'
UPNP_DEVICE_NAMESPACE = 'urn:schemas-upnp-org:device-1-0'
ROOT_CLOSING_TAGS = ('</s:Envelope>', '</root>')


def _strip_http_headers_prepended_by_windows_upnp(xml: str) -> str:
    xml_start = xml.find('<?xml')
    if xml_start > 0:
        return xml[xml_start:]
    return xml


def _strip_illegal_xml_chars_sent_by_sonos_and_others(xml: str) -> str:
    return _ILLEGAL_XML_1_0_CHARS_PER_SPEC_SECTION_2_2_AND_SOCO_RE.sub('', xml)


def _fix_oppo_ampersand_envelope_prefix(xml: str) -> str:
    xml = xml.replace('xmlns:&=', 'xmlns:s=')
    xml = xml.replace('<&', '<s:')
    return xml.replace('</&', '</s:')


def _declare_dlna_namespace_if_used_but_missing(xml: str) -> str:
    if 'dlna:' in xml and 'xmlns:dlna' not in xml:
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


async def add_device(device: "DlnaDevice") -> None:
    async with devices_lock:
        for existing in devices:
            if existing.uuid == device.uuid:
                return
        devices.append(device)


async def remove_device(uuid: str) -> bool:
    async with devices_lock:
        for i, device in enumerate(devices):
            if device.uuid == uuid:
                devices.pop(i)
                return True
        return False


def as_text(value: XmlValue, default: str | int | float | bool = "") -> str:
    extracted = extract_value(value, default)
    if extracted is None:
        return str(default)
    return str(extracted)


class DlnaDeviceService:

    def __init__(self, service_dict: Mapping[str, XmlValue], device: "DlnaDevice") -> None:
        self.service_type = as_text(service_dict.get('serviceType'))
        control_url = as_text(service_dict.get('controlURL'))
        event_url = as_text(service_dict.get('eventSubURL'))
        spec_url = as_text(service_dict.get('SCPDURL'))
        self.control_url = urljoin(device.location_url, control_url)
        self.event_url = urljoin(device.location_url, event_url)
        self.spec_url = urljoin(device.location_url, spec_url)
        self.urn = self.service_type
        self.device = device
        self.subscribed = False
        self.subscribe_loop_token: _SubscribeToken | None = None
        self._spec_info: DotMap | None = None
        self.next_subscribe_call_time: datetime | None = None
        self._subscription_expiry: datetime | None = None
        self._resubscribe_margin_seconds = 30
        self.sid: str | None = None
        self._last_errors: dict[str, str] = {}
        self._subscribe_failing = False

    def payload_from_template(self, action: str, data: Mapping[str, ActionFieldValue]) -> str:
        fields = ''
        for tag, value in data.items():
            escaped_value = xml_escape(as_text(value))
            fields += f'<{tag}>{escaped_value}</{tag}>'
        payload = PAYLOAD_FMT.format(action=action, urn=self.urn, fields=fields)
        return payload

    def _handled_as_upnp_soap_fault(self, response_text: str, action: str) -> bool:
        if not response_text or not response_text.strip():
            return False

        try:
            sanitized = sanitize_soap_response(response_text)
            info = xml2dict(sanitized)

            fault = info.Envelope.Body.Fault
            if fault:
                error_code = fault.detail.UPnPError.get('errorCode')
                error_desc = fault.detail.UPnPError.get('errorDescription')
                faultstring = fault.get('faultstring')

                if error_desc or error_code:
                    message = f"UPnP error {error_code}: {error_desc}"
                elif faultstring:
                    message = f"SOAP Fault: {faultstring}"
                else:
                    message = "SOAP Fault (no details)"
                same_error_as_previous_poll = self._last_errors.get(action) == message
                self._last_errors[action] = message
                logger.log(logging.DEBUG if same_error_as_previous_poll else logging.WARNING,
                           "dlna %s %s %s", self.device.name, action, message)

                return True
        except Exception as e:
            logger.debug("dlna %s %s HTTP 500 not parseable as SOAP Fault: %s",
                        self.device.name, action, str(e))

        return False

    async def control(
        self,
        action: str,
        data: ActionDataInput,
        client: aiohttp.ClientSession | None = None,
    ) -> DotMap | None:
        headers = {
            'Content-Type': 'text/xml; charset="utf-8"',
            'SOAPACTION': f'"{self.urn}#{action}"',
            'User-Agent': 'SonoPlay/1.0'
        }
        if client is None:
            client = g.http
        action_spec = await self.get_action_spec(action, client=client)
        if action_spec is None:
            raise Exception(f"No such action {action}, {self.service_type}")

        payload_data: dict[str, ActionFieldValue] = dict(data) if isinstance(data, Mapping) else {}
        if action_spec.argumentList.argument:
            args: list[DotMap]
            if isinstance(action_spec.argumentList.argument, list):
                args = action_spec.argumentList.argument
            else:
                args = [action_spec.argumentList.argument]
            if not isinstance(data, Mapping):
                none_default_arguments: list[DotMap] = []
                for argument in args:
                    arg_name = as_text(getattr(argument, 'name', None))
                    if arg_name not in DEFAULT_ACTION_DATA.keys():
                        none_default_arguments.append(argument)
                if len(none_default_arguments) == 1:
                    payload_data = {as_text(getattr(none_default_arguments[0], 'name', None)): data}
                elif len(none_default_arguments) != 0:
                    raise Exception(f"{action} needs {len(none_default_arguments)} arguments, pass data as dict.")
            for argument in args:
                arg_name = as_text(getattr(argument, 'name', None))
                if arg_name in DEFAULT_ACTION_DATA.keys() and arg_name not in payload_data.keys():
                    payload_data[arg_name] = DEFAULT_ACTION_DATA[arg_name]
        payload = self.payload_from_template(action, payload_data)

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                async with client.post(
                    self.control_url,
                    data=payload.encode('utf8'),
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=settings.http_timeout_dlna),
                ) as response:
                    upnp_may_deliver_soap_fault = 500 <= response.status < 600
                    if upnp_may_deliver_soap_fault:
                        response_text = await response.text()
                        if self._handled_as_upnp_soap_fault(response_text, action):
                            return None
                        raise ServerErrorException(response.status, response_text)
                    if not response.ok:
                        raise Exception(
                            f"service {self.control_url} {action} {response.status} {await response.text()}"
                        )
                    self.device.repeat_error_count = 0

                    response_text = await response.text()
                    sanitized = sanitize_soap_response(response_text)
                    if sanitized != response_text:
                        logger.debug("dlna %s %s sanitized malformed XML response", self.device.name, action)

                    try:
                        info = xml2dict(sanitized)
                    except Exception as parse_error:
                        logger.warning("dlna %s %s XML parse error: %s", self.device.name, action, str(parse_error))
                        return None

                    error = info.Envelope.Body.Fault.detail.UPnPError.get('errorDescription')
                    if error is not None:
                        logger.warning("dlna device control request error: %s", info.toDict())
                        return None
                    self._last_errors.pop(action, None)
                    return info.Envelope.Body.get(f"{action}Response")
            except (TimeoutError, ClientConnectionError) as e:
                if attempt < MAX_RETRIES:
                    logger.debug("dlna %s %s %s (attempt %d/%d), retrying: %s",
                                self.device.name, action,
                                "timeout" if isinstance(e, asyncio.TimeoutError) else "connection error",
                                attempt, MAX_RETRIES, str(e))
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue
                logger.warning("dlna %s %s connection failed after %d attempts: %s",
                              self.device.name, action, MAX_RETRIES, str(e))
                self.device.repeat_error_count += 1
                if self.device.repeat_error_count >= ERROR_COUNT_TO_REMOVE:
                    logger.warning(
                        "remove device %s due to %d connection errors", self.device.name, self.device.repeat_error_count
                    )
                    if asyncio.get_running_loop() == self.device.loop:
                        asyncio.create_task(self.device.remove_self())
                    else:
                        asyncio.run_coroutine_threadsafe(self.device.remove_self(), self.device.loop)
                raise
            except ServerErrorException as e:
                if attempt < MAX_RETRIES:
                    logger.debug("dlna %s %s server error %d (attempt %d/%d), retrying",
                                self.device.name, action, e.status, attempt, MAX_RETRIES)
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue
                logger.warning("dlna %s %s server error %d after %d attempts",
                              self.device.name, action, e.status, MAX_RETRIES)
                raise
            except Exception as e:
                logger.error("dlna %s %s control error %s: %s", self.device.name, action, e.__class__.__name__, str(e))
                if "different loop" in str(e):
                    traceback.print_tb(e.__traceback__)
                raise

    def effective_subscribe_timeout(self, timeout_sec: int | None = None) -> int:
        if timeout_sec is not None:
            return timeout_sec
        from dlna.quirks import get_device_quirks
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
        if settings.host_ip is None:
            settings.host_ip = guess_local_ip()
        if settings.host_ip in (None, "0.0.0.0"):
            logger.warning("dlna subscribe no host ip")
            return False
        if not force and self.next_subscribe_call_time is not None:
            if datetime.now(UTC) < self.next_subscribe_call_time:
                return None

        request_timeout = aiohttp.ClientTimeout(total=settings.http_timeout_dlna)
        is_renewal_or_still_failing = self._subscription_expiry is not None or self._subscribe_failing
        logger.log(logging.DEBUG if is_renewal_or_still_failing else logging.INFO,
                   "sub dlna device %s %s", self.device.name, self.service_type)

        if self.sid is not None:
            renew_headers = {
                'User-Agent': 'SonoPlay/1.0',
                'SID': self.sid,
                'Timeout': f'Second-{effective_timeout}',
            }
            async with g.http.request(
                "SUBSCRIBE", self.event_url, headers=renew_headers, timeout=request_timeout
            ) as response:
                if response.ok:
                    self._mark_subscribed(response.headers.get("SID") or self.sid, effective_timeout)
                    logger.debug("%s renewed subscription (%s), expires in %ds",
                                 self.device.name, self.sid, effective_timeout)
                    return True
                logger.debug("dlna %s renew failed (HTTP %s), falling back to fresh subscribe",
                             self.device.name, response.status)
                self.sid = None

        callback_host = settings.dlna_callback_host or settings.host_ip
        headers = {
            'Cache-Control': 'no-cache',
            'User-Agent': 'SonoPlay/1.0',
            'NT': 'upnp:event',
            'Callback': '<http://' + callback_host + ':' + str(settings.http_port) + '/dlna/callback/'
                        + self.device.uuid + '>',
            'Timeout': f'Second-{effective_timeout}',
        }
        async with g.http.request("SUBSCRIBE", self.event_url, headers=headers, timeout=request_timeout) as response:
            if response.ok:
                self._mark_subscribed(response.headers.get("SID"), effective_timeout)
                logger.debug("%s subscribed, expires in %ds", self.device.name, effective_timeout)
                return True
            logger.log(logging.DEBUG if self._subscribe_failing else logging.WARNING,
                       "dlna %s subscribe failed: HTTP %s", self.device.name, response.status)
            self._subscribe_failing = True
        return False

    def needs_resubscription(self) -> bool:
        if self._subscription_expiry is None:
            return False
        margin = timedelta(seconds=self._resubscribe_margin_seconds)
        return datetime.now(UTC) >= (self._subscription_expiry - margin)

    async def get_spec(self, client: aiohttp.ClientSession | None = None) -> DotMap:
        if self._spec_info is not None:
            return self._spec_info
        if client is None:
            client = g.http
        async with client.get(self.spec_url) as response:
            response.raise_for_status()
            xml = re.sub(" xmlns=\"[^\"]+\"", "", await response.text(), count=1)
            info = xml2dict(xml)
            self._spec_info = info
        return self._spec_info

    async def get_actions(self, client: aiohttp.ClientSession | None = None) -> list[DotMap]:
        spec = await self.get_spec(client=client)
        actions = spec['scpd']['actionList']['action']
        if not isinstance(actions, (list, tuple)):
            actions = [actions]
        return list(actions)

    async def get_action_spec(self, action_name: str, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        for action in await self.get_actions(client=client):
            if as_text(action.get('name')) == action_name:
                return action
        return None

    async def get_state_variables(self) -> list[DotMap]:
        spec = await self.get_spec()
        vars = spec['scpd']['serviceStateTable']['stateVariable']
        if not isinstance(vars, (list, tuple)):
            vars = [vars]
        return list(vars)


class DlnaDevice:

    def __init__(self, location_url: str) -> None:
        self.location_url = location_url
        self.name: str = ""
        self.manufacturer: str = ""
        self.model: str = ""
        self.ip: str = ""
        self.info: DotMap | None = None
        self.services: dict[str, DlnaDeviceService] = {}
        self.volume_max: int = 100
        self.volume_min: int = 0
        self.volume_step: int = 1
        self.uuid: str = ""
        self.loop = asyncio.get_running_loop()
        self.repeat_error_count = 0

    async def get_data(self) -> None:
        if self.info is None:
            async with g.http.get(self.location_url) as response:
                if response.ok:
                    xml = await response.text()
                    xml = re.sub(" xmlns=\"[^\"]+\"", "", xml, count=1)
                    info = xml2dict(xml)
                    info = info['root']
                    self.info = info
            if self.info:
                device_info = self.info['device']
                self.name = as_text(device_info.get('friendlyName'))
                self.manufacturer = as_text(device_info.get('manufacturer'))
                model_desc = device_info.get('modelDescription', settings.product)
                self.model = as_text(model_desc, settings.product)
                udn = as_text(device_info.get('UDN'))
                if udn.startswith("uuid:"):
                    udn = udn[len("uuid:"):]
                self.uuid = udn
                self.services = {}
                renderer_name = None

                def register_service(
                    service: Mapping[str, XmlValue],
                    source_device: Mapping[str, XmlValue] | None = None,
                ) -> None:
                    nonlocal renderer_name
                    service_type = as_text(service.get('serviceType'))
                    if not service_type:
                        return
                    normalized_type = service_type
                    service_lc = service_type.lower()
                    if service_lc.startswith("urn:schemas-upnp-org:service:avtransport:"):
                        normalized_type = UPNP_AVT_SERVICE_TYPE
                        if renderer_name is None and source_device is not None:
                            renderer_name = as_text(source_device.get('friendlyName')) or renderer_name
                    elif service_lc.startswith("urn:schemas-upnp-org:service:renderingcontrol:"):
                        normalized_type = UPNP_RC_SERVICE_TYPE
                    if normalized_type not in self.services:
                        self.services[normalized_type] = DlnaDeviceService(service, self)

                def walk_device(dev_section: Mapping[str, XmlValue]) -> None:
                    service_block = dev_section.get('serviceList', {})
                    raw_services = service_block.get('service') if isinstance(service_block, Mapping) else None
                    if raw_services is None:
                        service_list: list[Mapping[str, XmlValue]] = []
                    elif isinstance(raw_services, (list, tuple)):
                        service_list = [s for s in raw_services if isinstance(s, Mapping)]
                    elif isinstance(raw_services, Mapping):
                        service_list = [raw_services]
                    else:
                        service_list = []
                    for service in service_list:
                        if service:
                            register_service(service, source_device=dev_section)
                    device_block = dev_section.get('deviceList', {})
                    raw_children = device_block.get('device') if isinstance(device_block, Mapping) else None
                    if raw_children is None:
                        child_devices: list[Mapping[str, XmlValue]] = []
                    elif isinstance(raw_children, (list, tuple)):
                        child_devices = [c for c in raw_children if isinstance(c, Mapping)]
                    elif isinstance(raw_children, Mapping):
                        child_devices = [raw_children]
                    else:
                        child_devices = []
                    for child in child_devices:
                        if child:
                            walk_device(child)

                walk_device(device_info)
                if renderer_name and renderer_name.lower() != (self.name or '').lower():
                    self.name = renderer_name
            if not self.name or not self.uuid:
                raise NotARendererError("no friendlyName or UDN in device description")
            missing = [s for s in (UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE) if s not in self.services]
            if missing:
                raise NotARendererError(f"{self.name} is not a media renderer (missing {', '.join(missing)})")
            url = urlparse(self.location_url)
            self.ip = url.hostname or ""
            self.name = settings.dlna_name_alias(self.uuid, self.name, self.ip)
            await self.get_volume_info()
            await asyncio.gather(*[s.get_spec() for s in self.services.values()])

    async def _find_service_by_action(self, action: str) -> DlnaDeviceService | None:
        await self.get_data()
        for service in self.services.values():
            a = await service.get_action_spec(action)
            if a is not None:
                return service
        return None

    def __getattr__(self, item: str) -> Callable[..., Awaitable[DotMap | None]]:
        def action(
            data: ActionDataInput = None, client: aiohttp.ClientSession | None = None
        ) -> Awaitable[DotMap | None]:
            return self.action(item, data=data if data is not None else {}, client=client)
        return action

    async def action(
        self,
        action: str,
        data: ActionDataInput = None,
        service_type: str | None = None,
        client: aiohttp.ClientSession | None = None,
    ) -> DotMap | None:
        if data is None:
            empty_data: dict[str, ActionFieldValue] = {}
            data = empty_data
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
        return await service.control(action, data, client=client)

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
                    actions = getattr(result, "Actions", "") or ""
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
            logger.log(logging.DEBUG if message == last_error else logging.WARNING,
                       "dlna %s subscribe loop %s", self.name, message)
            last_error = message

        while service.subscribed and service.subscribe_loop_token is token:
            effective_timeout = service.effective_subscribe_timeout(timeout_sec)
            try:
                subscribed = await self.subscribe(
                    service_type=service_type,
                    timeout_sec=effective_timeout,
                    force=True,
                )
                if subscribed and last_error is not None:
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
            vars = await service.get_state_variables()
            for v in vars:
                if as_text(v.get('name')) == "Volume":
                    r = v.get('allowedValueRange')
                    if not r:
                        continue
                    self.volume_min = int(as_text(r.get('minimum'), 0))
                    self.volume_max = int(as_text(r.get('maximum'), 100))
                    self.volume_step = int(as_text(r.get('step'), 1))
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
        from plex.adapters import adapters
        from plex.subscribe import sub_man
        self.stop_subscribe()
        adapter = adapters.get(self.uuid)
        if adapter is not None and adapter.dlna is self:
            adapter.state.state = "STOPPED"
            adapter.state._thread_should_stop = True
            adapter.state._wakeup_loop()
            adapter.queue = None
            await remove_adapter(adapter)
        settings.mark_device_status(self.uuid, "offline")
        await sub_man.notify_device_disconnected(self)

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


async def _find_virtual_device_without_breaking_physical_lookup(uuid: str) -> "VirtualDlnaDevice | None":
    try:
        from dlna.virtual.devices import get_virtual_device_by_uuid

        return await get_virtual_device_by_uuid(uuid)
    except Exception:
        return None


async def get_device_by_uuid(uuid: str) -> "DlnaDevice | VirtualDlnaDevice | None":
    async with devices_lock:
        for device in devices:
            if device.uuid == uuid:
                break
        else:
            device = None

    if device is not None:
        await device.get_data()
        return device

    virtual_device = await _find_virtual_device_without_breaking_physical_lookup(uuid)
    if virtual_device is not None:
        return virtual_device
    logger.debug("device uuid not found: %s", uuid)
    return None
