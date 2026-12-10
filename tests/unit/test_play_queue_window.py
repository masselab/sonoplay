from unittest.mock import AsyncMock, patch

from plex_factories import make_play_queue, make_play_queue_page, make_plex_lib, make_plex_server
import pytest

from sonoplay.plex.models import PlexTrack
from sonoplay.plex.play_queue import PlayQueue, PlayQueueKey, parse_play_queue_key

TOTAL = 100
PAGE = 10


def _track(offset: int) -> PlexTrack:
    return PlexTrack.model_validate({"key": f"/t/{offset}", "ratingKey": str(offset), "playQueueItemID": offset})


def _page_around(start: int, *, selected: int | None = None, total: int | None = TOTAL):
    selected_offset = start if selected is None else selected
    return make_play_queue_page(
        tuple(_track(offset) for offset in range(start, start + PAGE)),
        selected_item_id=selected_offset,
        selected_offset=selected_offset,
        total=total,
    )


def _queue_loaded_around(start: int) -> PlayQueue:
    queue = make_play_queue(page=_page_around(start))
    queue.fetched_pages = 0

    async def more(after: bool = True) -> bool:
        queue.fetched_pages += 1
        if after:
            last = queue.last_offset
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

    assert queue.last_offset >= 45 + 25


def test_loaded_window_starts_where_the_selected_item_sits_in_the_page() -> None:
    queue = make_play_queue(page=_page_around(40, selected=43))

    assert (queue.start_offset, queue.selected_offset, queue.last_offset) == (40, 43, 49)


async def test_page_without_its_selected_item_indexes_from_zero_and_never_pages() -> None:
    page = make_play_queue_page(tuple(_track(offset) for offset in range(PAGE)), selected_item_id=999, total=TOTAL)
    queue = make_play_queue(page=page)
    queue.more = AsyncMock(return_value=True)

    assert (await queue.track(5)).rating_key == "5"
    queue.more.assert_not_awaited()


def test_queue_without_a_total_is_unlimited_and_cannot_shuffle() -> None:
    queue = make_play_queue(page=_page_around(0, total=None))

    assert queue.total_count == float("inf")
    assert not queue.allow_shuffle


async def test_load_fetches_the_key_without_own_and_builds_the_window() -> None:
    plex_lib = make_plex_lib(make_plex_server())
    key = PlayQueueKey(7, (("own", "1"), ("window", "200")))
    fetch = AsyncMock(return_value=_page_around(40, selected=41))

    with patch("sonoplay.plex.play_queue._fetch_page", fetch):
        queue = await PlayQueue.load(key, plex_lib)

    fetch.assert_awaited_once_with(plex_lib, "/playQueues/7?window=200")
    assert (queue.start_offset, queue.selected_offset) == (40, 41)


async def test_refresh_to_another_queue_fetches_the_new_id_and_keeps_the_selected_item() -> None:
    queue = make_play_queue(page=_page_around(40, selected=42))
    fetch = AsyncMock(return_value=_page_around(38, selected=40))

    with patch("sonoplay.plex.play_queue._fetch_page", fetch):
        await queue.refresh_queue(9)

    assert fetch.await_args.args[1] == "/playQueues/9"
    assert (queue.start_offset, queue.selected_offset) == (38, 42)


def test_more_pages_around_the_edge_item_without_the_previous_window_params() -> None:
    key = PlayQueueKey(7, (("own", "1"), ("center", "3")))

    assert key.page_path(55, after=True) == "/playQueues/7?own=1&includeAfter=1&includeBefore=0&center=55"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/playQueues/123", PlayQueueKey(123)),
        ("/playQueues/123?own=1&window=200", PlayQueueKey(123, (("own", "1"), ("window", "200")))),
    ],
)
def test_parse_play_queue_key_accepts_play_queue_paths(raw: str, expected: PlayQueueKey) -> None:
    assert parse_play_queue_key(raw) == expected


@pytest.mark.parametrize(
    "raw", ["/library/metadata/1", "/playQueues/abc", "/playQueues/", "http://evil/playQueues/1", ""]
)
def test_parse_play_queue_key_rejects_other_keys(raw: str) -> None:
    assert parse_play_queue_key(raw) is None
