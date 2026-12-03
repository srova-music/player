"""SROVA V2.2 TM-ENG-3: source-neutral Time Machine transport planner.

This is a transport *coordination seam*, not an audio engine or playable HTTP
route. The caller supplies the existing Local/TIDAL/Qobuz source runner. Each
runner MUST use ``commit_if_current(ticket, effect)`` for the final player
handoff; a resolve-time validity check alone is insufficient.

No production runner is bound here. In particular, this module cannot assert
that a provider request has played music just because a request was accepted.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Callable, Optional

from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket


@dataclass(frozen=True)
class SourceRequest:
    """Immutable original-recording request; never substitute metadata matches."""

    ticket: PlaybackTicket
    entry_id: str
    recording_id: str
    source: str
    metadata: dict


class TimeMachineTransportPlanner:
    """Serialize TM track selection, wrap and bounded unavailable fallback.

    Runner returns 'pending' (resolution ongoing), 'playing' (runner has
    synchronously used commit_if_current), or 'unavailable' (original source
    unresolvable). Returning 'playing' without a successful commit is rejected.

    The runner receives this planner's ``commit_if_current`` as the third
    argument. It must never perform audio loading or a provider status update
    outside that generation gate. Provider operations may remain asynchronous;
    they must retain the immutable SourceRequest and call complete_unavailable
    only for the matching request on failure.

    Lock order: planner -> coordinator -> TimeMachineStore. No runner may
    reenter this planner while the selection callback is executing; callbacks
    can report asynchronous failures after the runner has returned.
    """

    def __init__(self, store, coordinator: PlaybackCoordinator,
                 request_original: Callable[[SourceRequest, Callable], str],
                 stop_existing: Callable[..., None]):
        if not callable(request_original) or not callable(stop_existing):
            raise TypeError("transport_callbacks_required")
        self.store = store
        self.coordinator = coordinator
        self._request_original = request_original
        self._stop_existing = stop_existing
        self._lock = RLock()
        self._excluded: set[str] = set()
        # Session-local source-resolution failures. This is a UI status seam,
        # not a persistent catalogue attribute or an alternate-source policy.
        # Keep failed entries visible after a stop/fallback and clear the flag
        # only when the SAME original source successfully commits playback.
        self._unavailable_entries: set[str] = set()
        self._pending: Optional[PlaybackTicket] = None
        self._request_committed = False
        self._continuous = False
        self._direction = 1

    def snapshot(self) -> dict:
        with self._lock:
            # Prune deleted entries in one authoritative snapshot; the
            # transient failure ledger can never grow beyond collection size.
            current_ids = {row["entry_id"] for row in self.store.snapshot()["entries"]}
            self._unavailable_entries.intersection_update(current_ids)
            return {
                "pending_generation": self._pending.generation if self._pending else None,
                "committed_generation": (self._pending.generation
                                         if self._pending and self._request_committed else None),
                "excluded_entry_ids": sorted(self._excluded),
                # A removed entry must not leak into the public collection.
                # The store remains the authority for membership/metadata.
                "unavailable_entry_ids": sorted(self._unavailable_entries),
                "continuous": self._continuous,
                "direction": self._direction,
                **self.coordinator.snapshot(),
            }

    def commit_if_current(self, ticket: PlaybackTicket, effect: Callable[[], bool]) -> bool:
        """The sole authority to execute an existing-player start effect.

        Must be called from the SROVA media/main loop, not from an HTTP
        worker. The effect is a bounded synchronous final handover and must
        not itself invoke this planner recursively.
        """
        with self._lock:
            if ticket != self._pending or not self.coordinator.is_current(ticket):
                return False
            if self._request_committed:
                return False
            accepted = self.coordinator.commit_if_current(ticket, effect)
            if accepted:
                self._request_committed = True
                self._unavailable_entries.discard(ticket.entry_id)
            return accepted

    def _entry_for_ticket(self, ticket: PlaybackTicket) -> Optional[dict]:
        entry = self.store.resolve(ticket.entry_id)
        if not entry or entry.get("recording_id") != ticket.recording_id:
            return None
        if entry.get("source") not in ("local", "tidal", "qobuz"):
            return None
        return entry

    def _dispatch(self, ticket: PlaybackTicket) -> dict:
        """Dispatch a request; do not change the normal queue or provider."""
        if not self.coordinator.is_current(ticket):
            return {"outcome": "stale", "playback_generation": self.coordinator.snapshot()["playback_generation"]}
        entry = self._entry_for_ticket(ticket)
        if entry is None:
            return self._unavailable_locked(ticket)
        self._pending = ticket
        self._request_committed = False
        request = SourceRequest(ticket, ticket.entry_id, ticket.recording_id,
                                entry["source"], dict(entry.get("metadata") or {}))
        return self._dispatch_request(request)

    def _dispatch_request(self, request: SourceRequest) -> dict:
        ticket = request.ticket
        try:
            outcome = self._request_original(request, self.commit_if_current)
        except Exception:
            # Never leak provider exceptions or credentials to HTTP clients.
            outcome = "unavailable"
        if outcome == "playing" and self._request_committed:
            return {"outcome": "playing", "playback_generation": ticket.generation,
                    "entry_id": ticket.entry_id}
        if outcome == "pending" and not self._request_committed:
            return {"outcome": "pending", "playback_generation": ticket.generation,
                    "entry_id": ticket.entry_id}
        if self._request_committed:
            # Late runner outcome cannot reverse an already committed start.
            return {"outcome": "playing", "playback_generation": ticket.generation,
                    "entry_id": ticket.entry_id}
        return self._unavailable_locked(ticket)

    def _stop_locked(self, ticket: PlaybackTicket) -> None:
        if self.coordinator.stop_if_current(ticket, self._stop_existing):
            self._pending = None
            self._request_committed = False
            self._excluded.clear()
            self._continuous = False

    def _unavailable_locked(self, ticket: PlaybackTicket) -> dict:
        if not self.coordinator.is_current(ticket):
            return {"outcome": "stale"}
        self._excluded.add(ticket.entry_id)
        if self.store.resolve(ticket.entry_id) is not None:
            self._unavailable_entries.add(ticket.entry_id)
        if self._continuous:
            # One bounded pass over surviving entry IDs; absence of an original
            # source never removes it from persistent Time Machine storage.
            next_ticket = self.coordinator.next_tm(
                self.store, ticket, excluded=frozenset(self._excluded)
            ) if self._direction == 1 else self._previous_unexcluded(ticket)
            if next_ticket is not None:
                return self._dispatch(next_ticket)
        self._stop_locked(ticket)
        return {"outcome": "unavailable", "stopped": True,
                "playback_generation": self.coordinator.snapshot()["playback_generation"]}

    def _previous_unexcluded(self, ticket: PlaybackTicket) -> Optional[PlaybackTicket]:
        # Calculate the predecessor without moving the active ticket through
        # excluded entries; otherwise a full unavailable cycle could leave
        # ownership on an intermediate failed request.
        snap = self.store.snapshot()
        entries = snap["entries"]
        positions = {row["entry_id"]: i for i, row in enumerate(entries)}
        if ticket.entry_id not in positions:
            return None
        index = positions[ticket.entry_id]
        for offset in range(1, len(entries) + 1):
            candidate = entries[(index - offset) % len(entries)]
            if candidate["entry_id"] not in self._excluded:
                return self.coordinator.begin_tm(self.store, candidate["entry_id"])
        return None

    def select(self, entry_id: str, *, expected_revision: Optional[int] = None,
               expected_generation: Optional[int] = None) -> dict:
        """Explicit selection retries original source; no automatic substitute."""
        with self._lock:
            try:
                ticket = self.coordinator.begin_tm(
                    self.store, entry_id, expected_revision=expected_revision,
                    expected_generation=expected_generation,
                )
            except ValueError as exc:
                return {"outcome": str(exc)}
            self._excluded.clear()
            self._continuous = False
            self._direction = 1
            return self._dispatch(ticket)

    def _advance_with_eos(self, ticket, direction, eos_guard):
        """Prepare under the planner lock and dispatch after guarded publication."""
        before = (self._pending, self._request_committed, self._continuous,
                  self._direction, frozenset(self._excluded))
        request = None

        def planner_current():
            return (before[:4] == (self._pending, self._request_committed,
                                  self._continuous, self._direction)
                    and self._excluded == before[4])

        def prepare(target, entry):
            nonlocal request
            if entry is not None and entry.get("source") in ("local", "tidal", "qobuz"):
                request = SourceRequest(target, target.entry_id, target.recording_id,
                                        entry["source"], dict(entry.get("metadata") or {}))

            def publish():
                self._pending = target
                self._request_committed = False
                self._excluded.clear()
                self._continuous = target is not None
                self._direction = direction

            return publish

        committed = self.coordinator.commit_natural_tm(
            self.store, ticket, direction=direction, prepare_planner=prepare,
            planner_current=planner_current, eos_guard=eos_guard,
        )
        if committed is None:
            return {"outcome": "stale"}
        generation, target, settled = committed
        if target is None:
            # The guard issued native Stop. This callback only settles the
            # application state for the committed retired generation.
            self.coordinator.run_if_idle_generation(
                generation, lambda: self._stop_existing(_stop_issued=True),
            )
            return {"outcome": "no_successor", "stopped": bool(settled)}
        if not self.coordinator.is_current(target):
            return {"outcome": "stale", "playback_generation": self.coordinator.snapshot()["playback_generation"]}
        if request is None:
            return self._unavailable_locked(target)
        return self._dispatch_request(request)

    def advance(self, ticket: PlaybackTicket, *, direction=1,
                natural_end=False, eos_guard=None) -> dict:
        """Next/Previous and natural EOS have explicit generation identity."""
        if direction not in (1, -1):
            raise ValueError("invalid_direction")
        if eos_guard is not None and not natural_end:
            raise ValueError("eos_guard_requires_natural_end")
        with self._lock:
            if not self.coordinator.is_current(ticket) or ticket.origin != Origin.TIME_MACHINE:
                return {"outcome": "stale"}
            # Natural EOS must follow a verified committed start, not a pending
            # resolution or a stale callback. This is not full-listen proof.
            if natural_end and (ticket != self._pending or not self._request_committed):
                return {"outcome": "ignored_uncommitted_eos"}
            if eos_guard is not None:
                return self._advance_with_eos(ticket, direction, eos_guard)
            self._excluded.clear()
            self._continuous = True
            self._direction = direction
            target = (self.coordinator.next_tm(self.store, ticket)
                      if direction == 1 else self.coordinator.previous_tm(self.store, ticket))
            if target is None:
                self._stop_locked(ticket)
                return {"outcome": "no_successor", "stopped": True}
            return self._dispatch(target)

    def complete_unavailable(self, ticket: PlaybackTicket) -> dict:
        """Reject late Qobuz/TIDAL failures after handover or removal."""
        with self._lock:
            if ticket != self._pending or not self.coordinator.is_current(ticket):
                return {"outcome": "stale"}
            if self._request_committed:
                return {"outcome": "already_playing"}
            return self._unavailable_locked(ticket)

    def stop(self, ticket: PlaybackTicket) -> bool:
        with self._lock:
            if not self.coordinator.stop_if_current(ticket, self._stop_existing):
                return False
            self._pending = None
            self._request_committed = False
            self._excluded.clear()
            self._continuous = False
            return True
