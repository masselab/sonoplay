from pydantic import BaseModel, ConfigDict, Field


class PlexModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True, validate_by_name=True, validate_by_alias=True)


class PlexPart(PlexModel):
    key: str
    container: str | None = None


class PlexMedia(PlexModel):
    container: str | None = None
    bitrate: int | None = None
    audio_sample_rate: int | None = Field(default=None, alias="audioSampleRate")
    parts: tuple[PlexPart, ...] = Field(default=(), alias="Part")


class PlexTrack(PlexModel):
    key: str
    rating_key: str = Field(alias="ratingKey")
    play_queue_item_id: int | None = Field(default=None, alias="playQueueItemID")
    duration: int | None = None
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
    media: tuple[PlexMedia, ...] = Field(default=(), alias="Media")

    @property
    def first_media(self) -> PlexMedia | None:
        return self.media[0] if self.media else None

    @property
    def first_part(self) -> PlexPart | None:
        media = self.first_media
        return media.parts[0] if media is not None and media.parts else None

    @property
    def artwork_path(self) -> str | None:
        for candidate in (self.thumb, self.album_thumb, self.artist_thumb, self.art):
            if candidate:
                return candidate
        return None


class PlexPlayQueuePage(PlexModel):
    play_queue_id: int = Field(alias="playQueueID")
    play_queue_version: int = Field(alias="playQueueVersion")
    selected_item_id: int = Field(alias="playQueueSelectedItemID")
    selected_item_offset: int = Field(alias="playQueueSelectedItemOffset")
    total_count: int | None = Field(default=None, alias="playQueueTotalCount")
    allow_shuffle: bool | None = Field(default=None, alias="allowShuffle", strict=False)
    tracks: tuple[PlexTrack, ...] = Field(default=(), alias="Metadata")


class PlexPlayQueueResponse(PlexModel):
    media_container: PlexPlayQueuePage = Field(alias="MediaContainer")
