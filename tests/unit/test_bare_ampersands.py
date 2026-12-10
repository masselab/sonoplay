from sonoplay.dlna.renderer_replies import ActionResponse, PositionInfo, TransportChangeEvent, parse_soap_reply
from sonoplay.dlna.xml import escape_bare_ampersands, parse_xml

STREAM_URL = "http://192.0.2.1:32400/audio/start.mp3?path=%2Flibrary%2Fmetadata%2F1&session=abc&protocol=http"

YAMAHA_GET_POSITION_INFO_WITH_RAW_AMPERSAND_IN_TRACK_URI = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
    '<u:GetPositionInfoResponse xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<Track>1</Track><TrackDuration>0:04:14</TrackDuration>"
    f"<TrackURI>{STREAM_URL}</TrackURI>"
    "<RelTime>0:00:10</RelTime>"
    "</u:GetPositionInfoResponse></s:Body></s:Envelope>"
)

NOTIFY_WITH_ONCE_ESCAPED_URL_IN_LAST_CHANGE = (
    '<?xml version="1.0"?><e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
    "<e:property><LastChange>"
    '&lt;Event xmlns="urn:schemas-upnp-org:metadata-1-0/AVT/"&gt;&lt;InstanceID val="0"&gt;'
    '&lt;TransportState val="PLAYING"/&gt;'
    f'&lt;AVTransportURI val="{STREAM_URL.replace("&", "&amp;")}"/&gt;'
    "&lt;/InstanceID&gt;&lt;/Event&gt;"
    "</LastChange></e:property></e:propertyset>"
).encode()


def test_escapes_bare_ampersand():
    assert escape_bare_ampersands("a=1&b=2") == "a=1&amp;b=2"


def test_escape_bare_ampersands_keeps_existing_entities():
    s = "&amp; &lt; &gt; &quot; &apos; &#38; &#x26;"
    assert escape_bare_ampersands(s) == s


def test_notify_with_url_in_last_change_parses_into_a_transport_event():
    event = TransportChangeEvent.from_notify(parse_xml(NOTIFY_WITH_ONCE_ESCAPED_URL_IN_LAST_CHANGE))
    assert event is not None
    assert event.uri == STREAM_URL
    assert event.state == "PLAYING"


def test_soap_response_with_raw_ampersands_parses_once_escaped():
    reply = parse_soap_reply(
        "GetPositionInfo", escape_bare_ampersands(YAMAHA_GET_POSITION_INFO_WITH_RAW_AMPERSAND_IN_TRACK_URI)
    )
    assert isinstance(reply, ActionResponse)
    assert PositionInfo.from_soap(reply.out_args).track_uri == STREAM_URL


def test_cdata_and_comments_keep_literal_ampersands():
    text = f"<!-- retained & literal --> <![CDATA[\n{STREAM_URL}]]> {STREAM_URL}"
    assert escape_bare_ampersands(text) == (
        f"<!-- retained & literal --> <![CDATA[\n{STREAM_URL}]]> " + STREAM_URL.replace("&", "&amp;")
    )
