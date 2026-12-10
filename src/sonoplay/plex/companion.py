from enum import IntEnum, StrEnum


class MediaType(StrEnum):
    MUSIC = "music"
    VIDEO = "video"
    PHOTO = "photo"
    OTHER = "other"


MEDIA_TYPE_BY_VALUE = {media_type.value: media_type for media_type in MediaType}


def parse_media_type(raw: str) -> MediaType:
    return MEDIA_TYPE_BY_VALUE.get(raw, MediaType.OTHER)


class RepeatMode(IntEnum):
    OFF = 0
    ONE = 1
    ALL = 2
