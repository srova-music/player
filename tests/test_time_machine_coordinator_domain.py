"""Test coordinator against the real ENG-2 domain using ONLY temporary state."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

coordinator = load('time_machine_coordinator_realtest', ROOT / 'src/time_machine_coordinator.py')
domain = load('time_machine_realtest', ROOT / 'src/time_machine.py')

class RealDomainSeamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='srova-tm-eng3-')
        self.addCleanup(self.tmp.cleanup)
        self.store = domain.TimeMachineStore(path=Path(self.tmp.name) / 'time_machine.json')
        self.c = coordinator.PlaybackCoordinator()
        self.ids = [f'local:{i:032x}' for i in (1,2,3)]
        for i, track_id in enumerate(self.ids):
            self.store.add(track_id, {'title': f'Track {i+1}'})
        self.rows = self.store.snapshot()['entries']
        self.assertEqual(len(self.rows), 3)

    def test_real_store_select_and_active_delete(self):
        entry = self.rows[1]
        ticket = self.c.begin_tm(self.store, entry['entry_id'])
        self.assertEqual(ticket.recording_id, entry['recording_id'])
        self.assertEqual(ticket.origin, coordinator.Origin.TIME_MACHINE)
        called = []
        snapshot = self.store.snapshot()
        result = self.c.mutate_tm(self.store, 'delete',
             entry_id=entry['entry_id'], confirmed=True,
             expected_generation=ticket.generation,
             expected_revision=snapshot['collection_revision'],
             stop_transport=lambda: called.append(1))
        self.assertTrue(result['playback_stopped'])
        self.assertEqual(called, [1])
        self.assertNotIn(entry['entry_id'], [x['entry_id'] for x in self.store.snapshot()['entries']])

    def test_real_store_inactive_delete(self):
        ticket = self.c.begin_normal('qobuz:123')
        snap = self.store.snapshot()
        result = self.c.mutate_tm(self.store, 'delete',
             entry_id=self.rows[0]['entry_id'],
             expected_generation=ticket.generation,
             expected_revision=snap['collection_revision'])
        self.assertFalse(result['playback_stopped'])
        self.assertTrue(self.c.is_current(ticket))

    def test_real_store_clear_cancel_and_revision(self):
        ticket = self.c.begin_tm(self.store, self.rows[0]['entry_id'])
        rev=self.store.snapshot()['collection_revision']
        result=self.c.mutate_tm(self.store,'clear_all', confirmed=False,
            expected_generation=ticket.generation, expected_revision=rev)
        self.assertEqual(result['outcome'], 'cancelled')
        self.assertEqual(self.store.snapshot()['collection_revision'], rev)

if __name__ == '__main__':
    unittest.main()
