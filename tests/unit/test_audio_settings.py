from unittest.mock import MagicMock

from sonoplay.settings import Settings
from sonoplay.settings.datastore import AudioSettings, JSONDataStore, MetaRecord
from sonoplay.web.schemas import AudioSettingsUpdate


def _make_store():
    mock_settings = MagicMock()
    mock_settings.load_meta.return_value = MetaRecord()
    return JSONDataStore(mock_settings)


def _saved_audio_settings(store: JSONDataStore) -> dict[str, int | None]:
    return store._settings.save_meta.call_args.args[0].audio_settings.model_dump(exclude_unset=True)


def test_update_audio_settings_changes_only_the_sample_rate():
    store = _make_store()
    store.update_audio_settings(AudioSettingsUpdate(sample_rate_hz=44100).applied_to)
    assert _saved_audio_settings(store) == {"sample_rate_hz": 44100}


def test_update_audio_settings_changes_only_the_bitrate():
    store = _make_store()
    store.update_audio_settings(AudioSettingsUpdate(bitrate_kbps=320).applied_to)
    assert _saved_audio_settings(store) == {"bitrate_kbps": 320}


def test_audio_settings_update_keeps_null_fields_and_turns_zero_into_no_limit():
    payload = AudioSettingsUpdate.model_validate({"bitrate_kbps": 0, "sample_rate_hz": None})
    assert payload.applied_to(AudioSettings()).model_dump(exclude_unset=True) == {"bitrate_kbps": None}


def test_audio_settings_update_keeps_a_positive_limit():
    updated = AudioSettingsUpdate(sample_rate_hz=48000).applied_to(AudioSettings(bitrate_kbps=320))
    assert updated.model_dump(exclude_unset=True) == {"bitrate_kbps": 320, "sample_rate_hz": 48000}


def test_stored_audio_settings_layer_over_the_environment_defaults_without_changing_settings(tmp_path):
    env = Settings(config_path=str(tmp_path), audio_transcode_threshold_kbps=900)
    store = JSONDataStore(env)
    store.update_audio_settings(AudioSettingsUpdate(sample_rate_hz=44100).applied_to)

    resolved = store.get_audio_settings()

    assert (resolved.bitrate_kbps, resolved.sample_rate_hz) == (900, 44100)
    assert env.audio_transcode_max_sample_rate_hz == 48000
