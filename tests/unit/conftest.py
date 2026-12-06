from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.plex.adapters import PlexDlnaAdapter

type FakeDlnaFactory = Callable[[str], MagicMock]


def _fake_dlna_device(uuid: str) -> MagicMock:
    dlna = MagicMock(spec=DlnaDevice)
    dlna.uuid = uuid
    dlna.name = "Denon HEOS"
    dlna.volume_min = 0
    dlna.volume_max = 100
    dlna.volume_step = 1
    dlna.get_subscribe_timeout = MagicMock(return_value=300)
    dlna.stop_subscribe = MagicMock()
    return dlna


@pytest.fixture
def make_fake_dlna() -> FakeDlnaFactory:
    return _fake_dlna_device


@pytest.fixture
def uninitialized_adapter() -> PlexDlnaAdapter:
    return object.__new__(PlexDlnaAdapter)
