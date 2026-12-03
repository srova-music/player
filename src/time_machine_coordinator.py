"""SROVA V2.2 TM-ENG-3: playback-origin and generation authority.

No player, network, GLib, normal queue or default persistence path is accessed
here. TimeMachineStore and transport effects are supplied by the caller.

This coordinator alone does NOT integrate SROVA's shared player: backend ingress,
provider callbacks, EOS and HTTP/status must all be wired and tested separately.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading
from typing import Callable, Optional


class Origin(str, Enum):
    IDLE = "idle"
    NORMAL = "normal"
    TIME_MACHINE = "time_machine"
    RADIO = "radio"
    DIRECT = "direct"


@dataclass(frozen=True)
class PlaybackTicket:
    generation: int
    origin: Origin
    recording_id: str
    entry_id: Optional[str] = None


class PlaybackCoordinator:
    """Own logical playback requests, never the DAC or collection storage.

    Caller lock order: coordinator -> TimeMachineStore. Avoid acquiring this
    coordinator lock while holding existing TIDAL, Qobuz or normal queue locks.
    Effects passed to commit/stop run under coordinator lock; they must be
    bounded, synchronous main-loop operations and must not re-enter coordinator.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._generation = 0
        self._active: Optional[PlaybackTicket] = None
        self._phase = "idle"
        self._planned_next_entry_id: Optional[str] = None

    def snapshot(self) -> dict:
        with self._lock:
            active = self._active
            return {
                "playback_origin": active.origin.value if active else Origin.IDLE.value,
                "playback_generation": self._generation,
                "active_recording_id": active.recording_id if active else None,
                "active_tm_entry_id": active.entry_id if active else None,
                "phase": self._phase,
            }

    def _begin(self, origin: Origin, recording_id: str,
               entry_id: Optional[str] = None) -> PlaybackTicket:
        if not recording_id:
            raise ValueError("recording_id_required")
        self._generation += 1
        ticket = PlaybackTicket(self._generation, origin, recording_id, entry_id)
        self._active = ticket
        self._phase = "resolving"
        self._planned_next_entry_id = None
        return ticket

    def begin_normal(self, recording_id: str) -> PlaybackTicket:
        with self._lock:
            return self._begin(Origin.NORMAL, str(recording_id))

    def begin_other(self, origin: Origin, recording_id: str) -> PlaybackTicket:
        if origin not in (Origin.RADIO, Origin.DIRECT):
            raise ValueError("unsupported_other_origin")
        with self._lock:
            return self._begin(origin, str(recording_id))

    @staticmethod
    def _find(entries: list, entry_id: str) -> Optional[dict]:
        return next((x for x in entries if x.get("entry_id") == entry_id), None)

    @staticmethod
    def _successor(entries: list, entry_id: str, delta: int = 1) -> Optional[str]:
        if not entries:
            return None
        for idx, entry in enumerate(entries):
            if entry.get("entry_id") == entry_id:
                return entries[(idx + delta) % len(entries)].get("entry_id")
        return None

    def begin_tm(self, store, entry_id: str, *, expected_revision=None,
                 expected_generation=None) -> PlaybackTicket:
        """Atomically claim an original under an optional wire-generation fence.

        The check and claim happen under the same coordinator lock, so two
        delayed HTTP Play requests cannot both satisfy one stale generation.
        A separate planner lock is always acquired BEFORE this method.
        """
        with self._lock:
            if expected_generation is not None:
                if (type(expected_generation) is not int
                        or expected_generation < 0
                        or expected_generation != self._generation):
                    raise ValueError("stale_playback_generation")
            snap = store.snapshot()
            if (expected_revision is not None
                    and int(expected_revision) != snap["collection_revision"]):
                raise ValueError("stale_collection_revision")
            entry = self._find(snap["entries"], entry_id)
            if entry is None:
                raise ValueError("tm_entry_not_found")
            ticket = self._begin(Origin.TIME_MACHINE, str(entry["recording_id"]), entry_id)
            self._planned_next_entry_id = self._successor(snap["entries"], entry_id)
            return ticket

    def current_ticket(self) -> Optional[PlaybackTicket]:
        """Snapshot the active immutable ticket for queued GLib callbacks."""
        with self._lock:
            return self._active

    def transition_if_current(self, previous: PlaybackTicket,
                              origin: Origin, recording_id: str,
                              *, validate: Optional[Callable[[], bool]] = None,
                              eos_guard=None, eos_context=None) -> Optional[PlaybackTicket]:
        """Admit a successor only while its predecessor still owns audio.

        Validation runs under the coordinator lock; callers must respect
        coordinator -> normal queue lock ordering, and must never perform
        provider network I/O in validate. Used for scheduled Next/Previous
        callbacks that would otherwise recreate playback after source switch.
        """
        with self._lock:
            if previous is None or previous != self._active:
                return None
            if origin not in (Origin.NORMAL, Origin.DIRECT, Origin.RADIO):
                raise ValueError("unsupported_successor_origin")
            if validate is not None and not bool(validate()):
                return None
            if eos_guard is None:
                return self._begin(origin, str(recording_id))
            recording_id = str(recording_id)
            if not recording_id:
                raise ValueError("recording_id_required")
            generation = self._generation + 1
            target = PlaybackTicket(generation, origin, recording_id)

            def publish():
                self._generation = generation
                self._active = target
                self._phase = "resolving"
                self._planned_next_entry_id = None

            return target if eos_guard(
                "advance", publish, prepared=True, context=eos_context,
            ) else None

    def is_current(self, ticket: PlaybackTicket) -> bool:
        with self._lock:
            return ticket == self._active

    def run_if_current(self, ticket: PlaybackTicket, effect: Callable[[], None]) -> bool:
        """Serialize a bounded non-start side effect without changing play state.

        Use for CUE seeks, CUE pause/resume and deferred clock updates.  The
        effect must run on the existing media loop and must not acquire the
        transport planner lock or perform blocking provider I/O.
        """
        with self._lock:
            if ticket != self._active:
                return False
            effect()
            return True

    def commit_if_current(self, ticket: PlaybackTicket, effect: Callable[[], bool]) -> bool:
        """Run a short shared-player commit under the generation lock.

        Caller MUST use this gate around the final audio start/commit, not just
        an earlier request check. A false effect result leaves phase resolving.
        """
        with self._lock:
            if ticket != self._active:
                return False
            accepted = bool(effect())
            if accepted:
                self._phase = "playing"
            return accepted

    def set_paused_if_current(self, ticket: PlaybackTicket, paused: bool) -> bool:
        with self._lock:
            if ticket != self._active:
                return False
            self._phase = "paused" if paused else "playing"
            return True

    def run_if_idle_generation(self, generation: int,
                               effect: Callable[[], None]) -> bool:
        """Run a retired-owner cleanup only if no newer source was admitted.

        The HTTP mutation has already retired the deleted TM ticket under this
        lock. Actual shared-player and DAC operations must be queued on GLib,
        then revalidated atomically here. Not suitable for HTTP-thread effects.
        """
        if type(generation) is not int:
            return False
        with self._lock:
            if (generation != self._generation or self._active is not None
                    or self._phase != "idle"):
                return False
            effect()
            return True

    def stop_if_current(self, ticket: PlaybackTicket,
                        effect: Callable[[], None], *, eos_guard=None,
                        eos_stage="advance", eos_context=None) -> bool:
        """Invalidate obsolete requests before a serialized shared-player stop."""
        with self._lock:
            if ticket != self._active:
                return False
            generation = self._generation + 1

            def publish():
                self._generation = generation
                self._active = None
                self._phase = "idle"
                self._planned_next_entry_id = None

            if eos_guard is not None:
                return eos_guard(eos_stage, publish, prepared=True, after=effect, context=eos_context)
            publish()
            effect()
            return True

    def _tm_destination(self, entries, expected, delta, excluded, planned):
        if self._find(entries, expected.entry_id) is None:
            return None
        target = (planned if delta == 1 and planned and self._find(entries, planned)
                  else self._successor(entries, expected.entry_id, delta))
        if not target:
            return None
        # At most one full cycle; an unavailable source is never substituted.
        for _ in range(len(entries)):
            if target not in excluded:
                return self._find(entries, target)
            target = self._successor(entries, target, delta)
        return None

    def _move_tm(self, store, *, delta: int, expected: PlaybackTicket,
                 excluded=frozenset()) -> Optional[PlaybackTicket]:
        with self._lock:
            if expected != self._active or expected.origin != Origin.TIME_MACHINE:
                return None
            entries = store.snapshot()["entries"]
            entry = self._tm_destination(
                entries, expected, delta, excluded, self._planned_next_entry_id,
            )
            if entry is None:
                return None
            target = entry["entry_id"]
            ticket = self._begin(Origin.TIME_MACHINE, str(entry["recording_id"]), target)
            self._planned_next_entry_id = self._successor(entries, target)
            return ticket

    def commit_natural_tm(self, store, expected, *, direction, prepare_planner,
                          planner_current, eos_guard):
        """Publish a resolved natural transition while planner and ticket agree.

        The caller holds the planner lock. Use the same read and file lock as
        TimeMachineStore.snapshot(), keeping the collection stable through
        publication, including against direct durable writers. eos_guard must
        synchronously validate and run the bounded publication under the
        native-call lock. It must not dispatch or access the store.
        """
        with self._lock:
            if self._active != expected or expected.origin != Origin.TIME_MACHINE:
                return None
            before = (self._generation, self._active, self._phase, self._planned_next_entry_id)
            with store._locked():
                state, _ = store._read()
                entries = state["entries"]
                entry = self._tm_destination(entries, expected, direction, frozenset(), before[3])
                generation = before[0] + 1
                target = None
                next_entry_id = None
                if entry is not None:
                    entry_id = entry["entry_id"]
                    recording_id = str(entry["recording_id"])
                    if not recording_id:
                        raise ValueError("recording_id_required")
                    target = PlaybackTicket(generation, Origin.TIME_MACHINE, recording_id, entry_id)
                    next_entry_id = self._successor(entries, entry_id)
                publish_planner = prepare_planner(target, entry)
                committed = False

                def applicable():
                    return (not committed
                            and before == (self._generation, self._active, self._phase,
                                           self._planned_next_entry_id)
                            and planner_current())

                def publish():
                    nonlocal committed
                    # The guard has checked applicability, with every lock
                    # still held. Both publications contain only state writes.
                    publish_planner()
                    self._generation = generation
                    self._active = target
                    self._phase = "idle" if target is None else "resolving"
                    self._planned_next_entry_id = next_entry_id
                    committed = True

                settled = False
                if applicable():
                    settled = eos_guard(publish, validate=applicable, retiring=target is None)
                return (generation, target, settled) if committed else None

    def next_tm(self, store, expected: PlaybackTicket,
                *, excluded=frozenset()) -> Optional[PlaybackTicket]:
        return self._move_tm(store, delta=1, expected=expected, excluded=excluded)

    def previous_tm(self, store, expected: PlaybackTicket) -> Optional[PlaybackTicket]:
        return self._move_tm(store, delta=-1, expected=expected)

    def mutate_tm(self, store, operation: str, *, expected_generation: int,
                  expected_revision: int, entry_id=None, confirmed=False,
                  stop_transport: Optional[Callable[[], None]] = None,
                  **options) -> dict:
        """Serialize identity/revision checks, domain change, and active stop.

        This is only a TM data/backend seam. The real stop callback must
        invalidate provider work and stop the existing player before returning.
        """
        with self._lock:
            snap = store.snapshot()
            revision = snap["collection_revision"]
            if self._generation != expected_generation or revision != expected_revision:
                return {"outcome": "stale", "collection_revision": revision,
                        "playback_stopped": False}
            active = self._active if (self._active and self._active.origin == Origin.TIME_MACHINE) else None
            if operation == "delete":
                if not entry_id:
                    raise ValueError("entry_id_required")
                if active and active.entry_id == entry_id and not confirmed:
                    return {"outcome": "confirmation_required", "collection_revision": revision,
                            "playback_stopped": False}
                call = lambda: store.delete(entry_id, expected_revision=revision)
            elif operation == "clear":
                call = lambda: store.clear(expected_revision=revision)
            elif operation == "clear_all":
                if not confirmed:
                    return {"outcome": "cancelled", "collection_revision": revision,
                            "playback_stopped": False}
                call = lambda: store.clear_all(confirmed=True, expected_revision=revision)
            elif operation == "reorder":
                call = lambda: store.reorder(entry_id, options["index"], expected_revision=revision)
            elif operation == "add":
                call = lambda: store.add(options["track_id"], options.get("metadata"),
                                         expected_revision=revision, **options.get("decision_options", {}))
            elif operation == "keep":
                call = lambda: store.set_keep(entry_id, options["kept"], expected_revision=revision)
            elif operation == "keep_all":
                call = lambda: store.toggle_keep_all(expected_revision=revision)
            elif operation == "capacity":
                call = lambda: store.set_capacity(options["capacity"],
                                                 confirmed=confirmed, expected_revision=revision)
            elif operation == "automatic_updates":
                call = lambda: store.set_automatic_updates(options["enabled"],
                                                            expected_revision=revision)
            else:
                raise ValueError("unsupported_tm_mutation")
            # Require a bound, existing-player stop only if the active TM entry
            # could actually be removed. A non-playing Delete must not depend
            # on an audio callback, and a Kept active row survives TM Clear.
            active_entry = self._find(snap["entries"], active.entry_id) if active else None
            may_remove_active = bool(active and (
                (operation == "delete" and entry_id == active.entry_id)
                or (operation == "clear" and active_entry and not active_entry.get("kept"))
                or operation in ("clear_all", "add", "capacity")
            ))
            if may_remove_active and stop_transport is None:
                return {"outcome": "stop_handler_required", "collection_revision": revision,
                        "playback_stopped": False}
            result = call()
            if not isinstance(result, dict):
                raise TypeError("domain mutation must return dict")
            result = dict(result)
            removed = set(result.get("removed_entry_ids") or ())
            if result.get("evicted_entry_id"):
                removed.add(result["evicted_entry_id"])
            active_removed = bool(active and active.entry_id in removed)
            if active_removed:
                self._generation += 1
                self._active = None
                self._phase = "idle"
                self._planned_next_entry_id = None
                stop_transport()
            elif active and result.get("collection_revision") != revision:
                if operation == "reorder" or (self._planned_next_entry_id in removed):
                    after = store.snapshot()
                    self._planned_next_entry_id = self._successor(after["entries"], active.entry_id)
                # 'add' at position 1 intentionally preserves already-planned next.
            result["playback_stopped"] = active_removed
            result["playback_generation"] = self._generation
            return result

    def apply_normal_collection_action(self, mutate, *, stop_transport,
                                       stop_before_mutation=False,
                                       stop_direct_local_if=None) -> dict:
        """Atomically arbitrate a destructive NORMAL collection edit.

        This is an integration gate for the existing browser queue handlers,
        not a new audio player. The caller supplies a synchronous queue mutation
        returning ``removed_current`` and the existing shared-player stop.
        Lock order: coordinator -> normal _QUEUE_LOCK (inside mutate). No
        caller may enter holding the queue, TIDAL or Qobuz provider lock.

        A bound non-normal origin owns the transport even if the normal queue
        points at the same recording. Before legacy ingress is integrated, an
        unbound coordinator preserves V2.1's stop-on-current/clear-all rules.

        Full Clear All may additionally stop an explicitly verified DIRECT
        Local owner of the normal queue. Other DIRECT, RADIO and TIME_MACHINE
        transports retain their independent ownership protections.
        """
        if not callable(mutate) or not callable(stop_transport):
            raise TypeError("normal_queue_callbacks_required")
        if stop_direct_local_if is not None and not callable(stop_direct_local_if):
            raise TypeError("direct_local_stop_predicate_required")
        with self._lock:
            current = self._active

            # Only explicit full-clear callers may authorize the DIRECT
            # Local recording that actually owns normal queue membership.
            direct_local_owned = bool(
                stop_before_mutation
                and current is not None
                and current.origin == Origin.DIRECT
                and stop_direct_local_if is not None
                and stop_direct_local_if(current)
            )
            inactive = bool(
                current is not None
                and current.origin != Origin.NORMAL
                and not direct_local_owned
            )
            stopped = False

            def retire_owned_ticket():
                if current is not None and (
                    current.origin == Origin.NORMAL or direct_local_owned
                ):
                    # Invalidate the old audio generation BEFORE stop can
                    # invoke EOS or schedule a delayed provider callback.
                    self._generation += 1
                    self._active = None
                    self._phase = "idle"
                    self._planned_next_entry_id = None

            if stop_before_mutation and not inactive:
                # Preserve the legacy clear-all stop-before-clear ordering.
                retire_owned_ticket()
                stop_transport()
                stopped = True
            result = mutate()
            if not isinstance(result, dict):
                raise TypeError("normal_collection_mutation_must_return_dict")
            if (not stop_before_mutation and not inactive
                    and bool(result.get("removed_current"))):
                retire_owned_ticket()
                stop_transport()
                stopped = True
            return {**result, "stopped": stopped,
                    "inactive_collection": inactive,
                    "playback_generation": self._generation}
