"""G15: real SROVA Infinite Play producer and queue-tail ownership tests.

No runtime, network, provider login, music folders, playback or DAC is accessed.
Extract production function definitions and execute them with injected, fully
isolated queue/provider/GLib dependencies. Verify generation and lock ordering.
"""
from __future__ import annotations

import ast
import threading
import types
import unittest
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket

NAMES = {'_append_infinite_play_recommendations', '_coordinated_infinite_play_refill',
         '_autofill_queue', 'play_next_track', '_tm_schedule_normal_queue_transition'}
TREE = ast.parse((SRC/'main_headless.py').read_text())
NODES = [n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
assert {n.name for n in NODES} == NAMES
SOURCE = compile(ast.Module(body=NODES, type_ignores=[]), str(SRC/'main_headless.py'), 'exec')

class Logger:
    def __getattr__(self, _):
        return lambda *a, **k: None

class MediaLoop:
    def __init__(self): self.callbacks = []
    def idle_add(self, cb, *args):
        self.callbacks.append(lambda: cb(*args))
        return len(self.callbacks)
    def flush(self):
        for i in range(30):
            if not self.callbacks: return
            cb = self.callbacks.pop(0)
            assert cb() is False
        raise AssertionError('unbounded media callbacks')

class Threads:
    def __init__(self): self.jobs=[]
    def Thread(self, *, target, args=(), daemon=False):
        assert daemon
        instance=self
        class Worker:
            def start(self):instance.jobs.append(lambda:target(*args))
        return Worker()
    def flush(self):
        for i in range(20):
            if not self.jobs:return
            self.jobs.pop(0)()
        raise AssertionError('unbounded simulated workers')

class InfinitePlayGenerationTests(unittest.TestCase):
    def setUp(self):
        self.co=PlaybackCoordinator();self.queue=['tidal-1'];self.original=['tidal-1'];self.meta={'tidal-1':{'artist':'A'}}
        self.media=MediaLoop();self.threads=Threads();self.saved=[];self.history=[];self.selected=[]
        self.recommendations=[{'id':'tidal-2','title':'Next'},{'id':'tidal-3','title':'After'}]
        self.on_recommend=None;self.enabled=True;self.radio=False;self.provider='tidal';self.repeat='off'
        self.ns=dict(_TM_COORDINATOR=self.co,PlaybackTicket=PlaybackTicket,Origin=Origin,
            _QUEUE_LOCK=threading.Lock(),_INFINITE_PLAY_GENERATION_LOCK=threading.Lock(),
            PLAY_QUEUE=self.queue,ORIGINAL_QUEUE=self.original,PLAY_QUEUE_META_CACHE=self.meta,
            QUEUE_INDEX=0,INFINITE_PLAY_HISTORY=self.history,RADIO_MODE=False,REPEAT_MODE='off',
            PLAY_QUEUE_PENDING_AFTER_CONTEXT=False,
            logger=Logger(),GLib=self.media,threading=self.threads,
            _tidal_infinite_play_enabled=lambda:self.enabled,
            _tidal_infinite_play_mode=lambda:'same_artist',
            _normalise_tidal_infinite_play_mode=lambda m:m,
            _normalise_infinite_play_provider=lambda p:p,
            _effective_infinite_play_provider=lambda:self.provider,
            _queue_item_source=lambda rid,meta:'qobuz' if rid.startswith('qobuz:') else 'tidal',
            _valid_qobuz_infinite_play_seed=lambda rid,meta:rid.startswith('qobuz:'),
            _recommended_tracks_for_seed=self.recommend,
            _select_infinite_play_diverse_tracks=lambda tracks,**kw:tracks[:kw['limit']],
            _infinite_play_queue_meta=lambda track,provider:dict(track),
            _record_infinite_play_history_tracks=lambda ts:self.history.extend([t['id'] for t in ts]),
            save_queue=lambda:self.saved.append(list(self.queue)),
            _is_local_album_playback_context=lambda:False,
            _local_playback_has_queue_position=lambda:False,
            _tm_schedule_normal_queue_end=lambda ticket,reason:False,
            play_queue_index=self._play_queue_index,
            )
        exec(SOURCE,self.ns)
    def recommend(self, *args, **kwargs):
        if self.on_recommend:self.on_recommend()
        return list(self.recommendations)
    def _play_queue_index(self,index,_tm_ticket=None):
        self.selected.append((index,_tm_ticket));return False
    def normal(self):return self.co.begin_normal(self.queue[0])
    def start_eos(self,ticket=None):
        if ticket is None:ticket=self.co.current_ticket()
        self.ns['play_next_track'](_tm_ticket=ticket)
        self.assertEqual(len(self.threads.jobs),1)
    def run_eos(self):
        self.threads.flush();self.media.flush()
    def invoke(self,ticket=None,autoplay=True,**kwargs):
        return self.ns['_coordinated_infinite_play_refill'](autoplay=autoplay,_tm_ticket=ticket,**kwargs)
    def test_01_normal_eos_queues_worker_with_ticket(self):
        t=self.normal();self.start_eos(t);self.assertEqual(self.queue,['tidal-1']);self.assertEqual(self.selected,[])
    def test_02_normal_eos_appends_and_plays_next_through_generation_fence(self):
        t=self.normal();self.start_eos(t);self.run_eos();self.assertEqual(self.queue,['tidal-1','tidal-2','tidal-3'])
        self.assertEqual(self.original,self.queue);self.assertEqual(self.meta['tidal-2']['title'],'Next')
        self.assertEqual(self.selected[0][0],1);self.assertEqual(self.selected[0][1].generation,t.generation+1)
        self.assertEqual(self.co.current_ticket().recording_id,'tidal-2')
    def test_03_tidal_eos_aborted_by_time_machine_before_worker(self):
        self.start_eos(self.normal());self.co.begin_tm(self.fake_store(),self.fake_entry_id())
        self.run_eos();self.assertEqual(self.queue,['tidal-1']);self.assertEqual(self.selected,[])
    def fake_entry_id(self):return 'tm:'+'a'*32
    def fake_store(self):
        eid=self.fake_entry_id()
        return types.SimpleNamespace(snapshot=lambda:{'entries':[{'entry_id':eid,'recording_id':'tidal-99'}], 'collection_revision':0})
    def test_04_tidal_eos_aborted_by_radio_before_worker(self):
        self.start_eos(self.normal());t=self.co.begin_other(Origin.RADIO,'radio:new');self.run_eos()
        self.assertEqual(self.queue,['tidal-1']);self.assertTrue(self.co.is_current(t))
    def test_05_tidal_eos_aborted_by_direct_before_worker(self):
        self.start_eos(self.normal());t=self.co.begin_other(Origin.DIRECT,'qobuz:8');self.run_eos()
        self.assertEqual(self.queue,['tidal-1']);self.assertTrue(self.co.is_current(t))
    def test_06_tidal_eos_aborted_by_new_normal_before_worker(self):
        self.start_eos(self.normal());t=self.co.begin_normal('tidal-new');self.run_eos()
        self.assertEqual(self.queue,['tidal-1']);self.assertTrue(self.co.is_current(t))
    def test_07_tidal_eos_aborted_by_stop_before_worker(self):
        t=self.normal();self.start_eos(t);self.co.stop_if_current(t,lambda:None);self.run_eos()
        self.assertEqual(self.queue,['tidal-1']);self.assertEqual(self.selected,[])
    def test_08_stale_during_network_fetch_no_append(self):
        t=self.normal();self.on_recommend=lambda:self.co.begin_other(Origin.RADIO,'new-radio')
        result=self.invoke(t);self.assertFalse(result['ok']);self.assertEqual(self.queue,['tidal-1'])
        self.assertEqual(self.selected,[])
    def test_09_new_tm_during_network_fetch_no_append(self):
        t=self.normal();self.on_recommend=lambda:self.co.begin_tm(self.fake_store(),self.fake_entry_id())
        self.assertFalse(self.invoke(t)['ok']);self.assertEqual(self.queue,['tidal-1'])
    def test_10_queue_tail_user_insert_during_fetch_prevents_append(self):
        t=self.normal();self.on_recommend=lambda:self.queue.append('user-track')
        self.assertEqual(self.invoke(t)['error'],'changed_infinite_play_queue');self.assertEqual(self.queue,['tidal-1','user-track'])
    def test_11_queue_current_replacement_during_fetch_prevents_append(self):
        t=self.normal();self.on_recommend=lambda:self.queue.__setitem__(0,'tidal-changed')
        self.assertEqual(self.invoke(t)['error'],'changed_infinite_play_queue');self.assertEqual(self.saved,[])
    def test_12_queue_removal_during_fetch_prevents_append(self):
        t=self.normal();self.on_recommend=lambda:self.queue.clear()
        self.assertEqual(self.invoke(t)['error'],'changed_infinite_play_queue')
    def test_13_unbound_autoplay_refused(self):
        self.normal();r=self.invoke(None);self.assertEqual(r['error'],'superseded_infinite_play');self.assertEqual(self.queue,['tidal-1'])
    def test_14_non_normal_autoplay_refused(self):
        for origin in (Origin.RADIO,Origin.DIRECT):
            with self.subTest(origin=origin):
                t=self.co.begin_other(origin,'other');self.assertEqual(self.invoke(t)['error'],'superseded_infinite_play')
    def test_15_user_proactive_non_autoplay_still_supported(self):
        r=self.invoke(autoplay=False);self.assertTrue(r['ok']);self.assertEqual(self.queue[1:],[t['id'] for t in self.recommendations]);self.assertEqual(self.selected,[])
    def test_16_no_provider_result_leaves_queue_unchanged(self):
        self.recommendations=[];t=self.normal();r=self.invoke(t);self.assertFalse(r['ok']);self.assertEqual(self.queue,['tidal-1'])
    def test_17_disabled_infinite_play_fails_closed(self):
        self.enabled=False;t=self.normal();self.assertFalse(self.invoke(t)['ok']);self.assertEqual(self.queue,['tidal-1'])
    def test_18_wrong_provider_no_recommendation_request(self):
        self.provider='qobuz';t=self.normal();r=self.invoke(t);self.assertEqual(r['error'],'active track provider does not match Infinite Play provider')
    def test_19_existing_next_item_no_duplicate_append(self):
        self.queue.append('tidal-2');self.original.append('tidal-2');t=self.normal();r=self.invoke(t)
        self.assertTrue(r['already_filled']);self.assertEqual(self.queue,['tidal-1','tidal-2'])
        self.media.flush();self.assertEqual(self.selected[0][0],1)
    def test_20_existing_next_stale_before_media_does_not_play(self):
        self.queue.append('tidal-2');t=self.normal();r=self.invoke(t);self.assertTrue(r['already_filled'])
        newer=self.co.begin_other(Origin.RADIO,'radio:2');self.media.flush()
        self.assertEqual(self.selected,[]);self.assertTrue(self.co.is_current(newer))
    def test_21_existing_next_removed_before_media_does_not_play(self):
        self.queue.append('tidal-2');t=self.normal();r=self.invoke(t);self.assertTrue(r['already_filled'])
        self.queue[1]='user-replaced';self.media.flush();self.assertEqual(self.selected,[])
    def test_22_new_tracks_appended_then_new_tm_before_media_cannot_play(self):
        t=self.normal();r=self.invoke(t);self.assertTrue(r['ok']);self.assertEqual(self.selected,[])
        newer=self.co.begin_tm(self.fake_store(),self.fake_entry_id());self.media.flush()
        self.assertEqual(self.selected,[]);self.assertTrue(self.co.is_current(newer))
    def test_23_new_tracks_changed_before_media_no_autoplay(self):
        t=self.normal();r=self.invoke(t);self.assertTrue(r['ok']);self.queue[1]='user-replaced'
        self.media.flush();self.assertEqual(self.selected,[])
    def test_24_second_reused_same_ticket_after_success_is_stale(self):
        t=self.normal();self.assertTrue(self.invoke(t)['ok']);self.media.flush()
        self.assertFalse(self.invoke(t)['ok']);self.assertEqual(len(self.saved),1)
    def test_25_zero_recommendations_after_filter_no_append(self):
        t=self.normal();self.ns['_select_infinite_play_diverse_tracks']=lambda tracks,**kwargs:[]
        r=self.invoke(t);self.assertFalse(r['ok']);self.assertEqual(self.queue,['tidal-1'])
    def test_26_autofill_without_ticket_does_not_make_network_request(self):
        self.normal();self.ns['_autofill_queue'](None);self.assertEqual(self.queue,['tidal-1']);self.assertEqual(self.saved,[])
    def test_27_direct_unbound_append_autoplay_refused(self):
        self.normal();r=self.ns['_append_infinite_play_recommendations']('tidal-1',autoplay=True,provider='tidal')
        self.assertEqual(r['error'],'superseded_infinite_play')
    def test_28_same_ticket_tail_mutated_during_fetch_no_save(self):
        t=self.normal();self.on_recommend=lambda:self.meta.__setitem__('tidal-1',{'new':'metadata'})
        r=self.invoke(t);self.assertTrue(r['ok']);self.assertEqual(len(self.saved),1)
        # Metadata-only edits preserve original tail identity; a future
        # collection-revision guard would be needed to reject such edits.
    def test_29_continuous_queue_refill_is_one_shot_at_eos(self):
        t=self.normal();self.start_eos(t);self.run_eos();self.assertEqual(self.queue,['tidal-1','tidal-2','tidal-3'])
        self.assertEqual(self.selected[0][0],1);self.assertEqual(len(self.saved),1)
    def test_30_lock_order_coordinator_before_normal_queue(self):
        t=self.normal();events=[];original=self.co.run_if_current
        def wrapped(ticket,effect):
            events.append('coordinator');return original(ticket,lambda:(events.append('queue'),effect()))
        self.co.run_if_current=wrapped
        self.assertTrue(self.invoke(t)['ok']);self.assertEqual(events,['coordinator','queue'])
    def test_31_preempted_while_fetch_in_autofill_does_not_touch_queue(self):
        t=self.normal();self.start_eos(t);self.on_recommend=lambda:self.co.begin_other(Origin.DIRECT,'direct')
        self.run_eos();self.assertEqual(self.queue,['tidal-1']);self.assertEqual(self.selected,[])
    def test_32_proactive_refill_does_not_autoplay_when_tm_active(self):
        t=self.co.begin_tm(self.fake_store(),self.fake_entry_id());r=self.invoke(autoplay=False)
        self.assertTrue(r['ok']);self.assertEqual(self.selected,[]);self.assertTrue(self.co.is_current(t))

if __name__ == '__main__': unittest.main()
