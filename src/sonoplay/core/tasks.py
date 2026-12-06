import asyncio
from collections.abc import Coroutine
import logging

logger = logging.getLogger(__name__)

_background_tasks: set[asyncio.Task[None]] = set()


def _forget_and_log_failure(task: asyncio.Task[None]) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("background task %s failed", task.get_name(), exc_info=exc)


def spawn(coro: Coroutine[None, None, None], *, name: str) -> asyncio.Task[None]:
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_forget_and_log_failure)
    return task


async def cancel_background_tasks() -> None:
    pending = list(_background_tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def spawn_on(loop: asyncio.AbstractEventLoop, coro: Coroutine[None, None, None], *, name: str) -> None:
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        spawn(coro, name=name)
    else:
        loop.call_soon_threadsafe(lambda: spawn(coro, name=name))
