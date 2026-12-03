"""TM C17F: authentic native observation at committed playback start.

These tests isolate the production integration function using its AST.
They exercise the real FullListenQualifier and PlaybackCoordinator,
without importing or starting the SROVA application or audio engine.
"""

import ast
import logging
import sys
import threading
from collections import deque
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket
from time_machine_eos import NativeEOSGate
from time_machine_qualification import FullListenQualifier, POLL_INTERVAL_MS

SOURCE = ROOT / "src" / "main_headless.py"
AUDIO_SOURCE = ROOT / "src" / "_rust" / "audio.py"
CHECKED_HELPERS = {
    "_tm_full_listen_matches",
    "_tm_full_listen_read",
    "_tm_full_listen_admit",
}


def _load_checked_position_types():
    names = {"CheckedPosition", "CheckedPositionStatus"}
    tree = ast.parse(AUDIO_SOURCE.read_text(encoding="utf-8"))
    nodes = [
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in names
    ]
    assert {node.name for node in nodes} == names
    namespace = {"__name__": __name__, "dataclass": dataclass, "IntEnum": IntEnum}
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, str(AUDIO_SOURCE), "exec"), namespace)
    return namespace["CheckedPosition"], namespace["CheckedPositionStatus"]


CheckedPosition, Status = _load_checked_position_types()


def compile_observation_functions(*function_names):
    names = CHECKED_HELPERS | set(function_names)
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    assert {node.name for node in nodes} == names
    return compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec")


class Clock:
    def __init__(self, current=0.0):
        self.current = current

    def monotonic(self):
        return self.current


class CheckedCore:
    def __init__(self, epoch, *, position=0.0, duration=10.0, playing=True):
        self._call_lock = threading.RLock()
        self.epoch = epoch
        self.pos = position
        self.duration = duration
        self.playing = playing
        self.uri = "file:///fixture"
        self.outcomes = deque()
        self.requested_epochs = []

    @property
    def position_reads(self):
        return len(self.requested_epochs)

    def get_media_epoch(self):
        with self._call_lock:
            return self.epoch

    def get_position_checked(self, expected_epoch):
        with self._call_lock:
            self.requested_epochs.append(expected_epoch)
            assert type(expected_epoch) is int and expected_epoch > 0
            if expected_epoch != self.epoch:
                return CheckedPosition(Status.STALE_EPOCH)
            if self.outcomes:
                outcome = self.outcomes.popleft()
                if callable(outcome):
                    outcome = outcome()
                assert isinstance(outcome, CheckedPosition)
                if outcome.status is Status.OK:
                    assert outcome.media_epoch == expected_epoch
                return outcome
            return CheckedPosition(Status.OK, self.pos, self.epoch)

    def get_position(self):
        raise AssertionError("qualification must use checked position")

    def get_duration(self):
        return self.duration

    def is_playing(self):
        return self.playing

    def set_uri(self, uri):
        with self._call_lock:
            self.uri = uri
            self.epoch += 1


class FakeGLib:
    def __init__(self, clock):
        self.clock = clock
        self.timers = []

    def timeout_add(self, interval, callback):
        self.timers.append((interval, callback))
        return len(self.timers)

    def tick_at(self, now):
        self.clock.current = now
        assert len(self.timers) == 1
        return self.timers[0][1]()


def fixture(position, playing=True, *, first_result=None):
    coordinator = PlaybackCoordinator()
    ticket = coordinator.begin_normal("local:fixture")
    gate = NativeEOSGate(coordinator)
    qualifier = FullListenQualifier()
    native = CheckedCore(7, position=position, playing=playing)
    if first_result is not None:
        native.outcomes.append(first_result)
    player = SimpleNamespace(_rust=native, _tm_seek_serial=0, _tm_error_serial=0)
    clock = Clock()
    glib = FakeGLib(clock)
    namespace = {
        "PlaybackTicket": PlaybackTicket,
        "Origin": Origin,
        "canonical_recording": lambda track_id, metadata: {"source": "local"},
        "_TM_EOS_GATE": gate,
        "_TM_COORDINATOR": coordinator,
        "_TM_FULL_LISTEN": qualifier,
        "_TM_FULL_LISTEN_OWNER": None,
        "CheckedPositionStatus": Status,
        "GLib": glib,
        "POLL_INTERVAL_MS": POLL_INTERVAL_MS,
        "logger": logging.getLogger("tm-c17f-regression"),
        "time": clock,
        "TimeMachineError": RuntimeError,
    }
    exec(compile_observation_functions("_tm_full_listen_arm"), namespace)

    def handover():
        assert gate.bind(player, ticket)
        return namespace["_tm_full_listen_arm"](
            ticket, player, metadata={"source": "local"}, source="local",
        )

    assert coordinator.commit_if_current(ticket, handover) is True
    binding, core = namespace["_TM_FULL_LISTEN_OWNER"]
    assert binding is gate.snapshot()
    assert core is native
    assert native.requested_epochs == [7]
    return ticket, qualifier, native, glib



@pytest.mark.parametrize("position", [0.08, 0.80])
def test_native_start_observed_immediately(position):
    _, qualifier, native, glib = fixture(position)

    evidence = qualifier.inspect()

    assert evidence["armed"] is True
    assert evidence["started"] is True
    assert evidence["samples"] == 1
    assert evidence["last_position"] == position
    assert evidence["rejected"] is None
    assert native.position_reads == 1

    assert len(glib.timers) == 1
    assert glib.timers[0][0] == 100


def test_first_position_with_material_missing_beginning_rejected():
    _, qualifier, native, glib = fixture(1.01)

    evidence = qualifier.inspect()

    assert evidence["started"] is False
    assert evidence["samples"] == 0
    assert evidence["rejected"] == "did_not_observe_actual_start"

    assert native.position_reads == 1
    assert len(glib.timers) == 0


def test_early_start_alone_cannot_certify_full_listen():
    ticket, qualifier, native, glib = fixture(0.08)

    certificate = qualifier.complete(
        ticket,
        native_epoch=7,
        boundary="native_eos",
        now=glib.clock.current,
        seek_serial=0,
        error_serial=0,
    )

    assert certificate is None
    assert qualifier.inspect()["sealed"] is True


def test_genuine_zero_establishes_start():
    _, qualifier, native, glib = fixture(0.0)
    evidence = qualifier.inspect()
    assert evidence["started"] is True
    assert evidence["samples"] == 1
    assert evidence["last_position"] == 0.0
    assert native.requested_epochs == [7]
    assert len(glib.timers) == 1


@pytest.mark.parametrize("status", [Status.UNAVAILABLE, Status.QUERY_FAILED])
@pytest.mark.parametrize("position", [0.10, 1.00])
def test_initial_miss_retries_inside_start_window(status, position):
    _, qualifier, native, glib = fixture(
        0.0, first_result=CheckedPosition(status),
    )
    evidence = qualifier.inspect()
    assert evidence["started"] is False
    assert evidence["samples"] == 0
    assert evidence["last_position"] is None
    assert evidence["rejected"] is None
    assert len(glib.timers) == 1

    native.pos = position
    assert glib.tick_at(position) is True
    evidence = qualifier.inspect()
    assert evidence["started"] is True
    assert evidence["samples"] == 1
    assert evidence["last_position"] == position
    assert native.requested_epochs == [7, 7]
    assert len(glib.timers) == 1


def test_initial_miss_does_not_excuse_a_late_start():
    _, qualifier, native, glib = fixture(
        0.0, first_result=CheckedPosition(Status.UNAVAILABLE),
    )
    native.pos = 1.01
    assert glib.tick_at(1.01) is False
    evidence = qualifier.inspect()
    assert evidence["started"] is False
    assert evidence["samples"] == 0
    assert evidence["rejected"] == "did_not_observe_actual_start"


@pytest.mark.parametrize("status", [
    Status.INVALID_ARGUMENT,
    Status.STALE_EPOCH,
    Status.EPOCH_CHANGED,
    Status.CLOSED,
    Status.MISSING_SYMBOL,
    Status.MALFORMED_RESULT,
])
def test_hard_status_never_registers_polling(status):
    _, qualifier, native, glib = fixture(
        0.0, first_result=CheckedPosition(status),
    )
    evidence = qualifier.inspect()
    assert evidence["started"] is False
    assert evidence["samples"] == 0
    assert evidence["last_position"] is None
    assert evidence["rejected"] == "explicit_invalidation"
    assert native.requested_epochs == [7]
    assert glib.timers == []


def test_short_miss_preserves_continuity():
    _, qualifier, native, glib = fixture(0.0)
    first = qualifier.inspect()
    native.outcomes.append(CheckedPosition(Status.UNAVAILABLE))
    assert glib.tick_at(0.10) is True
    assert qualifier.inspect() == first

    native.pos = 0.20
    assert glib.tick_at(0.20) is True
    evidence = qualifier.inspect()
    assert evidence["rejected"] is None
    assert evidence["samples"] == 2
    assert evidence["last_position"] == 0.20


def test_missed_polls_leave_evidence_unchanged_until_consistent_progress():
    _, qualifier, native, glib = fixture(0.0)
    first = qualifier.inspect()
    for now, status in [
        (0.10, Status.UNAVAILABLE),
        (0.40, Status.QUERY_FAILED),
    ]:
        native.outcomes.append(CheckedPosition(status))
        assert glib.tick_at(now) is True
        assert qualifier.inspect() == first

    native.pos = 0.70
    assert glib.tick_at(0.70) is True
    evidence = qualifier.inspect()
    assert evidence["rejected"] is None
    assert evidence["samples"] == 2
    assert evidence["last_position"] == 0.70


def test_checked_poll_tolerates_minor_regression_and_preserves_clock_high_water():
    _, qualifier, native, glib = fixture(0.0)
    native.pos = 0.10
    assert glib.tick_at(0.20) is True

    native.pos = 0.15
    assert glib.tick_at(0.15) is True
    evidence = qualifier.inspect()
    assert evidence["rejected"] is None
    assert evidence["samples"] == 3
    assert evidence["last_position"] == 0.15

    # A 60 ms regression from the preceding read is 110 ms from the high water.
    native.pos = 0.16
    assert glib.tick_at(0.09) is False
    evidence = qualifier.inspect()
    assert evidence["rejected"] == "observation_gap_or_clock_regression"
    assert evidence["samples"] == 3
    assert evidence["last_position"] == 0.15
