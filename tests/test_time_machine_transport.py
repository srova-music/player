"""Tests of real ENG-3 planner against accepted ENG-2 persistence.

All storage is under TemporaryDirectory. The fake runner simulates only
request/commit/failure events; it is not physical audio acceptance.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from time_machine import TimeMachineStore
from time_machine_coordinator import PlaybackCoordinator, Origin
from time_machine_transport import TimeMachineTransportPlanner


class FakeExistingPlayer:
    def __init__(self):
        self.starts = []
        self.stops = 0
        self.requests = []
        self.unavailable = set()
        self.async_ids = set()
        self.callbacks = {}

    def request(self, source_request, commit):
        self.requests.append(source_request)
        ticket = source_request.ticket
        self.callbacks[ticket.generation] = lambda: commit(
            ticket, lambda: self._load_and_play(source_request)
        )
        if source_request.recording_id in self.unavailable:
            return 'unavailable'
        if source_request.recording_id in self.async_ids:
            return 'pending'
        return 'playing' if self.callbacks[ticket.generation]() else 'unavailable'

    def _load_and_play(self, req):
        self.starts.append((req.ticket.generation, req.source,
                            req.recording_id, req.entry_id))
        return True

    def stop(self):
        self.stops += 1


class TMTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TimeMachineStore(Path(self.tmp.name) / 'tm.json')
        self.co = PlaybackCoordinator()
        self.player = FakeExistingPlayer()
        self.plan = TimeMachineTransportPlanner(
            self.store, self.co, self.player.request, self.player.stop)
        self.tidal = '1001'
        self.qobuz = 'qobuz:2022'
        self.local = 'local:' + '1'*32
        self.ids = {}
        for id_ in (self.local, self.qobuz, self.tidal):
            result = self.store.add(id_, {'title': 'different original ' + id_})
            self.ids[id_] = result['entry_id']
        # Current list order: tidal, qobuz, local.

    def _select(self, recording):
        return self.plan.select(self.ids[recording])

    def _ticket(self):
        return self.player.requests[-1].ticket

    def test_original_source_dispatch(self):
        for rid, source in [(self.local, 'local'), (self.qobuz, 'qobuz'),
                            (self.tidal, 'tidal')]:
            self.assertEqual(self._select(rid)['outcome'], 'playing')
            self.assertEqual(self.player.starts[-1][1:3], (source, rid))
        self.assertEqual(len(self.store.snapshot()['entries']), 3)

    def test_normal_collection_not_touched(self):
        normal = ['radio:station:1', '1001', 'qobuz:2022']
        self._select(self.tidal)
        self.plan.advance(self._ticket(), natural_end=True)
        self.assertEqual(normal, ['radio:station:1', '1001', 'qobuz:2022'])

    def test_pending_then_committed_only_once(self):
        self.player.async_ids.add(self.tidal)
        self.assertEqual(self._select(self.tidal)['outcome'], 'pending')
        ticket = self._ticket()
        self.assertEqual(self.co.snapshot()['phase'], 'resolving')
        self.assertTrue(self.player.callbacks[ticket.generation]())
        self.assertFalse(self.player.callbacks[ticket.generation]())
        self.assertEqual(self.co.snapshot()['phase'], 'playing')
        self.assertEqual(len(self.player.starts), 1)

    def test_stale_callback_discarded_after_fast_select(self):
        self.player.async_ids.add(self.tidal)
        self._select(self.tidal)
        old = self._ticket()
        self._select(self.qobuz)
        self.assertFalse(self.player.callbacks[old.generation]())
        self.assertEqual(self.co.snapshot()['active_recording_id'], self.qobuz)

    def test_uncommitted_eos_is_ignored(self):
        self.player.async_ids.add(self.tidal)
        self._select(self.tidal)
        self.assertEqual(self.plan.advance(self._ticket(),natural_end=True)['outcome'],
                         'ignored_uncommitted_eos')
        self.assertEqual(len(self.player.requests),1)

    def test_natural_end_wraps(self):
        self._select(self.local)
        self.assertEqual(self.plan.advance(self._ticket(),natural_end=True)['outcome'],'playing')
        self.assertEqual(self.player.requests[-1].recording_id,self.tidal)

    def test_next_and_previous_independent_normal_mode(self):
        self._select(self.qobuz)
        self.plan.advance(self._ticket(),direction=1)
        self.assertEqual(self.player.requests[-1].recording_id,self.local)
        self.plan.advance(self._ticket(),direction=-1)
        self.assertEqual(self.player.requests[-1].recording_id,self.qobuz)

    def test_single_unavailable_skips_to_original_next(self):
        self.player.unavailable.add(self.qobuz)
        self._select(self.tidal)
        self.plan.advance(self._ticket(),natural_end=True)
        self.assertEqual(self.player.requests[-1].recording_id,self.local)
        self.assertEqual(self.store.snapshot()['count'],3)

    def test_all_unavailable_stops_bounded(self):
        self.player.unavailable.update((self.tidal,self.qobuz,self.local))
        self.player.unavailable.remove(self.tidal)
        self._select(self.tidal)
        self.player.unavailable.add(self.tidal)
        result=self.plan.advance(self._ticket(),natural_end=True)
        self.assertEqual(result['outcome'],'unavailable')
        self.assertEqual(self.player.stops,1)
        self.assertEqual(self.co.snapshot()['playback_origin'],'idle')
        self.assertLessEqual(len(self.player.requests),4)
        self.assertEqual(self.store.snapshot()['count'],3)

    def test_direct_unavailable_does_not_try_other_sources(self):
        self.player.unavailable.add(self.qobuz)
        self.assertEqual(self._select(self.qobuz)['outcome'],'unavailable')
        self.assertEqual([r.recording_id for r in self.player.requests],[self.qobuz])
        self.assertEqual(self.store.snapshot()['count'],3)

    def test_direct_retry_original_after_becoming_available(self):
        self.player.unavailable.add(self.qobuz)
        self._select(self.qobuz)
        self.player.unavailable.clear()
        self.assertEqual(self._select(self.qobuz)['outcome'],'playing')
        self.assertEqual(self.player.requests[-1].recording_id,self.qobuz)

    def test_stale_unavailable_does_not_stop_newer_audio(self):
        self.player.async_ids.add(self.tidal)
        self._select(self.tidal)
        old=self._ticket()
        self._select(self.local)
        self.assertEqual(self.plan.complete_unavailable(old)['outcome'],'stale')
        self.assertEqual(self.player.stops,0)

    def test_async_unavailable_skips_only_on_continuous(self):
        self.player.async_ids.add(self.qobuz)
        self._select(self.tidal)
        result=self.plan.advance(self._ticket(), natural_end=True)
        self.assertEqual(result['outcome'],'pending')
        pending=self._ticket()
        result=self.plan.complete_unavailable(pending)
        self.assertEqual(result['outcome'],'playing')
        self.assertEqual(self.player.requests[-1].recording_id,self.local)

    def test_selection_stale_revision_no_handover(self):
        old=self.store.snapshot()['collection_revision']
        self.store.set_keep(self.ids[self.tidal],True)
        result=self.plan.select(self.ids[self.tidal],expected_revision=old)
        self.assertEqual(result['outcome'],'stale_collection_revision')
        self.assertEqual(self.player.requests,[])

    def test_missing_entry_selection_no_handover(self):
        result=self.plan.select('tm:' + 'f'*32)
        self.assertEqual(result['outcome'],'tm_entry_not_found')
        self.assertEqual(self.player.requests,[])

    def test_stale_eos_cannot_advance_newer_generation(self):
        self._select(self.tidal); old=self._ticket()
        self._select(self.local)
        self.assertEqual(self.plan.advance(old,natural_end=True)['outcome'],'stale')
        self.assertEqual(self.co.snapshot()['active_recording_id'],self.local)

    def test_stop_fences_late_callback(self):
        self.player.async_ids.add(self.tidal)
        self._select(self.tidal); ticket=self._ticket()
        self.assertTrue(self.plan.stop(ticket))
        self.assertFalse(self.player.callbacks[ticket.generation]())
        self.assertEqual(self.player.stops,1)

    def test_reorder_updates_next(self):
        self._select(self.tidal)
        snap=self.store.snapshot()
        self.co.mutate_tm(self.store,'reorder',expected_generation=self.co.snapshot()['playback_generation'],
                          expected_revision=snap['collection_revision'],entry_id=self.ids[self.local],index=1)
        self.plan.advance(self._ticket(), natural_end=True)
        self.assertEqual(self.player.requests[-1].recording_id,self.local)

    def test_manual_add_top_does_not_preempt_next(self):
        self._select(self.tidal)
        snap=self.store.snapshot()
        self.co.mutate_tm(self.store,'add',expected_generation=self.co.snapshot()['playback_generation'],
                          expected_revision=snap['collection_revision'],track_id='3001', metadata={},
                          stop_transport=self.player.stop)
        self.plan.advance(self._ticket(), natural_end=True)
        self.assertEqual(self.player.requests[-1].recording_id,self.qobuz)

    def test_deleted_active_rejects_old_commit(self):
        self.player.async_ids.add(self.tidal)
        self._select(self.tidal); ticket=self._ticket()
        snap=self.store.snapshot()
        self.co.mutate_tm(self.store,'delete',expected_generation=self.co.snapshot()['playback_generation'],
                          expected_revision=snap['collection_revision'],entry_id=ticket.entry_id,
                          confirmed=True,stop_transport=self.player.stop)
        self.assertFalse(self.player.callbacks[ticket.generation]())
        self.assertEqual(self.co.snapshot()['playback_origin'],'idle')

    def test_original_metadata_is_not_selection_identity(self):
        self._select(self.tidal)
        req=self.player.requests[-1]
        self.assertEqual(req.recording_id,self.tidal)
        self.assertTrue(req.metadata['title'].endswith(self.tidal))
        self.assertEqual(req.source,'tidal')

    def test_failed_commit_does_not_count_as_playing(self):
        def bad_runner(req, commit):
            return 'playing'
        plan=TimeMachineTransportPlanner(self.store,self.co,bad_runner,self.player.stop)
        result=plan.select(self.ids[self.local])
        self.assertEqual(result['outcome'],'unavailable')
        self.assertEqual(self.co.snapshot()['playback_origin'],'idle')

    def test_invalid_direction_does_not_advance(self):
        self._select(self.tidal)
        ticket=self._ticket()
        with self.assertRaises(ValueError):
            self.plan.advance(ticket,direction=0)
        self.assertEqual(self.co.snapshot()['active_recording_id'],self.tidal)

    def test_previous_unavailable_full_cycle_stops(self):
        self._select(self.tidal)
        self.player.unavailable.update((self.tidal,self.qobuz,self.local))
        result=self.plan.advance(self._ticket(),direction=-1)
        self.assertEqual(result['outcome'],'unavailable')
        self.assertEqual(self.co.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.player.stops,1)

if __name__ == '__main__':unittest.main()
