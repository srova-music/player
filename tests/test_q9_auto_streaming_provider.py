"""Q9: Automatic streaming-provider memory acceptance tests."""

from types import SimpleNamespace

import pytest

import src.main_headless as backend


class FakeCurrentnessGate:
    def __init__(self):
        self.current = object()

    def run_if_current(self, ticket, effect):
        if ticket is not self.current:
            return False
        effect()
        return True


@pytest.fixture
def provider_state(monkeypatch):
    gate = FakeCurrentnessGate()
    saved = []

    monkeypatch.setattr(
        backend, "_APP_SETTINGS", dict(backend._APP_SETTINGS)
    )
    monkeypatch.setattr(backend, "_TM_COORDINATOR", gate)

    def save():
        saved.append(
            backend._APP_SETTINGS.get(
                "infinite_play_last_streaming_provider"
            )
        )
        return True

    monkeypatch.setattr(backend, "_save_app_settings", save)

    backend._APP_SETTINGS[
        "infinite_play_last_streaming_provider"
    ] = None

    return SimpleNamespace(gate=gate, saved=saved)


def test_unknown_startup_does_not_import_legacy_manual_provider(
    provider_state,
):
    backend._APP_SETTINGS["infinite_play_provider"] = "qobuz"

    assert backend._infinite_play_saved_provider() is None
    assert backend._effective_infinite_play_provider() is None


def test_genuine_tidal_start_updates_provider(provider_state):
    assert backend._remember_infinite_play_streaming_start(
        "tidal", provider_state.gate.current
    )

    assert backend._infinite_play_saved_provider() == "tidal"
    assert provider_state.saved == ["tidal"]


def test_genuine_qobuz_start_updates_provider(provider_state):
    assert backend._remember_infinite_play_streaming_start(
        "qobuz", provider_state.gate.current
    )

    assert backend._infinite_play_saved_provider() == "qobuz"
    assert provider_state.saved == ["qobuz"]


def test_superseded_start_cannot_overwrite(provider_state):
    stale_ticket = object()

    assert backend._remember_infinite_play_streaming_start(
        "qobuz", provider_state.gate.current
    )

    assert not backend._remember_infinite_play_streaming_start(
        "tidal", stale_ticket
    )

    assert backend._infinite_play_saved_provider() == "qobuz"
    assert provider_state.saved == ["qobuz"]


def test_invalid_or_missing_start_cannot_update(provider_state):
    assert not backend._remember_infinite_play_streaming_start(
        "spotify", provider_state.gate.current
    )
    assert not backend._remember_infinite_play_streaming_start(
        "tidal", None
    )

    assert backend._infinite_play_saved_provider() is None
    assert provider_state.saved == []


def test_repeat_start_does_not_rewrite_settings(provider_state):
    ticket = provider_state.gate.current

    assert backend._remember_infinite_play_streaming_start(
        "tidal", ticket
    )
    assert backend._remember_infinite_play_streaming_start(
        "tidal", ticket
    )

    assert provider_state.saved == ["tidal"]


def test_tlr_streaming_ticket_can_update_memory(provider_state):
    # Currentness, not the recommendation origin, controls memory.
    assert backend._remember_infinite_play_streaming_start(
        "qobuz", provider_state.gate.current
    )

    assert backend._infinite_play_saved_provider() == "qobuz"


def test_unavailable_remembered_provider_does_not_fallback(
    provider_state, monkeypatch
):
    backend._APP_SETTINGS[
        "infinite_play_last_streaming_provider"
    ] = "qobuz"

    monkeypatch.setattr(
        backend, "_tidal_login_snapshot", lambda: True
    )
    monkeypatch.setattr(
        backend, "_qobuz_infinite_play_available",
        lambda: False,
    )

    assert backend._effective_infinite_play_provider() is None
    assert backend._infinite_play_saved_provider() == "qobuz"


def test_available_remembered_provider_is_effective(
    provider_state, monkeypatch
):
    monkeypatch.setattr(
        backend, "_tidal_login_snapshot", lambda: True
    )
    monkeypatch.setattr(
        backend, "_qobuz_infinite_play_available",
        lambda: True,
    )

    backend._APP_SETTINGS[
        "infinite_play_last_streaming_provider"
    ] = "tidal"

    assert backend._effective_infinite_play_provider() == "tidal"

    backend._APP_SETTINGS[
        "infinite_play_last_streaming_provider"
    ] = "qobuz"

    assert backend._effective_infinite_play_provider() == "qobuz"


def test_manual_provider_setting_rejected_without_side_effect(
    provider_state,
):
    original = dict(backend._APP_SETTINGS)

    with pytest.raises(ValueError, match="automatically"):
        backend._set_tidal_infinite_play_settings(
            enabled=True,
            mode="surprise_me",
            provider="qobuz",
        )

    assert backend._APP_SETTINGS == original
    assert provider_state.saved == []


@pytest.mark.parametrize(
    "mode",
    ["same_artist", "similar_artist", "surprise_me"],
)
def test_all_three_modes_remain_available(
    provider_state, monkeypatch, mode
):
    monkeypatch.setattr(
        backend, "_tidal_login_snapshot", lambda: True
    )
    monkeypatch.setattr(
        backend, "_qobuz_infinite_play_available",
        lambda: False,
    )

    state = backend._set_tidal_infinite_play_settings(
        enabled=True,
        mode=mode,
    )

    assert state["enabled"] is True
    assert state["mode"] == mode
    assert state["provider"] is None


def test_qobuz_hardware_proof_records_current_provider(
    provider_state, monkeypatch
):
    ticket = provider_state.gate.current

    monkeypatch.setattr(
        backend, "_QOBUZ_HARDWARE_CLOCK_PENDING", None
    )
    monkeypatch.setattr(
        backend, "_QOBUZ_ACTIVE_TRACK_ID", "900"
    )
    monkeypatch.setattr(
        backend, "_QOBUZ_ACTIVE_QUEUE_ID", "qobuz:900"
    )
    monkeypatch.setattr(
        backend, "PLAYBACK_START_TIME",
        backend.PLAYBACK_START_TIME,
    )
    monkeypatch.setattr(
        backend,
        "_qobuz_hardware_playback_committed",
        lambda: True,
    )

    assert backend._arm_qobuz_hardware_clock_commit(
        900,
        "qobuz:900",
        playback_ticket=ticket,
    )

    assert backend._infinite_play_saved_provider() is None

    assert backend._maybe_commit_qobuz_hardware_clock_ready()

    assert backend._infinite_play_saved_provider() == "qobuz"


def test_stale_qobuz_hardware_proof_cannot_change_provider(
    provider_state, monkeypatch
):
    stale = object()

    monkeypatch.setattr(
        backend, "_QOBUZ_HARDWARE_CLOCK_PENDING", None
    )
    monkeypatch.setattr(
        backend, "_QOBUZ_ACTIVE_TRACK_ID", "901"
    )
    monkeypatch.setattr(
        backend, "_QOBUZ_ACTIVE_QUEUE_ID", "qobuz:901"
    )
    monkeypatch.setattr(
        backend, "PLAYBACK_START_TIME",
        backend.PLAYBACK_START_TIME,
    )
    monkeypatch.setattr(
        backend,
        "_qobuz_hardware_playback_committed",
        lambda: True,
    )

    assert backend._arm_qobuz_hardware_clock_commit(
        901,
        "qobuz:901",
        playback_ticket=stale,
    )

    assert backend._maybe_commit_qobuz_hardware_clock_ready()

    assert backend._infinite_play_saved_provider() is None
    assert provider_state.saved == []
