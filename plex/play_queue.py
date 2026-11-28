import logging
import math
from typing import TYPE_CHECKING, TypedDict

from dotmap import DotMap
from starlette.datastructures import QueryParams, URL

if TYPE_CHECKING:
    from plex.adapters import PlexLib

logger = logging.getLogger(__name__)

from settings import settings
from utils import DEFAULT_AUDIO_MIME_TYPE, build_didl_lite_metadata, g, mime_type_for_container

UNLIMITED = math.inf

MIN_QUEUE_GAP = 25


class TrackInfoDict(TypedDict):
    duration: int
    key: str
    ratingKey: str
    containerKey: str
    playQueueID: int | str
    playQueueVersion: int
    playQueueItemID: int | str
    title: str | None
    artist: str | None
    album: str | None
    thumb: str | None
    art: str | None
    grandparentThumb: str | None
    parentThumb: str | None


class PlayQueue:

    @classmethod
    def from_url(cls, url: str) -> "PlayQueue":
        from plex.adapters import PlexLib
        parsed = URL(url)
        plex_lib = PlexLib()
        plex_lib.protocol = parsed.scheme
        plex_lib.address = parsed.hostname or ""
        plex_lib.port = str(parsed.port) if parsed.port is not None else ""
        q = QueryParams(parsed.query)
        plex_lib.token = q.get("X-Plex-Token") or ""
        return PlayQueue(parsed.path + "?" + parsed.remove_query_params("X-Plex-Token").query,
                         plex_lib)

    def __init__(self, container_key: str, plex_lib: "PlexLib") -> None:
        self.container_key = container_key
        self.plex_lib = plex_lib
        self.info: DotMap | None = None
        self.start_offset: int | None = None
        self.repeat = 0

    def _fetch_key(self) -> str:
        key = URL("http://x" + self.container_key).remove_query_params("own")
        return key.path + ("?" + key.query if key.query else "")

    async def get_info(self) -> DotMap:
        if self.info is None:
            url = self.plex_lib.build_url(self._fetch_key())
            logger.debug("get queue %s", url)
            async with g.http.get(url, headers=self.plex_lib.request_headers(accept_json=True)) as res:
                res.raise_for_status()
                self.info = DotMap((await res.json())['MediaContainer'])
                for idx, track in enumerate(await self.available_tracks()):
                    if track.playQueueItemID == await self.selected_item_id():
                        self.start_offset = await self.selected_offset() - idx
                        break
        return self.info

    async def refresh_queue(self, playQueueID: int | str) -> None:
        current_info = await self.get_info()
        if playQueueID != current_info.playQueueID:
            logger.debug("refresh to a different queue? %s -> %s", current_info.playQueueID, playQueueID)
            self.container_key = self.container_key.replace(str(current_info.playQueueID), str(playQueueID), 1)
        old_selected_item_id = await self.selected_item_id()
        old_selected_item_offset = await self.selected_offset()
        url = self.plex_lib.build_url(self._fetch_key())
        logger.debug("refresh queue from %s", url)
        async with g.http.get(url, headers=self.plex_lib.request_headers(accept_json=True)) as res:
            res.raise_for_status()
            info = DotMap((await res.json())['MediaContainer'])
            logger.debug(
                "refresh queue raw selected id/offset %s %s total %s metadata %s",
                info.playQueueSelectedItemID,
                info.playQueueSelectedItemOffset,
                info.playQueueTotalCount,
                len(info.Metadata)
            )
            found = 0
            new_available_offset = None
            start_offset = None
            for idx, track in enumerate(info.Metadata):
                if track.playQueueItemID == old_selected_item_id:
                    new_available_offset = idx
                    found += 1
                if track.playQueueItemID == info.playQueueSelectedItemID:
                    start_offset = info.playQueueSelectedItemOffset - idx
                    found += 1
                if found >= 2:
                    break
            if new_available_offset is None or start_offset is None:
                raise Exception("refreshed queue has no current selected item?")
            selected_offset = new_available_offset + start_offset
            logger.debug(
                "refreshed queue mapping oldOffset %s -> %s localStart %s -> %s "
                "newAvailableOffset %s rawSelectedOffset %s rawStartOffset %s",
                old_selected_item_offset, selected_offset,
                self.start_offset, start_offset,
                new_available_offset,
                info.playQueueSelectedItemOffset,
                start_offset
            )
        info.playQueueSelectedItemID = old_selected_item_id
        info.playQueueSelectedItemOffset = selected_offset
        self.info = info
        self.start_offset = start_offset

    async def set_selected_offset(self, offset: int) -> None:
        total = await self.total_count()
        if not (0 <= offset < total):
            raise ValueError(f"Queue offset {offset} out of range [0, {total})")
        await self.get_info()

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

        info = await self.get_info()
        selected_track = await self.track(offset)
        info.playQueueSelectedItemOffset = offset
        info.playQueueSelectedItemID = selected_track.playQueueItemID

    async def track(self, offset: int) -> DotMap:
        if self.info is None:
            await self.get_info()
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
                    raise IndexError(f"play queue cannot move backward to offset {offset}; start_offset={self.start_offset}")
                continue
            break

        local_offset = offset - (self.start_offset or 0)
        tracks = await self.available_tracks()
        return tracks[local_offset]

    async def selected_track(self) -> DotMap:
        return await self.track(await self.selected_offset())

    async def prev_track(self) -> DotMap:
        return await self.next_track(reverse=True)

    async def next_track(self, reverse: bool = False) -> DotMap:
        direction = -1 if reverse else 1
        return await self.track(await self.selected_offset() + direction)

    async def select_track_key(self, key: str) -> None:
        for idx, track in enumerate(await self.available_tracks()):
            if track.key == key:
                await self.set_selected_offset(idx + (self.start_offset or 0))
                break

    def build_transcode_url(self, track: DotMap) -> str:
        """
        Build a Plex transcode URL that Sonos can play.
        
        Uses Plex's universal transcode endpoint. Requires session ID,
        protocol, and client identifier for Plex to accept the request.
        
        Args:
            track: The track object containing ratingKey
        
        Returns:
            URL string for transcoded audio stream
        """
        from urllib.parse import quote
        import uuid
        
        rating_key = track.ratingKey
        
        # URL-encode the path (slashes become %2F)
        encoded_path = quote(f'/library/metadata/{rating_key}', safe='')
        
        # Generate a unique session ID for this transcode request
        session_id = f"sonoplay-{uuid.uuid4().hex[:8]}"
        
        # Get client identifier from plex_lib if available
        client_id = getattr(self.plex_lib, 'client_identifier', None)
        if not client_id and hasattr(self.plex_lib, 'device') and self.plex_lib.device:
            client_id = getattr(self.plex_lib.device, 'uuid', 'sonoplay-default')
        if not client_id:
            client_id = 'sonoplay-default'
        
        # Build query with required parameters for Plex transcode
        query_parts = [
            f"path={encoded_path}",
            f"session={session_id}",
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
        query = "&".join(query_parts)
        
        # Build base URL - use .mp3 suffix for Sonos compatibility
        # Sonos requires a recognized audio file extension
        base_path = "/audio/:/transcode/universal/start.mp3"
        
        return self._build_stream_url(f"{base_path}?{query}")

    def _build_stream_url(self, resource: str) -> str:
        return self.plex_lib.build_url(resource, token=True)

    def url_for_track(self, track: DotMap, force_transcode: bool = False) -> str:
        """
        Get the URL for a track, using transcoding if needed.
        
        Args:
            track: The track object containing media information
            force_transcode: If True, returns a Plex transcode URL
        
        Returns:
            The URL string for playing the track
        """
        if force_transcode:
            logger.info("Using Plex transcode for high-bitrate track: %s", getattr(track, 'title', 'Unknown'))
            return self.build_transcode_url(track)
        
        return self._build_stream_url(track.Media[0].Part[0].key)

    def _album_art_uri_for_track(self, track: DotMap) -> str | None:
        """Return a full album art URL for the track, or None if unavailable."""
        artwork_path: str | None = None
        for attr in ("thumb", "parentThumb", "grandparentThumb", "art"):
            candidate = getattr(track, attr, None)
            if isinstance(candidate, str) and candidate:
                artwork_path = candidate
                break
        if not artwork_path:
            return None
        if artwork_path.startswith(("http://", "https://")):
            return artwork_path
        if self.plex_lib is None:
            return None
        if not settings.pms_address and not (
            getattr(self.plex_lib, "protocol", None) and getattr(self.plex_lib, "address", None)
        ):
            return None
        return self.plex_lib.build_url(artwork_path, token=True)

    def metadata_for_track(self, track: DotMap, url: str, force_transcode: bool = False) -> str:
        """
        Build DIDL-Lite CurrentURIMetaData for a track.

        Renderers like Samsung soundbars/TVs reject SetAVTransportURI when
        metadata is empty, so this describes the track (title/artist/album)
        and, importantly, the res protocolInfo the actual stream will be
        served as - a transcoded track is always audio/mpeg regardless of
        the source container.
        """
        if force_transcode:
            mime_type = DEFAULT_AUDIO_MIME_TYPE
        else:
            part = None
            media = track.Media[0] if hasattr(track, 'Media') and track.Media else None
            if media is not None and hasattr(media, 'Part') and media.Part:
                part = media.Part[0]
            container = getattr(part, 'container', None) or getattr(media, 'container', None)
            mime_type = mime_type_for_container(container)

        return build_didl_lite_metadata(
            item_id=getattr(track, 'ratingKey', None),
            title=getattr(track, 'title', None) or 'Unknown Title',
            url=url,
            mime_type=mime_type,
            artist=getattr(track, 'grandparentTitle', None),
            album=getattr(track, 'parentTitle', None),
            album_art_uri=self._album_art_uri_for_track(track),
            duration_ms=getattr(track, 'duration', None),
        )

    def is_track_playable(self, track: DotMap) -> bool:
        """
        Check if a track is playable based on bitrate/sample rate thresholds.
        Returns True if playable, False if it should be skipped.
        """
        # Get configured thresholds
        threshold_kbps = settings.audio_transcode_threshold_kbps
        sample_limit_hz = settings.audio_transcode_max_sample_rate_hz
        
        # If no thresholds configured, allow everything
        if not threshold_kbps and not sample_limit_hz:
            return True
        
        try:
            # Extract media info
            media = track.Media[0] if hasattr(track, 'Media') and track.Media else None
            if not media:
                return True  # No media info, assume playable
            
            # Check bitrate
            bitrate = getattr(media, 'bitrate', None)
            if bitrate and threshold_kbps and bitrate > threshold_kbps:
                return False
            
            # Check sample rate
            sample_rate = getattr(media, 'audioSampleRate', None)
            if sample_rate and sample_limit_hz and sample_rate > sample_limit_hz:
                return False
            
            return True
        except Exception:
            return True  # On error, assume playable

    async def allow_shuffle(self) -> bool:
        info = await self.get_info()
        if info.get("allowShuffle", None) is None:
            if (await self.total_count()) == UNLIMITED:
                return False
            return True
        return bool(info.allowShuffle)

    @property
    def last_offset(self) -> int | None:
        if self.start_offset is None or self.info is None:
            return None
        return self.start_offset + len(self.info.Metadata) - 1

    async def more(self, after: bool = True) -> bool:
        current_info = await self.get_info()
        url = URL(self.plex_lib.build_url(self.container_key))
        url = url.remove_query_params(["center", "includeBefore", "includeAfter"])
        args: dict[str, int | str] = {'includeAfter': 0, 'includeBefore': 0}
        if after:
            last_offset = self.last_offset
            total = await self.total_count()
            if last_offset is None or self.start_offset is None or last_offset >= total - 1:
                return False
            args['includeAfter'] = 1
            t = await self.track(self.start_offset + (await self.available_count()) - 1)
            args['center'] = t.playQueueItemID
        else:
            if self.start_offset is None or self.start_offset <= 1:
                return False
            args['includeBefore'] = 1
            t = await self.track(self.start_offset)
            args['center'] = t.playQueueItemID
        url = url.include_query_params(**args)
        async with g.http.get(str(url), headers=self.plex_lib.request_headers(accept_json=True)) as res:
            res.raise_for_status()
            info = DotMap((await res.json())['MediaContainer'])
            new_items = list(getattr(info, 'Metadata', []))
            if after:
                current_info.Metadata += new_items
                logger.debug("queue %s append %d items", self.container_key, len(new_items))
            else:
                current_info.Metadata = new_items + current_info.Metadata
                logger.debug("queue %s prepend %d items", self.container_key, len(new_items))
                self.start_offset = max(0, self.start_offset - len(new_items))
        return len(new_items) > 0

    async def available_tracks(self) -> list[DotMap]:
        info = await self.get_info()
        return list(info.Metadata)

    async def available_count(self) -> int:
        return len(await self.available_tracks())

    async def total_count(self) -> int | float:
        info = await self.get_info()
        if not info.playQueueTotalCount:
            return UNLIMITED
        return info.playQueueTotalCount

    async def selected_item_id(self) -> int | str:
        info = await self.get_info()
        return info.playQueueSelectedItemID

    async def selected_offset(self) -> int:
        info = await self.get_info()
        return info.playQueueSelectedItemOffset

    async def get_track_info(self) -> TrackInfoDict:
        info_obj = await self.get_info()
        track = await self.selected_track()
        info: TrackInfoDict = {
            'duration': track.duration,
            'key': track.key,
            'ratingKey': track.ratingKey,
            'containerKey': f"/playQueues/{info_obj.playQueueID}",
            'playQueueID': info_obj.playQueueID,
            'playQueueVersion': info_obj.playQueueVersion,
            'playQueueItemID': track.playQueueItemID,
            'title': getattr(track, 'title', None),
            'artist': getattr(track, 'grandparentTitle', None),
            'album': getattr(track, 'parentTitle', None),
            'thumb': getattr(track, 'thumb', None),
            'art': getattr(track, 'art', None),
            'grandparentThumb': getattr(track, 'grandparentThumb', None),
            'parentThumb': getattr(track, 'parentThumb', None),
        }
        return info

