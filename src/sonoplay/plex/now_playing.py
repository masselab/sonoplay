from typing import NotRequired, TypedDict

from sonoplay.plex.models import PlexTrack
from sonoplay.plex.plex_lib import PlexLib


class NowPlayingTrackDict(TypedDict):
    title: str | None
    artist: str | None
    album: str | None
    duration: int | None
    key: str | None
    ratingKey: str | None
    grandparentKey: str | None
    parentKey: str | None
    grandparentRatingKey: str | None
    parentRatingKey: str | None
    plex_web_url: NotRequired[str]


def now_playing_track(track: PlexTrack, plex_lib: PlexLib) -> NowPlayingTrackDict:
    summary: NowPlayingTrackDict = {
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "duration": track.duration,
        "key": track.key,
        "ratingKey": track.rating_key,
        "grandparentKey": track.artist_key,
        "parentKey": track.album_key,
        "grandparentRatingKey": track.artist_rating_key,
        "parentRatingKey": track.album_rating_key,
    }
    server = plex_lib.server
    if server is not None:
        summary["plex_web_url"] = (
            f"{server.protocol}://{server.address}:{server.port}/web/index.html#!/server/"
            f"{server.machine_identifier}/details?key={track.key}"
        )
    return summary


def artwork_urls(track: PlexTrack, plex_lib: PlexLib) -> list[str]:
    if plex_lib.server is None:
        return []
    paths = (track.thumb, track.art, track.artist_thumb, track.album_thumb)
    return [plex_lib.build_url(path, token=True) for path in paths if path]
