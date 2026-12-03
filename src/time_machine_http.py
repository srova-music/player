"""SROVA V2.2 TM-ENG-3: validated collection HTTP/domain seam.

Only existing TimeMachineStore, PlaybackCoordinator and transport planner are
used. This module has no player, provider, network or default-path dependencies.
Collection mutation and G14 HTTP transport admission remain separate strict
JSON contracts. The HTTP worker never executes audio or provider operations:
all accepted playback requests are scheduled on the existing GLib media loop.
"""
from __future__ import annotations

from typing import Callable

from time_machine import TimeMachineStore
from time_machine_coordinator import PlaybackCoordinator


class TimeMachineRequestError(ValueError):
    """A rejected wire request; never silently coerce types or identities."""


class TimeMachineHTTPBridge:
    """Real domain mutation bridge, with generation and revision fencing.

    The same coordinator must own future audio selection and current TM entry.
    Global authoritative transport cannot be inferred from collection browsing
    or the normal queue's index. G14 GET transport is TM-owner-specific.
    """

    _REQUIRED_COMMON = frozenset({"operation", "expected_generation", "expected_revision"})
    _ALLOWED = {
        "add": {"track_id", "metadata", "decision", "new_capacity", "replacement_entry_id", "replacement_confirmed"},
        "delete": {"entry_id", "confirmed"},
        "clear": set(),
        "clear_all": {"confirmed"},
        "reorder": {"entry_id", "index"},
        "keep": {"entry_id", "kept"},
        "keep_all": set(),
        "capacity": {"capacity", "confirmed"},
        "automatic_updates": {"enabled"},
    }
    _NEEDED = {
        "add": {"track_id"},
        "delete": {"entry_id"},
        "clear": set(),
        "clear_all": {"confirmed"},
        "reorder": {"entry_id", "index"},
        "keep": {"entry_id", "kept"},
        "keep_all": set(),
        "capacity": {"capacity"},
        "automatic_updates": {"enabled"},
    }

    def __init__(self, store: TimeMachineStore, coordinator: PlaybackCoordinator,
                 stop_transport: Callable[[], None]):
        self.store = store
        self.coordinator = coordinator
        self.stop_transport = stop_transport

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "collection": self.store.snapshot(),
            "playback_integration": "transport_api_ready",
            # This remains false as a GLOBAL guarantee: legacy normal/source
            # callbacks are not yet all independently hardware accepted.
            # GET /api/time-machine/transport projects TM-only authority.
            "authoritative_transport_state_available": False,
            "observed_playback_generation": self.coordinator.snapshot()["playback_generation"],
        }

    @staticmethod
    def _integer(data: dict, key: str, *, min_value: int = 0) -> int:
        value = data.get(key)
        if type(value) is not int or value < min_value:
            raise TimeMachineRequestError("invalid_" + key)
        return value

    @staticmethod
    def _boolean(data: dict, key: str, default=None) -> bool:
        value = data.get(key, default)
        if type(value) is not bool:
            raise TimeMachineRequestError("invalid_" + key)
        return value

    @staticmethod
    def _entry(data: dict, key: str) -> str:
        value = data.get(key)
        if not isinstance(value, str) or len(value) != 35 or not value.startswith("tm:"):
            raise TimeMachineRequestError("invalid_" + key)
        if any(char not in "0123456789abcdef" for char in value[3:]):
            raise TimeMachineRequestError("invalid_" + key)
        return value

    def action(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise TimeMachineRequestError("invalid_request")
        operation = body.get("operation")
        allowed = self._ALLOWED.get(operation) if isinstance(operation, str) else None
        if allowed is None:
            raise TimeMachineRequestError("unsupported_operation")
        required = self._REQUIRED_COMMON | self._NEEDED[operation]
        permitted = self._REQUIRED_COMMON | allowed
        if not required.issubset(body) or set(body) - permitted:
            raise TimeMachineRequestError("invalid_request_fields")
        gen = self._integer(body, "expected_generation")
        rev = self._integer(body, "expected_revision")
        args = {
            "expected_generation": gen,
            "expected_revision": rev,
            "stop_transport": self.stop_transport,
        }
        if operation == "add":
            tid = body.get("track_id")
            if not isinstance(tid, str) or not tid:
                raise TimeMachineRequestError("invalid_track_id")
            meta = body.get("metadata", None)
            if meta is not None and not isinstance(meta, dict):
                raise TimeMachineRequestError("invalid_metadata")
            decision_options = {}
            if "decision" in body:
                if body["decision"] not in ("cancel", "increase", "replace"):
                    raise TimeMachineRequestError("invalid_decision")
                decision_options["decision"] = body["decision"]
            if "new_capacity" in body:
                decision_options["new_capacity"] = self._integer(body, "new_capacity", min_value=1)
            if "replacement_entry_id" in body:
                decision_options["replacement_entry_id"] = self._entry(body, "replacement_entry_id")
            if "replacement_confirmed" in body:
                decision_options["replacement_confirmed"] = self._boolean(body, "replacement_confirmed")
            args.update(track_id=tid, metadata=meta, decision_options=decision_options)
        elif operation == "delete":
            args.update(entry_id=self._entry(body, "entry_id"),
                        confirmed=self._boolean(body, "confirmed", False))
        elif operation == "clear_all":
            args["confirmed"] = self._boolean(body, "confirmed")
        elif operation == "reorder":
            args.update(entry_id=self._entry(body, "entry_id"),
                        index=self._integer(body, "index"))
        elif operation == "keep":
            args.update(entry_id=self._entry(body, "entry_id"),
                        kept=self._boolean(body, "kept"))
        elif operation == "capacity":
            args.update(capacity=self._integer(body, "capacity", min_value=1),
                        confirmed=self._boolean(body, "confirmed", False))
        elif operation == "automatic_updates":
            args["enabled"] = self._boolean(body, "enabled")
        result = self.coordinator.mutate_tm(self.store, operation, **args)
        if not isinstance(result, dict):
            raise TypeError("Invalid coordinator result")
        return {"ok": True, **result}


class TimeMachineTransportHTTPBridge:
    """Strict public TM transport request validation, with NO player access.

    ``schedule`` injects the existing GLib idle scheduler. The HTTP worker
    may validate and enqueue, but never resolves providers or changes the DAC.
    A successful wire response means *scheduled*, never *playing*.
    The coordinator+store revision check is repeated AT ADMISSION on GLib.
    """
    _FIELDS = {
        "play": frozenset({"operation", "expected_generation", "expected_revision", "entry_id"}),
        "next": frozenset({"operation", "expected_generation"}),
        "previous": frozenset({"operation", "expected_generation"}),
        "stop": frozenset({"operation", "expected_generation"}),
        "pause": frozenset({"operation", "expected_generation"}),
        "resume": frozenset({"operation", "expected_generation"}),
        "seek": frozenset({"operation", "expected_generation", "position"}),
    }

    def __init__(self, store, coordinator, planner, schedule):
        if not callable(schedule):
            raise TypeError("tm_transport_scheduler_required")
        self.store = store
        self.coordinator = coordinator
        self.planner = planner
        self.schedule = schedule

    def snapshot(self) -> dict:
        """Only TM-owned generation is authoritative; never infer NORMAL idle."""
        co = self.coordinator.snapshot()
        active = co.get("playback_origin") == "time_machine"
        gen = co["playback_generation"]
        ps = self.planner.snapshot()
        result = {"ok": True, "transport_api": "ready",
                  "authoritative_transport_state_available": bool(active),
                  "playback_generation": gen,
                  "playback_origin": co["playback_origin"],
                  "tm_active": bool(active), "entry_id": None,
                  "recording_id": None, "source": None,
                  "committed": False, "phase": "inactive",
                  # Per-entry failures are authoritative even after the
                  # owning transport stops or advances past an unavailable
                  # original source; IDs alone, never provider credentials.
                  "unavailable_entry_ids": ps.get("unavailable_entry_ids", [])}
        if not active:
            return result
        ticket = self.coordinator.current_ticket()
        if (ticket is None or ticket.generation != gen
                or ticket.origin.value != "time_machine"):
            return {**result, "authoritative_transport_state_available": False,
                    "phase": "transitioning"}
        entry = self.store.resolve(ticket.entry_id)
        if not self.coordinator.is_current(ticket):
            return {**result, "authoritative_transport_state_available": False,
                    "phase": "transitioning"}
        valid = bool(isinstance(entry, dict)
                     and entry.get("entry_id") == ticket.entry_id
                     and entry.get("recording_id") == ticket.recording_id)
        committed = bool(valid and ps.get("playback_generation") == gen
                         and ps.get("pending_generation") == gen
                         and ps.get("committed_generation") == gen)
        result.update(entry_id=ticket.entry_id, recording_id=ticket.recording_id,
                      source=entry.get("source") if valid else None,
                      committed=committed,
                      phase=(co.get("phase") if committed else "loading") if valid else "transitioning")
        return result

    def action(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise TimeMachineRequestError("invalid_request")
        op = body.get("operation")
        fields = self._FIELDS.get(op) if isinstance(op, str) else None
        if fields is None:
            raise TimeMachineRequestError("unsupported_transport_operation")
        if set(body) != fields:
            raise TimeMachineRequestError("invalid_transport_fields")
        gen = TimeMachineHTTPBridge._integer(body, "expected_generation")
        ticket = None
        entry_id = None
        revision = None
        position = None
        co = self.coordinator.snapshot()
        if gen != co["playback_generation"]:
            return {"ok": True, "outcome": "stale", "playback_generation": co["playback_generation"]}
        if op == "play":
            revision = TimeMachineHTTPBridge._integer(body, "expected_revision")
            entry_id = TimeMachineHTTPBridge._entry(body, "entry_id")
            snap = self.store.snapshot()
            if revision != snap["collection_revision"]:
                return {"ok": True, "outcome": "stale", "playback_generation": gen}
            if not any(e["entry_id"] == entry_id for e in snap["entries"]):
                return {"ok": True, "outcome": "not_found", "playback_generation": gen}
        else:
            ticket = self.coordinator.current_ticket()
            if (ticket is None or ticket.generation != gen
                    or ticket.origin.value != "time_machine"
                    or not self.coordinator.is_current(ticket)):
                return {"ok": True, "outcome": "stale", "playback_generation": gen}
            if op in ("pause", "resume", "seek"):
                ps = self.planner.snapshot()
                if (ps.get("pending_generation") != gen
                        or ps.get("committed_generation") != gen):
                    return {"ok": True, "outcome": "not_committed", "playback_generation": gen}
            if op == "seek":
                import math
                raw = body["position"]
                if type(raw) not in (int, float):
                    raise TimeMachineRequestError("invalid_position")
                position = float(raw)
                if not math.isfinite(position) or position < 0:
                    raise TimeMachineRequestError("invalid_position")
                if co.get("phase") != "paused":
                    return {"ok": True, "outcome": "unsupported_playing_seek",
                            "playback_generation": gen}
        if not self.schedule(op, gen, entry_id, revision, position, ticket):
            return {"ok": False, "error": "transport_schedule_unavailable"}
        return {"ok": True, "outcome": "scheduled", "operation": op,
                "expected_generation": gen}
