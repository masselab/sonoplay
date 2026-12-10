from dataclasses import dataclass
import math
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, TypeAdapter

UNLIMITED = math.inf

type QueueSize = int | float


class PlexModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True, validate_by_name=True, validate_by_alias=True)


class PlexPart(PlexModel):
    key: str
    container: str | None = None


class PlexMedia(PlexModel):
    container: str | None = None
    bitrate: int | None = None
    audio_sample_rate: int | None = Field(default=None, alias="audioSampleRate")
    parts: list[PlexPart] = Field(default_factory=list[PlexPart], alias="Part")


@dataclass(frozen=True)
class TrackSource:
    part_key: str | None
    container: str
    bitrate_kbps: int
    sample_rate_hz: int


NO_MEDIA = TrackSource(part_key=None, container="", bitrate_kbps=0, sample_rate_hz=0)

_MEDIA_LIST = TypeAdapter(list[PlexMedia])


def _zero_when_null(raw: JsonValue) -> JsonValue:
    return 0 if raw is None else raw


type DurationMs = Annotated[int, BeforeValidator(_zero_when_null)]


def _source_of_first_media(raw_media: JsonValue) -> TrackSource:
    media_list = _MEDIA_LIST.validate_python(raw_media, strict=True)
    if not media_list:
        return NO_MEDIA
    media = media_list[0]
    part = media.parts[0] if media.parts else None
    return TrackSource(
        part_key=None if part is None else part.key,
        container=(part and part.container) or media.container or "",
        bitrate_kbps=media.bitrate or 0,
        sample_rate_hz=media.audio_sample_rate or 0,
    )


UNKNOWN_TITLE = "Unknown Title"
UNKNOWN_ARTIST = "Unknown Artist"


class PlexTrack(PlexModel):
    key: str
    rating_key: str = Field(alias="ratingKey")
    play_queue_item_id: int = Field(alias="playQueueItemID")
    duration: DurationMs = 0
    title: str | None = None
    artist: str | None = Field(default=None, alias="grandparentTitle")
    album: str | None = Field(default=None, alias="parentTitle")
    artist_key: str | None = Field(default=None, alias="grandparentKey")
    album_key: str | None = Field(default=None, alias="parentKey")
    artist_rating_key: str | None = Field(default=None, alias="grandparentRatingKey")
    album_rating_key: str | None = Field(default=None, alias="parentRatingKey")
    thumb: str | None = None
    album_thumb: str | None = Field(default=None, alias="parentThumb")
    artist_thumb: str | None = Field(default=None, alias="grandparentThumb")
    art: str | None = None
    source: Annotated[TrackSource, BeforeValidator(_source_of_first_media)] = Field(default=NO_MEDIA, alias="Media")

    @property
    def display_title(self) -> str:
        return self.title or UNKNOWN_TITLE

    @property
    def display_artist(self) -> str:
        return self.artist or UNKNOWN_ARTIST

    @property
    def artwork_path(self) -> str | None:
        for candidate in (self.thumb, self.album_thumb, self.artist_thumb, self.art):
            if candidate:
                return candidate
        return None


def _missing_or_zero_means_unlimited(total: JsonValue) -> JsonValue:
    return total or UNLIMITED


def _shuffle_allowed_when_limited(validated: dict[str, QueueSize]) -> bool:
    return validated["total_count"] != UNLIMITED


class PlexPlayQueuePage(PlexModel):
    play_queue_id: int = Field(alias="playQueueID")
    play_queue_version: int = Field(alias="playQueueVersion")
    selected_item_id: int = Field(alias="playQueueSelectedItemID")
    selected_item_offset: int = Field(alias="playQueueSelectedItemOffset")
    total_count: Annotated[QueueSize, BeforeValidator(_missing_or_zero_means_unlimited)] = Field(
        default=UNLIMITED, alias="playQueueTotalCount"
    )
    allow_shuffle: bool = Field(default_factory=_shuffle_allowed_when_limited, alias="allowShuffle", strict=False)
    tracks: tuple[PlexTrack, ...] = Field(default=(), alias="Metadata")

    def index_of_item(self, item_id: int) -> int | None:
        return next((index for index, track in enumerate(self.tracks) if track.play_queue_item_id == item_id), None)


class PlexPlayQueueResponse(PlexModel):
    media_container: PlexPlayQueuePage = Field(alias="MediaContainer")
