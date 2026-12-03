"""Deterministic application and adapter mutation-boundary qualification."""
import ast
import threading
from types import SimpleNamespace
import time

import pytest

import test_pi63a_lc1 as app
import test_pi63a_lc3 as pipewire


def add_functions(namespace, tree, names):
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<LC4 production>", "exec"), namespace)


def application(ids=("A",), *, repeat="off", infinite=False, qobuz=False):
    s = app.Scenario(ids, repeat=repeat, infinite=infinite, qobuz=qobuz)
    tree = ast.parse(app.MAIN.read_bytes())
    add_functions(s.ns, tree, {
        "_queue_current_identity_locked", "_queue_find_identity_index_locked",
        "_queue_remove_active_index_locked", "_queue_remove_value_once_locked",
        "_set_tidal_infinite_play_settings", "_tidal_infinite_play_enabled",
        "_tidal_infinite_play_mode", "_normalise_tidal_infinite_play_mode",
    })
    for path, predicate in (
        ("insert", "self.path == '/tidal/queue/insert_next'"),
        ("remove", "self.path.startswith('/tidal/queue/remove/')"),
        ("repeat", "self.path == '/tidal/repeat'"),
    ):
        route = app.extract_route(tree, predicate, path)
        route.body[0].names += ["REPEAT_MODE", "PLAY_QUEUE_PENDING_AFTER_CONTEXT"]
        exec(compile(ast.Module(body=[route], type_ignores=[]), str(app.MAIN), "exec"), s.ns)
    s.ns.update(_QUEUE_EOS_SELECTION=None,
                _APP_SETTINGS_LOCK=threading.Lock(),
                _APP_SETTINGS=dict(tidal_infinite_play=infinite,
                                   tidal_infinite_play_mode="same_artist",
                                   infinite_play_last_streaming_provider=s.provider),
                _active_local_cue_album_context=lambda: False,
                _save_app_settings=lambda: None,
                _infinite_play_settings_state=lambda: dict(s.ns["_APP_SETTINGS"]))

    def request(name, path, **payload):
        responses = []
        request = SimpleNamespace(path=path, _send_json=lambda data, **kw: responses.append(data))
        s.ns[name](request, payload)
        assert len(responses) == 1
        return responses[0]

    def insert(recording):
        assert request("insert", "/tidal/queue/insert_next",
                       tracks=[{"id": recording}])["result"] == "ok"

    def remove(index):
        assert request("remove", f"/tidal/queue/remove/{index}")["result"] == "ok"

    s.insert = insert
    s.remove = remove
    s.repeat = lambda: request("repeat", "/tidal/repeat")["repeat"]
    s.disable = lambda: s.ns["_set_tidal_infinite_play_settings"](enabled=False)
    return s


@pytest.mark.parametrize("edit,next_id", [
    ("insert", "qobuz:C"), ("append", "qobuz:B"),
    ("remove", "qobuz:C"), ("repeat", "qobuz:A"),
    ("repeat-all-append", "qobuz:C"),
])
def test_owned_qobuz_handoff_after_queue_edit(edit, next_id):
    ids = ("qobuz:A",) if edit == "repeat-all-append" else (
        ("qobuz:A", "qobuz:B", "qobuz:C") if edit == "remove" else ("qobuz:A", "qobuz:B")
    )
    s = application(ids, repeat="all" if edit in {"repeat", "repeat-all-append"} else "off",
                    qobuz=True)
    s.eos()
    original = s.ns["_QOBUZ_REPLACEMENT_PENDING"]
    if edit == "insert":
        s.insert("qobuz:C")
    elif edit in {"append", "repeat-all-append"}:
        s.append("qobuz:C")
    elif edit == "remove":
        s.remove(1)
    else:
        assert s.repeat() == "one"
    s.idles.append(s.idles[0])
    s.drain()
    assert s.starts == [next_id] and s.stops == [17]
    assert s.claims == [(1, True), (6, True)]
    assert s.ns["_QOBUZ_REPLACEMENT_PENDING"] is original
    assert original["target_queue_id"] == next_id


def test_same_destination_new_qobuz_request_supersedes_handoff():
    s = application(("qobuz:A", "qobuz:B"), qobuz=True)
    s.eos()
    first = s.ns["_QOBUZ_REPLACEMENT_PENDING"]
    request = s.ns["_prepare_qobuz_replacement_pending"]("qobuz:B", "queue-replace")
    s.drain()
    assert s.starts == [] and s.stops == [17]
    assert s.claims == [(1, True), (6, True)]
    assert s.ns["_QOBUZ_REPLACEMENT_PENDING"]["request_id"] == request != first["request_id"]


def tidal_application():
    s = application(("A", "B"))
    tree = ast.parse(app.MAIN.read_bytes())
    add_functions(s.ns, tree, {
        "play_queue_index", "_begin_tidal_stream_resolution", "_tidal_stream_resolution_matches",
    })
    s.loaded = []
    s.player.load = lambda uri: s.loaded.append((uri, s.ns["PLAY_QUEUE"][s.ns["QUEUE_INDEX"]])) or True
    s.player.play = lambda: True
    s.ns["APP_INSTANCE"].backend = SimpleNamespace(
        session=SimpleNamespace(track=lambda recording: SimpleNamespace(name=recording)),
        get_stream_url=lambda track: "mock:" + track.name,
    )
    s.ns.update(
        _TIDAL_STREAM_RESOLUTION_GENERATION=0, _TIDAL_STREAM_RESOLUTION_PENDING=None,
        _TIDAL_STREAM_RESOLUTION_LOCK=threading.Lock(), CURRENT_STREAM_INFO={}, CURRENT_CONTEXT={},
        _ensure_audio_output_for_playback=lambda *a: False,
        _clear_local_playback_context=lambda: None, cancel_scrobble=lambda: None,
        _set_player_live_radio_mode=lambda *a: None, _require_audio_output_for_playback=lambda *a: None,
        _cancel_idle_release=lambda: None, _arm_active_queue_auto_advance=lambda: None,
        _remember_infinite_play_streaming_start=lambda *a: None, time=time,
        threading=SimpleNamespace(Thread=lambda target, **kw:
                                  SimpleNamespace(start=lambda: s.workers.append(target))),
    )
    return s


@pytest.mark.parametrize("boundary", ["dispatch", "provider", "ordinary", "manual"])
def test_committed_recording_reaches_tidal_player(boundary):
    s = tidal_application()
    play = s.ns["play_queue_index"]
    if boundary == "dispatch":
        def dispatch(index, **kwargs):
            if not kwargs.get("_audio_ready"):
                s.insert("C")
            return play(index, **kwargs)
        s.ns["play_queue_index"] = dispatch
    if boundary == "manual":
        play(1)
    else:
        s.eos()
        s.step()
    if boundary == "provider":
        original_get = s.ns["APP_INSTANCE"].backend.get_stream_url

        def resolve(track):
            s.remove(0)
            return original_get(track)

        s.ns["APP_INSTANCE"].backend.get_stream_url = resolve
    if s.workers:
        s.workers.popleft()()
        s.idles.popleft()()
    assert s.loaded == [("mock:B", "B")]
    assert s.co.current_ticket().recording_id == "B"
    assert s.claims == ([] if boundary == "manual" else [(1, True), (2, True)])
    if boundary == "dispatch":
        assert s.ns["PLAY_QUEUE"] == ["A", "B", "C"] and s.ns["QUEUE_INDEX"] == 1
    if boundary == "provider":
        assert s.ns["PLAY_QUEUE"] == ["B"] and s.ns["QUEUE_INDEX"] == 0


@pytest.mark.parametrize("boundary", ["recommend", "fetch", "append", "mode"])
def test_disable_infinite_play_before_effect(boundary):
    s = application(infinite=True)
    s.eos()
    if boundary == "recommend":
        current = s.ns["_tm_infinite_play_seed_current_locked"]

        def disable_after_read(*args):
            result = current(*args)
            s.disable()
            return result

        s.ns["_tm_infinite_play_seed_current_locked"] = disable_after_read
    elif boundary == "fetch":
        s.after_fetch = s.disable
    else:
        meta = s.ns["_infinite_play_queue_meta"]

        def prepare(*args):
            if boundary == "mode":
                s.ns["_set_tidal_infinite_play_settings"](mode="surprise_me")
            else:
                s.disable()
            return meta(*args)

        s.ns["_infinite_play_queue_meta"] = prepare
    s.workers.popleft()()
    s.drain()
    assert s.ns["PLAY_QUEUE"] == ["A"] and s.ns["INFINITE_PLAY_HISTORY"] == []
    assert s.starts == [] and s.saves == []
    assert s.claims == ([(1, True)] if boundary == "recommend" else [(1, True), (4, True)])


class WriterProbe:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempted = threading.Event()
        self.writer = None
        self.acquired = None

    def __enter__(self):
        if threading.current_thread() is self.writer:
            self.acquired = self.lock.acquire(blocking=False)
            self.attempted.set()
            if self.acquired:
                return self
        assert self.lock.acquire(timeout=3)
        return self

    def __exit__(self, *exc):
        self.lock.release()


def test_settings_writer_cannot_enter_append_publication():
    s = application(infinite=True)
    lock = WriterProbe()
    s.ns["_APP_SETTINGS_LOCK"] = lock
    lock.writer = threading.Thread(target=s.disable, daemon=True)
    play = s.ns["play_next_track"]

    def intercept(*, _tm_ticket, _eos):
        def guard(stage, publish, **kwargs):
            if stage == "append":
                lock.writer.start()
                assert lock.attempted.wait(2)
                if lock.acquired:
                    lock.writer.join(2)
                    assert not lock.writer.is_alive()
            return _eos(stage, publish, **kwargs)
        return play(_tm_ticket=_tm_ticket, _eos=guard)

    s.ns["play_next_track"] = intercept
    s.eos()
    s.workers.popleft()()
    lock.writer.join(2)
    assert not lock.writer.is_alive() and lock.acquired is False
    assert s.ns["_APP_SETTINGS"]["tidal_infinite_play"] is False
    assert s.ns["PLAY_QUEUE"] == ["A", "R"] and len(s.ns["INFINITE_PLAY_HISTORY"]) == 1
    assert s.saves == [("A", "R")]
    s.drain()
    assert s.starts == ["R"] and s.claims == [(1, True), (4, True), (5, True), (2, True)]


@pytest.mark.parametrize("control", ["current", "later-disable", "user-successor"])
def test_infinite_play_commitment_controls(control):
    s = application(infinite=True)
    if control == "later-disable":
        s.after_save = s.disable
    if control == "user-successor":
        def user_edit():
            s.disable()
            s.append("B")
        s.after_fetch = user_edit
    s.eos()
    s.workers.popleft()()
    s.drain()
    target = "B" if control == "user-successor" else "R"
    assert s.starts == [target] and s.saves == [("A", target)]
    grants = [(1, True), (4, True)]
    if control != "user-successor":
        grants.append((5, True))
    assert s.claims == grants + [(2, True)]


def output_adapter():
    s = pipewire.Scenario()
    tree = ast.parse(pipewire.AUDIO.read_bytes())
    adapter, = (n for n in tree.body if isinstance(n, ast.ClassDef)
                and n.name == "RustAudioPlayerAdapter")
    namespace = s.adapter._maybe_pre_adjust_pipewire_rate.__func__.__globals__
    names = {"_apply_output_switch_once", "_restore_output_switch_state", "set_output"}
    add_functions(namespace, adapter, names)
    for name in names:
        setattr(type(s.adapter), name, namespace[name])
    namespace["_driver_key"] = lambda driver: str(driver or "").lower()
    s.adapter.__dict__.update(
        _output_switch_lock=threading.RLock(), _output_switch_inflight=False,
        _output_switch_pending=None, _last_output_switch_sig=None,
        _last_output_switch_ts=0, _output_switch_restore=None,
        requested_driver="PipeWire", requested_device_id="node-a",
        _ensure_pipewire_pro_audio_profile=lambda device: False,
        _release_alsa_reservation=lambda: None, _apply_driver_spectrum_policy=lambda driver: None,
    )

    def allow(*args):
        assert not s.core._call_lock._is_owned()
        return True

    s.adapter._native_output_claim_allowed = allow
    s.core.list_devices = lambda driver: []
    s.core.set_preferred_output_format = lambda format_: None
    s.core.get_last_error = lambda: "modeled failure"
    return s


def test_route_writer_serializes_with_prestart():
    s = output_adapter()
    native_done = threading.Event()
    attempted = threading.Event()
    reader_done = threading.Event()
    entered = []
    switch_outcome = []
    actual = s.core.set_output

    def after_native(driver, device, **kwargs):
        result = actual(driver, device, **kwargs)
        if threading.current_thread() is writer:
            native_done.set()
            assert attempted.wait(2)
            if entered[0]:
                assert reader_done.wait(2)
        return result

    s.core.set_output = after_native
    writer = threading.Thread(
        target=lambda: switch_outcome.append(s.adapter.set_output("PipeWire", "node-b")),
        daemon=True,
    )
    writer.start()
    try:
        assert native_done.wait(2)
        acquired = s.core._call_lock.acquire(blocking=False)
        if acquired:
            s.core._call_lock.release()
        entered.append(acquired)
        attempted.set()
        assert s.run() is True
    finally:
        reader_done.set()
        writer.join(3)
    assert switch_outcome == [True]
    assert [row[2] for row in s.rebinds] == [b"node-b", b"node-b"]
    assert entered == [False] and s.adapter._effective_output_selection() == ("PipeWire", "node-b")


@pytest.mark.parametrize("success", [False, True])
def test_manual_route_switch_and_clock_release(success):
    s = output_adapter()
    actual = s.core.lib.rac_set_output_tuned

    def change(handle, driver, device, *tuning):
        if device == b"node-b" and not success:
            return -1
        return actual(handle, driver, device, *tuning)

    s.core.lib.rac_set_output_tuned = change
    assert s.adapter.set_output("PipeWire", "node-b") is success
    device = "node-b" if success else "node-a"
    assert s.adapter._effective_output_selection() == ("PipeWire", device)
    assert s.run() is True and s.rebinds[-1][2] == device.encode()
    s.adapter._release_pipewire_clock_override("eos")
    assert s.rate == 0 and s.adapter._pw_target_rate_hz == 0
    assert s.adapter._pw_release_stamp is None
