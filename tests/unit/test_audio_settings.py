from unittest.mock import MagicMock

from sonoplay.settings.datastore import JSONDataStore
from sonoplay.web.schemas import AudioSettingsUpdate


def _make_store():
    mock_settings = MagicMock()
    mock_settings.load_meta.return_value = {}
    return JSONDataStore(mock_settings)


def _saved_audio_settings(store: JSONDataStore) -> dict[str, int | None]:
    return store._settings.save_meta.call_args.args[0]["audio_settings"]


def test_update_audio_settings_changes_only_the_sample_rate():
    store = _make_store()
    store.update_audio_settings({"sample_rate_hz": 44100})
    assert _saved_audio_settings(store) == {"sample_rate_hz": 44100}


def test_update_audio_settings_changes_only_the_bitrate():
    store = _make_store()
    store.update_audio_settings({"bitrate_kbps": 320})
    assert _saved_audio_settings(store) == {"bitrate_kbps": 320}


def test_audio_settings_update_keeps_null_fields_and_turns_zero_into_no_limit():
    payload = AudioSettingsUpdate.model_validate({"bitrate_kbps": 0, "sample_rate_hz": None})
    assert payload.changes() == {"bitrate_kbps": None}


def test_audio_settings_update_keeps_a_positive_limit():
    assert AudioSettingsUpdate(sample_rate_hz=48000).changes() == {"sample_rate_hz": 48000}
