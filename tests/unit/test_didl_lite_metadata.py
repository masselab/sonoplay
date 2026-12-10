from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

from dlna_factories import make_endpoint, make_service_spec

from sonoplay.dlna.didl import build_didl_lite_metadata, mime_type_for_container
from sonoplay.dlna.dlna_device import DlnaDeviceService


def test_mime_type_for_known_container():
    assert mime_type_for_container("flac") == "audio/flac"
    assert mime_type_for_container("MP3") == "audio/mpeg"


def test_mime_type_for_dsd_containers():
    assert mime_type_for_container("dsf") == "audio/dsd"
    assert mime_type_for_container("dff") == "audio/dsd"


def test_mime_type_for_unknown_or_missing_container_defaults_to_mpeg():
    assert mime_type_for_container("some-weird-format") == "audio/mpeg"
    assert mime_type_for_container("") == "audio/mpeg"


def test_didl_lite_is_populated_with_protocol_info_so_strict_renderers_accept_it():
    metadata = build_didl_lite_metadata(
        item_id="12345",
        title="Track Title",
        url="http://192.168.1.50:32400/library/parts/1/file.mp3",
        mime_type="audio/mpeg",
        artist="Some Artist",
        album="Some Album",
        duration_ms=(4 * 60 + 5) * 1000,
        album_art_uri=None,
    )
    assert metadata
    assert "<DIDL-Lite" in metadata
    assert 'protocolInfo="http-get:*:audio/mpeg:*"' in metadata
    assert "<dc:title>Track Title</dc:title>" in metadata
    assert "<upnp:artist>Some Artist</upnp:artist>" in metadata
    assert "<upnp:album>Some Album</upnp:album>" in metadata
    assert 'duration="0:04:05.000"' in metadata


def test_didl_lite_escapes_special_characters_and_stays_well_formed_xml():
    metadata = build_didl_lite_metadata(
        item_id="1",
        title="Rock & Roll <Live>",
        url="http://example.com/a.mp3?x=1&y=2",
        mime_type="audio/mpeg",
        artist="AT&T Band",
        album=None,
        album_art_uri=None,
        duration_ms=0,
    )
    assert "<Live>" not in metadata
    assert "Rock &amp; Roll" in metadata
    assert "AT&amp;T Band" in metadata

    root = ET.fromstring(metadata)
    ns = {"dc": "http://purl.org/dc/elements/1.1/"}
    title_el = root.find(".//dc:title", ns)
    assert title_el.text == "Rock & Roll <Live>"


def test_didl_lite_omits_optional_tags_when_absent():
    metadata = build_didl_lite_metadata(
        item_id="1",
        title="Title Only",
        url="http://example.com/a.mp3",
        mime_type="audio/mpeg",
        artist=None,
        album=None,
        album_art_uri=None,
        duration_ms=0,
    )
    assert "<upnp:artist>" not in metadata
    assert "<upnp:album>" not in metadata
    assert "<upnp:albumArtURI>" not in metadata
    assert "<dc:creator>" not in metadata
    assert "duration=" not in metadata


def test_didl_lite_includes_and_escapes_album_art_uri():
    art_url = "http://192.168.1.50:32400/library/metadata/10/thumb/1700000000?X-Plex-Token=abc&foo=bar"
    metadata = build_didl_lite_metadata(
        item_id="1",
        title="Track Title",
        url="http://192.168.1.50:32400/library/parts/1/file.mp3?X-Plex-Token=abc",
        album_art_uri=art_url,
        artist=None,
        album=None,
        duration_ms=0,
    )
    assert "<upnp:albumArtURI>" in metadata
    assert "dlna:profileID" not in metadata
    assert "X-Plex-Token=abc&amp;foo=bar" in metadata

    root = ET.fromstring(metadata)
    ns = {"upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/"}
    art_el = root.find(".//upnp:albumArtURI", ns)
    assert art_el is not None
    assert art_el.text == art_url


def test_didl_lite_omits_album_art_uri_when_none_or_empty():
    for empty_val in (None, ""):
        metadata = build_didl_lite_metadata(
            item_id="1",
            title="Track Title",
            url="http://example.com/a.mp3",
            album_art_uri=empty_val,
            artist=None,
            album=None,
            duration_ms=0,
        )
        assert "<upnp:albumArtURI>" not in metadata


def test_soap_payload_escapes_current_uri_metadata_so_didl_with_album_art_round_trips():
    art_url = "http://192.168.1.50:32400/library/metadata/10/thumb/1?X-Plex-Token=tok&size=large"
    stream_url = "http://192.168.1.50:32400/library/parts/1/file.flac?X-Plex-Token=tok"
    metadata = build_didl_lite_metadata(
        item_id="10",
        title="Song & Dance",
        url=stream_url,
        mime_type="audio/flac",
        album_art_uri=art_url,
        artist=None,
        album=None,
        duration_ms=0,
    )

    service = DlnaDeviceService(
        make_endpoint(
            "urn:schemas-upnp-org:service:AVTransport:1",
            "http://192.168.1.99:1400/xml/device_description.xml",
            "/MediaRenderer/AVTransport/Control",
            "/MediaRenderer/AVTransport/Event",
            "/xml/AVTransport1.xml",
        ),
        make_service_spec("SetAVTransportURI"),
        MagicMock(),
    )
    soap_payload = service.payload_from_template(
        "SetAVTransportURI",
        {
            "InstanceID": 0,
            "CurrentURI": stream_url,
            "CurrentURIMetaData": metadata,
        },
    )

    soap_root = ET.fromstring(soap_payload)
    meta_el = soap_root.find(".//CurrentURIMetaData")
    assert meta_el is not None
    assert meta_el.text == metadata

    didl_root = ET.fromstring(meta_el.text)
    ns = {"upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/"}
    art_el = didl_root.find(".//upnp:albumArtURI", ns)
    assert art_el is not None
    assert art_el.text == art_url
