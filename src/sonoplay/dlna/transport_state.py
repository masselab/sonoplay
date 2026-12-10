from enum import StrEnum
import logging

logger = logging.getLogger(__name__)


class TransportState(StrEnum):
    PLAYING = "PLAYING"
    PAUSED_PLAYBACK = "PAUSED_PLAYBACK"
    TRANSITIONING = "TRANSITIONING"
    STOPPED = "STOPPED"
    NO_MEDIA_PRESENT = "NO_MEDIA_PRESENT"
    RECORDING = "RECORDING"
    PAUSED_RECORDING = "PAUSED_RECORDING"


_TRANSPORT_STATE_BY_VALUE = {state.value: state for state in TransportState}


def parse_transport_state(raw: str | None) -> TransportState | None:
    if raw is None:
        return None
    state = _TRANSPORT_STATE_BY_VALUE.get(raw.strip().upper())
    if state is None and raw.strip():
        logger.debug("ignoring unknown transport state %r", raw)
    return state
