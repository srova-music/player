"""Exercise the actual pre-start adapter and bridge at both commit boundaries."""
import ast
import ctypes
import json
import logging
from pathlib import Path
import re
import threading
from types import SimpleNamespace

import pytest


AUDIO = Path(__file__).resolve().parents[1] / "src/_rust/audio.py"
CORE = {
    "_call_int", "get_pipewire_clock_metadata", "set_pipewire_clock_rate",
    "set_pipewire_allowed_rates", "set_output", "play", "pause", "stop",
}
ADAPTER = {
    "_read_pipewire_clock_metadata", "_parse_allowed_rates", "_wait_pipewire_metadata",
    "_effective_output_selection", "_maybe_pre_adjust_pipewire_rate",
    "_release_pipewire_clock_override", "play", "pause", "stop",
}
RATES = "44100,48000,88200,96000,176400,192000"
TARGET = 96000
NEWER = 48000


def methods():
    tree = ast.parse(AUDIO.read_bytes())
    types = ast.parse("class Core: pass\nclass Adapter: pass\n").body
    for target, source, wanted in zip(types, ("_RustAudioCore", "RustAudioPlayerAdapter"),
                                      (CORE, ADAPTER)):
        definition, = (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == source)
        target.body = [n for n in definition.body if isinstance(n, ast.FunctionDef)
                       and n.name in wanted]
        assert {n.name for n in target.body} == wanted
    return compile(ast.Module(body=types, type_ignores=[]), str(AUDIO), "exec")


METHODS = methods()


class Scenario:
    def __init__(self):
        namespace = dict(ctypes=ctypes, json=json, re=re, threading=threading,
                         logger=logging.getLogger(__name__),
                         time=SimpleNamespace(monotonic=lambda: 100.0, sleep=self.unexpected_sleep))
        exec(METHODS, namespace)
        self.core_type = namespace["Core"]
        self.trace = []
        self.rate = 0
        self.on_read = self.on_publish = self.on_permission = lambda: None
        self.buffer = None
        self.core = self.make_core()
        observed = self

        class InstrumentedAdapter(namespace["Adapter"]):
            @property
            def _pw_allowed_rates_applied(self):
                return self.allowed

            @_pw_allowed_rates_applied.setter
            def _pw_allowed_rates_applied(self, value):
                observed.on_publish()
                observed.trace.append(("publish", value))
                self.allowed = value

        self.adapter = InstrumentedAdapter()
        self.adapter.__dict__.update(
            _rust=self.core, current_driver="PipeWire", current_device_id="node-a",
            exclusive_lock_mode=False, active_rate_switch=True, allowed=False,
            _discoverer=SimpleNamespace(discover_uri=self.discover),
            _native_output_claim_allowed=self.permission,
            _native_audio_operation_allowed=lambda *args, **kw: True,
            _refresh_rust_cache=lambda **kw: None, _retune_idle_timers=lambda: None,
            _reset_rust_visual_sync_state=lambda: None, _pipewire_rate_blocked=False,
            output_state="idle", output_error=None,
        )

    @staticmethod
    def unexpected_sleep(seconds):
        pytest.fail("first modeled metadata response must resolve the wait")

    def make_core(self):
        engine = self.core_type()
        engine._call_lock = threading.RLock()
        engine._completion_cut = 0
        engine._pipewire_clock_serial = 0
        engine.available = True
        engine._closed = False
        engine.handle = 1

        def write_rate(handle, rate):
            assert engine._call_lock._is_owned()
            self.rate = rate.value
            self.trace.append(("rate", self.rate))
            return 0

        def write_allowed(handle, rates):
            assert engine._call_lock._is_owned()
            self.trace.append(("allowed-write", rates.decode()))
            return 0

        def metadata():
            assert not engine._call_lock._is_owned()
            hook, self.on_read = self.on_read, lambda: None
            reply = {"allowed_rates_raw": RATES, "force_rate": self.rate}
            hook()
            raw = json.dumps(reply).encode()
            self.buffer = ctypes.create_string_buffer(raw)
            return ctypes.addressof(self.buffer)

        def free_string(pointer):
            assert not engine._call_lock._is_owned()
            self.buffer = None

        def rebind(handle, driver, device, buffer_us, latency_us, exclusive):
            assert engine._call_lock._is_owned()
            self.trace.append(("rebind", driver, device, buffer_us.value,
                               latency_us.value, exclusive.value, self.rate))
            return 0

        def manual(name):
            def call(handle):
                assert engine._call_lock._is_owned()
                self.trace.append((name,))
                return 0
            return call

        engine.lib = SimpleNamespace(
            rac_set_pipewire_clock_rate=write_rate,
            rac_set_pipewire_allowed_rates=write_allowed,
            rac_get_pipewire_clock_metadata=metadata, rac_free_string=free_string,
            rac_set_output_tuned=rebind, rac_play=manual("play"),
            rac_pause=manual("pause"), rac_stop=manual("stop"),
        )
        return engine

    def discover(self, uri):
        assert not self.core._call_lock._is_owned()
        stream = SimpleNamespace(get_sample_rate=lambda: TARGET, get_depth=lambda: 24)
        return SimpleNamespace(get_audio_streams=lambda: [stream])

    def permission(self, driver, device, source):
        assert not self.core._call_lock._is_owned()
        assert (driver, device, source) == ("PipeWire", "node-a", "pipewire-rate-rebind")
        self.on_permission()
        return True

    def write_newer_intent(self):
        assert self.core.set_pipewire_clock_rate(NEWER) == 0

    def compete(self, boundary):
        result = []

        def contender():
            acquired = self.core._call_lock.acquire(blocking=False)
            if acquired:
                try:
                    self.write_newer_intent()
                finally:
                    self.core._call_lock.release()
            result.append(acquired)

        thread = threading.Thread(target=contender, daemon=True)
        thread.start()
        thread.join(2)
        assert not thread.is_alive() and len(result) == 1
        self.trace.append((boundary, result[0]))

    def run(self):
        return self.adapter._maybe_pre_adjust_pipewire_rate("file:///modeled.flac")

    @property
    def publishes(self):
        return [row for row in self.trace if row[0] == "publish"]

    @property
    def rebinds(self):
        return [row for row in self.trace if row[0] == "rebind"]


def test_current_prestart_observation_and_rebind():
    s = Scenario()
    assert s.run() is True
    assert s.trace == [
        ("rate", 0), ("allowed-write", RATES), ("publish", True), ("rate", TARGET),
        ("rebind", b"PipeWire", b"node-a", 100000, 10000, 0, TARGET),
    ]
    assert s.adapter.allowed and s.adapter._pw_target_rate_hz == TARGET
    assert (s.core._completion_cut, s.core._pipewire_clock_serial) == (1, 2)


@pytest.mark.parametrize("change", ["clock", "pause", "replace-engine", "close-engine"])
def test_superseded_allowed_rates_result_cannot_publish(change):
    s = Scenario()

    def supersede():
        if change == "clock":
            s.write_newer_intent()
        elif change == "pause":
            assert s.core.pause() == 0
        elif change == "replace-engine":
            replacement = s.make_core()
            replacement._pipewire_clock_serial = s.core._pipewire_clock_serial
            s.adapter._rust = replacement
        else:
            with s.core._call_lock:
                s.core._closed = True

    s.on_read = supersede
    assert s.run() is False
    assert s.publishes == [] and not s.adapter.allowed
    assert s.rebinds == [] and ("rate", TARGET) not in s.trace


def test_newer_intent_cannot_enter_during_observation_publication():
    s = Scenario()
    s.on_publish = lambda: s.compete("publication-contender")
    assert s.run() is True
    assert ("publication-contender", False) in s.trace
    s.write_newer_intent()
    assert s.trace.index(("publish", True)) < s.trace.index(("rate", NEWER))


@pytest.mark.parametrize("change", ["clock", "device"])
def test_rebind_revalidates_after_external_permission_check(change):
    s = Scenario()
    s.on_permission = (s.write_newer_intent if change == "clock"
                       else lambda: setattr(s.adapter, "current_device_id", "node-b"))
    assert s.run() is False
    assert s.publishes == [("publish", True)]
    assert s.rebinds == []


def test_newer_intent_cannot_enter_between_rebind_check_and_native_call():
    s = Scenario()
    set_output = s.core.set_output

    def at_rebind(*args, **kwargs):
        s.compete("rebind-contender")
        return set_output(*args, **kwargs)

    s.core.set_output = at_rebind
    assert s.run() is True
    assert ("rebind-contender", False) in s.trace
    assert len(s.rebinds) == 1 and s.rebinds[0][-1] == TARGET
    s.write_newer_intent()
    assert s.trace.index(s.rebinds[0]) < s.trace.index(("rate", NEWER))


def test_manual_play_pause_stop_preserve_lifecycle_and_clock_release():
    s = Scenario()
    assert s.adapter.play() is True
    s.adapter.pause()
    assert s.adapter.stop() is None
    assert s.trace == [("play",), ("pause",), ("rate", 0), ("stop",), ("rate", 0)]
    assert (s.core._completion_cut, s.core._pipewire_clock_serial) == (3, 2)
    assert s.adapter._pw_release_stamp is None and not s.adapter._cached_is_playing
