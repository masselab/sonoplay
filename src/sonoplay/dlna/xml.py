from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from html import unescape
import re

from dotmap import DotMap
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


def xml2dict(xml: str | bytes) -> DotMap:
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
    return DotMap(parsed)


type XmlScalar = str | int | float | bool


type XmlValue = XmlScalar | None | DotMap | Mapping[str, XmlValue] | Sequence[XmlValue]


def extract_value[T: XmlValue](value: XmlValue, default: T | None = None) -> XmlValue | T:
    if value is None:
        return default
    if isinstance(value, DotMap):
        if "@val" in value:
            return extract_value(value["@val"], default)
        values = list(value.values())
        if len(values) == 1:
            return extract_value(values[0], default)
        return default if default is not None else value
    if isinstance(value, dict):
        if "@val" in value:
            return extract_value(value["@val"], default)
        values = list(value.values())
        if len(values) == 1:
            return extract_value(values[0], default)
        return default if default is not None else value
    if isinstance(value, (list, tuple)):
        if len(value) == 0:
            return default
        return extract_value(value[0], default)
    return value


def _extract_time_value(value: XmlValue) -> str:
    extracted = extract_value(value, default="00:00:00")
    return str(extracted)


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
