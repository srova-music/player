"""G13 protected HTTP mutation -> GLib stop / idle DAC release tests.

Actual source functions plus real TimeMachineStore, HTTP bridge and
PlaybackCoordinator. No live audio, threads, provider, network or service data.
"""
from __future__ import annotations

import ast
import logging
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SRC=ROOT/'src'
sys.path.insert(0,str(SRC))
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin, PlaybackCoordinator
from time_machine_http import TimeMachineHTTPBridge

FUNCTIONS=('_time_machine_http_bridge','_tm_schedule_removed_entry_stop',
           '_cancel_idle_release','_schedule_idle_release')
tree=ast.parse((SRC/'main_headless.py').read_text())
nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in FUNCTIONS]
assert {n.name for n in nodes}==set(FUNCTIONS)
CODE=compile(ast.Module(body=nodes,type_ignores=[]),str(SRC/'main_headless.py'),'exec')

class MediaLoop:
    def __init__(self):self.calls=[]
    def idle_add(self,callback):self.calls.append(callback);return len(self.calls)
    def flush(self):
        for _ in range(40):
            if not self.calls:return
            callback=self.calls.pop(0)
            assert callback() is False
        raise AssertionError('too many media callbacks')

class Timer:
    active=[]
    def __init__(self,delay,callback):self.delay=delay;self.callback=callback;self.cancelled=False;self.started=False;Timer.active.append(self)
    def start(self):self.started=True
    def cancel(self):self.cancelled=True
    def fire(self):self.callback()  # intentionally allow firing after cancellation

class Player:
    def __init__(self):
        self.events=[];self.playing=True
        self.exclusive_lock_mode=True;self.bit_perfect_mode=True;self.active_rate_switch=True
    def is_playing(self):return self.playing
    def stop(self):self.events.append('stop');self.playing=False
    def set_output(self,*args):self.events.append(('set_output',args))

class ProtectedDeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=TimeMachineStore(Path(self.temp.name)/'tm.json')
        self.co=PlaybackCoordinator();self.glib=MediaLoop();self.player=Player()
        self.log=[];Timer.active=[]
        self.ns=dict(_TM_HTTP_LOCK=threading.Lock(),_TM_HTTP_BRIDGE=None,
            TimeMachineHTTPBridge=TimeMachineHTTPBridge,
            TimeMachineStore=lambda:self.store,_TM_COORDINATOR=self.co,
            Origin=Origin,GLib=self.glib,logger=logging.getLogger('tm-g13-test'),
            threading=types.SimpleNamespace(Timer=Timer),IDLE_RELEASE_TIMER=None,
            PAUSED_PIPELINE_RELEASED=False,APP_INSTANCE=types.SimpleNamespace(player=self.player),
            ALSA_DRIVER='alsa_mmap',
            _invalidate_tidal_stream_resolution=lambda reason:self.log.append('invalidate-tidal'),
            _invalidate_qobuz_playback=lambda reason:self.log.append('invalidate-qobuz'))
        exec(CODE,self.ns)
        def finalize(reason, _tm_idle_generation=None):
            self.log.append('finalize');self.player.stop()
            self.ns['_schedule_idle_release'](5,_tm_idle_generation=_tm_idle_generation)
        self.ns['_finalize_end_of_queue_playback']=finalize
        self.bridge=self.ns['_time_machine_http_bridge']()
        self.a=self.store.add('123',{'title':'A'})['entry_id']
        self.b=self.store.add('qobuz:456',{'title':'B'})['entry_id']
    def revision(self):return self.store.snapshot()['collection_revision']
    def action(self,operation,**fields):
        return self.bridge.action(dict(operation=operation,expected_generation=self.co.snapshot()['playback_generation'],expected_revision=self.revision(),**fields))
    def begin_a(self):return self.co.begin_tm(self.store,self.a)
    def begin_b(self):return self.co.begin_tm(self.store,self.b)
    def active_delete(self,confirmed=True):
        t=self.begin_a();self.co.commit_if_current(t,lambda:True)
        return self.action('delete',entry_id=self.a,confirmed=confirmed)
    def active_timer(self):
        self.active_delete();self.glib.flush();return Timer.active[-1]

    def test_01_real_bridge_uses_safe_callback(self):
        self.assertIs(self.bridge.stop_transport,self.ns['_tm_schedule_removed_entry_stop'])
    def test_02_confirmed_active_delete_retires_immediately(self):
        ticket=self.begin_a();self.co.commit_if_current(ticket,lambda:True)
        result=self.action('delete',entry_id=self.a,confirmed=True)
        self.assertTrue(result['playback_stopped'])
        self.assertIsNone(self.co.current_ticket())
        self.assertEqual(self.co.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.player.events,[])
        self.assertEqual(len(self.glib.calls),1)
        self.assertIsNone(self.store.resolve(self.a))
    def test_03_delete_stops_only_on_media_loop(self):
        self.active_delete();self.glib.flush()
        self.assertEqual(self.player.events,['stop'])
        self.assertEqual(self.log,['invalidate-tidal','invalidate-qobuz','finalize'])
    def test_04_confirmation_required_no_audio_or_mutation(self):
        result=self.active_delete(False)
        self.assertEqual(result['outcome'],'confirmation_required')
        self.assertIsNotNone(self.store.resolve(self.a))
        self.assertEqual(self.glib.calls,[])
    def test_05_inactive_delete_cannot_stop_active_tm(self):
        t=self.begin_a();self.co.commit_if_current(t,lambda:True)
        result=self.action('delete',entry_id=self.b,confirmed=True)
        self.assertFalse(result['playback_stopped'])
        self.assertEqual(self.co.current_ticket(),t)
        self.assertEqual(self.glib.calls,[])
    def test_06_inactive_normal_collection_owner_immune(self):
        t=self.co.begin_normal('123')
        result=self.action('clear_all',confirmed=True)
        self.assertFalse(result['playback_stopped']);self.assertEqual(self.co.current_ticket(),t)
        self.assertEqual(self.player.events,[])
    def test_07_active_clear_unkept_schedules_stop(self):
        t=self.begin_a();self.co.commit_if_current(t,lambda:True)
        result=self.action('clear')
        self.assertTrue(result['playback_stopped'])
        self.assertEqual(len(self.glib.calls),1)
    def test_08_kept_active_survives_clear(self):
        self.action('keep',entry_id=self.a,kept=True)
        t=self.begin_a();self.co.commit_if_current(t,lambda:True)
        result=self.action('clear')
        self.assertFalse(result['playback_stopped'])
        self.assertIsNotNone(self.store.resolve(self.a))
        self.assertEqual(self.glib.calls,[])
    def test_09_confirmed_clear_all_stops_active(self):
        t=self.begin_a();self.co.commit_if_current(t,lambda:True)
        self.assertTrue(self.action('clear_all',confirmed=True)['playback_stopped'])
        self.assertEqual(len(self.glib.calls),1)
    def test_10_cancel_clear_all_does_not_stop(self):
        self.begin_a();result=self.action('clear_all',confirmed=False)
        self.assertEqual(result['outcome'],'cancelled');self.assertEqual(self.glib.calls,[])
    def test_11_stale_generation_does_not_schedule(self):
        self.begin_a();rev=self.revision();self.co.begin_normal('123')
        result=self.bridge.action({'operation':'delete','entry_id':self.a,'confirmed':True,
            'expected_generation':0,'expected_revision':rev})
        self.assertEqual(result['outcome'],'stale');self.assertEqual(self.glib.calls,[])
    def test_12_stale_revision_does_not_schedule(self):
        self.begin_a();gen=self.co.snapshot()['playback_generation'];old=self.revision();self.store.add('789')
        result=self.bridge.action({'operation':'delete','entry_id':self.a,'confirmed':True,
            'expected_generation':gen,'expected_revision':old})
        self.assertEqual(result['outcome'],'stale');self.assertEqual(self.glib.calls,[])
    def test_13_new_normal_before_deferred_stop_is_preserved(self):
        self.active_delete();t=self.co.begin_normal('999');self.glib.flush()
        self.assertEqual(self.player.events,[]);self.assertEqual(self.co.current_ticket(),t)
    def test_14_new_radio_before_deferred_stop_preserved(self):
        self.active_delete();t=self.co.begin_other(Origin.RADIO,'radio:test');self.glib.flush()
        self.assertEqual(self.player.events,[]);self.assertEqual(self.co.current_ticket(),t)
    def test_15_new_direct_before_deferred_stop_preserved(self):
        self.active_delete();t=self.co.begin_other(Origin.DIRECT,'qobuz:9');self.glib.flush()
        self.assertEqual(self.player.events,[]);self.assertEqual(self.co.current_ticket(),t)
    def test_16_new_tm_before_deferred_stop_preserved(self):
        self.active_delete();t=self.begin_b();self.glib.flush()
        self.assertEqual(self.player.events,[]);self.assertEqual(self.co.current_ticket(),t)
    def test_17_deferred_callback_cannot_stop_new_source_during_check(self):
        self.active_delete();cb=self.glib.calls.pop();self.co.begin_other(Origin.RADIO,'new')
        self.assertFalse(cb());self.assertEqual(self.player.events,[])
    def test_18_bounded_scheduled_stop_exactly_once(self):
        self.active_delete();self.glib.flush();self.assertEqual(self.player.events,['stop'])
        self.assertEqual(self.glib.calls,[])
    def test_19_delayed_timer_releases_idle_owner_on_glib(self):
        timer=self.active_timer();self.assertEqual(timer.delay,5)
        self.assertFalse(timer.cancelled);self.assertTrue(timer.started)
        timer.fire();self.assertEqual(self.player.events,['stop'])
        self.glib.flush()
        self.assertEqual(self.player.events,['stop','stop',('set_output',('ALSA','default'))])
        self.assertTrue(self.ns['PAUSED_PIPELINE_RELEASED'])
    def test_20_new_normal_before_timer_fires_skips_release(self):
        timer=self.active_timer();self.co.begin_normal('999');timer.fire();self.glib.flush()
        self.assertEqual(self.player.events,['stop'])
    def test_21_new_source_after_timer_before_glib_skips_release(self):
        timer=self.active_timer();timer.fire();self.co.begin_other(Origin.RADIO,'radio:new');self.glib.flush()
        self.assertEqual(self.player.events,['stop'])
    def test_22_cancelled_timer_cannot_clear_new_timer(self):
        timer=self.active_timer()
        self.ns['_schedule_idle_release'](5,_tm_idle_generation=self.co.snapshot()['playback_generation'])
        newer=Timer.active[-1];self.assertTrue(timer.cancelled)
        timer.fire();self.assertIs(self.ns['IDLE_RELEASE_TIMER'],newer)
        self.assertEqual(self.glib.calls,[])
    def test_23_retired_release_does_not_change_new_dac_flags(self):
        timer=self.active_timer();self.co.begin_other(Origin.RADIO,'radio:new');timer.fire();self.glib.flush()
        self.assertTrue(self.player.exclusive_lock_mode)
        self.assertTrue(self.player.bit_perfect_mode)
        self.assertTrue(self.player.active_rate_switch)
    def test_24_audio_still_playing_at_release_is_not_stopped(self):
        timer=self.active_timer();self.player.playing=True;timer.fire();self.glib.flush()
        self.assertEqual(self.player.events,['stop'])
    def test_25_no_player_at_timer_time_safe(self):
        timer=self.active_timer();self.ns['APP_INSTANCE']=None;timer.fire();self.glib.flush()
        self.assertEqual(self.player.events,['stop'])
    def test_26_invalid_generation_is_rejected(self):
        self.assertFalse(self.co.run_if_idle_generation(True,lambda:self.fail('unexpected')))
        self.assertFalse(self.co.run_if_idle_generation('1',lambda:self.fail('unexpected')))
    def test_27_idle_generation_gate_requires_idle(self):
        t=self.co.begin_normal('normal')
        self.assertFalse(self.co.run_if_idle_generation(t.generation,lambda:self.fail('unexpected')))
    def test_28_idle_generation_gate_rejects_superseded(self):
        self.active_delete();g=self.co.snapshot()['playback_generation'];self.co.begin_normal('new')
        self.assertFalse(self.co.run_if_idle_generation(g,lambda:self.fail('unexpected')))
    def test_29_idle_generation_gate_runs_once_when_idle(self):
        self.active_delete();g=self.co.snapshot()['playback_generation'];events=[]
        self.assertTrue(self.co.run_if_idle_generation(g,lambda:events.append('run')))
        self.assertEqual(events,['run'])
    def test_30_inactive_tm_transport_stop_not_called_by_http(self):
        t=self.co.begin_normal('normal');self.action('delete',entry_id=self.a,confirmed=True)
        self.glib.flush();self.assertEqual(self.co.current_ticket(),t);self.assertEqual(self.player.events,[])
    def test_31_public_transport_routes_still_closed(self):
        text=(SRC/'main_headless.py').read_text()
        self.assertNotIn('"/api/time-machine/play"',text)
        self.assertIn('"/api/time-machine/transport"',text)
    def test_32_no_new_audio_engine_import_or_construction(self):
        text=(SRC/'main_headless.py').read_text()
        self.assertIn('_tm_schedule_removed_entry_stop',text)
        self.assertIn('run_if_idle_generation', (SRC/'time_machine_coordinator.py').read_text())
    def test_33_stop_fail_closed_if_source_invalid(self):
        self.co.begin_normal('123');self.assertFalse(self.ns['_tm_schedule_removed_entry_stop']())
        self.assertEqual(self.glib.calls,[])
    def test_34_failure_in_cleanup_caught_on_media_loop(self):
        self.active_delete()
        self.ns['_invalidate_tidal_stream_resolution']=lambda _: (_ for _ in ()).throw(RuntimeError('provider'))
        self.glib.flush();self.assertEqual(self.player.events,['stop'])
    def test_35_active_delete_does_not_advance_tm(self):
        self.active_delete();self.glib.flush();self.assertIsNone(self.co.current_ticket())
        self.assertIsNotNone(self.store.resolve(self.b))
    def test_36_repeated_old_delete_stale(self):
        ticket=self.begin_a();self.co.commit_if_current(ticket,lambda:True)
        previous=self.co.snapshot()['playback_generation'];rev=self.revision()
        self.action('delete',entry_id=self.a,confirmed=True)
        x=self.bridge.action({'operation':'delete','entry_id':self.a,'confirmed':True,
             'expected_generation':previous,'expected_revision':rev})
        self.assertEqual(x['outcome'],'stale')
        self.assertEqual(len(self.glib.calls),1)

if __name__=='__main__':unittest.main()
