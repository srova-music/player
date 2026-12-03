"""QUEUE-CLEAR-1: real backend function post-clear contracts.

Production functions are extracted from the actual source AST.
The player, GLib scheduler, and HTTP request remain synthetic.

No SROVA runtime, DAC, music root or network access.
"""

import ast
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from time_machine_coordinator import Origin, PlaybackTicket

HELPERS = ROOT / "tests/test_queue_clear_direct_local_regression.py"
spec = importlib.util.spec_from_file_location(
    "_queue_clear_qc3c_helpers",
    HELPERS,
)

assert spec is not None and spec.loader is not None

helpers = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = helpers
spec.loader.exec_module(helpers)

BACKEND = ROOT / "src/main_headless.py"
SOURCE_TEXT = BACKEND.read_text(encoding="utf-8")
SOURCE_AST = ast.parse(SOURCE_TEXT)


def install_real_function(namespace, name):
    matches = [
        node
        for node in SOURCE_AST.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]
    assert len(matches) == 1, (name, len(matches))
    module = ast.Module(body=[matches[0]], type_ignores=[])
    exec(compile(module, str(BACKEND), "exec"), namespace)


def fixture(tmp_path):
    case = helpers.new_case()

    local_id = str(case.queue[0])
    assert local_id.startswith("local:")

    case.queue[:] = [local_id, "local:next"]
    case.original[:] = list(case.queue)

    helpers.set_direct_local_context(case, local_id)

    ticket = case.coord.begin_other(Origin.DIRECT, local_id)
    ns = case.namespace()

    scheduled = []
    ns["PlaybackTicket"] = PlaybackTicket
    ns["Origin"] = Origin
    ns["GLib"] = SimpleNamespace(
        idle_add=lambda fn: scheduled.append(fn)
    )

    ns["logger"] = logging.getLogger("queue-clear-qc3c")
    ns["RADIO_MODE"] = False
    ns["CURRENT_RADIO"] = None
    ns["CURRENT_RADIO_METADATA"] = {}
    ns["CURRENT_STREAM_INFO"] = {
        "source": "local",
        "channels": 2,
    }
    ns["CURRENT_CONTEXT"] = {
        "track_id": local_id,
        "title": "Previous Local Song",
        "artist": "Previous Artist",
        "cover": "previous-artwork",
        "context_type": "local_album",
        "context_id": "local-album:test",
    }
    ns["PLAYBACK_START_TIME"] = 123.0
    ns["PLAY_QUEUE_PENDING_AFTER_CONTEXT"] = False
    ns["REPEAT_MODE"] = "off"
    ns["SHUFFLE_ON"] = False
    ns["PAUSED_PIPELINE_RELEASED"] = False

    ns["_set_player_live_radio_mode"] = (
        lambda *args, **kwargs: None
    )
    ns["_set_current_radio_artwork"] = lambda value: None

    ns["os"] = os
    ns["json"] = json
    ns["threading"] = threading
    ns["_QUEUE_FILE"] = str(tmp_path / "queue.json")
    ns["_QUEUE_SAVE_LOCK"] = threading.Lock()
    ns["_QUEUE_SAVE_GENERATION"] = 0
    ns["INFINITE_PLAY_HISTORY"] = []
    ns["INFINITE_PLAY_HISTORY_LIMIT"] = 100

    for name in (
        "_clear_local_playback_context",
        "_reset_idle_playback_context",
        "_is_local_playback_context",
        "_is_local_album_playback_context",
        "_play_local_context_index",
        "play_next_local_track",
        "_tidal_next_payload",
        "_tidal_resume_payload",
        "save_queue",
        "load_queue",
    ):
        install_real_function(ns, name)

    # The production reset clears both Local context and now-playing
    # metadata. Use that real reset rather than the older mock.
    real_reset = ns["_reset_idle_playback_context"]

    def reset_with_evidence():
        case.calls.append("real-status-reset")
        real_reset()

    ns["_reset_idle_playback_context"] = reset_with_evidence

    # Execute the real asynchronous persistence implementation, but
    # join its worker so assertions cannot race disk completion.
    real_save = ns["save_queue"]

    def synchronous_save():
        worker = real_save()
        worker.join(timeout=5)
        assert not worker.is_alive(), "Queue save did not complete"
        assert Path(ns["_QUEUE_FILE"]).is_file()

    ns["save_queue"] = synchronous_save

    ns["_cancel_qobuz_for_queue_transition"] = lambda reason: None
    ns["_require_audio_output_for_playback"] = lambda reason: None
    ns["_resume_position_for_track"] = lambda track_id: 0.0

    # Synthetic status adapter: derives validity strictly from the
    # real state-reset outputs, not the app's full status function.
    def synthetic_status(player):
        current = (
            ns["LOCAL_PLAYBACK_CONTEXT"].get("track_id")
            or ns["CURRENT_CONTEXT"].get("track_id")
        )
        return {
            "current_track_valid": bool(current),
            "current_track_id": current,
            "source": "local" if current else None,
        }

    ns["_status_playback_context"] = synthetic_status

    return case, ns, ticket, scheduled


def execute_clear(case, ns):
    exec(
        helpers.module.branch_test(
            "self.path == '/tidal/queue/clear'"
        ),
        ns,
    )
    request = helpers.module.FakeRequest(
        "/tidal/queue/clear"
    )
    ns["only_branch"](request)
    assert request.results == [{"result": "ok"}]


def assert_cleared(case, ns, ticket):
    assert not case.coord.is_current(ticket)
    assert case.coord.snapshot()["playback_origin"] == "idle"

    assert ns["PLAY_QUEUE"] == []
    assert ns["ORIGINAL_QUEUE"] == []
    assert ns["PLAY_QUEUE_META_CACHE"] == {}
    assert ns["QUEUE_INDEX"] == 0

    assert ns["LOCAL_PLAYBACK_ACTIVE"] is False
    assert ns["LOCAL_PLAYBACK_CONTEXT"] == {}

    for key in ("track_id", "title", "artist", "cover"):
        assert ns["CURRENT_CONTEXT"][key] is None

    assert ns["PLAYBACK_START_TIME"] is None
    assert "player-stop" in case.calls
    assert "real-status-reset" in case.calls


def test_clear_all_really_resets_local_status_play_and_next(tmp_path):
    case, ns, old_ticket, scheduled = fixture(tmp_path)

    assert ns["LOCAL_PLAYBACK_ACTIVE"] is True
    assert ns["CURRENT_CONTEXT"]["title"] == "Previous Local Song"

    execute_clear(case, ns)
    assert_cleared(case, ns, old_ticket)

    status = ns["_status_playback_context"](ns["APP_INSTANCE"].player)
    assert status["current_track_valid"] is False
    assert status["current_track_id"] is None

    # Exercise the production Resume and Next dispatch functions.
    resume = ns["_tidal_resume_payload"]()
    assert resume["result"] == "idle"

    next_result = ns["_tidal_next_payload"]()
    assert next_result["result"] == "next"

    # Neither operation may schedule a stale playback request.
    assert scheduled == []
    assert ns["PLAY_QUEUE"] == []
    assert ns["LOCAL_PLAYBACK_CONTEXT"] == {}


def test_delayed_local_successor_cannot_resurrect_cleared_queue(tmp_path):
    case, ns, old_ticket, scheduled = fixture(tmp_path)

    # Schedule an actual Local album successor before Clear All.
    assert ns["play_next_local_track"](
        _tm_ticket=old_ticket
    ) is True
    assert len(scheduled) == 1

    def forbidden_local_reload(*args, **kwargs):
        raise AssertionError(
            "Stale Local successor restarted playback"
        )

    ns["_local_library_play_payload"] = forbidden_local_reload

    execute_clear(case, ns)
    assert_cleared(case, ns, old_ticket)

    # A previously queued GLib callback now runs after Clear All.
    callback = scheduled.pop(0)
    assert callback() is False

    assert ns["PLAY_QUEUE"] == []
    assert ns["LOCAL_PLAYBACK_CONTEXT"] == {}
    assert not scheduled


def test_cleared_queue_persists_empty_after_reload(tmp_path):
    case, ns, old_ticket, scheduled = fixture(tmp_path)

    execute_clear(case, ns)
    assert_cleared(case, ns, old_ticket)

    stored = json.loads(Path(ns["_QUEUE_FILE"]).read_text())

    assert stored["queue"] == []
    assert stored["original_queue"] == []
    assert stored["meta_cache"] == {}
    assert stored["queue_index"] == 0

    # Simulate stale in-memory queue entries before reloading.
    ns["PLAY_QUEUE"].append("local:obsolete")
    ns["ORIGINAL_QUEUE"].append("local:obsolete")
    ns["PLAY_QUEUE_META_CACHE"]["local:obsolete"] = {
        "title": "Obsolete"
    }
    ns["QUEUE_INDEX"] = 1

    # Real production load_queue restores the saved empty state.
    ns["load_queue"]()

    assert ns["PLAY_QUEUE"] == []
    assert ns["ORIGINAL_QUEUE"] == []
    assert ns["PLAY_QUEUE_META_CACHE"] == {}
    assert ns["QUEUE_INDEX"] == 0
    assert scheduled == []
