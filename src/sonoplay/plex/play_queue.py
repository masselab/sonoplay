import logging
import math
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import quote
import uuid

from starlette.datastructures import URL

if TYPE_CHECKING:
    from sonoplay.plex.plex_lib import PlexLib

from sonoplay.core.http import http_session
from sonoplay.dlna.didl import TRANSCODED_STREAM_MIME_TYPE, build_didl_lite_metadata, mime_type_for_container
from sonoplay.plex.models import PlexPlayQueuePage, PlexPlayQueueResponse, PlexTrack
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

UNLIMITED = math.inf

MIN_QUEUE_GAP = 25

DEFAULT_TRANSCODE_CLIENT_IDENTIFIER = "sonoplay-default"
SONOS_PLAYABLE_UNIVERSAL_TRANSCODE_PATH = "/audio/:/transcode/universal/start.mp3"


class TrackInfoDict(TypedDict):
    duration: int
    key: str
    ratingKey: str
    containerKey: str
    playQueueID: int
    playQueueVersion: int
    playQueueItemID: int
    title: str | None
    artist: str | None
    album: str | None
    thumb: str | None
    art: str | None
    grandparentThumb: str | None
    parentThumb: str | None


class PlayQueue:
    def __init__(self, container_key: str, plex_lib: "PlexLib") -> None:
        self.container_key = container_key
        self.plex_lib = plex_lib
        self.page: PlexPlayQueuePage | None = None
        self.tracks: list[PlexTrack] = []
        self._selected_item_id = 0
        self._selected_offset = 0
        self.start_offset: int | None = None
        self.repeat = 0

    def _fetch_key(self) -> str:
        key = URL("http://x" + self.container_key).remove_query_params("own")
        return key.path + ("?" + key.query if key.query else "")

    async def _fetch_page(self, url: str) -> PlexPlayQueuePage:
        async with http_session().get(url, headers=self.plex_lib.request_headers(accept_json=True)) as res:
            res.raise_for_status()
            return PlexPlayQueueResponse.model_validate_json(await res.read()).media_container

    async def ensure_loaded(self) -> PlexPlayQueuePage:
        if self.page is None:
            url = self.plex_lib.build_url(self._fetch_key())
            logger.debug("get queue %s", url)
            page = await self._fetch_page(url)
            self.page = page
            self.tracks = list(page.tracks)
            self._selected_item_id = page.selected_item_id
            self._selected_offset = page.selected_item_offset
            for idx, track in enumerate(self.tracks):
                if track.play_queue_item_id == page.selected_item_id:
                    self.start_offset = page.selected_item_offset - idx
                    break
        return self.page

    async def refresh_queue(self, play_queue_id: int) -> None:
        current_page = await self.ensure_loaded()
        if play_queue_id != current_page.play_queue_id:
            logger.debug("refresh to a different queue? %s -> %s", current_page.play_queue_id, play_queue_id)
            self.container_key = self.container_key.replace(str(current_page.play_queue_id), str(play_queue_id), 1)
        old_selected_item_id = self._selected_item_id
        old_selected_item_offset = self._selected_offset
        url = self.plex_lib.build_url(self._fetch_key())
        logger.debug("refresh queue from %s", url)
        page = await self._fetch_page(url)
        logger.debug(
            "refresh queue raw selected id/offset %s %s total %s metadata %s",
            page.selected_item_id,
            page.selected_item_offset,
            page.total_count,
            len(page.tracks),
        )
        new_available_offset = None
        start_offset = None
        for idx, track in enumerate(page.tracks):
            if track.play_queue_item_id == old_selected_item_id:
                new_available_offset = idx
            if track.play_queue_item_id == page.selected_item_id:
                start_offset = page.selected_item_offset - idx
            if new_available_offset is not None and start_offset is not None:
                break
        if new_available_offset is None or start_offset is None:
            raise Exception("refreshed queue has no current selected item?")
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
        self._selected_item_id = old_selected_item_id
        self._selected_offset = selected_offset
        self.start_offset = start_offset

    async def set_selected_offset(self, offset: int) -> None:
        total = await self.total_count()
        if not (0 <= offset < total):
            raise ValueError(f"Queue offset {offset} out of range [0, {total})")
        await self.ensure_loaded()

        while True:
            last_offset = self.last_offset
            if last_offset is not None and offset > last_offset - MIN_QUEUE_GAP and last_offset + 1 < total:
                expanded = await self.more(after=True)
                if not expanded:
                    break
                continue
            if self.start_offset is not None and offset < self.start_offset + MIN_QUEUE_GAP and self.start_offset > 0:
                expanded = await self.more(after=False)
                if not expanded:
                    break
                continue
            break

        selected_track = await self.track(offset)
        self._selected_offset = offset
        if selected_track.play_queue_item_id is not None:
            self._selected_item_id = selected_track.play_queue_item_id

    async def track(self, offset: int) -> PlexTrack:
        await self.ensure_loaded()
        total = await self.total_count()
        if not (0 <= offset < total):
            raise ValueError(f"Queue offset {offset} out of range [0, {total})")

        while True:
            last_offset = self.last_offset
            if last_offset is not None and offset > last_offset:
                if not await self.more(after=True):
                    raise IndexError(f"play queue cannot move forward to offset {offset}; last_offset={last_offset}")
                continue
            if self.start_offset is not None and offset < self.start_offset:
                if not await self.more(after=False):
                    raise IndexError(
                        f"play queue cannot move backward to offset {offset}; start_offset={self.start_offset}"
                    )
                continue
            break

        return self.tracks[offset - (self.start_offset or 0)]

    async def selected_track(self) -> PlexTrack:
        return await self.track(await self.selected_offset())

    async def select_track_key(self, key: str) -> bool:
        await self.ensure_loaded()
        for idx, track in enumerate(self.tracks):
            if track.key == key:
                await self.set_selected_offset(idx + (self.start_offset or 0))
                return True
        return False

    def _transcode_client_identifier(self) -> str:
        client_id = self.plex_lib.client_identifier
        if not client_id and self.plex_lib.device:
            client_id = self.plex_lib.device.uuid
        return client_id or DEFAULT_TRANSCODE_CLIENT_IDENTIFIER

    def build_transcode_url(self, track: PlexTrack) -> str:
        rating_key = track.rating_key
        path_with_slashes_encoded = quote(f"/library/metadata/{rating_key}", safe="")
        unique_transcode_session_id = f"sonoplay-{uuid.uuid4().hex[:8]}"
        client_id = self._transcode_client_identifier()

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

    def url_for_track(self, track: PlexTrack, force_transcode: bool = False) -> str:
        part = track.first_part
        if force_transcode or part is None:
            logger.info("Using Plex transcode for track: %s", track.title or "Unknown")
            return self.build_transcode_url(track)
        return self._build_stream_url(part.key)

    def _album_art_uri_for_track(self, track: PlexTrack) -> str | None:
        artwork_path = track.artwork_path
        if not artwork_path:
            return None
        if artwork_path.startswith(("http://", "https://")):
            return artwork_path
        if self.plex_lib is None:
            return None
        if not settings.pms_address and not (self.plex_lib.protocol and self.plex_lib.address):
            return None
        return self.plex_lib.build_url(artwork_path, token=True)

    @staticmethod
    def _source_mime_type(track: PlexTrack) -> str:
        part = track.first_part
        media = track.first_media
        container = (part.container if part else None) or (media.container if media else None)
        return mime_type_for_container(container)

    def metadata_for_track(self, track: PlexTrack, url: str, force_transcode: bool = False) -> str:
        served_mime_type = TRANSCODED_STREAM_MIME_TYPE if force_transcode else self._source_mime_type(track)

        metadata_samsung_renderers_require_for_set_av_transport_uri = build_didl_lite_metadata(
            item_id=track.rating_key,
            title=track.title or "Unknown Title",
            url=url,
            mime_type=served_mime_type,
            artist=track.artist,
            album=track.album,
            album_art_uri=self._album_art_uri_for_track(track),
            duration_ms=track.duration,
        )
        return metadata_samsung_renderers_require_for_set_av_transport_uri

    def is_track_playable(self, track: PlexTrack) -> bool:
        threshold_kbps = settings.audio_transcode_threshold_kbps
        sample_limit_hz = settings.audio_transcode_max_sample_rate_hz
        media = track.first_media
        if media is None:
            return True
        if media.bitrate and threshold_kbps and media.bitrate > threshold_kbps:
            return False
        if media.audio_sample_rate and sample_limit_hz and media.audio_sample_rate > sample_limit_hz:
            return False
        return True

    async def allow_shuffle(self) -> bool:
        page = await self.ensure_loaded()
        if page.allow_shuffle is None:
            return (await self.total_count()) != UNLIMITED
        return page.allow_shuffle

    @property
    def last_offset(self) -> int | None:
        if self.start_offset is None or self.page is None:
            return None
        return self.start_offset + len(self.tracks) - 1

    async def more(self, after: bool = True) -> bool:
        await self.ensure_loaded()
        url = URL(self.plex_lib.build_url(self.container_key))
        url = url.remove_query_params(["center", "includeBefore", "includeAfter"])
        args: dict[str, int | str] = {"includeAfter": 0, "includeBefore": 0}
        if after:
            last_offset = self.last_offset
            total = await self.total_count()
            if last_offset is None or self.start_offset is None or last_offset >= total - 1:
                return False
            args["includeAfter"] = 1
            edge_track = self.tracks[-1]
        else:
            if self.start_offset is None or self.start_offset <= 1:
                return False
            args["includeBefore"] = 1
            edge_track = self.tracks[0]
        if edge_track.play_queue_item_id is None:
            return False
        args["center"] = edge_track.play_queue_item_id
        url = url.include_query_params(**args)
        new_items = list((await self._fetch_page(str(url))).tracks)
        if after:
            self.tracks += new_items
            logger.debug("queue %s append %d items", self.container_key, len(new_items))
        elif self.start_offset is not None:
            self.tracks = new_items + self.tracks
            logger.debug("queue %s prepend %d items", self.container_key, len(new_items))
            self.start_offset = max(0, self.start_offset - len(new_items))
        return len(new_items) > 0

    async def available_count(self) -> int:
        await self.ensure_loaded()
        return len(self.tracks)

    async def total_count(self) -> int | float:
        page = await self.ensure_loaded()
        if not page.total_count:
            return UNLIMITED
        return page.total_count

    async def selected_offset(self) -> int:
        await self.ensure_loaded()
        return self._selected_offset

    async def get_track_info(self) -> TrackInfoDict:
        page = await self.ensure_loaded()
        track = await self.selected_track()
        return {
            "duration": track.duration or 0,
            "key": track.key,
            "ratingKey": track.rating_key,
            "containerKey": f"/playQueues/{page.play_queue_id}",
            "playQueueID": page.play_queue_id,
            "playQueueVersion": page.play_queue_version,
            "playQueueItemID": track.play_queue_item_id or self._selected_item_id,
            "title": track.title,
            "artist": track.artist,
            "album": track.album,
            "thumb": track.thumb,
            "art": track.art,
            "grandparentThumb": track.artist_thumb,
            "parentThumb": track.album_thumb,
        }
