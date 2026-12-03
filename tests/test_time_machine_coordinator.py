"""Isolated coordinator tests: no real audio, network, default user-data path."""
from pathlib import Path
import sys
import unittest

src = str(Path(__file__).resolve().parents[1] / 'src')
if src not in sys.path:
    sys.path.insert(0, src)

from time_machine_coordinator import Origin, PlaybackCoordinator


class StubStore:
    def __init__(self, ids=('a', 'b', 'c')):
        self.entries = [{'entry_id': f'tm:{i}', 'recording_id': f'local:{i}', 'kept': False} for i in ids]
        self.revision = 0

    def snapshot(self):
        return {'entries': [dict(x) for x in self.entries], 'collection_revision': self.revision}

    def delete(self, entry_id, *, expected_revision):
        if expected_revision != self.revision:
            return {'outcome': 'stale', 'collection_revision': self.revision}
        old = len(self.entries)
        self.entries = [x for x in self.entries if x['entry_id'] != entry_id]
        removed = old != len(self.entries)
        self.revision += bool(removed)
        return {'outcome': 'applied' if removed else 'not_found',
                'removed_entry_ids': [entry_id] if removed else [],
                'collection_revision': self.revision}

    def clear(self, *, expected_revision):
        if expected_revision != self.revision:
            return {'outcome': 'stale', 'collection_revision': self.revision}
        removed = [x['entry_id'] for x in self.entries if not x['kept']]
        self.entries = [x for x in self.entries if x['kept']]
        self.revision += bool(removed)
        return {'outcome': 'applied', 'removed_entry_ids': removed,
                'collection_revision': self.revision}

    def clear_all(self, *, confirmed, expected_revision):
        assert confirmed
        if expected_revision != self.revision:
            return {'outcome': 'stale', 'collection_revision': self.revision}
        removed = [x['entry_id'] for x in self.entries]
        self.entries.clear()
        self.revision += bool(removed)
        return {'outcome': 'applied', 'removed_entry_ids': removed,
                'collection_revision': self.revision}

    def reorder(self, entry_id, index, *, expected_revision):
        if expected_revision != self.revision:
            return {'outcome': 'stale', 'collection_revision': self.revision}
        entry = next(x for x in self.entries if x['entry_id'] == entry_id)
        self.entries.remove(entry)
        self.entries.insert(index, entry)
        self.revision += 1
        return {'outcome': 'applied', 'removed_entry_ids': [],
                'collection_revision': self.revision}

    def add(self, track_id, metadata=None, *, expected_revision, **kwargs):
        if expected_revision != self.revision:
            return {'outcome': 'stale', 'collection_revision': self.revision}
        eid = 'tm:' + track_id.split(':')[-1]
        old = next((x for x in self.entries if x['entry_id'] == eid), None)
        if old:
            self.entries.remove(old)
        else:
            old = {'entry_id': eid, 'recording_id': track_id, 'kept': False}
        self.entries.insert(0, old)
        self.revision += 1
        return {'outcome': 'applied', 'removed_entry_ids': [],
                'collection_revision': self.revision}


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.store = StubStore()
        self.c = PlaybackCoordinator()

    def tm(self, entry='tm:a'):
        return self.c.begin_tm(self.store, entry)

    def mutate(self, action, *, stop=None, **options):
        return self.c.mutate_tm(self.store, action,
              expected_generation=self.c.snapshot()['playback_generation'],
              expected_revision=self.store.revision,
              stop_transport=stop, **options)

    def test_generation_and_origin_handover(self):
        t = self.tm()
        normal = self.c.begin_normal('qobuz:123')
        self.assertFalse(self.c.commit_if_current(t, lambda: True))
        self.assertTrue(self.c.commit_if_current(normal, lambda: True))
        self.assertEqual(self.c.snapshot()['playback_origin'], 'normal')
        self.assertGreater(normal.generation, t.generation)

    def test_stale_stop_does_not_stop_new_audio(self):
        old = self.tm()
        new = self.c.begin_normal('777')
        called = []
        self.assertFalse(self.c.stop_if_current(old, lambda: called.append('stop')))
        self.assertEqual(called, [])
        self.assertTrue(self.c.stop_if_current(new, lambda: called.append('stop')))
        self.assertEqual(called, ['stop'])
        self.assertEqual(self.c.snapshot()['phase'], 'idle')

    def test_repeat_all_and_previous(self):
        a = self.tm('tm:c')
        first = self.c.next_tm(self.store, a)
        self.assertEqual(first.entry_id, 'tm:a')
        before = self.c.previous_tm(self.store, first)
        self.assertEqual(before.entry_id, 'tm:c')

    def test_manual_add_preserves_planned_successor(self):
        t = self.tm('tm:c')
        self.mutate('add', stop=lambda: None, track_id='local:d')
        nxt = self.c.next_tm(self.store, t)
        self.assertEqual(nxt.entry_id, 'tm:a')

    def test_reorder_updates_next(self):
        t = self.tm('tm:a')
        result = self.mutate('reorder', entry_id='tm:c', index=1)
        self.assertEqual(result['outcome'], 'applied')
        nxt = self.c.next_tm(self.store, t)
        self.assertEqual(nxt.entry_id, 'tm:c')

    def test_delete_active_confirmation_and_stop(self):
        t = self.tm('tm:b')
        declined = self.mutate('delete', entry_id='tm:b', stop=lambda: None)
        self.assertEqual(declined['outcome'], 'confirmation_required')
        self.assertTrue(self.c.is_current(t))
        called=[]
        applied = self.mutate('delete', entry_id='tm:b', confirmed=True, stop=lambda: called.append(1))
        self.assertTrue(applied['playback_stopped'])
        self.assertEqual(called, [1])
        self.assertEqual(self.c.snapshot()['playback_origin'], 'idle')
        self.assertIsNone(self.c.next_tm(self.store, t))

    def test_inactive_collection_never_stops_normal(self):
        normal = self.c.begin_normal('local:a')
        called = []
        applied = self.mutate('clear_all', confirmed=True, stop=lambda: called.append('stop'))
        self.assertFalse(applied['playback_stopped'])
        self.assertEqual(called, [])
        self.assertTrue(self.c.is_current(normal))

    def test_clear_kept_active(self):
        self.store.entries[1]['kept']=True
        active = self.tm('tm:b')
        called=[]
        applied=self.mutate('clear', stop=lambda: called.append('stop'))
        self.assertFalse(applied['playback_stopped'])
        self.assertEqual(called, [])
        self.assertTrue(self.c.is_current(active))

    def test_nonplaying_delete_requires_no_transport_stop(self):
        active = self.tm('tm:a')
        outcome = self.mutate('delete', entry_id='tm:c')
        self.assertFalse(outcome['playback_stopped'])
        self.assertTrue(self.c.is_current(active))
        self.assertEqual(len(self.store.entries), 2)

    def test_clear_kept_active_requires_no_stop_handler(self):
        self.store.entries[1]['kept'] = True
        active = self.tm('tm:b')
        result = self.mutate('clear')
        self.assertFalse(result['playback_stopped'])
        self.assertTrue(self.c.is_current(active))

    def test_clear_unkept_active_stops(self):
        self.tm('tm:a')
        called=[]
        applied=self.mutate('clear', stop=lambda: called.append('stop'))
        self.assertTrue(applied['playback_stopped'])
        self.assertEqual(called, ['stop'])

    def test_stale_generation_and_revision_refused(self):
        gen=self.c.snapshot()['playback_generation']
        self.c.begin_normal('new')
        result=self.c.mutate_tm(self.store,'clear_all',confirmed=True,
             expected_generation=gen, expected_revision=self.store.revision)
        self.assertEqual(result['outcome'],'stale')
        self.assertEqual(len(self.store.entries),3)
        self.store.revision += 1
        result=self.c.mutate_tm(self.store,'clear_all',confirmed=True,
             expected_generation=self.c.snapshot()['playback_generation'],expected_revision=0)
        self.assertEqual(result['outcome'],'stale')

    def test_no_stop_handler_fails_closed(self):
        self.tm('tm:a')
        result=self.mutate('clear_all',confirmed=True)
        self.assertEqual(result['outcome'],'stop_handler_required')
        self.assertEqual(len(self.store.entries),3)

    def test_missing_entry_fails_without_handover(self):
        before=self.c.snapshot()
        with self.assertRaisesRegex(ValueError,'tm_entry_not_found'):
            self.c.begin_tm(self.store,'tm:absent')
        self.assertEqual(self.c.snapshot(),before)

    def test_bounded_exclusion(self):
        t=self.tm('tm:a')
        self.assertIsNone(self.c.next_tm(self.store,t,excluded={'tm:a','tm:b','tm:c'}))
        self.assertTrue(self.c.is_current(t))


if __name__ == '__main__':
    unittest.main()
