from pydantic import BaseModel, ConfigDict, Field

from sonoplay.core.serialization import is_none
from sonoplay.plex.models import PlexTrack
from sonoplay.plex.plex_lib import PlexLib


class NowPlayingTrack(BaseModel):
    model_config = ConfigDict(frozen=True, serialize_by_alias=True)

    title: str | None
    artist: str | None
    album: str | None
    duration: int | None
    key: str
    rating_key: str = Field(serialization_alias="ratingKey")
    artist_key: str | None = Field(serialization_alias="grandparentKey")
    album_key: str | None = Field(serialization_alias="parentKey")
    artist_rating_key: str | None = Field(serialization_alias="grandparentRatingKey")
    album_rating_key: str | None = Field(serialization_alias="parentRatingKey")
    plex_web_url: str | None = Field(exclude_if=is_none)


def _plex_web_url(track: PlexTrack, plex_lib: PlexLib) -> str | None:
    server = plex_lib.server
    if server is None:
        return None
    return (
        f"{server.protocol}://{server.address}:{server.port}/web/index.html#!/server/"
        f"{server.machine_identifier}/details?key={track.key}"
    )


def now_playing_track(track: PlexTrack, plex_lib: PlexLib) -> NowPlayingTrack:
    return NowPlayingTrack(
        title=track.title,
        artist=track.artist,
        album=track.album,
        duration=track.duration,
        key=track.key,
        rating_key=track.rating_key,
        artist_key=track.artist_key,
        album_key=track.album_key,
        artist_rating_key=track.artist_rating_key,
        album_rating_key=track.album_rating_key,
        plex_web_url=_plex_web_url(track, plex_lib),
    )


def artwork_urls(track: PlexTrack, plex_lib: PlexLib) -> list[str]:
    if plex_lib.server is None:
        return []
    paths = (track.thumb, track.art, track.artist_thumb, track.album_thumb)
    return [plex_lib.build_url(path, token=True) for path in paths if path]
