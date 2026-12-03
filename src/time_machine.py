"""SROVA Time Machine v1: isolated collection state and crash-safe persistence.

No audio, source lookup, HTTP handlers or normal Play Queue imports belong here.
The playback coordinator owns transport generation and active-removal stop policy.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 1
CAPACITIES = (20, 50, 100)
DEFAULT_CAPACITY = 50
MAX_METADATA_BYTES = 8192
MAX_STATE_BYTES = 2_000_000
# Retain fields useful for unavailable display and original-source diagnostics,
# never transient URLs, request tokens, OAuth data, or playback seek positions.
_METADATA_KEYS = frozenset({
    "title", "artist", "album", "album_artist", "artists", "artwork", "artwork_url",
    "cover", "cover_url", "image", "duration", "duration_seconds", "track_number",
    "disc_number", "codec", "bitrate", "bit_depth", "sample_rate", "quality",
    "release_date", "year", "provider_track_id", "path", "cue_path", "cue_audio_path",
    "cue_track_number", "cue_start_seconds", "cue_duration_seconds", "format",
})
_LOCAL_ID = re.compile(r"^local:[0-9a-f]{32}$")
# The V2.1 queue explicitly recognises legacy local-test: identifiers.
_LOCAL_TEST_ID = re.compile(r"^local-test:[^\s:]+$")
_QOBUZ_ID = re.compile(r"^qobuz:[0-9]+$")
_ENTRY_ID = re.compile(r"^tm:[0-9a-f]{32}$")


class TimeMachineError(Exception):
    """Base class for valid, actionable failures."""


class InvalidState(TimeMachineError):
    """State failed validation; do not discard user collection."""


class UnsupportedSchema(InvalidState):
    """A newer schema must not be downgraded or replaced."""


class RecoveryRequired(TimeMachineError):
    """Neither active nor previous durable state could be read safely."""


class StorageFailure(TimeMachineError):
    """Durability operation failed. Reopen and inspect before retrying."""


class InvalidRecording(TimeMachineError, ValueError):
    """The supplied source/native recording identifier is not replayable."""


def canonical_recording(track_id: str, metadata: dict | None = None) -> dict[str, str]:
    """Normalize *actual V2.1 queue IDs*, not title/artist/album strings.

    Return {source, recording_id, recording_key}; recording_id preserves the
    original queue ID exactly. Different source IDs and provider editions stay
    separate. Metadata source is never allowed to override a canonical prefix.
    """
    if not isinstance(track_id, str) or not track_id or track_id != track_id.strip():
        raise InvalidRecording("An exact nonempty V2.1 track ID is required")
    if len(track_id) > 512 or any(ord(c) < 32 for c in track_id):
        raise InvalidRecording("Invalid recording ID characters or length")
    if _LOCAL_ID.fullmatch(track_id) or _LOCAL_TEST_ID.fullmatch(track_id):
        source = "local"
    elif track_id.startswith("local:") or track_id.startswith("local-test:"):
        raise InvalidRecording("Malformed Local/CUE track ID")
    elif track_id.startswith("qobuz:"):
        if not _QOBUZ_ID.fullmatch(track_id) or int(track_id[6:]) <= 0:
            raise InvalidRecording("Malformed Qobuz track ID")
        source = "qobuz"
    elif ":" not in track_id:
        # V2.1 source policy: *every* unprefixed cloud queue ID is TIDAL.
        source = "tidal"
    else:
        raise InvalidRecording("Unsupported V2.1 source recording ID")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise InvalidRecording("Metadata must be a dictionary")
        supplied_source = str(metadata.get("source") or "").lower().strip()
        if supplied_source and supplied_source != source:
            # Existing V2.1 queue accepts stale metadata for unprefixed TIDAL.
            # Do not let metadata silently reclassify canonical identity.
            if source != "tidal":
                raise InvalidRecording("Source/track ID mismatch")
        native = str(metadata.get("provider_track_id") or "").strip()
        if source == "qobuz" and native and native != track_id[6:]:
            raise InvalidRecording("Qobuz provider native ID mismatch")
    return {
        "source": source,
        "recording_id": track_id,
        "recording_key": f"tmrec:v1:{source}:{track_id}",
    }


def _metadata_snapshot(value: dict | None) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvalidRecording("Expected metadata dictionary")
    result = {key: copy.deepcopy(item) for key, item in value.items() if key in _METADATA_KEYS}
    try:
        serialized = json.dumps(result, allow_nan=False, ensure_ascii=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise InvalidRecording("Metadata is not finite JSON") from exc
    if len(serialized.encode("utf-8")) > MAX_METADATA_BYTES:
        raise InvalidRecording("Metadata snapshot too large")
    return result


def _initial_state() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "collection_revision": 0,
        "capacity": DEFAULT_CAPACITY,
        "automatic_updates": True,
        "last_track_entry_id": None,
        "entries": [],
    }


def _validate_state(value: Any) -> dict:
    if not isinstance(value, dict):
        raise InvalidState("TM state must be an object")
    version = value.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise UnsupportedSchema(f"Unsupported TM state schema: {version!r}")
    required = set(_initial_state())
    if set(value) != required:
        raise InvalidState("Invalid or unexpected state fields")
    rev = value["collection_revision"]
    cap = value["capacity"]
    aut = value["automatic_updates"]
    entries = value["entries"]
    last = value["last_track_entry_id"]
    if type(rev) is not int or rev < 0 or rev > (2 ** 63 - 2):
        raise InvalidState("Invalid collection revision")
    if type(cap) is not int or cap not in CAPACITIES:
        raise InvalidState("Invalid capacity")
    if type(aut) is not bool:
        raise InvalidState("Invalid Automatic Updates preference")
    if not isinstance(entries, list) or len(entries) > cap:
        raise InvalidState("Invalid ordered entry count")
    seen_entries: set[str] = set()
    seen_keys: set[str] = set()
    normalized = []
    for item in entries:
        if not isinstance(item, dict) or set(item) != {
            "entry_id", "source", "recording_id", "recording_key", "kept", "metadata"
        }:
            raise InvalidState("Invalid entry fields")
        entry_id = item["entry_id"]
        if not isinstance(entry_id, str) or not _ENTRY_ID.fullmatch(entry_id):
            raise InvalidState("Invalid entry instance identity")
        if type(item["kept"]) is not bool:
            raise InvalidState("Invalid Keep value")
        try:
            ident = canonical_recording(item["recording_id"], item["metadata"])
            meta = _metadata_snapshot(item["metadata"])
        except InvalidRecording as exc:
            raise InvalidState(str(exc)) from exc
        if any(item[field] != ident[field] for field in ident):
            raise InvalidState("Noncanonical persisted recording identity")
        if entry_id in seen_entries or item["recording_key"] in seen_keys:
            raise InvalidState("Duplicate TM membership or instance ID")
        seen_entries.add(entry_id)
        seen_keys.add(item["recording_key"])
        normalized.append({**ident, "entry_id": entry_id, "kept": item["kept"], "metadata": meta})
    if last is not None and (not isinstance(last, str) or last not in seen_entries):
        raise InvalidState("Last selected entry is not a current entry")
    return {
        "schema_version": version,
        "collection_revision": rev,
        "capacity": cap,
        "automatic_updates": aut,
        "last_track_entry_id": last,
        "entries": normalized,
    }


def _decode(data: bytes) -> dict:
    if len(data) > MAX_STATE_BYTES:
        raise InvalidState("TM file exceeds maximum size")
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise InvalidState("TM state is not valid JSON") from exc
    return _validate_state(obj)


def _encode(state: dict) -> bytes:
    data = json.dumps(_validate_state(state), ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(data) > MAX_STATE_BYTES:
        raise InvalidState("TM file exceeds maximum size")
    return data


class TimeMachineStore:
    """Serialized, independent, revision-checked Time Machine domain repository.

    Every mutation loads the latest durable state under an OS file lock, applies
    one atomic data-layer transition, fsyncs a previous-valid backup, then
    fsyncs the new primary. Explicit `expected_revision` supports stale-UI
    rejection. No service, stream, Play Queue or DAC side effect is possible.
    """

    def __init__(self, path: os.PathLike | str | None = None):
        self.path = Path(path) if path is not None else (
            Path.home() / ".local" / "share" / "hiresti" / "srova_time_machine.json"
        )
        self.backup_path = self.path.with_name(self.path.name + ".bak")
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._thread_lock = threading.RLock()
        # Read without writing any TM state on first installation.
        self.snapshot()

    @contextmanager
    def _locked(self):
        with self._thread_lock:
            # Separate lock inode remains stable across atomic replacements.
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _read(self) -> tuple[dict, str]:
        primary_exists = self.path.exists()
        backup_exists = self.backup_path.exists()
        if not primary_exists and not backup_exists:
            # The interrupted initial write must not be mistaken for an empty
            # first installation if an orphan tmp file is present.
            if list(self.path.parent.glob(self.path.name + ".tmp.*")):
                raise RecoveryRequired("Interrupted initial TM state write requires inspection")
            return _initial_state(), "new"
        primary_error = None
        if primary_exists:
            try:
                return _decode(self.path.read_bytes()), "primary"
            except UnsupportedSchema:
                raise
            except (InvalidState, OSError) as exc:
                primary_error = exc
        if backup_exists:
            try:
                return _decode(self.backup_path.read_bytes()), "backup"
            except UnsupportedSchema:
                raise
            except (InvalidState, OSError):
                pass
        raise RecoveryRequired("TM primary and recovery snapshot are unavailable or invalid") from primary_error

    def _sync_dir(self):
        fd = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _atomic_file(self, destination: Path, data: bytes):
        fd, name = tempfile.mkstemp(prefix=self.path.name + ".tmp.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, destination)
            self._sync_dir()
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _write(self, previous: dict, source: str, next_state: dict):
        # Do not back up an invalid/corrupted primary. The in-memory previous
        # state comes from the validated primary or validated .bak snapshot.
        prior_bytes = _encode(previous)
        next_bytes = _encode(next_state)
        try:
            # A valid snapshot is available before replacing the primary.
            self._atomic_file(self.backup_path, prior_bytes)
            self._atomic_file(self.path, next_bytes)
        except OSError as exc:
            raise StorageFailure("TM durable state commit failed; inspect/reopen before retry") from exc

    def snapshot(self) -> dict:
        """Latest validated disk snapshot and derived counts, independent of the queue."""
        with self._locked():
            state, source = self._read()
            return self._public(state, recovery_source=source)

    @staticmethod
    def _public(state: dict, recovery_source: str | None = None) -> dict:
        result = copy.deepcopy(state)
        kept = sum(item["kept"] for item in result["entries"])
        count = len(result["entries"])
        result["count"] = count
        result["kept_count"] = kept
        result["unkept_count"] = count - kept
        result["keep_all_state"] = (
            "none" if kept == 0 else "all" if kept == count else "some"
        )
        if recovery_source is not None:
            result["recovery_source"] = recovery_source
        return result

    def resolve(self, entry_id: str) -> dict | None:
        snap = self.snapshot()
        return next((x for x in snap["entries"] if x["entry_id"] == entry_id), None)

    def find_recording(self, track_id: str) -> dict | None:
        key = canonical_recording(track_id)["recording_key"]
        snap = self.snapshot()
        return next((x for x in snap["entries"] if x["recording_key"] == key), None)

    def next_entry(self, current_entry_id: str | None, *, wrap: bool = True) -> dict | None:
        snap = self.snapshot()
        entries = snap["entries"]
        if not entries:
            return None
        if current_entry_id is None:
            return entries[0]
        position = next((i for i, x in enumerate(entries) if x["entry_id"] == current_entry_id), None)
        if position is None:
            return None
        if position + 1 < len(entries):
            return entries[position + 1]
        return entries[0] if wrap else None

    def _change(self, mutate: Callable[[dict], tuple[str, dict]], *,
                expected_revision: int | None) -> dict:
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError("expected_revision must be a nonnegative integer")
        with self._locked():
            previous, source = self._read()
            rev = previous["collection_revision"]
            if expected_revision is not None and expected_revision != rev:
                return {"outcome": "stale", "collection_revision": rev}
            state = copy.deepcopy(previous)
            outcome, details = mutate(state)
            if state == previous:
                return {"outcome": outcome, "collection_revision": rev, **details}
            state["collection_revision"] = rev + 1
            _validate_state(state)
            self._write(previous, source, state)
            return {"outcome": outcome, "collection_revision": rev + 1, **details}

    def add(self, track_id: str, metadata: dict | None = None, *,
            automatic: bool = False, expected_revision: int | None = None,
            decision: str | None = None, new_capacity: int | None = None,
            replacement_entry_id: str | None = None,
            replacement_confirmed: bool = False) -> dict:
        """Explicit manual add or *verified* normal-listening event from ENG-4.

        This method is deliberately NOT a playback completion detector.
        Transport must never invoke `automatic=True` for TM-origin playback.
        """
        ident = canonical_recording(track_id, metadata)
        meta = _metadata_snapshot(metadata)
        if decision not in (None, "cancel", "increase", "replace"):
            raise ValueError("Unknown manual capacity decision")

        def mutate(state):
            rows = state["entries"]
            if automatic and not state["automatic_updates"]:
                return "automatic_updates_off", {}
            if not automatic and decision == "cancel":
                return "cancelled", {}
            idx = next((i for i, x in enumerate(rows) if x["recording_key"] == ident["recording_key"]), None)
            if idx is not None:
                entry = rows.pop(idx)
                if meta:
                    entry["metadata"] = meta
                rows.insert(0, entry)
                return "moved_to_top", {"entry_id": entry["entry_id"], "already_member": True}

            evicted = None
            if len(rows) >= state["capacity"]:
                evict_idx = next((i for i in range(len(rows) - 1, -1, -1)
                                  if not rows[i]["kept"]), None)
                if evict_idx is not None:
                    evicted = rows.pop(evict_idx)["entry_id"]
                elif automatic:
                    return "full_all_kept_skipped", {}
                else:
                    options = [c for c in CAPACITIES if c > state["capacity"]]
                    if decision is None:
                        return "decision_required", {"increase_choices": options,
                                                     "replacement_required": True}
                    if decision == "increase":
                        if type(new_capacity) is not int or new_capacity not in options:
                            return "invalid_decision", {"increase_choices": options}
                        state["capacity"] = new_capacity
                    elif decision == "replace":
                        if not replacement_confirmed or not replacement_entry_id:
                            return "decision_required", {"increase_choices": options,
                                                         "replacement_required": True}
                        target_idx = next((i for i, x in enumerate(rows)
                                           if x["entry_id"] == replacement_entry_id), None)
                        if target_idx is None:
                            return "not_found", {}
                        evicted = rows.pop(target_idx)["entry_id"]
                    else:
                        return "decision_required", {"increase_choices": options,
                                                     "replacement_required": True}
            entry_id = "tm:" + uuid.uuid4().hex
            rows.insert(0, {"entry_id": entry_id, **ident, "metadata": meta, "kept": False})
            if evicted == state["last_track_entry_id"]:
                state["last_track_entry_id"] = None
            return "added", {"entry_id": entry_id, "evicted_entry_id": evicted,
                             "capacity": state["capacity"], "already_member": False}

        return self._change(mutate, expected_revision=expected_revision)

    def record_verified_completion(self, track_id: str, metadata: dict | None = None, *,
                                   origin: str, playback_generation: int,
                                   full_natural_completion_verified: bool,
                                   expected_revision: int | None = None) -> dict:
        """ENG-4 integration entry point; does not determine full-play coverage.

        The trusted qualification worker supplies positive full-natural-end
        proof associated with an authoritative NORMAL playback generation.
        Transport origin and generation must be validated by ENG-3/4 before
        calling. This method refuses TM-origin and unverified deliveries.
        """
        if origin != "normal" or full_natural_completion_verified is not True:
            return {"outcome": "not_qualified", "collection_revision":
                    self.snapshot()["collection_revision"]}
        if type(playback_generation) is not int or playback_generation < 1:
            raise ValueError("A positive playback generation is required")
        return self.add(track_id, metadata, automatic=True,
                        expected_revision=expected_revision)

    def set_keep(self, entry_id: str, kept: bool, *, expected_revision: int | None = None) -> dict:
        if type(kept) is not bool:
            raise ValueError("kept must be bool")

        def mutate(state):
            for entry in state["entries"]:
                if entry["entry_id"] == entry_id:
                    entry["kept"] = kept
                    return "applied", {"entry_id": entry_id, "kept": kept}
            return "not_found", {}
        return self._change(mutate, expected_revision=expected_revision)

    def toggle_keep_all(self, *, expected_revision: int | None = None) -> dict:
        def mutate(state):
            rows = state["entries"]
            keep_all = not (bool(rows) and all(x["kept"] for x in rows))
            for item in rows:
                item["kept"] = keep_all
            return "applied" if rows else "no_op", {"kept": keep_all if rows else False, "affected": len(rows)}
        return self._change(mutate, expected_revision=expected_revision)

    def reorder(self, entry_id: str, index: int, *, expected_revision: int | None = None) -> dict:
        if type(index) is not int:
            raise ValueError("index must be an integer")
        def mutate(state):
            rows = state["entries"]
            if index < 0 or index >= len(rows):
                return "invalid_index", {}
            old = next((i for i, item in enumerate(rows) if item["entry_id"] == entry_id), None)
            if old is None:
                return "not_found", {}
            entry = rows.pop(old)
            rows.insert(index, entry)
            return "applied", {"entry_id": entry_id, "index": index}
        return self._change(mutate, expected_revision=expected_revision)

    def delete(self, entry_id: str, *, expected_revision: int | None = None) -> dict:
        def mutate(state):
            rows = state["entries"]
            idx = next((i for i, item in enumerate(rows) if item["entry_id"] == entry_id), None)
            if idx is None:
                return "not_found", {}
            rows.pop(idx)
            if state["last_track_entry_id"] == entry_id:
                state["last_track_entry_id"] = None
            return "applied", {"removed_entry_ids": [entry_id]}
        return self._change(mutate, expected_revision=expected_revision)

    def clear(self, *, expected_revision: int | None = None) -> dict:
        """Remove Unkept only; ENG-3 decides if any active TM row must stop."""
        def mutate(state):
            removed = [x["entry_id"] for x in state["entries"] if not x["kept"]]
            state["entries"] = [x for x in state["entries"] if x["kept"]]
            if state["last_track_entry_id"] in removed:
                state["last_track_entry_id"] = None
            return "applied" if removed else "no_op", {"removed_entry_ids": removed}
        return self._change(mutate, expected_revision=expected_revision)

    def clear_all(self, *, confirmed: bool = False, expected_revision: int | None = None) -> dict:
        """Collection data only. The caller coordinates confirmation and transport."""
        def mutate(state):
            if not confirmed:
                return "cancelled", {}
            removed = [x["entry_id"] for x in state["entries"]]
            state["entries"] = []
            state["last_track_entry_id"] = None
            return "applied" if removed else "no_op", {"removed_entry_ids": removed}
        return self._change(mutate, expected_revision=expected_revision)

    def set_capacity(self, capacity: int, *, confirmed: bool = False,
                     expected_revision: int | None = None) -> dict:
        if type(capacity) is not int or capacity not in CAPACITIES:
            raise ValueError("Capacity must be 20, 50 or 100")
        def mutate(state):
            previous_cap = state["capacity"]
            if previous_cap == capacity:
                return "no_op", {"capacity": capacity}
            kept_count = sum(x["kept"] for x in state["entries"])
            if kept_count > capacity:
                return "blocked_kept", {"required_unkeep_or_delete_count": kept_count - capacity,
                                        "kept_count": kept_count}
            remove_count = max(0, len(state["entries"]) - capacity)
            if remove_count and not confirmed:
                return "confirmation_required", {"remove_count": remove_count,
                                                 "capacity": capacity}
            removed = []
            while len(state["entries"]) > capacity:
                idx = next(i for i in range(len(state["entries"]) - 1, -1, -1)
                           if not state["entries"][i]["kept"])
                removed.append(state["entries"].pop(idx)["entry_id"])
            if state["last_track_entry_id"] in removed:
                state["last_track_entry_id"] = None
            state["capacity"] = capacity
            return "applied", {"capacity": capacity, "removed_entry_ids": removed}
        return self._change(mutate, expected_revision=expected_revision)

    def set_automatic_updates(self, enabled: bool, *, expected_revision: int | None = None) -> dict:
        if type(enabled) is not bool:
            raise ValueError("enabled must be bool")
        def mutate(state):
            state["automatic_updates"] = enabled
            return "applied", {"automatic_updates": enabled}
        return self._change(mutate, expected_revision=expected_revision)

    def set_last_track(self, entry_id: str | None, *, expected_revision: int | None = None) -> dict:
        def mutate(state):
            if entry_id is not None and all(x["entry_id"] != entry_id for x in state["entries"]):
                return "not_found", {}
            state["last_track_entry_id"] = entry_id
            return "applied", {"last_track_entry_id": entry_id}
        return self._change(mutate, expected_revision=expected_revision)
