"""Deterministic authenticated TM commitment and bridge ordering controls."""
import ast
from collections import deque
import ctypes
import logging
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from time_machine import TimeMachineStore
from time_machine_coordinator import PlaybackCoordinator
from time_machine_transport import TimeMachineTransportPlanner


class Guard:
    """Synthetic bridge. Only the actual planner and coordinator publish state."""

    def __init__(self):
        self.lock = threading.RLock()
        self.current = True
        self.count = self.stops = 0
        self.before = self.inside = self.after = lambda: None

    def cut(self):
        with self.lock:
            self.current = False

    def __call__(self, publish, *, validate, retiring):
        self.before()
        with self.lock:
            if not validate() or not self.current or self.count:
                return False
            self.count += 1
            publish()
            self.stops += int(retiring)
            self.inside()
        self.after()
        return True


@pytest.fixture
def rig(tmp_path):
    store = TimeMachineStore(tmp_path / "tm.json")
    first = store.add("101")["entry_id"]
    second = store.add("102")["entry_id"]
    co = PlaybackCoordinator()
    guard = Guard()
    requests, stopped = [], []

    def request(req, commit):
        assert not guard.lock._is_owned()
        assert not store._thread_lock._is_owned()
        requests.append(req.ticket)
        assert commit(req.ticket, lambda: True)
        return "playing"

    def stop(**options):
        assert not guard.lock._is_owned()
        assert not store._thread_lock._is_owned()
        stopped.append(options)

    plan = TimeMachineTransportPlanner(store, co, request, stop)
    assert plan.select(first)["outcome"] == "playing"
    old = co.current_ticket()
    return SimpleNamespace(store=store, first=first, second=second, co=co,
                           plan=plan, old=old, guard=guard, requests=requests, stopped=stopped)


def advance(rig):
    return rig.plan.advance(rig.old, natural_end=True, eos_guard=rig.guard)


def state(rig):
    return rig.plan.snapshot(), rig.co._planned_next_entry_id


def assert_denied(rig, before):
    assert advance(rig) == {"outcome": "stale"}
    assert state(rig) == before and rig.co.current_ticket() is rig.old
    assert rig.requests == [rig.old] and not rig.stopped
    assert rig.guard.count == rig.guard.stops == 0


def test_joint_commit_before_dispatch(rig):
    def observe():
        target = rig.co.current_ticket()
        assert target.entry_id == rig.second and target.generation == rig.old.generation + 1
        assert rig.plan._pending is target and not rig.plan._request_committed
        assert rig.plan._continuous and rig.requests == [rig.old]

    rig.guard.inside = observe
    assert advance(rig)["outcome"] == "playing"
    assert rig.requests == [rig.old, rig.co.current_ticket()] and rig.guard.count == 1


def test_cut_during_traversal(rig, monkeypatch):
    before = state(rig)
    destination = rig.co._tm_destination

    def cut(*args):
        assert not rig.guard.lock._is_owned()
        row = destination(*args)
        rig.guard.cut()
        return row

    monkeypatch.setattr(rig.co, "_tm_destination", cut)
    assert_denied(rig, before)


def test_cut_during_durable_read(rig, monkeypatch):
    before = state(rig)
    read = rig.store._read

    def cut():
        assert not rig.guard.lock._is_owned()
        result = read()
        rig.guard.cut()
        return result

    monkeypatch.setattr(rig.store, "_read", cut)
    assert_denied(rig, before)


def test_cut_at_guard_entry(rig):
    before = state(rig)
    rig.guard.before = rig.guard.cut
    assert_denied(rig, before)


def test_cut_during_prepared_successor_ticket(rig, monkeypatch):
    before = state(rig)
    successor = rig.co._successor

    def cut(entries, entry_id, delta=1):
        assert not rig.guard.lock._is_owned()
        assert entry_id == rig.second
        following = successor(entries, entry_id, delta)
        rig.guard.cut()
        return following

    monkeypatch.setattr(rig.co, "_successor", cut)
    assert_denied(rig, before)


def test_collection_failure_before_publication(rig, monkeypatch):
    before = state(rig)

    def failed():
        raise OSError("injected collection read failure")

    with monkeypatch.context() as patch:
        patch.setattr(rig.store, "_read", failed)
        with pytest.raises(OSError, match="injected"):
            advance(rig)
    assert state(rig) == before and rig.co.current_ticket() is rig.old
    assert rig.guard.count == 0 and rig.requests == [rig.old]


@pytest.mark.parametrize("current", [True, False], ids=["current", "stale"])
def test_retirement(rig, current):
    rig.store.delete(rig.first)
    before = state(rig)
    if not current:
        rig.guard.cut()
        assert_denied(rig, before)
        return
    assert advance(rig) == {"outcome": "no_successor", "stopped": True}
    assert rig.guard.count == rig.guard.stops == 1
    assert rig.stopped == [{"_stop_issued": True}] and rig.requests == [rig.old]
    assert rig.co.current_ticket() is None and rig.plan._pending is None
    assert rig.co.snapshot()["playback_generation"] == rig.old.generation + 1


def test_duplicate_delivery(rig):
    assert advance(rig)["outcome"] == "playing"
    target = rig.co.current_ticket()
    assert advance(rig) == {"outcome": "stale"}
    assert rig.guard.count == 1 and rig.requests == [rig.old, target]


def test_concurrent_manual_uses_original_ticket(rig):
    entering = threading.Event()
    results = []

    def manual():
        entering.set()
        results.append(rig.plan.advance(rig.old, direction=-1))

    worker = threading.Thread(target=manual, daemon=True)

    def while_guarded():
        worker.start()
        assert entering.wait(2)

    rig.guard.before = while_guarded
    assert advance(rig)["outcome"] == "playing"
    worker.join(2)
    assert not worker.is_alive() and results == [{"outcome": "stale"}]
    assert len(rig.requests) == 2 and rig.co.current_ticket().entry_id == rig.second


def test_changed_planner_state_preserved(rig):
    rig.guard.before = lambda: setattr(rig.plan, "_direction", -1)
    assert advance(rig) == {"outcome": "stale"}
    assert rig.plan._direction == -1 and rig.plan._pending is rig.old
    assert rig.co.current_ticket() is rig.old and rig.guard.count == 0
    assert rig.requests == [rig.old]


def test_changed_coordinator_state_preserved(rig):
    newer = []
    rig.guard.before = lambda: newer.append(rig.co.begin_normal("999"))
    assert advance(rig) == {"outcome": "stale"}
    assert rig.co.current_ticket() is newer[0] and rig.plan._pending is rig.old
    assert rig.guard.count == 0 and rig.requests == [rig.old]


def test_committed_successor_survives_cut(rig):
    rig.guard.after = rig.guard.cut
    assert advance(rig)["outcome"] == "playing"
    assert not rig.guard.current and rig.guard.count == 1
    assert rig.requests[-1] is rig.co.current_ticket()


def test_store_lock_stabilizes_prepared_collection(rig):
    entering = threading.Event()
    wrote = threading.Event()

    def write():
        entering.set()
        rig.store.delete(rig.second)
        wrote.set()

    worker = threading.Thread(target=write, daemon=True)

    def while_guarded():
        worker.start()
        assert entering.wait(2)
        assert rig.store._thread_lock._is_owned() and not wrote.is_set()

    rig.guard.before = while_guarded
    assert advance(rig)["outcome"] == "playing"
    worker.join(2)
    assert wrote.is_set() and not worker.is_alive()
    assert rig.requests[-1].entry_id == rig.second
    assert rig.store.resolve(rig.second) is None


def test_locks_and_reentrant_provider_commit(rig, monkeypatch):
    read = rig.store._read
    reads = []

    def checked_read():
        assert rig.plan._lock._is_owned() and rig.co._lock._is_owned()
        assert rig.store._thread_lock._is_owned() and not rig.guard.lock._is_owned()
        reads.append(1)
        return read()

    def checked_publish():
        assert rig.plan._lock._is_owned() and rig.co._lock._is_owned()
        assert rig.store._thread_lock._is_owned() and rig.guard.lock._is_owned()

    monkeypatch.setattr(rig.store, "_read", checked_read)
    rig.guard.inside = checked_publish
    assert advance(rig)["outcome"] == "playing"
    assert reads == [1] and rig.plan._request_committed


def test_manual_advance_and_stop_unchanged(rig):
    assert rig.plan.advance(rig.old, direction=1)["outcome"] == "playing"
    assert rig.co.current_ticket().entry_id == rig.second
    assert rig.plan.advance(rig.co.current_ticket(), direction=-1)["outcome"] == "playing"
    assert rig.co.current_ticket().entry_id == rig.first
    assert rig.plan.stop(rig.co.current_ticket()) and rig.stopped == [{}]
    assert rig.guard.count == 0


def audio_functions(*names):
    path = ROOT / "src/_rust/audio.py"
    tree = ast.parse(path.read_text())
    bodies = (node for cls in tree.body if isinstance(cls, ast.ClassDef) for node in cls.body)
    found = [node for node in bodies if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in found} == set(names)
    return compile(ast.Module(body=found, type_ignores=[]), str(path), "exec")


def event_rig():
    namespace = dict(deque=deque, ctypes=ctypes, logger=logging.getLogger(__name__))
    exec(audio_functions("close", "_call_int", "set_event_callback", "pump_events"), namespace)
    core = SimpleNamespace(
        _closed=False, available=True, handle=1, _call_lock=threading.RLock(),
        _pump_callbacks=None, _last_eos_receipt=0, EVENT_EOS=3,
        _notifications=deque(), _event_draining=False,
        _event_delivery_lock=threading.RLock(), _event_cb_fn=None, _event_py_cb=None,
        get_media_epoch=lambda: 7, get_completion_receipt=lambda: 1,
        _pipewire_clock_serial=0, _completion_cut=0,
    )
    namespace["_CompletionReceipt"] = lambda core, epoch, identity: SimpleNamespace(
        core=core, epoch=epoch, receipt_id=identity,
    )
    core.lib = SimpleNamespace(rac_set_event_callback=lambda *args: 0,
                               rac_pump_events=lambda handle: 0, rac_free=lambda handle: None)
    return namespace, core


def test_post_pump_fifo_orders_reentrant_notifications():
    namespace, core = event_rig()
    seen = []

    def pump(handle):
        core._event_cb_fn(1, b"state", None)
        core._event_cb_fn(4, b"tag", None)
        assert not seen
        return 2

    core.lib.rac_pump_events = pump

    def callback(event, message):
        assert not core._call_lock._is_owned()
        seen.append((event, message))
        if message == "state":
            assert namespace["pump_events"](core) == 0
            core._event_cb_fn(2, b"nested-call", None)

    namespace["set_event_callback"](core, callback)
    assert namespace["pump_events"](core) == 2
    assert seen == [(1, "state"), (4, "tag"), (2, "nested-call")]


def test_fifo_listener_replacement_with_concurrent_control():
    ns, core = event_rig()
    seen = []
    failures = []
    first = threading.Event()
    appended = threading.Event()

    def old(evt, msg):
        seen.append(("old", msg))
        if msg == "first":
            first.set()
            if not appended.wait(2):
                failures.append('concurrent append timed out')

    def control(handle):
        core._event_cb_fn(1, b"third", None)
        assert seen == [("old", "first")]
        return 0

    def worker():
        try:
            assert first.wait(2)
            ns["set_event_callback"](core, lambda evt, msg: seen.append(("new", msg)))
            assert ns["_call_int"](core, "rac_control") == 0
            assert ns["pump_events"](core) == 0
        except BaseException as exc:
            failures.append(exc)
        finally:
            appended.set()

    def pump(handle):
        core._event_cb_fn(1, b"first", None)
        core._event_cb_fn(1, b"second", None)
        return 2

    core.lib.rac_control = control
    core.lib.rac_pump_events = pump
    ns["set_event_callback"](core, old)
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert ns["pump_events"](core) == 2
    thread.join(2)
    assert not thread.is_alive() and not failures
    assert seen == [("old", "first"), ("old", "second"), ("new", "third")]


def test_fifo_close_during_selected_callback_discards_pending():
    ns, core = event_rig()
    seen = []
    entered = threading.Event()
    freed = threading.Event()
    returned = threading.Event()
    closure_order = []

    def listener(evt, msg):
        seen.append(msg)
        entered.set()
        closure_order.append((freed.wait(2), returned.is_set()))

    def close():
        ns["close"](core)
        returned.set()

    def pump(handle):
        core._event_cb_fn(1, b"selected", None)
        core._event_cb_fn(1, b"pending", None)
        return 2

    core.lib.rac_free = lambda handle: freed.set()
    core.lib.rac_pump_events = pump
    ns["set_event_callback"](core, listener)
    drainer = threading.Thread(target=ns["pump_events"], args=(core,), daemon=True)
    closer = threading.Thread(target=close, daemon=True)
    drainer.start()
    assert entered.wait(2)
    closer.start()
    for thread in (drainer, closer):
        thread.join(2)
        assert not thread.is_alive()
    assert returned.is_set() and seen == ["selected"]
    assert closure_order == [(True, False)]
    assert ns["pump_events"](core) == 0


def test_fifo_failed_pump_salvages_state_without_authenticating_eos(caplog):
    ns, core = event_rig()
    seen = []
    ns["set_event_callback"](core, lambda *args: seen.append(args))

    def pump(handle):
        core._event_cb_fn(1, b"captured-state", None)
        core._event_cb_fn(3, b"eos:epoch:7", None)
        raise RuntimeError("injected pump failure")

    core.lib.rac_pump_events = pump
    assert ns["pump_events"](core) == 0
    assert seen == [(1, "captured-state")]
    assert core._last_eos_receipt == 0
    assert "Native event pump failed" in caplog.text


def test_fifo_listener_error_does_not_redeliver_an_attempted_receipt(caplog):
    ns, core = event_rig()
    seen = []

    def listener(evt, msg, receipt=None):
        seen.append((evt, msg))
        if receipt is not None:
            raise RuntimeError("injected after producing an effect")

    def pump(handle):
        core._event_cb_fn(3, b"eos:epoch:7", None)
        core._event_cb_fn(1, b"state", None)
        return 2

    core.lib.rac_pump_events = pump
    ns["set_event_callback"](core, listener)
    assert ns["pump_events"](core) == ns["pump_events"](core) == 2
    assert seen == [(3, "eos:epoch:7"), (1, "state"), (1, "state")]
    assert "Rust audio event callback failed: event=3" in caplog.text


@pytest.mark.parametrize("new_write", [False, True], ids=["verified", "superseded"])
def test_eos_pipewire_verification_off_glib_and_versioned(new_write):
    jobs, reads = [], []
    thread = lambda **options: SimpleNamespace(start=lambda: jobs.append(options["target"]))
    namespace = dict(threading=SimpleNamespace(Thread=thread), time=__import__("time"),
                     logger=logging.getLogger(__name__))
    exec(audio_functions("_release_pipewire_clock_override"), namespace)
    core = SimpleNamespace(_call_lock=threading.RLock(), _closed=False,
                           _completion_cut=0, _pipewire_clock_serial=0)

    def set_rate(rate):
        assert core._call_lock._is_owned()
        core._pipewire_clock_serial += 1
        return 0

    def read(observed_core):
        assert observed_core is core and not core._call_lock._is_owned()
        reads.append(1)
        return {"force_rate": 0}

    core.set_pipewire_clock_rate = set_rate
    player = SimpleNamespace(_rust=core, current_driver="PipeWire", _pw_target_rate_hz=48000,
                             _read_pipewire_clock_metadata=read)
    namespace["_release_pipewire_clock_override"](player, "eos", defer_verification=True)
    assert not reads and len(jobs) == 1 and player._pw_target_rate_hz == 48000
    if new_write:
        with core._call_lock:
            core.set_pipewire_clock_rate(48000)
    jobs.pop()()
    assert reads == ([] if new_write else [1])
    assert player._pw_target_rate_hz == (48000 if new_write else 0)


@pytest.mark.parametrize("change", ["new-intent", "replacement", "closed", "missing"])
def test_eos_pipewire_rechecks_after_unlocked_observation(change):
    jobs = []
    logs = []
    namespace = dict(
        threading=SimpleNamespace(Thread=lambda **kw: SimpleNamespace(
            start=lambda: jobs.append(kw["target"])
        )),
        time=SimpleNamespace(monotonic=iter((0, 2, 3)).__next__, sleep=lambda _: None),
        logger=SimpleNamespace(
            warning=lambda *args: logs.append(args), info=lambda *args: None,
            debug=lambda *args, **kw: pytest.fail(f"unexpected release error: {args}"),
        ),
    )
    exec(audio_functions("_release_pipewire_clock_override"), namespace)
    core = SimpleNamespace(_call_lock=threading.RLock(), _closed=False,
                           _completion_cut=0, _pipewire_clock_serial=0)

    def set_rate(value):
        assert core._call_lock._is_owned()
        core._pipewire_clock_serial += 1
        return 0

    core.set_pipewire_clock_rate = set_rate
    player = SimpleNamespace(_rust=core, current_driver="PipeWire", _pw_target_rate_hz=48000)

    def observe(observed_core):
        assert observed_core is core and not core._call_lock._is_owned()
        with core._call_lock:
            if change == "new-intent":
                set_rate(96000)
                player._pw_target_rate_hz = 96000
            elif change == "replacement":
                player._rust = object()
            elif change == "closed":
                core._closed = True
        return {} if change == "missing" else {"force_rate": 0}

    player._read_pipewire_clock_metadata = observe
    namespace["_release_pipewire_clock_override"](player, "eos", defer_verification=True)
    assert len(jobs) == 1 and player._pw_target_rate_hz == 48000
    jobs.pop()()
    assert player._pw_target_rate_hz == (96000 if change == "new-intent" else 48000)
    assert len(logs) == int(change == "missing")
