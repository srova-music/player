"""Q9 additional coordinator-sequence and persistence tests."""

import ast
import json
from pathlib import Path

import pytest

import src.main_headless as backend


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def state(monkeypatch, tmp_path):
    settings = dict(backend._APP_SETTINGS)

    settings["infinite_play_last_streaming_provider"] = None

    monkeypatch.setattr(
        backend, "_APP_SETTINGS", settings
    )

    monkeypatch.setattr(
        backend,
        "_APP_SETTINGS_FILE",
        str(tmp_path / "config" / "settings.json"),
    )

    coordinator = type(backend._TM_COORDINATOR)()

    monkeypatch.setattr(
        backend, "_TM_COORDINATOR", coordinator
    )

    return coordinator


def start(state, provider, recording_id):
    ticket = state.begin_normal(recording_id)

    assert backend._remember_infinite_play_streaming_start(
        provider, ticket
    )

    return ticket


def test_tidal_followed_by_qobuz(state):
    start(state, "tidal", "tidal:101")

    assert backend._infinite_play_saved_provider() == "tidal"

    start(state, "qobuz", "qobuz:202")

    assert backend._infinite_play_saved_provider() == "qobuz"


def test_qobuz_followed_by_tidal(state):
    start(state, "qobuz", "qobuz:101")

    assert backend._infinite_play_saved_provider() == "qobuz"

    start(state, "tidal", "tidal:202")

    assert backend._infinite_play_saved_provider() == "tidal"


def test_superseded_cross_provider_event_cannot_overwrite(state):
    old = start(state, "tidal", "tidal:101")

    start(state, "qobuz", "qobuz:202")

    assert not backend._remember_infinite_play_streaming_start(
        "tidal", old
    )

    assert backend._infinite_play_saved_provider() == "qobuz"


def test_provider_memory_survives_settings_reload(
    state, monkeypatch
):
    backend._APP_SETTINGS["tidal_infinite_play"] = True
    backend._APP_SETTINGS[
        "tidal_infinite_play_mode"
    ] = "surprise_me"

    start(state, "qobuz", "qobuz:301")

    settings_path = Path(backend._APP_SETTINGS_FILE)

    assert settings_path.is_file()

    saved = json.loads(settings_path.read_text())

    assert saved[
        "infinite_play_last_streaming_provider"
    ] == "qobuz"

    assert saved["tidal_infinite_play"] is True

    monkeypatch.setattr(
        backend,
        "_APP_SETTINGS",
        {
            "infinite_play_last_streaming_provider": None,
            "tidal_infinite_play": False,
            "tidal_infinite_play_mode": "similar_artist",
        },
    )

    backend._load_app_settings()

    assert backend._infinite_play_saved_provider() == "qobuz"
    assert backend._tidal_infinite_play_enabled() is True
    assert backend._tidal_infinite_play_mode() == "surprise_me"


def test_legacy_manual_choice_is_not_migrated_as_playback(
    state,
):
    path = Path(backend._APP_SETTINGS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)

    path.write_text(
        json.dumps({
            "infinite_play_provider": "qobuz",
            "tidal_infinite_play": True,
        }),
        encoding="utf-8",
    )

    backend._load_app_settings()

    assert backend._infinite_play_saved_provider() is None
    assert backend._APP_SETTINGS.get(
        "infinite_play_provider"
    ) is None

    assert backend._tidal_infinite_play_enabled() is True


def test_provider_memory_does_not_toggle_infinite_play(state):
    backend._APP_SETTINGS["tidal_infinite_play"] = False

    start(state, "tidal", "tidal:401")

    assert backend._tidal_infinite_play_enabled() is False

    backend._APP_SETTINGS["tidal_infinite_play"] = True

    start(state, "qobuz", "qobuz:402")

    assert backend._tidal_infinite_play_enabled() is True


def test_remember_calls_only_in_streaming_commit_paths():
    source = (
        ROOT / "src" / "main_headless.py"
    ).read_text(encoding="utf-8")

    tree = ast.parse(source)

    callers = []

    def visit(node, parents):
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            parents = parents + (node.name,)

        if isinstance(node, ast.Call):
            func = node.func

            if (
                isinstance(func, ast.Name)
                and func.id
                    == "_remember_infinite_play_streaming_start"
            ):
                callers.append(parents[-1])

        for child in ast.iter_child_nodes(node):
            visit(child, parents)

    visit(tree, ())

    assert sorted(callers) == sorted([
        "_tm_complete_original_tidal",
        "play_queue_index",
        "_maybe_commit_qobuz_hardware_clock_ready",
    ])


def test_failed_tidal_start_has_explicit_result_guards():
    source = (
        ROOT / "src" / "main_headless.py"
    ).read_text(encoding="utf-8")

    assert "if player.load(uri) is False:" in source
    assert "if player.play() is False:" in source

    assert (
        '_remember_infinite_play_streaming_start('
        '"tidal", _tm_ticket)'
    ) in source


def test_tlr_memory_does_not_enable_autofill():
    source = (
        ROOT / "src" / "main_headless.py"
    ).read_text(encoding="utf-8")

    tree = ast.parse(source)

    autofill = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_autofill_queue"
    ]

    assert len(autofill) == 1

    body = ast.get_source_segment(
        source, autofill[0]
    )

    assert "Origin.NORMAL" in body
    assert "_TM_COORDINATOR.is_current" in body
    assert "limit=10" in body
