"""QUEUE-CLEAR-1 regression tests.

Exercise the accepted production HTTP Clear All branch and
PlaybackCoordinator through the existing synthetic test harness.

No network, audio DAC, installed application, or service HOME.
"""

from pathlib import Path
import importlib.util
import inspect
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from time_machine_coordinator import Origin
ORIGINAL = ROOT / "tests" / "test_time_machine_normal_isolation.py"

spec = importlib.util.spec_from_file_location(
    "_queue_clear_original_isolation",
    ORIGINAL,
)

if spec is None or spec.loader is None:
    raise RuntimeError("Original isolation harness unavailable")

module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

harnesses = [
    obj
    for obj in vars(module).values()
    if inspect.isclass(obj)
    and obj.__module__ == module.__name__
    and "run_get" in obj.__dict__
    and "namespace" in obj.__dict__
]

if len(harnesses) != 1:
    raise RuntimeError(
        f"Expected one HTTP fixture; found {len(harnesses)}"
    )

Harness = harnesses[0]


def new_case():
    case = Harness(methodName="runTest")
    case.setUp()

    # The extracted production HTTP branch executes in an isolated
    # namespace rather than main_headless's real module globals.
    # Supply the Origin enum imported by the production module.
    original_namespace = case.namespace

    def namespace():
        ns = original_namespace()
        ns["Origin"] = Origin
        return ns

    case.namespace = namespace
    return case


def clear_all(case):
    return case.run_get(
        "self.path == '/tidal/queue/clear'",
        "/tidal/queue/clear",
    )


def set_direct_local_context(
    case, track_id, *, context_track_id=None
):
    """Supply the independently owned Local playback state."""
    context_track_id = (
        track_id
        if context_track_id is None
        else context_track_id
    )

    original_namespace = case.namespace

    def namespace():
        ns = original_namespace()

        ns["LOCAL_PLAYBACK_ACTIVE"] = True

        ns["LOCAL_PLAYBACK_CONTEXT"] = {
            "track_id": context_track_id,
            "context_type": "local_album",
            "track_ids": list(case.queue),
            "current_index": 0,
        }

        ns["CURRENT_CONTEXT"] = {
            "track_id": context_track_id,
            "context_type": "local_album",
        }

        ns["_is_local_playback_context"] = lambda: True

        return ns

    case.namespace = namespace


def test_direct_local_active_clear_all_must_stop_and_retire():
    case = new_case()

    assert case.queue
    track_id = str(case.queue[0])
    assert track_id.startswith("local:")

    # Genuine My Music-only album queue.
    case.queue[:] = [track_id, "local:next"]
    case.original[:] = list(case.queue)

    set_direct_local_context(case, track_id)

    old = case.coord.begin_other(Origin.DIRECT, track_id)

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.original == []

    # This is the expected RED assertion in accepted V2.2.
    assert not case.coord.is_current(old), (
        "REGRESSION: direct Local ticket survived Clear All"
    )

    assert case.coord.snapshot()["playback_origin"] == "idle"
    assert "player-stop" in case.calls
    assert "status-reset" in case.calls
    assert "save" in case.calls



def test_direct_local_unrelated_queue_remains_isolated():
    case = new_case()

    local_id = str(case.queue[0])
    assert local_id.startswith("local:")

    case.queue[:] = ["qobuz:44", "221"]
    case.original[:] = list(case.queue)

    set_direct_local_context(case, local_id)

    old = case.coord.begin_other(
        Origin.DIRECT, local_id
    )

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.coord.is_current(old)
    assert "player-stop" not in case.calls
    assert "status-reset" not in case.calls


def test_direct_local_context_mismatch_remains_isolated():
    case = new_case()

    local_id = str(case.queue[0])
    assert local_id.startswith("local:")

    set_direct_local_context(
        case,
        local_id,
        context_track_id="local:unrelated",
    )

    old = case.coord.begin_other(
        Origin.DIRECT, local_id
    )

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.coord.is_current(old)
    assert "player-stop" not in case.calls
    assert "status-reset" not in case.calls


def test_normal_owned_local_clear_all_remains_correct():
    case = new_case()

    old = case.coord.begin_normal(str(case.queue[0]))

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert not case.coord.is_current(old)
    assert case.coord.snapshot()["playback_origin"] == "idle"
    assert "player-stop" in case.calls
    assert "status-reset" in case.calls


def test_direct_qobuz_remains_isolated():
    case = new_case()

    old = case.coord.begin_other(
        Origin.DIRECT,
        "qobuz:987654",
    )

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.coord.is_current(old)
    assert case.coord.snapshot()["playback_origin"] == "direct"
    assert "player-stop" not in case.calls
    assert "status-reset" not in case.calls


def test_time_machine_local_remains_isolated():
    case = new_case()

    with case.coord._lock:
        old = case.coord._begin(
            Origin.TIME_MACHINE,
            str(case.queue[0]),
            "tm:protected",
        )

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.coord.is_current(old)
    assert case.coord.snapshot()["playback_origin"] == "time_machine"
    assert "player-stop" not in case.calls
    assert "status-reset" not in case.calls


def test_radio_remains_isolated():
    case = new_case()

    old = case.coord.begin_other(
        Origin.RADIO,
        "radio:station",
    )

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.coord.is_current(old)
    assert "player-stop" not in case.calls
    assert "status-reset" not in case.calls


def test_unrelated_direct_origin_remains_isolated():
    case = new_case()

    old = case.coord.begin_other(
        Origin.DIRECT,
        "other:independent",
    )

    result = clear_all(case)

    assert result["result"] == "ok"
    assert case.queue == []
    assert case.coord.is_current(old)
    assert "player-stop" not in case.calls
    assert "status-reset" not in case.calls
