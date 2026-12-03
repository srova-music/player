"""TLR-only CUE-ready native observation regression tests.

Extracts the actual production integration function.
Does not start audio, mutate storage or execute main_headless.
"""

from types import SimpleNamespace

from test_time_machine_initial_native_observation import (
    CheckedCore, CheckedPosition, Clock, Status, compile_observation_functions,
)
from time_machine_coordinator import PlaybackCoordinator
from time_machine_eos import NativeEOSGate

CUE_TOKEN = 13


class Qualifier:
    def __init__(self, ticket, *, ready=True, observed=True):
        self.ticket = ticket
        self.ready_result = ready
        self.observe_result = observed
        self.ready_calls = []
        self.observe_calls = []
        self.invalidations = []

    def inspect(self):
        return {
            "generation": self.ticket.generation,
            "sealed": False,
            "rejected": "explicit_invalidation" if self.invalidations else None,
        }

    def cue_ready(self, ticket, **kwargs):
        self.ready_calls.append((ticket, kwargs))
        return self.ready_result

    def observe(self, ticket, **kwargs):
        self.observe_calls.append((ticket, kwargs))
        return self.observe_result

    def invalidate(self, ticket):
        self.invalidations.append(ticket)


def harness(*, ready=True, observed=True, current=True):
    coordinator = PlaybackCoordinator()
    ticket = coordinator.begin_normal("local:cue-fixture")
    qualifier = Qualifier(ticket, ready=ready, observed=observed)
    native = CheckedCore(17, position=1141.661, duration=2519.0)
    player = SimpleNamespace(_rust=native, _tm_seek_serial=2, _tm_error_serial=0)
    gate = NativeEOSGate(coordinator)

    assert coordinator.commit_if_current(
        ticket, lambda: gate.bind(player, ticket)
    )

    binding = gate.snapshot()

    if not current:
        coordinator.begin_normal("local:successor")

    namespace = {
        "_TM_COORDINATOR": coordinator,
        "_TM_EOS_GATE": gate,
        "_TM_FULL_LISTEN": qualifier,
        "_TM_FULL_LISTEN_OWNER": (binding, native),
        "LOCAL_CUE_BOUNDARY_TOKEN": CUE_TOKEN,
        "CheckedPositionStatus": Status,
        "time": Clock(9876.543),
    }

    exec(
        compile_observation_functions("_tm_full_listen_cue_ready"),
        namespace,
    )

    return (
        namespace["_tm_full_listen_cue_ready"],
        ticket, player, coordinator, qualifier, native,
    )




def test_cue_ready_immediately_samples_native_position():
    function, ticket, player, _, qualifier, native = harness()

    assert function(ticket, player, cue_token=CUE_TOKEN) is True

    assert len(qualifier.ready_calls) == 1
    assert len(qualifier.observe_calls) == 1, (
        "CUE_READY_NATIVE_SAMPLE_MISSING"
    )

    observed_ticket, values = qualifier.observe_calls[0]

    assert observed_ticket is ticket
    assert values["native_epoch"] == 17
    assert values["position"] == native.pos
    assert values["duration"] == native.duration
    assert values["playing"] is True
    assert values["seek_serial"] == 2
    assert values["error_serial"] == 0
    assert values["now"] == 9876.543
    assert native.requested_epochs == [17]


def test_cue_ready_refusal_never_samples():
    function, ticket, player, _, qualifier, native = harness(
        ready=False
    )

    assert function(ticket, player, cue_token=CUE_TOKEN) is False
    assert len(qualifier.ready_calls) == 1
    assert qualifier.observe_calls == []
    assert native.requested_epochs == []


def test_stale_ticket_never_changes_qualifier():
    function, ticket, player, _, qualifier, native = harness(
        current=False
    )

    assert function(ticket, player, cue_token=CUE_TOKEN) is False
    assert qualifier.ready_calls == []
    assert qualifier.observe_calls == []
    assert native.requested_epochs == []
    assert qualifier.invalidations == []


def test_rejected_native_sample_cannot_qualify():
    function, ticket, player, _, qualifier, _ = harness(
        observed=False
    )

    assert function(ticket, player, cue_token=CUE_TOKEN) is False
    assert len(qualifier.observe_calls) == 1


def test_native_clock_failure_invalidates_ticket():
    function, ticket, player, _, qualifier, native = harness()
    native.outcomes.append(CheckedPosition(Status.CALL_FAILED))

    assert function(ticket, player, cue_token=CUE_TOKEN) is False
    assert qualifier.invalidations == [ticket]
    assert qualifier.observe_calls == []
    assert native.requested_epochs == [17]


def test_epoch_change_invalidates_ticket():
    function, ticket, player, _, qualifier, native = harness()

    def change_epoch_during_sample():
        native.set_uri(native.uri)
        return CheckedPosition(Status.EPOCH_CHANGED)

    native.outcomes.append(change_epoch_during_sample)

    assert function(ticket, player, cue_token=CUE_TOKEN) is False
    assert native.requested_epochs == [17]
    assert native.get_media_epoch() == 18
    assert len(qualifier.ready_calls) == 1
    assert qualifier.invalidations == [ticket]
    assert qualifier.observe_calls == []


def test_stale_cue_token_never_changes_qualifier():
    function, ticket, player, _, qualifier, native = harness()

    assert function(ticket, player, cue_token=CUE_TOKEN - 1) is False
    assert native.requested_epochs == []
    assert qualifier.ready_calls == []
    assert qualifier.observe_calls == []
    assert qualifier.invalidations == []
