"""FD01 ownership boundaries with controlled queue and native effects."""
import ast
import threading
from types import SimpleNamespace

import pytest

import test_pi63a_lc1 as lc1
import test_pi63a_lc4_r2 as lc4


@pytest.mark.parametrize("result", ["empty", "unusable", "provider-error", "refill", "user-successor"])
def test_qobuz_refill_handoff_terminal_ownership(result):
    s = lc4.application(("qobuz:22", "qobuz:23"), infinite=True, qobuz=True)
    s.eos()
    pending = s.ns["_QOBUZ_REPLACEMENT_PENDING"]
    assert pending["target_queue_id"] == "qobuz:23"
    s.remove(1)
    s.step()

    def fetch(seed, **options):
        assert seed == "qobuz:22" and options["provider"] == "qobuz"
        if result == "provider-error":
            raise RuntimeError("modeled provider refusal")
        if result == "user-successor":
            s.append("qobuz:24")
        if result == "unusable":
            return [{"id": ""}]
        return [{"id": "qobuz:24"}] if result == "refill" else []

    s.ns["_recommended_tracks_for_seed"] = fetch
    assert len(s.workers) == 1
    s.workers.popleft()()
    s.drain()
    assert s.stops == [17] and s.claims == [(1, True), (6, True)]
    if result in {"empty", "unusable", "provider-error"}:
        assert not s.starts and s.ns["_QOBUZ_REPLACEMENT_PENDING"] is None
    else:
        assert s.starts == ["qobuz:24"] and s.ns["PLAY_QUEUE"] == ["qobuz:22", "qobuz:24"]
        assert s.ns["_QOBUZ_REPLACEMENT_PENDING"] is pending
        assert pending["target_queue_id"] == "qobuz:24" and pending["generation"] == 71


def pending_tidal():
    s = lc4.tidal_application()
    tree = ast.parse(lc1.MAIN.read_bytes())
    lc4.add_functions(s.ns, tree, {"_invalidate_tidal_stream_resolution",
                                   "_queue_move_upcoming_index_locked"})
    s.append("C")
    s.append("D")
    s.eos()
    s.step()
    s.workers.popleft()()
    return s, tree


@pytest.mark.parametrize("jumps,expected", [((2,), "C"), ((2, 3), "D")])
def test_real_jump_owns_selection_before_deferred_playback(jumps, expected):
    s, _ = pending_tidal()
    for index in jumps:
        s.jump(index)
        assert s.co.current_ticket().recording_id == s.ns["PLAY_QUEUE"][index]
    s.drain()
    assert len(s.workers) == 1
    s.workers.popleft()()
    s.idles.popleft()()
    assert not s.idles and s.loaded == [("mock:" + expected, expected)]
    assert s.claims == [(1, True), (2, True)]


def test_real_jump_waits_for_inflight_natural_load():
    s, _ = pending_tidal()
    lock = s.co._lock
    loading = threading.Event()
    observed = threading.Event()
    errors = []

    class Probe:
        def __enter__(self):
            if threading.current_thread() is contender and not lock.acquire(blocking=False):
                observed.set()
                assert lock.acquire(timeout=3)
            elif threading.current_thread() is not contender:
                assert lock.acquire(timeout=3)
            return self

        def __exit__(self, *exc):
            lock.release()

    def jump():
        try:
            assert loading.wait(2)
            s.jump(2)
        except BaseException as exc:
            errors.append(exc)
        finally:
            observed.set()

    load = s.player.load

    def at_load(uri):
        if uri == "mock:B":
            loading.set()
            assert observed.wait(2)
        return load(uri)

    s.player.load = at_load
    contender = threading.Thread(target=jump, daemon=True)
    s.co._lock = Probe()
    contender.start()
    try:
        s.idles.popleft()()
    finally:
        contender.join(3)
    assert not contender.is_alive() and not errors
    assert s.loaded == [("mock:B", "B")]
    s.drain()
    s.workers.popleft()()
    s.idles.popleft()()
    assert not s.idles and s.loaded == [("mock:B", "B"), ("mock:C", "C")]
    assert s.claims == [(1, True), (2, True)]


def test_permitted_reorder_preserves_committed_tidal_recording():
    s, tree = pending_tidal()
    route = lc1.extract_route(tree, "self.path == '/tidal/queue/reorder'", "reorder")
    exec(compile(ast.Module(body=[route], type_ignores=[]), str(lc1.MAIN), "exec"), s.ns)
    response = []
    s.ns["reorder"](SimpleNamespace(path="/tidal/queue/reorder", _send_json=response.append),
                    {"from_index": 3, "to_index": 2})
    assert response[0]["ok"] and s.ns["PLAY_QUEUE"] == ["A", "B", "D", "C"]
    s.idles.popleft()()
    assert not s.idles and s.loaded == [("mock:B", "B")]
    assert s.claims == [(1, True), (2, True)]


@pytest.mark.parametrize("boundary", ["before-installation", "after-installation", "prestart-rebind"])
def test_pipewire_failed_switch_route_availability(boundary):
    s = lc4.output_adapter()
    native = s.core.lib.rac_set_output_tuned
    installed = []
    refusal = 0

    def set_output(handle, driver, device, *tuning):
        if refusal == -11:
            return refusal
        result = native(handle, driver, device, *tuning)
        installed.append(device)
        return refusal or result

    s.core.lib.rac_set_output_tuned = set_output
    s.core.lib.rac_set_uri = lambda handle, uri: 0
    s.adapter._mark_transport_error = lambda *args: None
    assert s.adapter.set_output("PipeWire", "node-a") is True
    refusal = -11 if boundary == "before-installation" else -4
    if boundary == "prestart-rebind":
        assert s.run() is False
        assert installed[-1] == b"node-a"
    else:
        assert s.adapter.set_output("PipeWire", "node-b") is False
        assert installed[-1] == (b"node-a" if refusal == -11 else b"node-b")
    if boundary == "before-installation":
        assert s.adapter._effective_output_selection() == ("PipeWire", "node-a")
        refusal = 0
        assert s.run() is True
        return

    assert s.adapter._effective_output_selection() == (None, None)
    prior = tuple(installed)
    assert s.run() is False and s.adapter.play() is False
    assert s.core._call_int("rac_set_uri", b"fixture:23") != 0
    assert tuple(installed) == prior and not any(x[0] == "play" for x in s.trace)
    s.adapter._release_pipewire_clock_override("eos")
    assert s.rate == 0
    refusal = -11
    assert s.adapter.set_output("PipeWire", "node-a") is False
    assert s.adapter._effective_output_selection() == (None, None)
    refusal = 0
    assert s.adapter.set_output("PipeWire", "node-a") is True
    assert s.adapter._effective_output_selection() == ("PipeWire", "node-a")
    assert s.run() is True
