"""Production-domain tests; all disk mutations occur under TemporaryDirectory."""
import concurrent.futures
import json
import os
import subprocess
from unittest import mock
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # installed to tests/ -> corrected below
_repo_src = Path(__file__).resolve().parents[1] / "src"
if _repo_src.is_dir():
    sys.path.insert(0, str(_repo_src))

from time_machine import (
    InvalidRecording, InvalidState, RecoveryRequired, StorageFailure, TimeMachineStore,
    UnsupportedSchema, canonical_recording,
)


def local(i):
    return "local:" + f"{i:032x}"


def cue(i):
    return "local:" + f"{i + 10000:032x}"


def qobuz(i):
    return f"qobuz:{i}"


def titles(store):
    return [e["metadata"].get("title") for e in store.snapshot()["entries"]]


class TimeMachineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="srova-tm-eng2-")
        self.path = Path(self.temp.name) / "state" / "srova_time_machine.json"
        self.store = TimeMachineStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def add(self, i, *, source="local", automatic=False, title=None, **kwargs):
        raw = local(i) if source == "local" else qobuz(i) if source == "qobuz" else str(i)
        return self.store.add(raw, {"title": title or f"T{i}"}, automatic=automatic, **kwargs)

    def entry(self, i=0):
        return self.store.snapshot()["entries"][i]

    def fill(self, n=20):
        for i in range(n):
            self.add(i)

    def test_defaults_no_file_on_first_read(self):
        s = self.store.snapshot()
        self.assertEqual((s["count"], s["capacity"], s["collection_revision"]), (0,50,0))
        self.assertTrue(s["automatic_updates"])
        self.assertEqual(s["keep_all_state"], "none")
        self.assertFalse(self.path.exists())

    def test_sources_separate_even_same_metadata(self):
        for raw in (local(1), "123", qobuz(123)):
            self.store.add(raw, {"title": "Same", "artist": "Same"})
        self.assertEqual(len({e["recording_key"] for e in self.store.snapshot()["entries"]}), 3)

    def test_source_specific_editions(self):
        self.store.add("777", {"title": "Same"})
        self.store.add("778", {"title": "Same"})
        self.store.add(qobuz(777), {"title": "Same"})
        self.assertEqual(self.store.snapshot()["count"],3)

    def test_local_nas_and_cue_ids_survive_restart(self):
        for raw in (local(10), local(11), cue(12)):
            self.store.add(raw, {"title":"One"})
        before = [(x["recording_id"],x["entry_id"]) for x in self.store.snapshot()["entries"]]
        after = [(x["recording_id"],x["entry_id"]) for x in TimeMachineStore(self.path).snapshot()["entries"]]
        self.assertEqual(before,after)

    def test_legacy_local_test_id_preserved(self):
        self.assertEqual(canonical_recording("local-test:abc123")["source"],"local")

    def test_unprefixed_tidal_overrides_stale_meta(self):
        self.assertEqual(canonical_recording("123",{"source":"qobuz"})["source"],"tidal")

    def test_bad_and_mismatched_ids_rejected(self):
        for raw in ("", "local:nope", "qobuz:0", "qobuz:-1", "qobuz:abc", "radio:station:44", " x", "tidal:22"):
            with self.subTest(raw=raw), self.assertRaises(InvalidRecording):
                canonical_recording(raw)
        with self.assertRaises(InvalidRecording):
            canonical_recording(qobuz(1), {"provider_track_id":"2"})
        with self.assertRaises(InvalidRecording):
            canonical_recording(qobuz(1), {"source":"local"})

    def test_duplicate_prevention_and_stable_entry_id(self):
        a = self.add(1)
        self.add(2)
        again = self.add(1)
        self.assertEqual(again["entry_id"],a["entry_id"])
        self.assertEqual(self.store.snapshot()["count"],2)
        self.assertEqual(titles(self.store),["T1","T2"])

    def test_replay_moves_top_and_preserves_keep(self):
        a=self.add(1)["entry_id"]
        self.add(2)
        self.store.set_keep(a,True)
        result=self.add(1, automatic=True)
        self.assertEqual(result["outcome"],"moved_to_top")
        self.assertEqual(self.entry()["entry_id"],a)
        self.assertTrue(self.entry()["kept"])

    def test_manual_reorder_preserves_other_order(self):
        self.fill(5)
        old=[e["entry_id"] for e in self.store.snapshot()["entries"]]
        self.store.reorder(old[3],0)
        new=[e["entry_id"] for e in self.store.snapshot()["entries"]]
        self.assertEqual(new,[old[3]]+old[:3]+old[4:])

    def test_keep_does_not_prevent_reorder(self):
        self.fill(2)
        target=self.entry(1)["entry_id"]
        self.store.set_keep(target,True)
        self.store.reorder(target,0)
        self.assertEqual(self.entry()["entry_id"],target)
        self.assertTrue(self.entry()["kept"])

    def test_keep_all_states_and_toggle(self):
        self.fill(3)
        self.assertEqual(self.store.snapshot()["keep_all_state"],"none")
        self.store.set_keep(self.entry()["entry_id"],True)
        self.assertEqual(self.store.snapshot()["keep_all_state"],"some")
        self.store.toggle_keep_all()
        self.assertEqual(self.store.snapshot()["keep_all_state"],"all")
        self.store.toggle_keep_all()
        self.assertEqual(self.store.snapshot()["keep_all_state"],"none")

    def test_keep_all_not_sticky_for_new_arrivals(self):
        self.fill(2)
        self.store.toggle_keep_all()
        self.add(3)
        self.assertEqual(self.store.snapshot()["keep_all_state"],"some")
        self.assertFalse(self.entry()["kept"])

    def test_capacity_defaults_and_permitted_values(self):
        self.assertEqual(self.store.snapshot()["capacity"],50)
        for capacity in (20,100,50):
            self.assertEqual(self.store.set_capacity(capacity)["outcome"],"applied")
            self.assertEqual(self.store.snapshot()["capacity"],capacity)
        with self.assertRaises(ValueError):
            self.store.set_capacity(30)

    def test_bottommost_unkept_eviction_preserves_kept(self):
        self.store.set_capacity(20)
        self.fill(20)
        bottom=self.entry(19)["entry_id"]
        self.store.set_keep(bottom,True)
        evict=self.entry(18)["entry_id"]
        result=self.add(21,automatic=True)
        self.assertEqual(result["evicted_entry_id"],evict)
        self.assertIsNotNone(self.store.resolve(bottom))
        self.assertEqual(self.store.snapshot()["count"],20)

    def test_full_all_kept_auto_skips_silently(self):
        self.store.set_capacity(20)
        self.fill(20)
        self.store.toggle_keep_all()
        revision=self.store.snapshot()["collection_revision"]
        result=self.add(21,automatic=True)
        self.assertEqual(result["outcome"],"full_all_kept_skipped")
        self.assertEqual(self.store.snapshot()["collection_revision"],revision)

    def test_space_all_kept_still_allows_add(self):
        self.fill(3)
        self.store.toggle_keep_all()
        self.assertEqual(self.add(4,automatic=True)["outcome"],"added")
        self.assertFalse(self.entry()["kept"])

    def test_manual_full_all_kept_requires_choice(self):
        self.store.set_capacity(20)
        self.fill(20)
        self.store.toggle_keep_all()
        self.assertEqual(self.add(21)["outcome"],"decision_required")
        self.assertEqual(self.store.snapshot()["count"],20)

    def test_manual_full_all_kept_cancel(self):
        self.store.set_capacity(20)
        self.fill(20)
        self.store.toggle_keep_all()
        before=self.store.snapshot()
        self.assertEqual(self.add(21,decision="cancel")["outcome"],"cancelled")
        self.assertEqual(self.store.snapshot()["collection_revision"],before["collection_revision"])

    def test_manual_full_all_kept_increase(self):
        self.store.set_capacity(20)
        self.fill(20)
        self.store.toggle_keep_all()
        self.assertEqual(self.add(21,decision="increase",new_capacity=50)["outcome"],"added")
        self.assertEqual(self.store.snapshot()["capacity"],50)
        self.assertEqual(self.store.snapshot()["count"],21)
        self.assertEqual(self.store.snapshot()["kept_count"],20)

    def test_invalid_manual_increase_keeps_state(self):
        self.store.set_capacity(20)
        self.fill(20)
        self.store.toggle_keep_all()
        before=self.store.snapshot()
        self.assertEqual(self.add(21,decision="increase",new_capacity=30)["outcome"],"invalid_decision")
        self.assertEqual(self.store.snapshot(),before)

    def test_manual_full_all_kept_replace_explicit(self):
        self.store.set_capacity(20)
        self.fill(20)
        self.store.toggle_keep_all()
        victim=self.entry(3)["entry_id"]
        self.assertEqual(self.add(21,decision="replace",replacement_entry_id=victim)["outcome"],"decision_required")
        result=self.add(21,decision="replace",replacement_entry_id=victim,replacement_confirmed=True)
        self.assertEqual(result["outcome"],"added")
        self.assertEqual(result["evicted_entry_id"],victim)
        self.assertEqual(self.store.snapshot()["count"],20)

    def test_max_capacity_all_kept_has_no_increase_option(self):
        self.store.set_capacity(100)
        self.fill(100)
        self.store.toggle_keep_all()
        self.assertEqual(self.add(120)["increase_choices"],[])

    def test_capacity_reduction_guard_kept(self):
        self.fill(21)
        self.store.toggle_keep_all()
        result=self.store.set_capacity(20)
        self.assertEqual(result["outcome"],"blocked_kept")
        self.assertEqual(result["required_unkeep_or_delete_count"],1)

    def test_reduction_confirmation_and_bottommost_trimming(self):
        self.fill(25)
        self.store.set_keep(self.entry(23)["entry_id"],True)
        prior=[x["entry_id"] for x in self.store.snapshot()["entries"]]
        r=self.store.set_capacity(20)
        self.assertEqual(r["outcome"],"confirmation_required")
        self.assertEqual(r["remove_count"],5)
        self.assertEqual(self.store.snapshot()["capacity"],50)
        r=self.store.set_capacity(20,confirmed=True)
        self.assertEqual(len(r["removed_entry_ids"]),5)
        survivors=[x for x in prior if x not in r["removed_entry_ids"]]
        self.assertEqual([x["entry_id"] for x in self.store.snapshot()["entries"]],survivors)

    def test_verified_completion_rejects_tm_origin_and_unverified(self):
        for origin, is_verified in (("time_machine", True), ("normal", False), ("radio", True)):
            r=self.store.record_verified_completion(local(1),{"title":"T"},
                origin=origin, playback_generation=1,
                full_natural_completion_verified=is_verified)
            self.assertEqual(r["outcome"],"not_qualified")
        self.assertEqual(self.store.snapshot()["count"],0)

    def test_verified_completion_requires_generation(self):
        with self.assertRaises(ValueError):
            self.store.record_verified_completion(local(1), origin="normal",
                playback_generation=0, full_natural_completion_verified=True)

    def test_verified_completion_accepts_trusted_normal_event(self):
        result=self.store.record_verified_completion(local(1),{"title":"T"},
            origin="normal", playback_generation=17,
            full_natural_completion_verified=True)
        self.assertEqual(result["outcome"],"added")

    def test_disable_auto_allows_manual(self):
        self.store.set_automatic_updates(False)
        self.assertEqual(self.add(1,automatic=True)["outcome"],"automatic_updates_off")
        self.assertEqual(self.add(1)["outcome"],"added")
        self.assertEqual(self.store.snapshot()["count"],1)

    def test_disable_auto_prevents_replay_reposition(self):
        self.fill(2)
        self.store.set_automatic_updates(False)
        before=self.store.snapshot()
        self.add(1,automatic=True)
        self.assertEqual(self.store.snapshot(),before)

    def test_clear_retains_kept_in_relative_order(self):
        self.fill(6)
        before=self.store.snapshot()["entries"]
        for index in (1,3,5):
            self.store.set_keep(before[index]["entry_id"],True)
        expected=[before[i]["entry_id"] for i in (1,3,5)]
        self.store.clear()
        self.assertEqual([x["entry_id"] for x in self.store.snapshot()["entries"]],expected)

    def test_clear_all_cancel_and_confirm(self):
        self.fill(2)
        rev=self.store.snapshot()["collection_revision"]
        self.assertEqual(self.store.clear_all()["outcome"],"cancelled")
        self.assertEqual(self.store.snapshot()["collection_revision"],rev)
        self.assertEqual(self.store.clear_all(confirmed=True)["outcome"],"applied")
        self.assertEqual(self.store.snapshot()["count"],0)

    def test_delete_kept_entry_allowed(self):
        entry=self.add(1)["entry_id"]
        self.store.set_keep(entry,True)
        self.store.delete(entry)
        self.assertEqual(self.store.snapshot()["count"],0)

    def test_last_entry_identity_clear_when_deleted(self):
        entry=self.add(1)["entry_id"]
        self.store.set_last_track(entry)
        self.assertEqual(self.store.snapshot()["last_track_entry_id"],entry)
        self.store.delete(entry)
        self.assertIsNone(self.store.snapshot()["last_track_entry_id"])

    def test_last_entry_identity_remains_when_reordered(self):
        entry=self.add(1)["entry_id"]
        self.add(2)
        self.store.set_last_track(entry)
        self.store.reorder(entry,0)
        self.assertEqual(self.store.snapshot()["last_track_entry_id"],entry)

    def test_next_entry_live_reorder_wrap_and_missing(self):
        self.fill(3)
        ordered=[e["entry_id"] for e in self.store.snapshot()["entries"]]
        self.assertEqual(self.store.next_entry(ordered[0])["entry_id"],ordered[1])
        self.store.reorder(ordered[2],1)
        self.assertEqual(self.store.next_entry(ordered[0])["entry_id"],ordered[2])
        self.assertEqual(self.store.next_entry(ordered[1])["entry_id"],ordered[0])
        self.assertIsNone(self.store.next_entry("tm:ffffffffffffffffffffffffffffffff"))
        self.assertIsNone(self.store.next_entry(ordered[1],wrap=False))

    def test_metadata_credential_like_fields_not_persisted(self):
        self.store.add(local(1),{"title":"T","provider_token":"secret","stream_url":"secret","password":"secret"})
        self.assertNotIn("secret",self.path.read_text())
        self.assertEqual(self.entry()["metadata"],{"title":"T"})

    def test_no_resume_position_or_autoplay_in_schema(self):
        self.add(1)
        data=self.path.read_text()
        self.assertNotIn('"position"',data)
        self.assertNotIn('"autoplay"',data)

    def test_restart_exact_order_keep_preferences(self):
        self.fill(3)
        self.store.set_keep(self.entry(1)["entry_id"],True)
        self.store.set_capacity(100)
        self.store.set_automatic_updates(False)
        self.store.set_last_track(self.entry(1)["entry_id"])
        old=self.store.snapshot()
        new=TimeMachineStore(self.path).snapshot()
        for k in ("entries","capacity","automatic_updates","last_track_entry_id","collection_revision"):
            self.assertEqual(old[k],new[k])

    def test_corrupted_primary_recovers_previous_snapshot(self):
        self.add(1)
        before=self.store.snapshot()
        self.add(2)
        self.path.write_text("{broken")
        recovered=TimeMachineStore(self.path).snapshot()
        self.assertEqual(recovered["recovery_source"],"backup")
        self.assertEqual(recovered["entries"],before["entries"])

    def test_malformed_both_files_fail_closed(self):
        self.add(1)
        self.add(2)
        self.path.write_text("invalid")
        self.store.backup_path.write_text("invalid")
        with self.assertRaises(RecoveryRequired):
            TimeMachineStore(self.path)

    def test_unrecognized_schema_fails_closed(self):
        self.add(1)
        raw=json.loads(self.path.read_text())
        raw["schema_version"]=2
        self.path.write_text(json.dumps(raw))
        with self.assertRaises(UnsupportedSchema):
            TimeMachineStore(self.path)

    def test_interrupted_write_orphan_does_not_override_valid_state(self):
        self.add(1)
        orphan=self.path.parent / (self.path.name + ".tmp.interrupted")
        orphan.write_text("unfinished")
        self.assertEqual(TimeMachineStore(self.path).snapshot()["count"],1)

    def test_orphan_without_primary_prevents_silent_empty_reset(self):
        orphan=self.path.parent / (self.path.name + ".tmp.interrupted")
        orphan.write_text("unfinished")
        with self.assertRaises(RecoveryRequired):
            TimeMachineStore(self.path)

    def test_corrupt_primary_then_first_mutation_recovers_without_overwriting_valid_snapshot(self):
        self.add(1)
        self.add(2)
        self.path.write_text("broken")
        recovered=TimeMachineStore(self.path)
        recovered.add(local(3),{"title":"three"})
        self.assertEqual(recovered.snapshot()["count"],2)
        self.assertEqual(TimeMachineStore(self.path).snapshot()["count"],2)

    def test_revision_stale_never_changes_state(self):
        self.add(1)
        old=self.store.snapshot()
        self.add(2)
        result=self.store.delete(old["entries"][0]["entry_id"],expected_revision=old["collection_revision"])
        self.assertEqual(result["outcome"],"stale")
        self.assertEqual(self.store.snapshot()["count"],2)

    def test_revision_idempotent_noop(self):
        a=self.add(1)["entry_id"]
        rev=self.store.snapshot()["collection_revision"]
        self.store.set_keep(a,False)
        self.assertEqual(self.store.snapshot()["collection_revision"],rev)
        self.store.reorder(a,0)
        self.assertEqual(self.store.snapshot()["collection_revision"],rev)

    def test_multistore_serializes_and_reloads_latest(self):
        other=TimeMachineStore(self.path)
        self.store.add(local(1))
        other.add(local(2))
        self.assertEqual(self.store.snapshot()["count"],2)

    def test_threaded_distinct_insertions_do_not_lose_updates(self):
        def worker(i):
            return TimeMachineStore(self.path).add(local(i))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            results=list(ex.map(worker, range(35)))
        self.assertEqual(len([r for r in results if r["outcome"] == "added"]),35)
        self.assertEqual(self.store.snapshot()["count"],35)
        self.assertEqual(self.store.snapshot()["collection_revision"],35)

    def test_concurrent_stale_revision_one_wins(self):
        self.add(1)
        rev=self.store.snapshot()["collection_revision"]
        barrier=threading.Barrier(2)
        def worker(i):
            store=TimeMachineStore(self.path)
            barrier.wait()
            return store.add(local(i),expected_revision=rev)["outcome"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(worker,[2,3]))
        self.assertCountEqual(results,["added","stale"])
        self.assertEqual(self.store.snapshot()["count"],2)

    def test_multiprocess_writes_are_serialized(self):
        self.store.set_capacity(100)
        code = """import sys
from time_machine import TimeMachineStore
s=TimeMachineStore(sys.argv[1])
start=int(sys.argv[2])
for i in range(start,start+8):
    r=s.add('local:'+format(i,'032x'))
    assert r['outcome']=='added',r
"""
        env={**os.environ,"PYTHONPATH":str(Path(__file__).resolve().parents[1]/"src")}
        if not (Path(env["PYTHONPATH"]) / "time_machine.py").exists():
            env["PYTHONPATH"]=str(Path(__file__).resolve().parent)
        processes=[subprocess.Popen([sys.executable,"-c",code,str(self.path),str(i*8+1)],env=env,
                                    stdout=subprocess.PIPE,stderr=subprocess.PIPE) for i in range(3)]
        for p in processes:
            _out,err=p.communicate(timeout=15)
            self.assertEqual(p.returncode,0,err.decode())
        self.assertEqual(self.store.snapshot()["count"],24)

    def test_failed_primary_commit_keeps_prior_state(self):
        self.add(1)
        before=self.store.snapshot()
        original=self.store._atomic_file
        def failing_write(destination,data):
            if destination==self.store.path:
                raise OSError("injected disk failure")
            return original(destination,data)
        with mock.patch.object(self.store,"_atomic_file",side_effect=failing_write):
            with self.assertRaises(StorageFailure):
                self.add(2)
        self.assertEqual(self.store.snapshot()["entries"],before["entries"])
        self.assertEqual(self.store.snapshot()["collection_revision"],before["collection_revision"])

    def test_invalid_json_entry_recovers_previous_snapshot(self):
        self.add(1)
        self.add(2)
        raw=json.loads(self.path.read_text())
        raw["entries"][0]["kept"]="maybe"
        self.path.write_text(json.dumps(raw))
        recovery=TimeMachineStore(self.path).snapshot()
        self.assertEqual(recovery["recovery_source"],"backup")
        self.assertEqual(recovery["count"],1)

    def test_unavailable_track_not_deleted_on_read(self):
        self.store.add(local(1),{"title":"Unplugged NAS", "path":"/mnt/offline/music.flac"})
        self.assertEqual(self.store.snapshot()["count"],1)
        self.assertEqual(TimeMachineStore(self.path).snapshot()["entries"][0]["metadata"]["title"],"Unplugged NAS")

    def test_no_queue_or_audio_import(self):
        source=(Path(__file__).resolve().parents[1]/"src"/"time_machine.py")
        if not source.exists():
            source=Path(__file__).resolve().parent/"time_machine.py"
        data=source.read_text()
        self.assertNotIn("from main_headless import",data)
        self.assertNotIn("import main_headless",data)
        self.assertNotIn("PLAY_QUEUE =",data)


if __name__ == "__main__":
    unittest.main()
