import pytest

from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice

PLAYING = TransportState.PLAYING
PAUSED = TransportState.PAUSED_PLAYBACK
TRANSITIONING = TransportState.TRANSITIONING
STOPPED = TransportState.STOPPED


@pytest.mark.parametrize(
    ("members", "group"),
    [
        ([PAUSED, PLAYING], PLAYING),
        ([PAUSED, TRANSITIONING], TRANSITIONING),
        ([PAUSED, PAUSED], PAUSED),
        ([PAUSED, STOPPED], PAUSED),
        ([STOPPED, STOPPED], STOPPED),
    ],
)
def test_group_reports_least_settled_member(members, group):
    assert VirtualDlnaDevice._least_settled_member_state(members) == group
