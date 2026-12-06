GROUP_VOLUME_MIN = 0
GROUP_VOLUME_MAX = 100


def map_volume_to_device(
    group_volume: int,
    device_min: int,
    device_max: int,
) -> int:
    group_volume = max(GROUP_VOLUME_MIN, min(GROUP_VOLUME_MAX, group_volume))

    device_has_single_volume_level = device_max == device_min
    if device_has_single_volume_level:
        return device_min

    range_size = device_max - device_min
    scaled = device_min + (group_volume / 100) * range_size

    return round(scaled)


def map_device_to_group_volume(
    device_volume: int,
    device_min: int,
    device_max: int,
) -> int:
    if device_max == device_min:
        return GROUP_VOLUME_MAX if device_volume >= device_min else GROUP_VOLUME_MIN

    range_size = device_max - device_min
    percentage = ((device_volume - device_min) / range_size) * 100

    return round(max(GROUP_VOLUME_MIN, min(GROUP_VOLUME_MAX, percentage)))
