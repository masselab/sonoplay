from unittest.mock import AsyncMock, MagicMock

import pytest

from sonoplay.plex.models import PlexTrack
from sonoplay.plex.play_queue import PlayQueue

TOTAL = 100
PAGE = 10


def _track(offset: int) -> PlexTrack:
    return PlexTrack.model_validate({"key": f"/t/{offset}", "ratingKey": str(offset), "playQueueItemID": offset})


def _queue_loaded_around(start: int) -> PlayQueue:
    queue = PlayQueue("/playQueues/1", MagicMock())
    queue.page = MagicMock(total_count=TOTAL)
    queue.start_offset = start
    queue.tracks = [_track(offset) for offset in range(start, start + PAGE)]
    queue.fetched_pages = 0

    async def more(after: bool = True) -> bool:
        queue.fetched_pages += 1
        assert queue.start_offset is not None
        if after:
            last = queue.start_offset + len(queue.tracks) - 1
            queue.tracks += [_track(offset) for offset in range(last + 1, min(last + 1 + PAGE, TOTAL))]
            return True
        first = max(queue.start_offset - PAGE, 0)
        queue.tracks = [_track(offset) for offset in range(first, queue.start_offset)] + queue.tracks
        queue.start_offset = first
        return True

    queue.more = more
    return queue


@pytest.mark.parametrize("offset", [0, 3, 47, 99])
async def test_track_loads_pages_until_the_offset_is_in_the_window(offset: int) -> None:
    queue = _queue_loaded_around(40)

    assert (await queue.track(offset)).rating_key == str(offset)


async def test_track_already_loaded_fetches_nothing() -> None:
    queue = _queue_loaded_around(40)

    await queue.track(45)

    assert queue.fetched_pages == 0


async def test_track_that_cannot_be_reached_raises() -> None:
    queue = _queue_loaded_around(40)
    queue.more = AsyncMock(return_value=False)

    with pytest.raises(IndexError):
        await queue.track(80)


async def test_selecting_keeps_a_margin_of_loaded_tracks_after_the_selection() -> None:
    queue = _queue_loaded_around(40)

    await queue.set_selected_offset(45)

    assert queue.last_offset is not None and queue.last_offset >= 45 + 25
