"""ENG-4 strict real implementation tests: simulated native position observations.

No fake reference collector is used. The real production qualifier is exercised
with normal/direct/TM tickets and the accepted ENG-2 TimeMachineStore.
"""
from __future__ import annotations

import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from time_machine_coordinator import Origin, PlaybackCoordinator
from time_machine_qualification import FullListenQualifier
from time_machine import TimeMachineStore


class ListenEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.co = PlaybackCoordinator()
        self.proof = FullListenQualifier()
        self.ticket = self.co.begin_normal("22019")
        self.epoch = 11
        self.seek = 0
        self.error = 0
        self.now = 0.0
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TimeMachineStore(Path(self.tmp.name) / "actual_tm.json")

    def arm(self, *, ticket=None, start=0, end=4, cue=False, pending=False):
        ticket = ticket or self.ticket
        self.native_end = 4.0 if end is None else end
        return self.proof.arm(
            ticket, native_epoch=self.epoch, source="local" if cue else "tidal",
            metadata={"title": "Simulated original", "duration": (end-start if end is not None else 0), "source": "local" if cue else "tidal"},
            start=start, end=end, seek_serial=self.seek, error_serial=self.error,
            cue_pending=pending, cue_track=cue, cue_boundary_known=cue and end is not None,
        )

    def obs(self, pos, *, playing=True, dt=0.1, epoch=None):
        self.now += dt
        return self.proof.observe(
            self.ticket, native_epoch=self.epoch if epoch is None else epoch,
            position=pos, duration=self.native_end, playing=playing,
            seek_serial=self.seek, error_serial=self.error, now=self.now,
        )

    def finish(self, boundary="native_eos", epoch=None):
        return self.proof.complete(
            self.ticket, native_epoch=self.epoch if epoch is None else epoch,
            boundary=boundary, now=self.now+0.02,
            seek_serial=self.seek, error_serial=self.error,
        )

    def full(self, end=4.0):
        self.assertTrue(self.arm(end=end))
        for i in range(40):
            self.assertTrue(self.obs(i/10))
        self.assertTrue(self.obs(end - 0.1))
        return self.finish()

    def test_full_natural_eos_produces_single_certificate(self):
        certificate = self.full()
        self.assertIsNotNone(certificate)
        self.assertEqual(certificate.ticket, self.ticket)
        self.assertEqual(certificate.boundary, 'native_eos')
        self.assertIsNone(self.finish())

    def test_certified_real_store_insert_then_replay_to_top_preserves_keep(self):
        cert = self.full()
        first = self.store.record_verified_completion(
            cert.ticket.recording_id, cert.metadata,
            origin="normal", playback_generation=cert.ticket.generation,
            full_natural_completion_verified=True,
        )
        self.assertEqual(first["outcome"], "added")
        self.store.set_keep(first["entry_id"], True)
        self.store.add("qobuz:520", {"source":"qobuz", "title":"Another master"})
        self.ticket = self.co.begin_normal("22019")
        self.now = 0
        cert = self.full()
        result = self.store.record_verified_completion(
            cert.ticket.recording_id, cert.metadata,
            origin="normal", playback_generation=cert.ticket.generation,
            full_natural_completion_verified=True,
        )
        self.assertEqual(result["outcome"], "moved_to_top")
        snap = self.store.snapshot()
        self.assertEqual(snap["entries"][0]["recording_id"], "22019")
        self.assertTrue(snap["entries"][0]["kept"])
        self.assertEqual(len(snap["entries"]), 2)

    def test_auto_updates_off_and_tm_suppression_store(self):
        self.store.set_automatic_updates(False)
        cert = self.full()
        result = self.store.record_verified_completion(
            cert.ticket.recording_id, cert.metadata, origin="normal",
            playback_generation=cert.ticket.generation,
            full_natural_completion_verified=True,
        )
        self.assertEqual(result["outcome"], "automatic_updates_off")
        self.assertEqual(self.store.snapshot()["count"], 0)
        self.assertFalse(self.arm(ticket=self.co.begin_tm(
            self._tm_store_with_entry(), self._entry_id)))

    def _tm_store_with_entry(self):
        # Re-enable only for verifying suppression in the qualification layer.
        added = self.store.add("9988", {"title": "TM playback"})
        self._entry_id = added["entry_id"]
        return self.store

    def test_direct_local_qobuz_eligible_normal_environment(self):
        for identity, source in (("local:"+"a"*32, "local"), ("qobuz:55", "qobuz")):
            with self.subTest(identity=identity):
                ticket = self.co.begin_other(Origin.DIRECT, identity)
                p = FullListenQualifier()
                self.assertTrue(p.arm(ticket, native_epoch=8, source=source,
                    metadata={"title": "Original", "source": source},
                    start=0, end=1, seek_serial=0, error_serial=0))
                for n in range(10):
                    p.observe(ticket, native_epoch=8, position=n/10,
                        duration=1, playing=True, seek_serial=0,
                        error_serial=0, now=n/10)
                self.assertIsNotNone(p.complete(ticket, native_epoch=8,
                    boundary="native_eos", now=0.94, seek_serial=0, error_serial=0))

    def test_pause_resume_with_contiguous_native_position_qualifies(self):
        self.assertTrue(self.arm(end=2))
        for i in range(9):
            self.assertTrue(self.obs(i/10))
        last = 0.8
        for _ in range(20):
            self.assertTrue(self.obs(last, playing=False))
        for i in range(9, 20):
            self.assertTrue(self.obs(i/10))
        self.assertIsNotNone(self.finish())

    def test_pause_resume_then_missed_playing_observation_qualifies(self):
        self.assertTrue(self.arm(end=2.0))
        self.assertTrue(self.obs(0.15, dt=0.15))
        self.assertTrue(self.obs(0.15, playing=False))
        self.assertTrue(self.obs(0.15, playing=False, dt=2.0))
        self.assertTrue(self.obs(0.25, dt=1.2))
        # The next playing interval permits consistent progress over missed polls.
        self.assertTrue(self.obs(1.05, dt=0.8))
        self.assertTrue(self.obs(1.85, dt=0.8))
        self.assertIsNotNone(self.finish())

    def test_stationary_pause_cannot_repay_forward_lead(self):
        self.assertTrue(self.arm(end=2.0))
        self.assertTrue(self.obs(0.10))
        self.assertTrue(self.obs(0.38))
        self.assertTrue(self.obs(0.38, playing=False, dt=3.0))
        self.assertTrue(self.obs(0.38, playing=False, dt=3.0))
        self.assertTrue(self.obs(0.48, dt=3.0))
        self.assertTrue(self.obs(0.58))
        self.assertFalse(self.obs(0.83))
        self.assertEqual(self.proof.inspect()["rejected"], "media_position_jump")

    def test_short_recordings_with_observed_progress_qualify(self):
        for end, positions in ((1.0, (0.25, 0.39, 0.59, 0.79)),
                               (0.08, (0.01, 0.06))):
            with self.subTest(end=end):
                self.assertTrue(self.arm(end=end))
                for position in positions:
                    self.assertTrue(self.obs(position, dt=0.2))
                self.assertIsNotNone(self.finish())

    def test_short_recording_jitter_and_past_end_position_do_not_count(self):
        for positions in ((0.90, 0.90), (0.86, 0.90), (0.90, 1.11)):
            with self.subTest(positions=positions):
                self.assertTrue(self.arm(end=1.0))
                for position in positions:
                    self.assertTrue(self.obs(position, dt=0.3))
                self.assertIsNone(self.finish())
                self.assertEqual(
                    self.proof.inspect()["rejected"],
                    "completion_short_recording_progress_not_observed",
                )

    def test_short_recording_overlap_boundaries(self):
        for precise, threshold in ((True, 1.36), (False, 1.82)):
            for end in (threshold - 0.001, threshold, threshold + 0.001):
                with self.subTest(precise=precise, end=end):
                    self.assertTrue(self.arm(end=end))
                    if not precise:
                        self.native_end = 0  # No decoder duration available.
                    self.assertTrue(self.obs(1.0))
                    self.assertTrue(self.obs(1.06))
                    self.assertEqual(self.finish() is not None, end > threshold)
                    if end <= threshold:
                        self.assertEqual(
                            self.proof.inspect()["rejected"],
                            "completion_short_recording_progress_not_observed",
                        )

    def test_next_previous_queue_jump_stop_stream_error_source_switch_fail_closed(self):
        for name in ("next", "previous", "jump", "stop", "error", "source_switch"):
            with self.subTest(reason=name):
                self.proof = FullListenQualifier()
                self.now = 0
                self.assertTrue(self.arm(end=2))
                for i in range(6): self.assertTrue(self.obs(i/10))
                if name == "error":
                    self.error += 1
                else:
                    self.co.begin_normal(name+" replacement")
                    self.proof.invalidate(self.ticket)
                self.assertIsNone(self.finish())

    def test_manual_seek_past_material_audio_and_final_second_rejected(self):
        for jump in (1.5, 3.95):
            with self.subTest(jump=jump):
                self.proof = FullListenQualifier()
                self.now = 0
                self.assertTrue(self.arm())
                for i in range(5): self.assertTrue(self.obs(i/10))
                self.seek += 1
                self.assertFalse(self.obs(jump))
                self.assertIsNone(self.finish())

    def test_manual_seek_immediately_before_eos_cannot_bypass_poll(self):
        self.assertTrue(self.arm())
        for i in range(40): self.assertTrue(self.obs(i/10))
        self.seek += 1
        self.assertIsNone(self.finish())

    def test_stream_error_immediately_before_eos_rejected(self):
        self.assertTrue(self.arm())
        for i in range(40): self.assertTrue(self.obs(i/10))
        self.error += 1
        self.assertIsNone(self.finish())

    def test_epoch_change_and_stale_generation_rejected(self):
        self.assertTrue(self.arm())
        self.assertTrue(self.obs(0.0))
        self.assertFalse(self.obs(0.1, epoch=99))
        self.assertIsNone(self.finish())
        self.assertIsNone(self.proof.complete(self.co.begin_normal("another"),
            native_epoch=11, boundary="native_eos", now=self.now,
            seek_serial=self.seek, error_serial=self.error))

    def test_material_position_discontinuity_rejected(self):
        self.assertTrue(self.arm())
        self.assertTrue(self.obs(0.1))
        self.assertFalse(self.obs(3.0))
        self.assertEqual(self.proof.inspect()["rejected"], "media_position_jump")
        self.assertIsNone(self.finish())

    def test_cue_observation_gap_remains_strict(self):
        self.assertTrue(self.arm(start=15, end=17, cue=True))
        self.assertTrue(self.obs(15.0))
        self.assertFalse(self.obs(15.7, dt=0.7))
        self.assertEqual(
            self.proof.inspect()["rejected"], "observation_gap_or_clock_regression"
        )
        self.assertIsNone(self.finish("local_cue_boundary"))

    def test_partial_audition_or_uncommitted_start_rejected(self):
        self.assertTrue(self.arm())
        self.assertIsNone(self.finish())
        self.proof = FullListenQualifier()
        self.assertTrue(self.arm())
        self.assertFalse(self.obs(1.3))  # never saw start
        self.assertIsNone(self.finish())

    def test_cue_virtual_start_and_real_boundary(self):
        self.assertTrue(self.arm(start=15, end=17, cue=True, pending=True))
        # Pre-roll cannot be counted; the internal CUE seek is exempt only here.
        self.assertTrue(self.obs(1.0))
        self.seek += 1
        # The periodic monitor still runs while the internal seek is settling.
        self.assertTrue(self.obs(15.0, playing=False))
        self.assertTrue(self.proof.cue_ready(self.ticket, native_epoch=self.epoch,
            seek_serial=self.seek, error_serial=self.error))
        for i in range(18):
            self.assertTrue(self.obs(15+i/10))
        self.assertIsNotNone(self.finish('local_cue_boundary'))
        self.assertIsNone(self.finish('native_eos'))

    def test_cue_no_initial_seek_ready_never_qualifies(self):
        self.assertTrue(self.arm(start=15, end=17, cue=True, pending=True))
        for i in range(18): self.assertTrue(self.obs(15+i/10))
        self.assertIsNone(self.finish('local_cue_boundary'))

    def test_cue_early_manual_skip_and_native_eos_do_not_qualify(self):
        self.assertTrue(self.arm(start=0, end=3, cue=True))
        for i in range(28): self.assertTrue(self.obs(i/10))
        self.assertIsNone(self.finish('native_eos'))
        self.proof = FullListenQualifier()
        self.now = 0
        self.assertTrue(self.arm(start=0, end=3, cue=True))
        for i in range(8): self.assertTrue(self.obs(i/10))
        self.seek += 1
        self.assertFalse(self.obs(2.9))
        self.assertIsNone(self.finish('local_cue_boundary'))

    def test_integer_catalogue_duration_falls_back_with_bounded_end_rounding(self):
        self.assertTrue(self.arm(end=4))
        # A provider duration rounded to 4s may report native EOS near 3.6s.
        # No reliable decoder duration becomes available on this stream.
        for i in range(37):
            self.now += 0.1
            self.assertTrue(self.proof.observe(
                self.ticket, native_epoch=self.epoch, position=i/10,
                duration=0, playing=True, seek_serial=self.seek,
                error_serial=self.error, now=self.now))
        self.assertIsNotNone(self.finish())

    def test_catalogue_decoder_duration_minor_disagreement_qualifies(self):
        for catalogue, decoder in ((4, 4.9), (75, 76.4), (150, 151.9)):
            with self.subTest(catalogue=catalogue, decoder=decoder):
                self.proof = FullListenQualifier()
                self.now = 0.0
                self.assertTrue(self.arm(end=catalogue))
                self.native_end = decoder
                self.assertTrue(self.obs(0.0))
                self.assertEqual(self.proof.inspect()["end"], decoder)
                last_whole_second = int(decoder)
                for position in range(1, last_whole_second + 1):
                    self.assertTrue(self.obs(position, dt=1.0))
                final_position = decoder - 0.1
                self.assertTrue(
                    self.obs(final_position, dt=final_position - last_whole_second)
                )
                self.assertIsNotNone(self.finish())

    def test_catalogue_decoder_duration_disagreement_rejected(self):
        for catalogue, decoder in ((4, 7.0), (4, 5.1), (75, 76.6), (150, 152.1)):
            with self.subTest(catalogue=catalogue, decoder=decoder):
                self.proof = FullListenQualifier()
                self.now = 0.0
                self.assertTrue(self.arm(end=catalogue))
                self.native_end = decoder
                self.assertFalse(self.obs(0.1))
                evidence = self.proof.inspect()
                self.assertEqual(evidence["rejected"], "decoder_duration_mismatch")
                self.assertEqual(evidence["end"], catalogue)
                self.assertEqual(evidence["samples"], 0)
                self.assertIsNone(self.finish())

    def test_cue_initial_seek_error_fails_closed_before_ready(self):
        self.assertTrue(self.arm(start=15,end=17,cue=True,pending=True))
        self.error += 1
        self.assertFalse(self.obs(15, playing=False))
        self.assertFalse(self.proof.cue_ready(self.ticket, native_epoch=self.epoch,
            seek_serial=self.seek, error_serial=self.error))
        self.assertIsNone(self.finish('local_cue_boundary'))

    def test_missing_end_must_be_proved_by_native_duration(self):
        self.assertTrue(self.arm(start=0, end=None))
        for i in range(40): self.assertTrue(self.obs(i/10))
        self.assertIsNotNone(self.finish())

    def test_missing_native_duration_fails_closed(self):
        self.assertTrue(self.arm(start=0, end=None))
        for i in range(2):
            self.now += 0.1
            self.proof.observe(self.ticket, native_epoch=self.epoch,
                position=i/10, duration=0, playing=True,
                seek_serial=self.seek,error_serial=self.error,now=self.now)
        self.assertIsNone(self.finish())

    def test_unverified_completion_store_refuses(self):
        invalid = self.store.record_verified_completion("22019", {"title":"x"},
            origin="normal",playback_generation=1,
            full_natural_completion_verified=False)
        self.assertEqual(invalid["outcome"], "not_qualified")
        self.assertEqual(self.store.snapshot()["count"],0)


if __name__ == "__main__":
    unittest.main()
