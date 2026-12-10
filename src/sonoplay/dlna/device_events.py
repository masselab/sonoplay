from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sonoplay.dlna.dlna_device import DlnaDevice
    from sonoplay.dlna.virtual.devices import VirtualDlnaDevice

type DisconnectListener = Callable[[DlnaDevice | VirtualDlnaDevice], Awaitable[None]]

_disconnect_listeners: list[DisconnectListener] = []


def on_device_disconnected(listener: DisconnectListener) -> None:
    _disconnect_listeners.append(listener)


async def announce_device_disconnected(device: DlnaDevice | VirtualDlnaDevice) -> None:
    await asyncio.gather(*(listener(device) for listener in _disconnect_listeners))
