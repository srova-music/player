"""PC-4F: diagnostic-only TIDAL native-position observations.

Extract the actual worker arm/observer function, use the actual strict
qualifier and synthetic native observations. No runtime or audio imports.
"""

from types import SimpleNamespace

from test_time_machine_initial_native_observation import (
    CheckedCore, CheckedPosition, Clock, Status,
    compile_observation_functions,
)
from time_machine_coordinator import (
    Origin, PlaybackCoordinator, PlaybackTicket,
)
from time_machine_eos import NativeEOSGate
from time_machine_qualification import (
    FullListenQualifier, POLL_INTERVAL_MS,
)


class Logger:
    def __init__(self):
        self.lines = []

    def info(self, message, *args):
        self.lines.append(message % args if args else message)

    def warning(self, message, *args):
        self.lines.append(message % args if args else message)

    def debug(self, message, *args):
        self.lines.append(message % args if args else message)




class GLibRecorder:
    def __init__(self):
        self.callbacks = []

    def timeout_add(self, interval, callback):
        assert interval == 100
        self.callbacks.append(callback)
        return len(self.callbacks)


def exercise(source, positions, clocks, seek_change=False):
    assert len(positions) == len(clocks)

    native = CheckedCore(31, duration=223.0)

    native.outcomes.extend(
        position if isinstance(position, CheckedPosition)
        else CheckedPosition(Status.OK, position, 31)
        for position in positions
    )

    player = SimpleNamespace(
        _rust=native,
        _tm_seek_serial=0,
        _tm_error_serial=0,
    )

    coordinator = PlaybackCoordinator()

    for index in range(14):
        coordinator.begin_normal(f"local:prior-{index}")

    ticket = coordinator.begin_normal(
        source + ":diagnostic-test"
    )

    gate = NativeEOSGate(coordinator)
    qualifier = FullListenQualifier()
    diagnostic_logger = Logger()
    glib = GLibRecorder()
    clock = Clock(clocks[0])

    namespace = {
        "PlaybackTicket": PlaybackTicket,
        "Origin": Origin,
        "TimeMachineError": RuntimeError,
        "_TM_COORDINATOR": coordinator,
        "_TM_EOS_GATE": gate,
        "_TM_FULL_LISTEN": qualifier,
        "_TM_FULL_LISTEN_OWNER": None,
        "CheckedPositionStatus": Status,
        "POLL_INTERVAL_MS": POLL_INTERVAL_MS,
        "GLib": glib,
        "logger": diagnostic_logger,
        "time": clock,
        "canonical_recording": lambda recording_id, metadata: {
            "source": metadata.get("source"),
        },
    }

    exec(
        compile_observation_functions("_tm_full_listen_arm"),
        namespace,
    )

    def handover():
        assert gate.bind(player, ticket)
        return namespace["_tm_full_listen_arm"](
            ticket,
            player,
            source=source,
            metadata={"source": source, "duration": 223},
            end=223.0,
        )

    assert coordinator.commit_if_current(
        ticket, handover
    ) is True

    assert len(glib.callbacks) == 1
    assert namespace["_TM_FULL_LISTEN_OWNER"][0] is gate.snapshot()

    returns = []

    for number, now in enumerate(clocks[1:]):
        clock.current = now

        if seek_change and number == 0:
            player._tm_seek_serial = 1

        returns.append(glib.callbacks[0]())

    assert not native.outcomes
    assert native.requested_epochs == [31] * len(positions)

    diagnostics = [
        line for line in diagnostic_logger.lines
        if line.startswith("TM tidal native position jump:")
    ]

    return (
        qualifier.inspect(),
        diagnostics,
        returns,
        native.position_reads,
    )




def test_tidal_initial_jump_reports_native_observation_values():
    evidence, logs, returns, calls = exercise(
        "tidal",
        [0.016, 1.25],
        [100.0, 100.1],
    )

    assert evidence["rejected"] == "media_position_jump"
    assert returns == [False]
    assert calls == 2

    assert len(logs) == 1
    assert "generation=15" in logs[0]
    assert "native_epoch=31" in logs[0]
    assert "last_position_s=0.016000000" in logs[0]
    assert "observed_position_s=1.250000000" in logs[0]
    assert "position_delta_s=1.234000000" in logs[0]
    assert "monotonic_dt_s=0.100000000" in logs[0]


def test_tidal_later_jump_uses_last_accepted_sample():
    evidence, logs, returns, calls = exercise(
        "tidal",
        [0.016, 0.116, 1.35],
        [100.0, 100.1, 100.2],
    )

    assert evidence["rejected"] == "media_position_jump"
    assert returns == [True, False]
    assert calls == 3

    assert len(logs) == 1
    assert "last_position_s=0.116000000" in logs[0]
    assert "observed_position_s=1.350000000" in logs[0]


def test_continuous_tidal_position_remains_accepted():
    evidence, logs, returns, calls = exercise(
        "tidal",
        [0.016, 0.116, 0.216],
        [100.0, 100.1, 100.2],
    )

    assert evidence["rejected"] is None
    assert evidence["samples"] == 3
    assert returns == [True, True]
    assert logs == []
    assert calls == 3


def test_qobuz_jump_stays_rejected_without_tidal_log():
    evidence, logs, returns, calls = exercise(
        "qobuz",
        [0.016, 1.25],
        [100.0, 100.1],
    )

    assert evidence["rejected"] == "media_position_jump"
    assert returns == [False]
    assert logs == []
    assert calls == 2


def test_tidal_seek_stays_rejected_without_false_jump_log():
    evidence, logs, returns, calls = exercise(
        "tidal",
        [0.016, 1.25],
        [100.0, 100.1],
        seek_change=True,
    )

    assert evidence["rejected"] == "native_epoch_seek_or_error_changed"
    assert returns == [False]
    assert logs == []
    assert calls == 2


def test_tidal_jump_after_miss_uses_last_genuine_position_and_clock():
    evidence, logs, returns, calls = exercise(
        "tidal",
        [
            0.016,
            CheckedPosition(Status.UNAVAILABLE),
            1.25,
        ],
        [100.0, 100.1, 100.2],
    )

    assert evidence["rejected"] == "media_position_jump"
    assert evidence["samples"] == 1
    assert evidence["last_position"] == 0.016
    assert returns == [True, False]
    assert calls == 3
    assert len(logs) == 1

    assert "generation=15" in logs[0]
    assert "native_epoch=31" in logs[0]
    assert "last_position_s=0.016000000" in logs[0]
    assert "observed_position_s=1.250000000" in logs[0]
    assert "position_delta_s=1.234000000" in logs[0]
    assert "monotonic_dt_s=0.200000000" in logs[0]
