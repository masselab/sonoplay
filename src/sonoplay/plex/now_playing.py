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


def now_playing_track(track: PlexTrack, plex_lib: PlexLib | None) -> NowPlayingTrackDict:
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
    if plex_lib and plex_lib.protocol and plex_lib.address and plex_lib.machine_id:
        summary["plex_web_url"] = (
            f"{plex_lib.protocol}://{plex_lib.address}:{plex_lib.port}/web/index.html#!/server/"
            f"{plex_lib.machine_id}/details?key={track.key}"
        )
    return summary


def artwork_urls(track: PlexTrack, plex_lib: PlexLib | None) -> list[str]:
    if not (plex_lib and plex_lib.protocol and plex_lib.address):
        return []
    paths = (track.thumb, track.art, track.artist_thumb, track.album_thumb)
    return [plex_lib.build_url(path, token=True) for path in paths if path]
