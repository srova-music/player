"""ENG-4 integration: *actual* main_headless arm/EOS/CUE/store functions.

Extract production AST to avoid importing the service or touching its HOME,
network, real DAC or existing V2.1 installation. No reference implementation.
"""
from __future__ import annotations
import ast
import logging
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock
from test_time_machine_initial_native_observation import (
    CheckedCore, CheckedPosition, Clock, Status,
    compile_observation_functions,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from time_machine import TimeMachineStore, TimeMachineError, canonical_recording
from time_machine_coordinator import PlaybackCoordinator, Origin, PlaybackTicket
from time_machine_eos import NativeEOSGate
from test_time_machine_rust_eos_provenance import expose_receipt
from time_machine_qualification import FullListenQualifier, POLL_INTERVAL_MS

PRODUCTION = compile_observation_functions(
    "_tm_full_listen_arm",
    "_tm_full_listen_cue_ready",
    "_tm_full_listen_complete",
    "install_eos_hook",
    "_monitor_local_cue_boundary",
    "_seek_local_cue_start",
)


class Player:
    def __init__(self):
        self._rust = CheckedCore(21, duration=1.0)
        self._tm_seek_serial = 0
        self._tm_error_serial = 0
        self._tm_verified_eos_media_epoch = None
        self._on_eos_callback = mock.Mock()
        self.stops = 0

    def is_playing(self):
        return self._rust.playing

    def pause(self):
        self._rust.playing = False

    def seek(self, position):
        with self._rust._call_lock:
            self._tm_seek_serial += 1
            self._rust.pos = position

    def play(self):
        self._rust.playing = True

    def stop(self):
        with self._rust._call_lock:
            self.stops += 1
            self._rust.playing = False
            self._rust.epoch += 1


class Scheduler:
    def __init__(self):
        self.ticks = []
        self.idles = []
        self.cue_timers = []

    def timeout_add(self, interval, tick):
        if interval == POLL_INTERVAL_MS:
            self.ticks.append(tick)
        else:
            assert interval in (150, 700)
            self.cue_timers.append((interval, tick))
        return len(self.ticks) + len(self.cue_timers)

    def idle_add(self, callback):
        self.idles.append(callback)
        return len(self.idles)

    def sample(self):
        for callback in self.ticks[:]:
            if not callback():
                self.ticks.remove(callback)

    def drain(self):
        while self.idles:
            self.idles.pop(0)()


class ProductionBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = TimeMachineStore(Path(self.temp.name) / "tm_real.json")
        self.co = PlaybackCoordinator()
        self.gate = NativeEOSGate(self.co)
        self.proof = FullListenQualifier()
        self.clock = Clock()
        self.player = Player()
        self.scheduler = Scheduler()
        self.next = mock.Mock()
        def submit(effect):
            self.assertFalse(self.player._rust._call_lock._is_owned())
            effect()

        self.submit = mock.Mock(side_effect=submit)

        self.ns = {
            "Origin": Origin, "PlaybackTicket": PlaybackTicket,
            "_TM_COORDINATOR": self.co, "_TM_EOS_GATE": self.gate,
            "_TM_FULL_LISTEN": self.proof,
            "_TM_FULL_LISTEN_OWNER": None,
            "CheckedPositionStatus": Status,
            "canonical_recording": canonical_recording,
            "TimeMachineError": TimeMachineError,
            "POLL_INTERVAL_MS": POLL_INTERVAL_MS,
            "GLib": self.scheduler,
            "logger": logging.getLogger("test.full.listen"),
            "time": self.clock,
            "_TM_FULL_LISTEN_STORE_EXECUTOR": types.SimpleNamespace(
                submit=self.submit),
            "APP_INSTANCE": types.SimpleNamespace(player=self.player),
            "_time_machine_http_bridge": lambda: types.SimpleNamespace(store=self.store),
            "_radio_eos_should_ignore": lambda: False,
            "_radio_context_active": lambda: False,
            "_qobuz_playback_is_active": lambda: False,
            "play_next_track": self.next,
            "_is_local_playback_context": lambda: True,
            "_player_position_seconds": lambda player: player._rust.pos,
            "_local_cue_has_continuation": lambda: True,
            "LOCAL_CUE_BOUNDARY_TOKEN": 13,
            "LOCAL_PLAYBACK_CONTEXT": {"cue_end_seconds": 1.0},
        }
        exec(PRODUCTION, self.ns)
        self.ns["install_eos_hook"]()

    def arm_current(self, ticket, *, source, end, metadata):
        def handover():
            self.assertTrue(self.gate.bind(self.player, ticket))
            return self.ns["_tm_full_listen_arm"](
                ticket, self.player, metadata=metadata,
                source=source, end=end,
            )

        self.assertTrue(self.co.commit_if_current(ticket, handover))
        binding, core = self.ns["_TM_FULL_LISTEN_OWNER"]
        self.assertIs(binding, self.gate.snapshot())
        self.assertIs(core, self.player._rust)

    def begin(self, recording_id="123", *, source="tidal",
              origin=Origin.NORMAL, end=1.0, metadata=None):
        if origin == Origin.NORMAL:
            ticket = self.co.begin_normal(recording_id)
        else:
            ticket = self.co.begin_other(origin, recording_id)

        meta = dict(metadata or {
            "title": "Verified simulated recording",
            "source": source,
        })

        self.arm_current(
            ticket, source=source, end=end, metadata=meta,
        )
        return ticket


    def samples(self, *, start=0.0, end=0.9):
        sample_count = round((end-start)*10)+1
        for i in range(sample_count):
            self.clock.current += 0.1
            self.player._rust.pos = start + i*0.1
            self.scheduler.sample()

    def eos(self, epoch=None):
        observed = self.player._rust.epoch if epoch is None else epoch
        existing = getattr(self.player, "_tm_completion_receipt", None)
        binding = self.gate.snapshot()
        if existing is None or existing.epoch != observed or self.last_eos_binding is not binding:
            expose_receipt(self.player, observed)
        self.last_eos_binding = binding
        self.player._on_eos_callback()

    def test_real_native_eos_from_normal_integrates_actual_store(self):
        self.begin()
        self.samples()
        self.eos()
        self.assertEqual(self.store.snapshot()["count"], 1)
        self.assertEqual(self.store.snapshot()["entries"][0]["recording_id"], "123")
        self.assertEqual(self.next.call_count, 1)
        self.eos()
        self.assertEqual(self.store.snapshot()["collection_revision"], 1)

    def test_normal_infinite_play_recording_is_eligible(self):
        # Infinite Play's provider track enters via the same NORMAL generation.
        self.begin("86753", metadata={"source":"tidal", "title":"Infinite result"})
        self.samples();self.eos()
        self.assertEqual(self.store.snapshot()["entries"][0]["recording_id"],"86753")

    def test_direct_qobuz_collection_source_canonical(self):
        self.begin("qobuz:882",source="qobuz",origin=Origin.DIRECT,
                   metadata={"source":"qobuz", "title":"Qobuz", "provider_track_id":"882"})
        self.samples();self.eos()
        snap=self.store.snapshot()
        self.assertEqual(snap["entries"][0]["source"],"qobuz")
        self.assertEqual(snap["entries"][0]["recording_id"],"qobuz:882")

    def test_direct_local_music_collection_source_canonical(self):
        self.begin("local:"+"f"*32,source="local",origin=Origin.DIRECT)
        self.samples();self.eos()
        self.assertEqual(self.store.snapshot()["entries"][0]["source"],"local")


    def test_local_arm_source_mismatch_reports_reason(self):
        rid = "local:" + "f" * 32
        ticket = self.co.begin_normal(rid)
        self.assertTrue(self.gate.bind(self.player, ticket))
        with self.assertLogs("test.full.listen", level="INFO") as logs:
            accepted = self.ns["_tm_full_listen_arm"](
                ticket, self.player, source="tidal",
                metadata={"source": "local"}, end=1.0)
        self.assertFalse(accepted)
        self.assertIn("canonical_source_mismatch",
                      "\\n".join(logs.output))

    def test_qobuz_arm_missing_eos_binding_reports_reason(self):
        ticket = self.co.begin_normal("qobuz:882")
        with self.assertLogs("test.full.listen", level="INFO") as logs:
            accepted = self.ns["_tm_full_listen_arm"](
                ticket, self.player, source="qobuz",
                metadata={"source": "qobuz",
                          "provider_track_id": "882"}, end=1.0)
        self.assertFalse(accepted)
        self.assertIn("native_eos_binding_mismatch",
                      "\\n".join(logs.output))

    def test_local_conflicting_metadata_reports_validation(self):
        ticket = self.co.begin_normal("local:" + "f" * 32)
        self.assertTrue(self.gate.bind(self.player, ticket))
        with self.assertLogs("test.full.listen", level="INFO") as logs:
            accepted = self.ns["_tm_full_listen_arm"](
                ticket, self.player, source="local",
                metadata={"source": "qobuz"}, end=1.0)
        self.assertFalse(accepted)
        self.assertIn("validation_InvalidRecording",
                      "\\n".join(logs.output))

    def test_qobuz_successful_arm_reports_ownership(self):
        with self.assertLogs("test.full.listen", level="INFO") as logs:
            self.begin(
                "qobuz:882", source="qobuz",
                metadata={"source": "qobuz",
                          "provider_track_id": "882"})
        self.assertIn("TM qualification armed:",
                      "\\n".join(logs.output))

    def test_tm_origin_and_radio_never_arm(self):
        self.store.add("444",{"title":"a"})
        entry=self.store.snapshot()["entries"][0]["entry_id"]
        ticket=self.co.begin_tm(self.store,entry)
        self.assertTrue(self.co.commit_if_current(ticket,
            lambda:self.gate.bind(self.player,ticket)))
        self.assertFalse(self.ns["_tm_full_listen_arm"](
            ticket,self.player,source="tidal",metadata={"title":"x"},end=1))
        self.samples();self.eos()
        self.assertEqual(self.store.snapshot()["count"],1)
        ticket=self.co.begin_other(Origin.RADIO,"radio:station:xyz")
        self.assertFalse(self.ns["_tm_full_listen_arm"](
            ticket,self.player,source="tidal",metadata={"title":"x"},end=1))

    def test_auto_updates_off_is_storage_only_no_transport_changes(self):
        self.store.set_automatic_updates(False)
        ticket=self.begin()
        self.samples();self.eos()
        self.assertEqual(self.store.snapshot()["count"],0)
        self.assertTrue(self.co.is_current(ticket))
        self.assertEqual(self.player.stops,0)

    def test_manual_seek_final_second_never_reorders(self):
        self.store.add("123",{"title":"kept"})
        first_rev=self.store.snapshot()["collection_revision"]
        self.begin()
        self.samples()
        self.player._tm_seek_serial += 1
        self.eos()
        self.assertEqual(self.store.snapshot()["collection_revision"],first_rev)

    def test_superseded_generation_native_eos_does_not_insert(self):
        self.begin()
        self.samples(start=0,end=0.6)
        self.co.begin_other(Origin.RADIO,"radio:station:1")
        self.eos()
        self.assertEqual(self.store.snapshot()["count"],0)

    def test_cue_virtual_boundary_uses_actual_production_monitor(self):
        rid="local:"+"b"*32
        ticket=self.begin(rid,source="local",end=1,metadata={
            "source":"local", "is_cue_track":1,"cue_start_seconds":0,
            "cue_end_seconds":1,"title":"Cue section"})
        self.samples(end=0.8)
        self.player._rust.pos=0.9
        result=self.ns["_monitor_local_cue_boundary"](13,1,ticket)
        self.assertFalse(result)
        self.assertEqual(self.store.snapshot()["count"],1)
        self.assertEqual(self.next.call_count,1)
        self.assertEqual(self.store.snapshot()["entries"][0]["recording_id"],rid)

    def test_cue_previous_track_never_certified_by_file_eos(self):
        rid="local:"+"c"*32
        self.begin(rid,source="local",end=1,metadata={
            "source":"local", "is_cue_track":1,"cue_start_seconds":0,
            "cue_end_seconds":1,"title":"Cue section"})
        self.samples()
        self.eos()
        self.assertEqual(self.store.snapshot()["count"],0)



    def test_delayed_cue_readiness_retries_missing_immediate_position(self):
        native = self.player._rust
        native.duration = 60.0

        ticket = self.begin(
            "local:" + "d" * 32,
            source="local",
            end=17.0,
            metadata={
                "source": "local",
                "is_cue_track": 1,
                "cue_start_seconds": 15.0,
                "cue_end_seconds": 17.0,
                "title": "CUE offset",
            },
        )

        self.assertFalse(self.proof.inspect()["ready"])
        self.assertEqual(self.proof.inspect()["samples"], 0)
        self.assertEqual(len(self.scheduler.ticks), 1)
        poll = self.scheduler.ticks[0]

        self.clock.current = 0.08
        self.assertFalse(
            self.ns["_seek_local_cue_start"](
                13, 15.0, _tm_ticket=ticket,
            )
        )
        self.assertFalse(self.player.is_playing())

        interval, seek = self.scheduler.cue_timers.pop(0)
        self.assertEqual(interval, 150)
        self.clock.current = 0.23
        self.assertFalse(seek())
        self.assertEqual(self.player._tm_seek_serial, 1)
        self.assertEqual(native.pos, 15.0)

        self.clock.current = 0.30
        self.scheduler.sample()
        self.assertFalse(self.proof.inspect()["ready"])
        self.assertEqual(self.proof.inspect()["samples"], 0)

        interval, resume = self.scheduler.cue_timers.pop(0)
        self.assertEqual(interval, 700)
        native.outcomes.append(CheckedPosition(Status.UNAVAILABLE))
        self.clock.current = 0.93
        self.assertFalse(resume())
        self.assertTrue(self.player.is_playing())

        evidence = self.proof.inspect()
        self.assertTrue(evidence["ready"])
        self.assertEqual(evidence["samples"], 0)
        self.assertIsNone(evidence["last_position"])
        self.assertEqual(self.scheduler.ticks, [poll])

        native.pos = 15.10
        self.clock.current = 1.03
        self.scheduler.sample()

        evidence = self.proof.inspect()
        self.assertTrue(evidence["started"])
        self.assertEqual(evidence["samples"], 1)
        self.assertEqual(evidence["last_position"], 15.10)
        self.assertIsNone(evidence["rejected"])

    def test_same_uri_replacement_between_sampling_and_admission(self):
        ticket = self.begin()
        native = self.player._rust
        native.pos = 0.10
        self.clock.current = 0.10
        run_if_current = self.co.run_if_current

        def replace_before_admission(candidate, effect):
            self.assertEqual(candidate, ticket)
            self.assertEqual(native.requested_epochs, [21, 21])
            self.assertFalse(native._call_lock._is_owned())
            native.set_uri(native.uri)
            return run_if_current(candidate, effect)

        with mock.patch.object(
            self.co,
            "run_if_current",
            side_effect=replace_before_admission,
        ) as admission:
            self.scheduler.sample()

        admission.assert_called_once()
        self.assertTrue(self.co.is_current(ticket))
        self.assertEqual(native.get_media_epoch(), 22)

        evidence = self.proof.inspect()
        self.assertEqual(evidence["samples"], 1)
        self.assertEqual(evidence["last_position"], 0.0)
        self.assertEqual(evidence["rejected"], "explicit_invalidation")
        self.assertEqual(self.scheduler.ticks, [])
        self.assertEqual(self.store.snapshot()["count"], 0)

    def assert_old_poll_leaves_replacement_intact(self, *, reuse_ticket):
        predecessor = self.begin()
        native = self.player._rust
        old_poll = self.scheduler.ticks[0]
        old_owner = self.ns["_TM_FULL_LISTEN_OWNER"]

        native.pos = 0.10
        self.clock.current = 0.10
        run_if_current = self.co.run_if_current
        replacement_evidence = []

        def replace_before_admission(candidate, effect):
            self.assertEqual(candidate, predecessor)
            self.assertEqual(native.requested_epochs, [21, 21])
            self.assertFalse(native._call_lock._is_owned())
            native.set_uri(native.uri)
            native.pos = 0.0

            if reuse_ticket:
                self.arm_current(
                    predecessor,
                    source="tidal",
                    end=1.0,
                    metadata={
                        "source": "tidal",
                        "title": "Reloaded",
                    },
                )
            else:
                self.begin("456")

            replacement_evidence.append(self.proof.inspect())
            return run_if_current(candidate, effect)

        with mock.patch.object(
            self.co,
            "run_if_current",
            side_effect=replace_before_admission,
        ) as admission:
            self.scheduler.sample()

        admission.assert_called_once()
        self.assertIsNot(self.ns["_TM_FULL_LISTEN_OWNER"], old_owner)
        self.assertEqual(self.proof.inspect(), replacement_evidence[0])
        self.assertEqual(self.proof.inspect()["samples"], 1)
        self.assertEqual(self.proof.inspect()["last_position"], 0.0)
        self.assertIsNone(self.proof.inspect()["rejected"])
        self.assertEqual(native.requested_epochs, [21, 21, 22])
        self.assertEqual(len(self.scheduler.ticks), 1)
        self.assertIsNot(self.scheduler.ticks[0], old_poll)
        self.assertFalse(old_poll())
        self.assertEqual(self.proof.inspect(), replacement_evidence[0])

    def test_old_generation_poll_cannot_mutate_successor(self):
        self.assert_old_poll_leaves_replacement_intact(
            reuse_ticket=False,
        )

    def test_old_owner_poll_cannot_mutate_same_ticket_rebind(self):
        self.assert_old_poll_leaves_replacement_intact(
            reuse_ticket=True,
        )

    def test_authenticated_eos_after_missed_final_poll_seals_once(self):
        ticket = self.begin()
        self.samples()
        before = self.proof.inspect()

        self.assertGreaterEqual(before["last_position"], 0.90)

        epoch = self.gate.snapshot().native_epoch
        self.player._rust.outcomes.append(
            CheckedPosition(Status.UNAVAILABLE)
        )
        self.clock.current += 1.90
        self.scheduler.sample()

        self.assertEqual(self.proof.inspect(), before)
        self.assertEqual(len(self.scheduler.ticks), 1)

        self.eos(epoch=epoch)
        self.assertTrue(self.proof.inspect()["sealed"])

        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["count"], 1)
        self.assertEqual(
            snapshot["entries"][0]["recording_id"],
            ticket.recording_id,
        )
        self.assertEqual(snapshot["collection_revision"], 1)
        self.assertEqual(self.next.call_count, 1)

        self.eos(epoch=epoch)
        self.submit.assert_called_once()
        self.assertEqual(
            self.store.snapshot()["collection_revision"], 1
        )

    def test_missed_final_poll_does_not_extend_eos_freshness(self):
        self.begin()
        self.samples()
        before = self.proof.inspect()

        self.player._rust.outcomes.append(
            CheckedPosition(Status.QUERY_FAILED)
        )
        self.clock.current += 1.90
        self.scheduler.sample()

        self.assertEqual(self.proof.inspect(), before)
        self.clock.current += 0.20
        self.eos(epoch=self.gate.snapshot().native_epoch)

        evidence = self.proof.inspect()
        self.assertTrue(evidence["sealed"])
        self.assertEqual(
            evidence["rejected"],
            "completion_last_sample_too_old",
        )
        self.submit.assert_not_called()
        self.assertEqual(self.store.snapshot()["count"], 0)

    def test_authenticated_eos_after_delayed_start_and_missed_polls(self):
        native = self.player._rust
        native.duration = 2.0
        native.outcomes.append(CheckedPosition(Status.UNAVAILABLE))
        ticket = self.begin(end=2.0)
        self.assertEqual(self.proof.inspect()["samples"], 0)

        native.pos = 0.80
        self.clock.current = 0.80
        self.scheduler.sample()
        first = self.proof.inspect()
        self.assertEqual(first["last_position"], 0.80)
        self.assertEqual(first["samples"], 1)

        for now, status in ((0.95, Status.UNAVAILABLE), (1.30, Status.QUERY_FAILED)):
            native.outcomes.append(CheckedPosition(status))
            self.clock.current = now
            self.scheduler.sample()
            self.assertEqual(self.proof.inspect(), first)

        for now, position in ((1.55, 1.55), (1.90, 1.90)):
            self.clock.current = now
            native.pos = position
            self.scheduler.sample()
        self.assertEqual(self.proof.inspect()["samples"], 3)
        self.assertEqual(self.proof.inspect()["last_position"], 1.90)

        self.clock.current = 2.0
        self.eos()
        self.assertTrue(self.proof.inspect()["sealed"])
        self.submit.assert_called_once()
        entries = self.store.snapshot()["entries"]
        self.assertEqual([entry["recording_id"] for entry in entries], [ticket.recording_id])

    def test_authenticated_eos_after_minor_clock_regression(self):
        self.begin()
        for now, position in ((0.30, 0.25), (0.22, 0.30), (0.90, 0.90)):
            self.clock.current = now
            self.player._rust.pos = position
            self.scheduler.sample()
        self.assertEqual(self.proof.inspect()["samples"], 4)
        self.assertEqual(self.proof.inspect()["last_position"], 0.90)

        self.clock.current = 1.0
        self.eos()
        self.assertTrue(self.proof.inspect()["sealed"])
        self.submit.assert_called_once()
        self.assertEqual(self.store.snapshot()["count"], 1)

    def test_native_stop_after_eos_precheck_prevents_certificate(self):
        ticket = self.begin()
        self.samples()
        epoch = self.gate.snapshot().native_epoch
        run_if_current = self.co.run_if_current

        def stop_before_sealing(candidate, effect):
            self.assertEqual(candidate, ticket)
            self.assertEqual(
                self.player._rust.get_media_epoch(), epoch
            )
            self.player.stop()
            return run_if_current(candidate, effect)

        with mock.patch.object(
            self.co,
            "run_if_current",
            side_effect=stop_before_sealing,
        ) as admission:
            self.eos(epoch=epoch)

        admission.assert_called_once()
        self.assertTrue(self.co.is_current(ticket))
        self.assertEqual(
            self.player._rust.get_media_epoch(), epoch + 1
        )
        self.assertFalse(self.proof.inspect()["sealed"])
        self.submit.assert_not_called()
        self.assertEqual(self.store.snapshot()["count"], 0)


    def test_slot7_denial_is_terminal_for_the_attempt_and_does_not_block_next(self):
        ticket = self.begin()
        self.samples()
        native = self.player._rust
        expose_receipt(self.player, native.epoch)
        received = self.player._tm_completion_receipt
        self.last_eos_binding = self.gate.snapshot()
        claim = native.claim_completion_effect
        slots = []
        before = self.proof.inspect()

        def deny(identity, slot):
            if slot != 7:
                return claim(identity, slot)
            self.assertTrue(native._call_lock._is_owned())
            self.assertTrue(self.proof._lock._is_owned())
            self.assertEqual(self.proof.inspect(), before)
            slots.append((identity, slot))
            return 1  # ambiguous Python result, deliberately not True

        with mock.patch.object(native, "claim_completion_effect", side_effect=deny):
            with self.assertLogs("test.full.listen", level="INFO") as logs:
                self.eos()
        self.assertIn("authorization denied", "\\n".join(logs.output))
        self.assertEqual(slots, [(received.receipt_id, 7)])
        self.assertEqual(self.proof.inspect(), before)
        self.next.assert_called_once()
        self.submit.assert_not_called()

        complete = self.ns["_tm_full_listen_complete"]
        options = dict(player=self.player, expected_epoch=native.epoch)
        self.assertFalse(complete(ticket, boundary="native_eos", _receipt=received, **options))
        self.player._tm_completion_receipt = None
        self.assertFalse(complete(ticket, boundary="local_cue_boundary", **options))
        self.assertFalse(self.ns["_tm_full_listen_arm"](
            ticket, self.player, metadata={"source": "tidal"}, source="tidal", end=1,
        ))
        self.assertEqual(self.proof.inspect(), before)
        self.assertEqual(self.store.snapshot()["count"], 0)

    def test_certificate_persists_after_replacement_and_cannot_retry_failure(self):
        for failure in ("submit", "write", "none"):
            with self.subTest(failure=failure):
                self.player._rust.pos = 0
                self.player._rust.playing = True
                ticket = self.begin()
                self.samples()
                native = self.player._rust
                received_epoch = native.epoch
                deferred = []
                self.submit.reset_mock()
                self.submit.side_effect = (
                    RuntimeError("executor closed") if failure == "submit" else deferred.append
                )
                self.eos()
                self.assertTrue(self.proof.inspect()["sealed"])
                self.eos()
                self.submit.assert_called_once()
                self.assertEqual(len(deferred), int(failure != "submit"))
                self.player.stop()
                self.co.begin_normal("replacement")
                if deferred:
                    if failure == "write":
                        with mock.patch.object(self.store, "record_verified_completion",
                                               side_effect=OSError("isolated write failure")) as write:
                            deferred.pop()()
                            write.assert_called_once()
                    else:
                        deferred.pop()()
                self.eos(epoch=received_epoch)
                self.submit.assert_called_once()
                self.assertEqual(self.store.snapshot()["count"], int(failure == "none"))

    def test_final_cue_physical_eof_uses_slot7(self):
        native = self.player._rust
        ticket = self.begin("local:" + "e"*32, source="local", metadata={
            "source": "local", "is_cue_track": 1, "cue_start_seconds": 0.25,
            "cue_end_seconds": 0, "title": "Final CUE track",
        })
        native.pos = 0.25
        self.assertTrue(self.ns["_tm_full_listen_cue_ready"](ticket, self.player, cue_token=13))
        self.samples(start=0.25, end=0.95)
        expose_receipt(self.player, native.epoch)
        self.last_eos_binding = self.gate.snapshot()
        with mock.patch.object(native, "claim_completion_effect",
                               wraps=native.claim_completion_effect) as claim:
            self.eos()
        claim.assert_any_call(self.player._tm_completion_receipt.receipt_id, 7)
        self.submit.assert_called_once()
        self.assertEqual(self.store.snapshot()["entries"][0]["recording_id"], ticket.recording_id)

    def test_terminal_writer_values_reject_after_authenticated_grant(self):
        for writer, expected in (("seek", "completion_seek_serial_changed"),
                                 ("error", "completion_error_serial_changed")):
            with self.subTest(writer=writer):
                self.player._rust.pos = 0
                self.player._rust.playing = True
                self.begin()
                self.samples()
                native = self.player._rust
                with native._call_lock:
                    if writer == "seek":
                        self.player.seek(native.pos)
                    else:
                        self.player._tm_error_serial += 1
                self.eos()
                self.assertTrue(self.proof.inspect()["sealed"])
                self.assertEqual(self.proof.inspect()["rejected"], expected)
                self.eos()
                self.submit.assert_not_called()
                self.player.stop()

    def test_tidal_duration_mismatch_requires_admitted_position(self):
        native = self.player._rust
        native.duration = 4.0
        native.outcomes.append(CheckedPosition(Status.QUERY_FAILED))

        with mock.patch.object(
            native, "get_duration", wraps=native.get_duration
        ) as read_duration:
            ticket = self.begin(end=1.0)
            read_duration.assert_not_called()
            waiting = self.proof.inspect()
            self.assertFalse(waiting["started"])
            self.assertEqual(waiting["samples"], 0)
            self.assertIsNone(waiting["rejected"])

            native.pos = 0.10
            self.clock.current = 0.10
            self.scheduler.sample()
            read_duration.assert_called_once_with()

        evidence = self.proof.inspect()
        self.assertEqual(evidence["rejected"], "decoder_duration_mismatch")
        self.assertEqual(evidence["end"], 1.0)
        self.assertEqual(evidence["samples"], 0)
        self.assertEqual(self.scheduler.ticks, [])

        self.eos(epoch=self.gate.snapshot().native_epoch)
        self.assertTrue(self.proof.inspect()["sealed"])
        self.assertEqual(
            self.proof.inspect()["rejected"], "decoder_duration_mismatch"
        )
        self.next.assert_called_once_with(_tm_ticket=ticket, _eos=mock.ANY)
        self.submit.assert_not_called()
        self.assertEqual(self.store.snapshot()["count"], 0)


if __name__ == "__main__":unittest.main()
