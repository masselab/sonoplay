from html import escape as xml_escape

CONTAINER_MIME_TYPES = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "wave": "audio/wav",
    "aac": "audio/aac",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "alac": "audio/mp4",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/opus",
    "wma": "audio/x-ms-wma",
    "ape": "audio/x-ape",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "dsf": "audio/dsd",
    "dff": "audio/dsd",
}


TRANSCODED_STREAM_MIME_TYPE = "audio/mpeg"
DEFAULT_AUDIO_MIME_TYPE = TRANSCODED_STREAM_MIME_TYPE


def mime_type_for_container(container: str | None) -> str:
    if not container:
        return DEFAULT_AUDIO_MIME_TYPE
    return CONTAINER_MIME_TYPES.get(container.strip().lower(), DEFAULT_AUDIO_MIME_TYPE)


def _format_upnp_res_duration_h_mm_ss_mmm(duration_ms: int | str | None) -> str | None:
    if not duration_ms:
        return None
    try:
        duration_ms = int(duration_ms)
    except (TypeError, ValueError):
        return None
    total_seconds, millis = divmod(duration_ms, 1000)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def build_didl_lite_metadata(
    *,
    item_id: str | int | None,
    title: str | None,
    url: str | None,
    mime_type: str = DEFAULT_AUDIO_MIME_TYPE,
    upnp_class: str = "object.item.audioItem.musicTrack",
    artist: str | None = None,
    album: str | None = None,
    album_art_uri: str | None = None,
    duration_ms: int | str | None = None,
) -> str:
    def esc(value: str | int | None) -> str:
        return xml_escape(str(value)) if value else ""

    duration_attr = ""
    duration = _format_upnp_res_duration_h_mm_ss_mmm(duration_ms)
    if duration:
        duration_attr = f' duration="{esc(duration)}"'

    creator_tag = f"<dc:creator>{esc(artist)}</dc:creator>" if artist else ""
    artist_tag = f"<upnp:artist>{esc(artist)}</upnp:artist>" if artist else ""
    album_tag = f"<upnp:album>{esc(album)}</upnp:album>" if album else ""
    album_art_tag = f"<upnp:albumArtURI>{esc(album_art_uri)}</upnp:albumArtURI>" if album_art_uri else ""

    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        f'<item id="{esc(item_id) or "0"}" parentID="-1" restricted="1">'
        f"<dc:title>{esc(title)}</dc:title>"
        f"{creator_tag}{artist_tag}{album_tag}{album_art_tag}"
        f"<upnp:class>{esc(upnp_class)}</upnp:class>"
        f'<res protocolInfo="http-get:*:{esc(mime_type)}:*"{duration_attr}>{esc(url)}</res>'
        "</item>"
        "</DIDL-Lite>"
    )
