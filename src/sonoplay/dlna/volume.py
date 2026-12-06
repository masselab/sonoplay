def convert_volume(
    value: int,
    from_max: int,
    from_min: int,
    to_max: int,
    to_min: int,
    to_step: int,
) -> int:
    if from_max == to_max and from_min == to_min:
        return value
    if from_max - from_min == to_max - to_min:
        return value - from_min + to_min
    from_range = from_max - from_min
    if from_range == 0:
        return to_min
    if to_step == 0:
        to_step = 1
    percent = float(value - from_min) / float(from_range)
    scaled = percent * (to_max - to_min)
    return int(scaled / to_step) + to_min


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
