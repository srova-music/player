"""QUEUE-CLEAR-1 concurrent Local queue and persistence regressions.

Uses production Local playback, Clear All, coordinator and save_queue
functions with synthetic hardware, library and queue-file fixtures.

No production installation, network services or audio hardware.
"""

import ast
import builtins
import json
import logging
import os
from pathlib import Path
import sys
import threading
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import test_time_machine_local_generation as local_tests
import test_queue_clear_direct_local_regression as clear_tests
import test_queue_clear_postclear_state as state_tests

from time_machine_coordinator import Origin


class GatedQueueLock:
    """Suspend one Local queue mutation before taking the queue lock."""

    def __init__(self, original, coordinator):
        self.original = original
        self.coordinator = coordinator
        self.arrived = threading.Event()
        self.release = threading.Event()
        self.owner_held = None

    def __enter__(self):
        if (
            threading.current_thread().name
            == "QC3G-LOCAL-REQUEST"
            and not self.arrived.is_set()
        ):
            checker = getattr(
                self.coordinator._lock,
                "_is_owned",
                None,
            )

            if not callable(checker):
                raise RuntimeError(
                    "Coordinator ownership inspection unavailable"
                )

            self.owner_held = bool(checker())
            self.arrived.set()

            if not self.release.wait(timeout=8):
                raise RuntimeError(
                    "Local queue admission gate timed out"
                )

        return self.original.__enter__()

    def __exit__(self, *args):
        return self.original.__exit__(*args)


@pytest.mark.parametrize(
    "context_type",
    ["local_album", "local"],
)
def test_clear_cannot_be_undone_by_admitted_local_request(
    context_type,
):
    case = local_tests.LocalGenerationTests(
        methodName="runTest"
    )
    case.setUp()

    try:
        ns = case.ns
        local_id = case.track_id

        ns["PLAY_QUEUE"][:] = [
            local_id,
            "local:22223333",
        ]
        ns["ORIGINAL_QUEUE"][:] = list(
            ns["PLAY_QUEUE"]
        )

        ns["LOCAL_PLAYBACK_ACTIVE"] = True
        ns["LOCAL_PLAYBACK_CONTEXT"] = {
            "track_id": local_id,
            "context_type": "local_album",
            "track_ids": list(ns["PLAY_QUEUE"]),
            "current_index": 0,
        }

        ns["CURRENT_CONTEXT"] = {
            "track_id": local_id,
            "title": "Original Local Track",
        }

        ns["_is_local_playback_context"] = (
            lambda: bool(ns["LOCAL_PLAYBACK_ACTIVE"])
        )

        ns["_disarm_queue_auto_advance"] = (
            lambda reason: None
        )
        ns["_schedule_idle_release"] = (
            lambda seconds: None
        )

        def reset_idle():
            ns["LOCAL_PLAYBACK_ACTIVE"] = False
            ns["LOCAL_PLAYBACK_CONTEXT"] = {}
            ns["CURRENT_CONTEXT"]["track_id"] = None

        ns["_reset_idle_playback_context"] = reset_idle

        gate = GatedQueueLock(
            ns["_QUEUE_LOCK"],
            case.coord,
        )
        ns["_QUEUE_LOCK"] = gate

        original_ticket = case.coord.begin_other(
            Origin.DIRECT,
            local_id,
        )

        exec(
            clear_tests.module.branch_test(
                "self.path == '/tidal/queue/clear'"
            ),
            ns,
        )

        errors = []
        results = {}
        clear_started = threading.Event()
        clear_completed = threading.Event()

        request_payload = {
            "id": local_id,
            "context_type": context_type,
            "context_id": "local-album:qc3g",
            "track_ids": [
                local_id,
                "local:22223333",
            ],
            "start_index": 0,
        }

        def local_request():
            try:
                results["local"] = ns[
                    "_local_library_play_payload"
                ](
                    request_payload,
                    _tm_ticket=original_ticket,
                )
            except BaseException as exc:
                errors.append(
                    ("local", repr(exc))
                )

        def clear_request():
            clear_started.set()
            try:
                request = clear_tests.module.FakeRequest(
                    "/tidal/queue/clear"
                )
                ns["only_branch"](request)
                results["clear"] = request.results
            except BaseException as exc:
                errors.append(
                    ("clear", repr(exc))
                )
            finally:
                clear_completed.set()

        local_thread = threading.Thread(
            target=local_request,
            name="QC3G-LOCAL-REQUEST",
        )
        clear_thread = threading.Thread(
            target=clear_request,
            name="QC3G-CLEAR-REQUEST",
        )

        local_thread.start()

        try:
            assert gate.arrived.wait(timeout=5), (
                "Local request never reached queue admission"
            )

            clear_thread.start()

            assert clear_started.wait(timeout=5)

            # With the current unprotected implementation, Clear All
            # completes while Local is halted before queue mutation.
            #
            # With atomic generation fencing, Clear All must wait for
            # Local's coordinator-owned mutation to complete.
            completed_before_release = clear_completed.wait(
                timeout=1.0 if not gate.owner_held else 0.1
            )

        finally:
            gate.release.set()

        local_thread.join(timeout=8)

        if clear_thread.ident is not None:
            clear_thread.join(timeout=8)

        assert not local_thread.is_alive()
        assert not clear_thread.is_alive()
        assert not errors, errors

        if not gate.owner_held:
            assert completed_before_release, (
                "Unprotected Local race was not exercised"
            )
        else:
            assert not completed_before_release, (
                "Clear All completed despite Local owning "
                "the coordinator lock"
            )

        assert results["clear"] == [
            {"result": "ok"}
        ]

        assert not case.coord.is_current(
            original_ticket
        )

        assert ns["PLAY_QUEUE"] == [], (
            "QC3G_LOCAL_QUEUE_RACE: "
            f"stale {context_type} request rebuilt "
            "the queue after Clear All"
        )

        assert ns["ORIGINAL_QUEUE"] == []
        assert ns["PLAY_QUEUE_META_CACHE"] == {}
        assert ns["QUEUE_INDEX"] == 0

    finally:
        case.doCleanups()


def test_older_async_save_cannot_overwrite_cleared_queue(
    tmp_path,
):
    queue_file = tmp_path / "queue.json"
    tmp_file = str(queue_file) + ".tmp"

    ns = {
        "os": os,
        "json": json,
        "threading": threading,
        "logger": logging.getLogger(
            "qc3g-queue-persistence"
        ),
        "_QUEUE_FILE": str(queue_file),
        "_QUEUE_LOCK": threading.Lock(),
        "_QUEUE_SAVE_LOCK": threading.Lock(),
        "_QUEUE_SAVE_GENERATION": 0,
        "PLAY_QUEUE": ["local:old"],
        "ORIGINAL_QUEUE": ["local:old"],
        "PLAY_QUEUE_META_CACHE": {
            "local:old": {
                "title": "Old Local Track",
            },
        },
        "QUEUE_INDEX": 0,
        "REPEAT_MODE": "off",
        "SHUFFLE_ON": False,
        "INFINITE_PLAY_HISTORY": [],
    }

    state_tests.install_real_function(
        ns,
        "save_queue",
    )

    old_save_at_write = threading.Event()
    release_old_save = threading.Event()

    intercept_lock = threading.Lock()
    first_writer = [False]

    real_open = builtins.open

    def gated_open(file, mode="r", *args, **kwargs):
        if (
            os.fspath(file) == tmp_file
            and mode == "w"
        ):
            with intercept_lock:
                pause_writer = not first_writer[0]
                if pause_writer:
                    first_writer[0] = True

            if pause_writer:
                old_save_at_write.set()

                if not release_old_save.wait(timeout=8):
                    raise RuntimeError(
                        "Old save gate timed out"
                    )

        return real_open(
            file,
            mode,
            *args,
            **kwargs,
        )

    first = None
    second = None

    try:
        with mock.patch(
            "builtins.open",
            side_effect=gated_open,
        ):
            first = ns["save_queue"]()

            assert old_save_at_write.wait(timeout=5), (
                "Old save never reached its write boundary"
            )

            # Represents the normal queue mutation after Clear All.
            ns["PLAY_QUEUE"].clear()
            ns["ORIGINAL_QUEUE"].clear()
            ns["PLAY_QUEUE_META_CACHE"].clear()
            ns["QUEUE_INDEX"] = 0

            second = ns["save_queue"]()

            # Allow a newer save to complete first when the current
            # implementation has no save serialization.
            second.join(timeout=1)

            release_old_save.set()

            first.join(timeout=8)
            second.join(timeout=8)

            assert not first.is_alive()
            assert not second.is_alive()

    finally:
        release_old_save.set()

        if first is not None:
            first.join(timeout=8)

        if second is not None:
            second.join(timeout=8)

    assert queue_file.is_file()

    stored = json.loads(
        queue_file.read_text(encoding="utf-8")
    )

    assert stored["queue"] == [], (
        "QC3G_STALE_PERSISTENCE: "
        "older asynchronous queue save overwrote "
        "the cleared queue"
    )

    assert stored["original_queue"] == []
    assert stored["meta_cache"] == {}
    assert stored["queue_index"] == 0
