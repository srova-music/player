"""A5D1 tests of the production coordinator and actual legacy HTTP branches.

All state is synthetic. No service HOME, provider account, network, or audio DAC.
"""
from pathlib import Path
import ast
import copy
import sys
import threading
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from time_machine_coordinator import PlaybackCoordinator, Origin


class NormalCollectionGateTests(unittest.TestCase):
    def setUp(self):
        self.c = PlaybackCoordinator()
        self.calls = []

    def action(self, removed=False, clear=False):
        def change():
            self.calls.append('mutate')
            return {'removed_current': removed}
        def stop():
            self.calls.append('stop')
        return self.c.apply_normal_collection_action(
            change, stop_transport=stop, stop_before_mutation=clear)

    def test_unbound_delete_current_preserves_v21_stop(self):
        result = self.action(removed=True)
        self.assertTrue(result['stopped'])
        self.assertEqual(self.calls, ['mutate', 'stop'])

    def test_unbound_clear_all_preserves_v21_stop_first(self):
        result = self.action(clear=True)
        self.assertTrue(result['stopped'])
        self.assertEqual(self.calls, ['stop', 'mutate'])

    def test_normal_owned_delete_current_stops_and_retires(self):
        old = self.c.begin_normal('local:a')
        result = self.action(removed=True)
        self.assertTrue(result['stopped'])
        self.assertGreater(result['playback_generation'], old.generation)
        self.assertFalse(self.c.is_current(old))
        self.assertEqual(self.c.snapshot()['playback_origin'], 'idle')

    def test_normal_owned_clear_all_stop_first_and_retires(self):
        old = self.c.begin_normal('333')
        result = self.action(clear=True)
        self.assertTrue(result['stopped'])
        self.assertEqual(self.calls, ['stop','mutate'])
        self.assertFalse(self.c.is_current(old))

    def test_noncurrent_normal_delete_keeps_audio_and_ticket(self):
        old = self.c.begin_normal('qobuz:33')
        result = self.action(removed=False)
        self.assertFalse(result['stopped'])
        self.assertTrue(self.c.is_current(old))
        self.assertEqual(self.calls, ['mutate'])

    def test_time_machine_owns_same_underlying_recording_delete_no_stop(self):
        with self.c._lock:
            ticket = self.c._begin(Origin.TIME_MACHINE, 'local:same', 'tm:a')
        old_generation = ticket.generation
        result = self.action(removed=True)
        self.assertTrue(result['inactive_collection'])
        self.assertFalse(result['stopped'])
        self.assertEqual(self.calls, ['mutate'])
        self.assertTrue(self.c.is_current(ticket))
        self.assertEqual(result['playback_generation'], old_generation)

    def test_time_machine_clear_all_has_no_transport_effect(self):
        with self.c._lock:
            ticket = self.c._begin(Origin.TIME_MACHINE, 'qobuz:123', 'tm:x')
        result = self.action(clear=True)
        self.assertTrue(result['inactive_collection'])
        self.assertFalse(result['stopped'])
        self.assertEqual(self.calls, ['mutate'])
        self.assertTrue(self.c.is_current(ticket))

    def test_other_bound_origins_protected_from_normal_clear(self):
        for origin in (Origin.RADIO, Origin.DIRECT):
            with self.subTest(origin=origin):
                ticket=self.c.begin_other(origin, 'source:item')
                self.calls.clear()
                result=self.action(clear=True)
                self.assertFalse(result['stopped'])
                self.assertTrue(self.c.is_current(ticket))
                self.assertEqual(self.calls, ['mutate'])

    def test_raises_without_running_unprovided_callbacks(self):
        with self.assertRaises(TypeError):
            self.c.apply_normal_collection_action(lambda: {},stop_transport=None)
        self.assertEqual(self.c.snapshot()['playback_generation'],0)

    def test_mutation_exception_does_not_stop(self):
        def fail():
            raise RuntimeError('failure')
        with self.assertRaisesRegex(RuntimeError,'failure'):
            self.c.apply_normal_collection_action(fail,stop_transport=lambda:self.calls.append('stop'))
        self.assertEqual(self.calls,[])

    def test_invalid_mutation_result_rejected(self):
        with self.assertRaisesRegex(TypeError,'must_return_dict'):
            self.c.apply_normal_collection_action(lambda:None, stop_transport=lambda:None)

    def test_handover_waits_for_atomic_mutation(self):
        entered=threading.Event()
        release=threading.Event()
        finished=threading.Event()
        def mutate():
            entered.set()
            if not release.wait(timeout=2):
                raise RuntimeError('mutation timeout')
            return {'removed_current': True}
        old=self.c.begin_normal('abc')
        def action():
            self.c.apply_normal_collection_action(mutate,stop_transport=lambda:self.calls.append('stop'))
        def handover():
            self.c.begin_other(Origin.RADIO,'radio:xyz')
            finished.set()
        first=threading.Thread(target=action)
        second=threading.Thread(target=handover)
        first.start()
        try:
            self.assertTrue(entered.wait(timeout=2))
            second.start()
            self.assertFalse(finished.wait(timeout=0.02))
        finally:
            release.set()
            first.join(timeout=2)
            if second.ident: second.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(self.calls,['stop'])
        self.assertEqual(self.c.snapshot()['playback_origin'],'radio')


MAIN = ROOT / 'src/main_headless.py'

def branch_test(path_needle):
    tree=ast.parse(MAIN.read_text(),filename=str(MAIN))
    control=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='ControlHandler')
    get=next(n for n in control.body if isinstance(n,ast.FunctionDef) and n.name=='do_GET')
    matches=[]
    for node in get.body:
        if isinstance(node,ast.If) and path_needle in ast.unparse(node.test):
            matches.append(node)
    if len(matches)!=1:
        raise AssertionError(f'expected one {path_needle} branch; got {len(matches)}')
    method=ast.FunctionDef(name='only_branch',args=ast.arguments(posonlyargs=[],args=[ast.arg(arg='self')],kwonlyargs=[],kw_defaults=[],defaults=[]),body=[copy.deepcopy(matches[0])],decorator_list=[])
    code=ast.Module(body=[method],type_ignores=[])
    ast.fix_missing_locations(code)
    return compile(code,str(MAIN),'exec')

class FakeRequest:
    def __init__(self,path):
        self.path=path
        self.results=[]
    def _send_json(self,payload,**kwargs):
        self.results.append(payload)
    def send_error(self,n):
        self.results.append({'error':n})

class ActualBackendBranchTests(unittest.TestCase):
    def setUp(self):
        self.coord=PlaybackCoordinator()
        self.queue=['local:same','qobuz:44','221']
        self.original=list(self.queue)
        self.meta={str(x):{} for x in self.queue}
        self.index=0
        self.calls=[]
        self.lock=threading.Lock()

    def namespace(self):
        ns={
            '_TM_COORDINATOR':self.coord,
            '_QUEUE_LOCK':self.lock,
            'PLAY_QUEUE':self.queue,
            'ORIGINAL_QUEUE':self.original,
            'PLAY_QUEUE_META_CACHE':self.meta,
            'QUEUE_INDEX':self.index,
            '_queue_ensure_canonical_locked':lambda:None,
            'save_queue':lambda:self.calls.append('save'),
            '_finalize_end_of_queue_playback':lambda reason:self.calls.append('stop'),
            '_invalidate_tidal_stream_resolution':lambda reason:self.calls.append('tidal-invalidate'),
            '_invalidate_qobuz_playback':lambda reason:self.calls.append('qobuz-invalidate'),
            '_disarm_queue_auto_advance':lambda reason:self.calls.append('eos-disarm'),
            '_schedule_idle_release':lambda seconds:self.calls.append('dac-release'),
            '_reset_idle_playback_context':lambda:self.calls.append('status-reset'),
            'APP_INSTANCE':SimpleNamespace(player=SimpleNamespace(stop=lambda:self.calls.append('player-stop'))),
        }
        def remove(idx):
            current=idx==ns['QUEUE_INDEX']
            if 0<=idx<len(self.queue):
                self.queue.pop(idx)
                self.original[:]=list(self.queue)
                if current: ns['QUEUE_INDEX']=min(idx,len(self.queue)-1) if self.queue else 0
            return current
        ns['_queue_remove_active_index_locked']=remove
        return ns

    def run_get(self,path_needle,actual_path):
        ns=self.namespace()
        exec(branch_test(path_needle),ns)
        req=FakeRequest(actual_path)
        ns['only_branch'](req)
        self.assertEqual(len(req.results),1)
        return req.results[0]

    def test_real_delete_branch_normal_current_stops(self):
        result=self.run_get('/tidal/queue/remove/','/tidal/queue/remove/0')
        self.assertTrue(result['stopped'])
        self.assertEqual(self.queue,['qobuz:44','221'])
        self.assertEqual(self.calls,['stop','save'])

    def test_real_delete_branch_when_tm_active_preserves_transport(self):
        with self.coord._lock:
            t=self.coord._begin(Origin.TIME_MACHINE,'local:same','tm:x')
        result=self.run_get('/tidal/queue/remove/','/tidal/queue/remove/0')
        self.assertFalse(result['stopped'])
        self.assertEqual(self.calls,['save'])
        self.assertTrue(self.coord.is_current(t))

    def test_real_clear_branch_unbound_preserves_legacy_order(self):
        result=self.run_get('self.path == \'/tidal/queue/clear\'','/tidal/queue/clear')
        self.assertEqual(result['result'],'ok')
        self.assertEqual(self.calls,['tidal-invalidate','qobuz-invalidate','eos-disarm','player-stop','dac-release','status-reset','save'])
        self.assertEqual(self.queue,[])

    def test_real_clear_branch_tm_active_preserves_transport(self):
        with self.coord._lock:
            t=self.coord._begin(Origin.TIME_MACHINE,'qobuz:44','tm:x')
        result=self.run_get('self.path == \'/tidal/queue/clear\'','/tidal/queue/clear')
        self.assertEqual(result['result'],'ok')
        self.assertEqual(self.calls,['save'])
        self.assertEqual(self.queue,[])
        self.assertTrue(self.coord.is_current(t))

    def test_real_clear_branch_normal_active_invalidates_generation(self):
        old=self.coord.begin_normal('local:same')
        self.run_get('self.path == \'/tidal/queue/clear\'','/tidal/queue/clear')
        self.assertFalse(self.coord.is_current(old))
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')

if __name__=='__main__':unittest.main()
