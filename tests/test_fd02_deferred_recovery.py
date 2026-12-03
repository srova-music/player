import threading
import time

from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from _rust import audio


def make_core(calls):
    core = object.__new__(audio._RustAudioCore)

    core._call_lock = threading.RLock()
    core._event_delivery_lock = threading.RLock()
    core._notifications = deque()
    core._event_py_cb = None
    core._event_cb_fn = None

    core._closed = False
    core.available = True
    core.handle = 1
    core._completion_cut = 0
    core._last_eos_receipt = 0
    core._pipewire_clock_serial = 0
    core._output_route_uncertain = False

    def operation(name):
        def execute(*args):
            calls.append(name)
            return 0
        return execute

    core.lib = SimpleNamespace(
        rac_set_uri=operation("uri"),
        rac_play=operation("play"),
        rac_pause=operation("pause"),
        rac_stop=operation("stop"),
        rac_seek=operation("seek"),
        rac_set_output_tuned=operation("output"),
        rac_set_limiter_enabled=operation("limiter"),
        rac_free=operation("free"),
        rac_get_media_epoch=lambda *_args: 9,
    )

    core.get_last_error = lambda: ""

    return core


def make_adapter(monkeypatch):
    assert Path(audio.__file__).resolve() == (
        Path(__file__).resolve().parents[1]
        / "src/_rust/audio.py"
    )

    calls = []
    scheduled = []
    seek_callbacks = []

    adapter = object.__new__(
        audio.RustAudioPlayerAdapter
    )

    adapter._rust = make_core(calls)

    adapter._limiter_negotiation_retry_pending = False
    adapter._rust_disconnect_recovering = False
    adapter.limiter_enabled = True
    adapter._live_radio_mode = False
    adapter._last_loaded_uri = "file:///music/original.flac"

    adapter._tm_seek_serial = 0
    adapter._tm_error_serial = 0

    adapter._cached_is_playing = True
    adapter._cached_pos_s = 10.0
    adapter._cached_dur_s = 60.0

    adapter._last_seek_issue_target = None
    adapter._last_seek_issue_ts = 0.0
    adapter._last_seek_dispatch_ts = 0.0
    adapter._last_seek_dispatched_target = None
    adapter._seek_coalesce_target = None
    adapter._seek_flush_source = 0
    adapter._seek_dispatch_lock = threading.RLock()

    adapter.current_driver = "ALSA"
    adapter.current_device_id = "hw:1,0"
    adapter.exclusive_lock_mode = False

    adapter.output_state = "active"
    adapter.output_error = None

    adapter.event_log = []
    adapter.stream_info = {}
    adapter._pipewire_rate_blocked = False

    adapter._effective_output_selection = lambda: (
        adapter.current_driver,
        adapter.current_device_id,
    )

    adapter._reset_rust_visual_sync_state = lambda: None
    adapter._refresh_rust_cache = lambda **_kw: None
    adapter._retune_idle_timers = lambda: None
    adapter._release_pipewire_clock_override = lambda **_kw: None
    adapter._maybe_pre_adjust_pipewire_rate = lambda _uri: True

    monkeypatch.setattr(
        audio.GLib,
        "idle_add",
        lambda fn, *args: scheduled.append((fn, args)) or 1,
    )

    monkeypatch.setattr(
        audio.GLib,
        "timeout_add",
        lambda _ms, fn, *args:
            seek_callbacks.append((fn, args)) or 1,
    )

    return adapter, calls, scheduled, seek_callbacks


def queue_recovery(adapter, kind):
    if kind == "limiter":
        adapter._apply_rust_error_policy(
            "codec", "streaming stopped, reason not-negotiated (-4)"
        )
    else:
        adapter._apply_rust_error_policy(
            "device", "USB audio device disconnected"
        )


def pending(adapter, kind):
    if kind == "limiter":
        return adapter._limiter_negotiation_retry_pending
    return adapter._rust_disconnect_recovering


def execute(entry):
    fn, args = entry
    return fn(*args)


def snapshot(adapter, calls):
    return (
        tuple(calls),
        adapter.output_state,
        adapter.output_error,
        adapter._last_loaded_uri,
        adapter.limiter_enabled,
        adapter._cached_is_playing,
        tuple(
            item for item in adapter.event_log
            if not item.startswith("Rust audio retired error: ")
        ),
    )


TRANSITIONS = [
    "stop",
    "replacement",
    "seek",
    "coalesced_seek",
    "output_rebind",
    "pause",
    "play",
    "close",
    "core_replacement",
    "same_uri_before_native",
]


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
@pytest.mark.parametrize("transition", TRANSITIONS)
def test_stale_recovery_is_inert(
    monkeypatch, kind, transition
):
    adapter, calls, scheduled, seek_callbacks = make_adapter(
        monkeypatch
    )

    original_core = adapter._rust

    assert original_core.get_media_epoch() == 9

    queue_recovery(adapter, kind)

    assert len(scheduled) == 1

    original_cut = original_core._completion_cut

    if transition == "stop":
        adapter.stop()

    elif transition == "replacement":
        adapter.set_uri("file:///music/successor.flac")

    elif transition == "seek":
        adapter.seek(20.0)

    elif transition == "coalesced_seek":
        adapter._last_seek_dispatch_ts = time.monotonic()
        adapter.seek(20.0)

        assert len(seek_callbacks) == 1
        assert original_core._completion_cut == original_cut

    elif transition == "output_rebind":
        assert adapter._rust.set_output("ALSA", "hw:2,0") == 0

    elif transition == "pause":
        adapter.pause()

    elif transition == "play":
        assert adapter.play() is True

    elif transition == "close":
        original_core.close()

    elif transition == "core_replacement":
        adapter._rust = make_core(calls)

        assert adapter._rust.get_media_epoch() == 9
        assert adapter._rust._completion_cut == original_cut

    elif transition == "same_uri_before_native":
        adapter._maybe_pre_adjust_pipewire_rate = (
            lambda _uri: False
        )

        adapter.set_uri(adapter._last_loaded_uri)

        assert original_core._completion_cut == original_cut

    if transition != "close":
        assert adapter._rust.get_media_epoch() == 9

    before = snapshot(adapter, calls)

    assert execute(scheduled[0]) is False

    assert snapshot(adapter, calls) == before
    assert pending(adapter, kind) is False


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
def test_current_recovery_remains_operational(
    monkeypatch, kind
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    queue_recovery(adapter, kind)

    assert len(scheduled) == 1
    assert execute(scheduled[0]) is False

    if kind == "limiter":
        assert calls == ["limiter", "uri", "play"]
        assert adapter.limiter_enabled is False
        assert adapter._cached_is_playing is True
    else:
        assert calls == ["stop"]
        assert adapter.output_state == "fallback"

    assert pending(adapter, kind) is False


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
def test_old_callback_cannot_clear_new_pending(
    monkeypatch, kind
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    queue_recovery(adapter, kind)

    assert len(scheduled) == 1

    adapter.stop()

    queue_recovery(adapter, kind)

    assert len(scheduled) == 2

    successor = pending(adapter, kind)

    assert successor

    before = snapshot(adapter, calls)

    assert execute(scheduled[0]) is False

    assert snapshot(adapter, calls) == before
    assert pending(adapter, kind) is successor

    assert execute(scheduled[1]) is False

    assert pending(adapter, kind) is False

    if kind == "limiter":
        assert calls == ["stop", "limiter", "uri", "play"]
    else:
        assert calls == ["stop", "stop"]


def enable_native_notification_fixture(adapter):
    core = adapter._rust

    core._pump_callbacks = None
    core._event_draining = False

    core.lib.rac_set_event_callback = lambda *_args: 0
    core.lib.rac_pump_events = lambda *_args: 0

    adapter._last_rust_error_msg = ""
    adapter._last_rust_error_ts = 0.0
    adapter._rust_error_repeat = 0

    core.set_event_callback(adapter._on_rust_event)

    assert core._event_cb_fn is not None

    return core


def enqueue_native_failure(core, kind):
    message = (
        "streaming stopped, reason not-negotiated (-4)"
        if kind == "limiter"
        else "USB audio device disconnected"
    )

    core._event_cb_fn(
        core.EVENT_ERROR,
        message.encode(),
        None,
    )

    assert core._notifications


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
@pytest.mark.parametrize(
    "transition",
    ["stop", "seek", "coalesced_seek", "replacement", "rebind", "core_replacement"],
)
def test_native_enqueued_error_cannot_recover_successor(
    monkeypatch, kind, transition
):
    adapter, calls, scheduled, seek_callbacks = make_adapter(
        monkeypatch
    )

    core = enable_native_notification_fixture(adapter)

    enqueue_native_failure(core, kind)

    assert not scheduled

    if transition == "stop":
        adapter.stop()

    elif transition == "seek":
        adapter.seek(20.0)

    elif transition == "coalesced_seek":
        adapter._last_seek_dispatch_ts = time.monotonic()
        adapter.seek(20.0)
        assert len(seek_callbacks) == 1

    elif transition == "replacement":
        assert adapter.load("file:///music/successor.flac")

    elif transition == "rebind":
        assert core.set_output("ALSA", "hw:2,0") == 0

    elif transition == "core_replacement":
        adapter._rust = make_core(calls)

    before = snapshot(adapter, calls)
    error_serial = adapter._tm_error_serial

    assert core.pump_events() == 0

    assert not scheduled
    assert snapshot(adapter, calls) == before
    assert adapter._tm_error_serial == error_serial


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
def test_current_native_notification_retains_legitimate_recovery(
    monkeypatch, kind
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    core = enable_native_notification_fixture(adapter)

    enqueue_native_failure(core, kind)

    assert core.pump_events() == 0
    assert len(scheduled) == 1

    assert execute(scheduled[0]) is False

    if kind == "limiter":
        assert calls == ["limiter", "uri", "play"]
    else:
        assert calls == ["stop"]

    assert pending(adapter, kind) is False


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
@pytest.mark.parametrize("entrypoint", ["load", "set_uri"])
def test_uri_preparation_retires_pending_and_queued_recovery(
    monkeypatch, kind, entrypoint
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    core = enable_native_notification_fixture(adapter)

    # Existing deferred callback and an older undelivered native
    # notification must both become ineligible before preparation.
    queue_recovery(adapter, kind)
    enqueue_native_failure(core, kind)

    assert len(scheduled) == 1

    def preparing(_uri):
        assert pending(adapter, kind) is False

        before = snapshot(adapter, calls)
        serial = adapter._tm_error_serial

        assert execute(scheduled[0]) is False
        assert snapshot(adapter, calls) == before

        assert core.pump_events() == 0
        assert adapter._tm_error_serial == serial

        # A further outgoing native notification during preparation
        # must not schedule successor recovery either.
        enqueue_native_failure(core, kind)

        assert core.pump_events() == 0
        assert adapter._tm_error_serial == serial
        assert len(scheduled) == 1

        # Leave preparation before any native set_uri cut.
        return False

    adapter._maybe_pre_adjust_pipewire_rate = preparing

    getattr(adapter, entrypoint)(
        "file:///music/successor.flac"
    )

    assert not calls
    assert pending(adapter, kind) is False

    assert getattr(core, "_fd02_uri_preparation", None) is None


@pytest.mark.parametrize("kind", ["limiter", "disconnect"])
def test_notification_queued_during_preparation_remains_retired(
    monkeypatch, kind
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    core = enable_native_notification_fixture(adapter)

    def preparing(_uri):
        enqueue_native_failure(core, kind)
        return True

    adapter._maybe_pre_adjust_pipewire_rate = preparing

    assert adapter.load("file:///music/successor.flac")

    before = snapshot(adapter, calls)

    assert core.pump_events() == 0

    assert not scheduled
    assert snapshot(adapter, calls) == before
    assert calls == ["uri"]


@pytest.mark.parametrize(
    "transition",
    ["stop", "pause", "play", "seek", "rebind", "replacement"],
)
def test_recovery_preparation_releases_lock_and_rejects_external_cut(
    monkeypatch, transition
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core = adapter._rust

    entered = threading.Event()
    release = threading.Event()
    worker_errors = []
    results = []

    def preparing(_uri):
        entered.set()
        if not release.wait(3):
            raise AssertionError("Preparation gate expired")
        return True

    adapter._maybe_pre_adjust_pipewire_rate = preparing

    queue_recovery(adapter, "limiter")

    assert len(scheduled) == 1

    def retry():
        try:
            results.append(execute(scheduled[0]))
        except BaseException as error:
            worker_errors.append(error)

    thread = threading.Thread(target=retry, daemon=True)
    thread.start()

    try:
        assert entered.wait(2)

        # Prove another thread can actually acquire the native lock
        # during slow recovery preparation.
        assert core._call_lock.acquire(timeout=0.5)
        core._call_lock.release()

        if transition == "stop":
            adapter.stop()
        elif transition == "pause":
            adapter.pause()
        elif transition == "play":
            assert adapter.play()
        elif transition == "seek":
            adapter.seek(20.0)
        elif transition == "rebind":
            assert core.set_output("ALSA", "hw:2,0") == 0
        else:
            adapter._maybe_pre_adjust_pipewire_rate = lambda _uri: True
            assert adapter.load("file:///music/successor.flac")

        before = snapshot(adapter, calls)

    finally:
        release.set()
        thread.join(4)

    assert not thread.is_alive()
    assert not worker_errors
    assert results == [False]
    assert snapshot(adapter, calls) == before
    assert pending(adapter, "limiter") is False
    assert getattr(core, "_fd02_uri_preparation", None) is None


def test_recovery_does_not_play_after_failed_preparation(monkeypatch):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    adapter._maybe_pre_adjust_pipewire_rate = lambda _uri: False

    queue_recovery(adapter, "limiter")

    assert execute(scheduled[0]) is False
    assert calls == ["limiter"]
    assert pending(adapter, "limiter") is False


def test_recovery_does_not_play_after_failed_native_uri(monkeypatch):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    def fail_uri(*_args):
        calls.append("uri")
        return -4

    adapter._rust.lib.rac_set_uri = fail_uri

    queue_recovery(adapter, "limiter")

    assert execute(scheduled[0]) is False
    assert calls == ["limiter", "uri"]
    assert adapter.output_state == "error"
    assert pending(adapter, "limiter") is False


def test_recovery_revalidates_after_playback_permission(monkeypatch):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)

    def permission(operation, **details):
        if operation == "playback_start":
            if details.get("source") == "play-rust-call":
                adapter.stop()
        return True

    adapter._native_audio_guard = permission

    queue_recovery(adapter, "limiter")

    assert execute(scheduled[0]) is False
    assert calls == ["limiter", "uri", "stop"]
    assert pending(adapter, "limiter") is False


def test_recovery_owned_pipewire_rebind_remains_eligible(monkeypatch):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core = adapter._rust

    adapter.current_driver = "PipeWire"
    adapter.current_device_id = "test-sink"
    adapter.active_rate_switch = True

    stream = SimpleNamespace(
        get_sample_rate=lambda: 48000,
        get_depth=lambda: 16,
    )

    def discover(_uri):
        assert not core._call_lock._is_owned()
        return SimpleNamespace(
            get_audio_streams=lambda: [stream]
        )

    adapter._discoverer = SimpleNamespace(discover_uri=discover)

    def clock(rate):
        core._pipewire_clock_serial += 1
        calls.append("clock")
        adapter._test_force_rate = rate
        return 0

    core.set_pipewire_clock_rate = clock

    core.set_pipewire_allowed_rates = (
        lambda _rates: calls.append("allowed-rates") or 0
    )

    def wait_metadata(check, **_kwargs):
        assert not core._call_lock._is_owned()

        meta = {
            "force_rate": adapter._test_force_rate,
            "allowed_rates_raw": "44100,48000,88200,96000,176400,192000",
        }

        assert check(meta)
        return meta, True

    adapter._parse_allowed_rates = (
        lambda raw: {int(item) for item in raw.split(",")}
    )

    adapter._wait_pipewire_metadata = wait_metadata

    adapter._maybe_pre_adjust_pipewire_rate = (
        audio.RustAudioPlayerAdapter._maybe_pre_adjust_pipewire_rate
        .__get__(adapter)
    )

    queue_recovery(adapter, "limiter")

    assert execute(scheduled[0]) is False

    assert calls == [
        "limiter", "clock", "allowed-rates",
        "clock", "output", "uri", "play",
    ]

    assert adapter._cached_is_playing
    assert pending(adapter, "limiter") is False


def test_retired_notification_diagnostic_is_retained(monkeypatch):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core = enable_native_notification_fixture(adapter)

    enqueue_native_failure(core, "disconnect")

    adapter.stop()

    before = snapshot(adapter, calls)

    assert core.pump_events() == 0

    assert not scheduled
    assert snapshot(adapter, calls) == before

    assert any(
        item == "Rust audio retired error: USB audio device disconnected"
        for item in adapter.event_log
    )





def enable_provenance_fixture(adapter):
    core = adapter._rust
    native_attempt = [101]

    core.lib.rac_set_event_callback_v2 = lambda *_args: 0
    core.lib.rac_get_notification_attempt = (
        lambda *_args: native_attempt[0]
    )

    enable_native_notification_fixture(adapter)

    assert core.get_notification_attempt() == 101
    assert core._event_cb_fn is not None

    def emit(provenance, message, attempt=None):
        core._event_cb_fn(
            core.EVENT_ERROR,
            message.encode(),
            provenance,
            native_attempt[0] if attempt is None else attempt,
            None,
        )

    return core, native_attempt, emit


def test_authoritative_initialization_failure_remains_visible(
    monkeypatch,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    def fail_initialization(*_args):
        calls.append("uri")
        emit(2, "initialization failed without identifying text")
        return -5

    core.lib.rac_set_uri = fail_initialization

    assert not adapter.load("file:///music/failure.flac")

    before = adapter._tm_error_serial

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_state == "error"
    assert "initialization failed" in adapter.output_error
    assert "play" not in calls
    assert not scheduled


@pytest.mark.parametrize(
    "provenance, attempt_id",
    [(3, 0), (3, 101), (1, 100), (2, 100),
     (1, 0), (2, 0), (99, 101)],
)
def test_explicitly_unowned_notifications_cannot_recover(
    monkeypatch, provenance, attempt_id,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    before = adapter._tm_error_serial

    emit(
        provenance,
        "audio-filter sync failed after set_uri: historical "
        "USB audio device disconnected",
        attempt_id,
    )

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before
    assert not scheduled
    assert adapter.output_state == "active"
    assert any(
        "Rust audio retired error:" in item
        for item in adapter.event_log
    )


@pytest.mark.parametrize(
    "transition",
    ["pause", "rejected_seek", "receipt_advanced"],
)
def test_current_fatal_survives_delivery_cut_without_recovery(
    monkeypatch, transition,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    emit(1, "USB audio device disconnected")

    if transition == "pause":
        assert core.pause() == 0
    elif transition == "rejected_seek":
        core.lib.rac_seek = lambda *_args: -3
        assert core.seek(20.0) == -3
    else:
        core._last_eos_receipt += 1

    before = adapter._tm_error_serial

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_state == "error"
    assert not scheduled


def test_fatal_observed_after_pause_does_not_restart(
    monkeypatch,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()
    assert core.pause() == 0

    before = adapter._tm_error_serial

    emit(1, "USB audio device disconnected")

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_state == "error"
    assert not scheduled


def test_native_attempt_replacement_retires_queued_fatal(
    monkeypatch,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    emit(1, "USB audio device disconnected")

    attempt[0] = 102

    before = adapter._tm_error_serial

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before
    assert not scheduled


@pytest.mark.parametrize(
    "message",
    [
        "streaming stopped, reason not-negotiated (-4)",
        "USB audio device disconnected",
    ],
)
def test_current_native_fatal_retains_legitimate_recovery(
    monkeypatch, message,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    before = adapter._tm_error_serial

    emit(1, message)

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_state == "fallback"
    assert len(scheduled) == 1


def test_initialization_notification_retires_on_native_replacement(
    monkeypatch,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    emit(2, "initialization failure")
    attempt[0] = 102

    before = adapter._tm_error_serial

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before
    assert not scheduled


def test_legacy_initialization_text_has_no_special_authority(
    monkeypatch,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core = enable_native_notification_fixture(adapter)

    def native_uri(*_args):
        calls.append("uri")
        core._event_cb_fn(
            core.EVENT_ERROR,
            b"audio-filter sync failed after set_uri: legacy",
            None,
        )
        return 0

    core.lib.rac_set_uri = native_uri

    assert adapter.load("file:///music/legacy.flac")
    assert adapter.play()

    before = adapter._tm_error_serial

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before
    assert not scheduled



@pytest.mark.parametrize("attempt_id", [100, 101])
def test_worker_unavailable_does_not_authorize_recovery(
    monkeypatch, attempt_id,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    before = adapter._tm_error_serial

    emit(
        5,
        "USB audio device disconnected; writer unavailable",
        attempt_id,
    )

    assert core.pump_events() == 0
    assert not scheduled

    if attempt_id == attempt[0]:
        assert adapter._tm_error_serial == before + 1
        assert adapter.output_state == "error"
        assert "writer unavailable" in adapter.output_error
    else:
        assert adapter._tm_error_serial == before
        assert adapter.output_state == "active"



@pytest.mark.parametrize(
    "events, expected",
    [
        ([(4, 100, 9)], 0),
        ([(4, 101, 9)], 1),
        ([(4, 100, 9), (4, 101, 9)], 1),
        ([(1, 101, 9)], 0),
        ([(4, 0, 9)], 0),
        ([(4, 101, 8), (4, 101, 9)], 1),
        ([(4, 101, 9), (4, 101, 9)], 1),
    ],
)
def test_explicit_terminal_attempt_receipt_association(
    monkeypatch, events, expected,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    delivered = []

    core.set_event_callback(
        lambda *args: delivered.append(args)
    )

    core.get_media_epoch = lambda: 9
    core.get_completion_receipt = lambda: 7
    core._last_eos_receipt = 0

    def native_pump(*_args):
        for provenance, attempt_id, epoch in events:
            core._event_cb_fn(
                core.EVENT_EOS,
                f"eos:epoch:{epoch}".encode(),
                provenance,
                attempt_id,
                None,
            )
        return len(events)

    core.lib.rac_pump_events = native_pump

    assert core.pump_events() == len(events)
    assert len(delivered) == expected

    if expected:
        evt, msg, receipt = delivered[0]

        assert evt == core.EVENT_EOS
        assert msg == "eos:epoch:9"
        assert isinstance(receipt, audio._CompletionReceipt)
        assert receipt.core is core
        assert receipt.epoch == 9
        assert receipt.receipt_id == 7
        assert core._last_eos_receipt == 7
    else:
        assert core._last_eos_receipt == 0

    # Repeated native notifications cannot duplicate delivery
    # of an already observed receipt.
    core.pump_events()
    assert len(delivered) == expected



@pytest.mark.parametrize(
    "message",
    [
        "streaming stopped, reason not-negotiated (-4)",
        "USB audio device disconnected",
    ],
)
@pytest.mark.parametrize("attempt_id", [100, 101])
def test_unresolved_veto_remains_visible_without_recovery(
    monkeypatch, message, attempt_id,
):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    before = adapter._tm_error_serial
    before_calls = list(calls)

    emit(6, message, attempt_id)

    assert core.pump_events() == 0
    assert not scheduled
    assert calls == before_calls

    if attempt_id == attempt[0]:
        assert adapter._tm_error_serial == before + 1
        assert adapter.output_state == "error"
        assert adapter.output_error == message
    else:
        assert adapter._tm_error_serial == before
        assert adapter.output_state == "active"



@pytest.mark.parametrize("transition", ["rejected_seek", "active_rebind"])
@pytest.mark.parametrize("message", [
    "streaming stopped, reason not-negotiated (-4)",
    "USB audio device disconnected",
])
def test_im7_python_current_recovery(monkeypatch, transition, message):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()
    core.lib.rac_is_playing = lambda *_args: 1
    core._rac_get_completion_receipt = lambda *_args: 0

    previous_cut = core._completion_cut

    if transition == "rejected_seek":
        core.lib.rac_seek = lambda *_args: -3
        assert core.seek(20.0) == -3
        assert core.get_notification_attempt() == 101
    else:
        def rebind(*_args):
            attempt[0] = 102
            return 0

        core.lib.rac_set_output_tuned = rebind
        assert core.set_output("ALSA", "hw:2,0") == 0
        assert core.get_notification_attempt() == 102

    assert core._completion_cut != previous_cut
    assert not scheduled

    before = adapter._tm_error_serial
    emit(1, message)

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_state == "fallback", (
        "new current fatal lost recovery authority"
    )
    assert len(scheduled) == 1


@pytest.mark.parametrize("provenance", [1, 6])
@pytest.mark.parametrize("message", [
    "Server does not support seeking.",
    "Server does not accept Range HTTP header",
])
def test_im7_python_benign_radio(monkeypatch, provenance, message):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    adapter._live_radio_mode = True
    assert adapter.is_live_radio_mode()
    assert adapter.play()
    assert core.pause() == 0

    adapter._cached_is_playing = False
    adapter.output_state = "idle"

    before = adapter._tm_error_serial
    emit(provenance, message)

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_error is None, (
        "benign Radio notification changed display"
    )
    assert adapter.output_state == "idle"
    assert not scheduled


@pytest.mark.parametrize("transition", [
    "paused_rebind",
    "failed_rebind",
    "inactive_rebind",
    "completed_rebind",
    "unexpected_seek_return",
])
def test_im7_python_recovery_stays_denied(monkeypatch, transition):
    adapter, calls, scheduled, _ = make_adapter(monkeypatch)
    core, attempt, emit = enable_provenance_fixture(adapter)

    assert adapter.play()

    core.lib.rac_is_playing = lambda *_args: (
        0 if transition == "inactive_rebind" else 1
    )

    core._rac_get_completion_receipt = lambda *_args: (
        8 if transition == "completed_rebind" else 0
    )

    if transition == "paused_rebind":
        assert core.pause() == 0

    if transition == "unexpected_seek_return":
        core.lib.rac_seek = lambda *_args: -4
        assert core.seek(20.0) == -4
    else:
        expected = -4 if transition == "failed_rebind" else 0

        def rebind(*_args):
            attempt[0] = 102
            return expected

        core.lib.rac_set_output_tuned = rebind
        assert core.set_output("ALSA", "hw:2,0") == expected

    before = adapter._tm_error_serial

    emit(1, "USB audio device disconnected")

    assert core.pump_events() == 0
    assert adapter._tm_error_serial == before + 1
    assert adapter.output_state == "error"
    assert not scheduled
