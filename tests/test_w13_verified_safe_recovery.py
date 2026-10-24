"""Synthetic safety tests; never invoke live SROVA or hardware."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from services.spotify_coordinator import (
    SpotifyCoordinator,
    SpotifyLifecycle,
)
from services.spotify_orchestrator import SpotifyOrchestrator
from services.spotify_endpoint_lifecycle import SpotifyEndpointLifecycle


class Component:
    def __init__(self, state, events, stop_name, stubborn=False):
        self.state = state
        self.events = events
        self.stop_name = stop_name
        self.stubborn = stubborn

    def status_snapshot(self):
        return dict(self.state)

    def stop(self):
        self.events.append(self.stop_name)
        if not self.stubborn:
            for key in self.state:
                if key.endswith("_running"):
                    self.state[key] = False


class Runtime(Component):
    def stop_private_graph(self):
        self.stop()


class PCM:
    def __init__(self):
        self.wait_free = True
        self.free = True
        self.absent = False

    def wait_until_free(self, *, card_number, device_number):
        assert (card_number, device_number) == (2, 0)
        return self.wait_free

    def is_free(self, *, card_number, device_number):
        assert (card_number, device_number) == (2, 0)
        return self.free

    def is_absent(self, *, card_number, device_number):
        assert (card_number, device_number) == (2, 0)
        return self.absent


class Network:
    def __init__(self, events):
        self.events = events
        self.lease_active = True
        self.fail_release = False
        self.stale_cleanup_calls = 0
        self.force_active_status = False

    def release(self):
        self.events.append("network.release")
        if self.fail_release:
            raise RuntimeError("synthetic network release failure")
        self.lease_active = False
        return True

    def cleanup_stale(self):
        self.events.append("network.cleanup_stale")
        self.stale_cleanup_calls += 1
        self.lease_active = False
        return True

    def status_snapshot(self):
        return {
            "lease_active": (
                True if self.force_active_status else self.lease_active
            )
        }


class System:
    def __init__(self, *, stubborn_component=False):
        self.events = []
        self.coordinator = SpotifyCoordinator()
        self.pcm = PCM()

        self.runtime = Runtime(
            {
                "pipewire_running": True,
                "wireplumber_running": True,
            },
            self.events,
            "runtime.stop",
        )
        self.soloist = Component(
            {"soloist_running": True},
            self.events,
            "soloist.stop",
            stubborn=stubborn_component,
        )
        self.observer = Component(
            {"observer_running": True},
            self.events,
            "observer.stop",
        )
        self.network = Network(self.events)

        self.orchestrator = SpotifyOrchestrator(
            coordinator=self.coordinator,
            secret_store=SimpleNamespace(),
            runtime_supervisor=self.runtime,
            dac_resolver=SimpleNamespace(),
            pipewire_prearm=SimpleNamespace(),
            soloist_supervisor=self.soloist,
            observer=self.observer,
            pcm_verifier=self.pcm,
            card_number=2,
            device_number=0,
            device_name="Synthetic USB DAC",
        )
        self.lifecycle = SpotifyEndpointLifecycle(
            orchestrator=self.orchestrator,
            network_access=self.network,
        )

    def start_unsafe(self):
        self.coordinator.mark_unsafe_error()

    def mark_components_absent(self):
        self.runtime.state = {
            "pipewire_running": False,
            "wireplumber_running": False,
        }
        self.soloist.state = {"soloist_running": False}
        self.observer.state = {"observer_running": False}


def test_verified_cleanup_and_network_release_complete_to_disabled():
    system = System()
    system.start_unsafe()

    assert system.lifecycle.reconcile() is True
    assert system.coordinator.state is SpotifyLifecycle.DISABLED
    assert system.orchestrator.status_snapshot()["native_blocked"] is False
    assert system.network.lease_active is False
    assert system.events.index("network.release") > (
        system.events.index("runtime.stop")
    )


def test_busy_pcm_remains_native_blocked():
    system = System()
    system.start_unsafe()
    system.pcm.wait_free = False
    system.pcm.free = False

    system.lifecycle.reconcile()

    assert system.coordinator.state is SpotifyLifecycle.UNSAFE_ERROR
    assert system.coordinator.can_native_play() is False


def test_managed_component_still_running_prevents_disabled():
    system = System(stubborn_component=True)
    system.start_unsafe()

    system.lifecycle.reconcile()

    assert system.coordinator.state is SpotifyLifecycle.SAFE_ERROR
    assert system.soloist.state["soloist_running"] is True


def test_network_release_failure_prevents_disabled_even_after_stale_cleanup():
    system = System()
    system.start_unsafe()
    system.network.fail_release = True

    system.lifecycle.reconcile()

    assert system.network.stale_cleanup_calls == 1
    assert system.coordinator.state is SpotifyLifecycle.SAFE_ERROR


def test_native_pcm_busy_prevents_safe_error_finalization():
    system = System()
    system.mark_components_absent()
    system.coordinator.mark_safe_error(verified_safe=True)
    system.pcm.free = False

    system.lifecycle.reconcile()

    assert system.coordinator.state is SpotifyLifecycle.SAFE_ERROR


def test_unconfirmed_network_lease_prevents_disabled():
    system = System()
    system.mark_components_absent()
    system.coordinator.mark_safe_error(verified_safe=True)
    system.network.force_active_status = True

    system.lifecycle.reconcile()

    assert system.coordinator.state is SpotifyLifecycle.SAFE_ERROR


def test_direct_completion_requires_network_assertion():
    system = System()
    system.mark_components_absent()
    system.coordinator.mark_safe_error(verified_safe=True)

    assert system.orchestrator.complete_verified_safe_recovery(
        network_release_verified=False
    ) is False
    assert system.coordinator.state is SpotifyLifecycle.SAFE_ERROR


def test_unsafe_error_cannot_be_directly_promoted():
    system = System()
    system.mark_components_absent()
    system.start_unsafe()

    assert system.orchestrator.complete_verified_safe_recovery(
        network_release_verified=True
    ) is False
    assert system.coordinator.state is SpotifyLifecycle.UNSAFE_ERROR


def test_unresolved_network_activation_error_prevents_disabled():
    system = System()
    system.mark_components_absent()
    system.coordinator.mark_safe_error(verified_safe=True)
    system.lifecycle._network_activation_failed = True

    system.lifecycle.reconcile()

    assert system.coordinator.state is SpotifyLifecycle.SAFE_ERROR


def test_original_coordinator_disable_transition_is_still_required():
    system = System()
    system.mark_components_absent()
    system.coordinator.mark_safe_error(verified_safe=True)

    assert system.orchestrator.complete_verified_safe_recovery(
        network_release_verified=True
    ) is True
    assert system.coordinator.state is SpotifyLifecycle.DISABLED
    assert system.orchestrator._phase == "disabled"
