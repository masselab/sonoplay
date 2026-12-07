from collections.abc import Mapping
from datetime import datetime, timedelta
from html import unescape
import re

import xmltodict

UPNP_AVT_SERVICE_TYPE = "urn:schemas-upnp-org:service:AVTransport:1"
UPNP_RC_SERVICE_TYPE = "urn:schemas-upnp-org:service:RenderingControl:1"
SOAP_FAULT_UPNP_ERROR_NAMESPACE = "urn:schemas-upnp-org:control-1-0"


def unescape_xml(xml: bytes) -> str:
    return unescape(xml.decode())


_CDATA_OR_XML_COMMENT_KEPT_VERBATIM = r"(<!\[CDATA\[.*?\]\]>|<!--.*?-->)"
_AMPERSAND_NOT_STARTING_AN_ENTITY = r"&(?!(?:amp|lt|gt|quot|apos|#[0-9]+|#x[0-9a-fA-F]+);)"
_BARE_AMPERSAND_RE = re.compile(
    f"{_CDATA_OR_XML_COMMENT_KEPT_VERBATIM}|{_AMPERSAND_NOT_STARTING_AN_ENTITY}",
    flags=re.DOTALL,
)


def _keep_verbatim_section_or_escape_ampersand(match: re.Match[str]) -> str:
    verbatim_section = match.group(1)
    return verbatim_section or "&amp;"


def escape_bare_ampersands(xml: str) -> str:
    return _BARE_AMPERSAND_RE.sub(_keep_verbatim_section_or_escape_ampersand, xml)


type XmlValue = str | None | XmlElement | list[XmlValue]
type XmlElement = dict[str, XmlValue]
type XmlParserOutput = str | None | list[XmlParserOutput] | Mapping[str, XmlParserOutput]


def _as_xml_value(raw: XmlParserOutput) -> XmlValue:
    if raw is None or isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return [_as_xml_value(item) for item in raw]
    return {key: _as_xml_value(value) for key, value in raw.items()}


def parse_xml(xml: str | bytes) -> XmlElement:
    if not isinstance(xml, str):
        xml = escape_bare_ampersands(unescape_xml(xml))
    parsed = xmltodict.parse(
        xml,
        process_namespaces=True,
        namespaces={
            UPNP_AVT_SERVICE_TYPE: None,
            UPNP_RC_SERVICE_TYPE: None,
            "http://schemas.xmlsoap.org/soap/envelope/": None,
            "urn:schemas-upnp-org:event-1-0": None,
            "urn:schemas-upnp-org:metadata-1-0/AVT/": None,
            SOAP_FAULT_UPNP_ERROR_NAMESPACE: None,
        },
    )
    return {key: _as_xml_value(value) for key, value in parsed.items()}


def element(node: XmlValue, *path: str) -> XmlElement | None:
    current = node
    for key in path:
        if isinstance(current, list):
            current = current[0] if current else None
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    if isinstance(current, list):
        current = current[0] if current else None
    return current if isinstance(current, dict) else None


def elements(node: XmlValue, key: str) -> list[XmlElement]:
    if not isinstance(node, dict):
        return []
    value = node.get(key)
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def text(node: XmlValue, *path: str) -> str | None:
    current = node
    for key in path:
        if isinstance(current, list):
            current = current[0] if current else None
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return extract_value(current)


def extract_value(value: XmlValue) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, list):
        return extract_value(value[0]) if value else None
    if "@val" in value:
        return extract_value(value["@val"])
    if "#text" in value:
        return extract_value(value["#text"])
    values = list(value.values())
    if len(values) == 1:
        return extract_value(values[0])
    return None


def _extract_time_value(value: XmlValue) -> str:
    return extract_value(value) or "00:00:00"


def parse_timedelta(value: XmlValue) -> timedelta:
    s = _extract_time_value(value)
    if not s or s in ("NOT_IMPLEMENTED", "None"):
        return timedelta(0)
    try:
        t = datetime.strptime(s, "%H:%M:%S")
    except ValueError:
        if "." in s:
            base, _, _ = s.partition(".")
            try:
                t = datetime.strptime(base, "%H:%M:%S")
            except ValueError:
                return timedelta(0)
        else:
            return timedelta(0)
    delta = timedelta(hours=t.hour, minutes=t.minute, seconds=t.second)
    return delta
