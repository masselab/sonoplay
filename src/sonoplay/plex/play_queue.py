from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
import logging
import re
from typing import TYPE_CHECKING, Self
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
import uuid

if TYPE_CHECKING:
    from sonoplay.plex.plex_lib import PlexLib

from sonoplay.core.http import http_session
from sonoplay.core.ids import PlexKey, TrackUri
from sonoplay.dlna.didl import TRANSCODED_STREAM_MIME_TYPE, build_didl_lite_metadata, mime_type_for_container
from sonoplay.plex.companion import RepeatMode
from sonoplay.plex.models import PlexPlayQueuePage, PlexPlayQueueResponse, PlexTrack, QueueSize
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

MIN_QUEUE_GAP = 25
PLAY_QUEUE_PATH = re.compile(r"/playQueues/([0-9]+)")
WINDOW_QUERY_PARAMS = frozenset({"center", "includeBefore", "includeAfter"})

SONOS_PLAYABLE_UNIVERSAL_TRANSCODE_PATH = "/audio/:/transcode/universal/start.mp3"


@dataclass(frozen=True)
class PlayQueueKey:
    play_queue_id: int
    query: tuple[tuple[str, str], ...] = ()

    def _path(self, query: Iterable[tuple[str, str]]) -> str:
        encoded = urlencode(list(query))
        return f"/playQueues/{self.play_queue_id}" + (f"?{encoded}" if encoded else "")

    def fetch_path(self) -> str:
        return self._path((name, value) for name, value in self.query if name != "own")

    def page_path(self, center: int, *, after: bool) -> str:
        kept = [(name, value) for name, value in self.query if name not in WINDOW_QUERY_PARAMS]
        window = {"includeAfter": int(after), "includeBefore": int(not after), "center": center}
        return self._path([*kept, *((name, str(value)) for name, value in window.items())])

    def __str__(self) -> str:
        return self._path(self.query)


def parse_play_queue_key(raw: str) -> PlayQueueKey | None:
    parts = urlsplit(raw)
    matched = PLAY_QUEUE_PATH.fullmatch(parts.path)
    if matched is None or parts.scheme or parts.netloc:
        return None
    return PlayQueueKey(int(matched.group(1)), tuple(parse_qsl(parts.query, keep_blank_values=True)))


async def _fetch_page(plex_lib: PlexLib, resource: str) -> PlexPlayQueuePage:
    url = plex_lib.build_url(resource)
    logger.debug("get queue %s", url)
    async with http_session().get(url, headers=plex_lib.request_headers(accept_json=True)) as res:
        res.raise_for_status()
        return PlexPlayQueueResponse.model_validate_json(await res.read()).media_container


def _exceeds_limit(value: int, limit: int | None) -> bool:
    return limit is not None and limit < value


class PlayQueue:
    def __init__(self, key: PlayQueueKey, plex_lib: PlexLib, page: PlexPlayQueuePage) -> None:
        self.key = key
        self.plex_lib = plex_lib
        self.page = page
        self.tracks = list(page.tracks)
        self._selected_item_id = page.selected_item_id
        self._selected_offset = page.selected_item_offset
        selected_index = page.index_of_item(page.selected_item_id)
        self.window_is_anchored = selected_index is not None
        self.start_offset = 0 if selected_index is None else page.selected_item_offset - selected_index
        self.repeat = RepeatMode.OFF

    @classmethod
    async def load(cls, key: PlayQueueKey, plex_lib: PlexLib) -> Self:
        return cls(key, plex_lib, await _fetch_page(plex_lib, key.fetch_path()))

    async def refresh_queue(self, play_queue_id: int) -> None:
        if play_queue_id != self.page.play_queue_id:
            logger.debug("refresh to a different queue? %s -> %s", self.page.play_queue_id, play_queue_id)
            self.key = replace(self.key, play_queue_id=play_queue_id)
        old_selected_item_offset = self._selected_offset
        page = await _fetch_page(self.plex_lib, self.key.fetch_path())
        logger.debug(
            "refresh queue raw selected id/offset %s %s total %s metadata %s",
            page.selected_item_id,
            page.selected_item_offset,
            page.total_count,
            len(page.tracks),
        )
        new_available_offset = page.index_of_item(self._selected_item_id)
        selected_index = page.index_of_item(page.selected_item_id)
        if new_available_offset is None or selected_index is None:
            raise Exception("refreshed queue has no current selected item?")
        start_offset = page.selected_item_offset - selected_index
        selected_offset = new_available_offset + start_offset
        logger.debug(
            "refreshed queue mapping oldOffset %s -> %s localStart %s -> %s "
            "newAvailableOffset %s rawSelectedOffset %s rawStartOffset %s",
            old_selected_item_offset,
            selected_offset,
            self.start_offset,
            start_offset,
            new_available_offset,
            page.selected_item_offset,
            start_offset,
        )
        self.page = page
        self.tracks = list(page.tracks)
        self._selected_offset = selected_offset
        self.start_offset = start_offset
        self.window_is_anchored = True

    def _check_in_range(self, offset: int) -> None:
        if not (0 <= offset < self.total_count):
            raise ValueError(f"Queue offset {offset} out of range [0, {self.total_count})")

    async def set_selected_offset(self, offset: int) -> None:
        self._check_in_range(offset)
        await self._grow_window_around(offset, margin=MIN_QUEUE_GAP)
        selected_track = await self.track(offset)
        self._selected_offset = offset
        self._selected_item_id = selected_track.play_queue_item_id

    async def track(self, offset: int) -> PlexTrack:
        self._check_in_range(offset)
        if not await self._grow_window_around(offset, margin=0):
            raise IndexError(f"play queue cannot reach offset {offset}; loaded {self.start_offset}-{self.last_offset}")
        return self.tracks[offset - self.start_offset]

    async def _grow_window_around(self, offset: int, *, margin: int) -> bool:
        while self.window_is_anchored:
            if offset > self.last_offset - margin and self.last_offset + 1 < self.total_count:
                after = True
            elif offset < self.start_offset + margin and self.start_offset > 0:
                after = False
            else:
                return True
            if not await self.more(after=after):
                return False
        return True

    async def selected_track(self) -> PlexTrack:
        return await self.track(self.selected_offset)

    async def select_track_key(self, key: PlexKey) -> bool:
        for idx, track in enumerate(self.tracks):
            if track.key == key:
                await self.set_selected_offset(idx + self.start_offset)
                return True
        return False

    def build_transcode_url(self, track: PlexTrack) -> str:
        rating_key = track.rating_key
        path_with_slashes_encoded = quote(f"/library/metadata/{rating_key}", safe="")
        unique_transcode_session_id = f"sonoplay-{uuid.uuid4().hex[:8]}"
        client_id = self.plex_lib.client_identifier

        parameters_plex_requires_to_accept_transcode = [
            f"path={path_with_slashes_encoded}",
            f"session={unique_transcode_session_id}",
            "protocol=http",
            "directPlay=0",
            "directStream=0",
            "mediaIndex=0",
            "partIndex=0",
            "fastSeek=1",
            "copyts=1",
            "offset=0",
            "X-Plex-Platform=Chrome",
            f"X-Plex-Client-Identifier={client_id}",
        ]
        query = "&".join(parameters_plex_requires_to_accept_transcode)

        return self._build_stream_url(f"{SONOS_PLAYABLE_UNIVERSAL_TRANSCODE_PATH}?{query}")

    def _build_stream_url(self, resource: str) -> str:
        return self.plex_lib.build_url(resource, token=True)

    def url_for_track(self, track: PlexTrack, force_transcode: bool = False) -> TrackUri:
        part_key = track.source.part_key
        if force_transcode or part_key is None:
            logger.info("Using Plex transcode for track: %s", track.display_title)
            return TrackUri(self.build_transcode_url(track))
        return TrackUri(self._build_stream_url(part_key))

    def _album_art_uri_for_track(self, track: PlexTrack) -> str | None:
        artwork_path = track.artwork_path
        if not artwork_path:
            return None
        if artwork_path.startswith(("http://", "https://")):
            return artwork_path
        return self.plex_lib.build_url(artwork_path, token=True)

    def metadata_for_track(self, track: PlexTrack, url: TrackUri, force_transcode: bool = False) -> str:
        served_mime_type = (
            TRANSCODED_STREAM_MIME_TYPE if force_transcode else mime_type_for_container(track.source.container)
        )

        metadata_samsung_renderers_require_for_set_av_transport_uri = build_didl_lite_metadata(
            item_id=track.rating_key,
            title=track.display_title,
            url=url,
            mime_type=served_mime_type,
            artist=track.artist,
            album=track.album,
            album_art_uri=self._album_art_uri_for_track(track),
            duration_ms=track.duration,
        )
        return metadata_samsung_renderers_require_for_set_av_transport_uri

    def is_track_playable(self, track: PlexTrack) -> bool:
        source = track.source
        limits = settings.datastore.get_audio_settings()
        return not (
            _exceeds_limit(source.bitrate_kbps, limits.bitrate_kbps)
            or _exceeds_limit(source.sample_rate_hz, limits.sample_rate_hz)
        )

    @property
    def allow_shuffle(self) -> bool:
        return self.page.allow_shuffle

    @property
    def last_offset(self) -> int:
        return self.start_offset + len(self.tracks) - 1

    async def more(self, after: bool = True) -> bool:
        if after and self.last_offset >= self.total_count - 1:
            return False
        if not after and self.start_offset <= 1:
            return False
        edge_track = self.tracks[-1] if after else self.tracks[0]
        page_path = self.key.page_path(edge_track.play_queue_item_id, after=after)
        new_items = list((await _fetch_page(self.plex_lib, page_path)).tracks)
        if after:
            self.tracks += new_items
            logger.debug("queue %s append %d items", self.key, len(new_items))
        else:
            self.tracks = new_items + self.tracks
            logger.debug("queue %s prepend %d items", self.key, len(new_items))
            self.start_offset = max(0, self.start_offset - len(new_items))
        return len(new_items) > 0

    @property
    def available_count(self) -> int:
        return len(self.tracks)

    @property
    def total_count(self) -> QueueSize:
        return self.page.total_count

    @property
    def selected_offset(self) -> int:
        return self._selected_offset
