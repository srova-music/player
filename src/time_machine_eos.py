"""SROVA V2.2 TM-ENG-3 native media-epoch to playback-ticket EOS binding.

The Rust audio core supplies provenance for its native media epoch; this gate
requires a separate coordinator ticket to be current at EOS delivery.  A valid
media epoch alone cannot authorize progression of a different collection.

This module has no audio, filesystem, network or persistence side effects.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Callable, Optional

from time_machine_coordinator import PlaybackCoordinator, PlaybackTicket


@dataclass(frozen=True)
class NativeEOSBinding:
    native_epoch: int
    ticket: PlaybackTicket
    player: object


class NativeEOSGate:
    """Bridge the independently versioned native and coordinator lifetimes.

    Caller lock order: coordinator -> gate, never the reverse. dispatch()
    releases the gate lock before entering coordinator.run_if_current().
    All player starts must call bind() inside the generation-protected final
    handover, after successful player.load()/player.play().
    """
    def __init__(self, coordinator: PlaybackCoordinator):
        self._coordinator = coordinator
        self._lock = threading.Lock()
        self._binding: Optional[NativeEOSBinding] = None

    @staticmethod
    def _epoch(player) -> Optional[int]:
        core = getattr(player, "_rust", None)
        get_epoch = getattr(core, "get_media_epoch", None)
        if not callable(get_epoch):
            return None
        try:
            epoch = get_epoch()
            if type(epoch) is not int or epoch <= 0:
                return None
            return epoch
        except Exception:
            return None

    def bind(self, player, ticket: PlaybackTicket) -> bool:
        """Bind only the actual native media started by this source ticket.

        Fails closed when the native library is absent or not paired with the
        Python adapter. Playback may still be started, but EOS cannot advance
        without a verifiable native media epoch.
        """
        epoch = self._epoch(player)
        if not isinstance(ticket, PlaybackTicket) or epoch is None:
            return False
        if not self._coordinator.is_current(ticket):
            return False
        with self._lock:
            self._binding = NativeEOSBinding(epoch, ticket, player)
        return True

    def snapshot(self) -> Optional[NativeEOSBinding]:
        with self._lock:
            return self._binding

    def dispatch(self, player, observed_epoch,
                 effect: Callable[[PlaybackTicket], None]) -> bool:
        """Run an EOS effect only while both independent epochs still match.

        No gate lock is held when the coordinator lock is acquired; all final
        provider and queue effects remain serialized with source handovers.
        """
        if type(observed_epoch) is not int or observed_epoch <= 0:
            return False
        with self._lock:
            binding = self._binding
        if (binding is None or binding.player is not player
                or binding.native_epoch != observed_epoch):
            return False
        # The G6/R1 adapter also checks this before scheduling the callback.
        # Re-check here because an original app callback can be invoked from
        # other contexts, including tests and UI layers.
        if self._epoch(player) != observed_epoch:
            return False
        return self._coordinator.run_if_current(
            binding.ticket, lambda: effect(binding.ticket)
        )
