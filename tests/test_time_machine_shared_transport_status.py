"""G11 actual backend-function tests for private TM transport and status.

No server, provider, DAC or service-default storage. All TimeMachineStore I/O
occurs below TemporaryDirectory. This is not physical playback acceptance.
"""
from __future__ import annotations

import ast
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SRC=ROOT/'src'
sys.path.insert(0,str(SRC))
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket
from time_machine_transport import TimeMachineTransportPlanner


def code_of(*names):
    module=ast.parse((SRC/'main_headless.py').read_text())
    nodes=[n for n in module.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert len(nodes)==len(names),(names,[n.name for n in nodes])
    return compile(ast.Module(body=nodes,type_ignores=[]),str(SRC/'main_headless.py'),'exec')

PRIVATE=code_of('_tm_schedule_transport_advance','_tm_schedule_transport_stop',
                 '_tm_authoritative_status_context','_status_playback_context',
                 '_tidal_next_payload','_tidal_prev_payload',
                 '_tidal_pause_payload','_tidal_resume_payload','_tidal_seek_payload')

class DummyPlayer:
    def __init__(self):
        self.playing=False
        self.stopped=0
        self.starts=[]
    def is_playing(self):return self.playing
    def stop(self):self.stopped+=1;self.playing=False

class GLibQueue:
    def __init__(self):self.callbacks=[]
    def idle_add(self,cb):self.callbacks.append(cb);return len(self.callbacks)
    def flush(self):
        for _ in range(30):
            if not self.callbacks:return
            cb=self.callbacks.pop(0)
            assert cb() is False
        raise AssertionError('unbounded scheduled callbacks')

class SharedTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=TimeMachineStore(Path(self.temp.name)/'tm.json')
        self.co=PlaybackCoordinator();self.player=DummyPlayer();self.glib=GLibQueue()
        self.requests=[]
        self.pending=set()
        self.stops=[]
        def request(req,commit):
            self.requests.append((req,commit))
            if req.recording_id in self.pending:return 'pending'
            return 'playing' if commit(req.ticket,lambda:self.play(req)) else 'unavailable'
        def stop():self.stops.append('stop');self.player.stop()
        self.plan=TimeMachineTransportPlanner(self.store,self.co,request,stop)
        self.ns=dict(PlaybackTicket=PlaybackTicket,Origin=Origin,
            _TM_COORDINATOR=self.co,_TM_TRANSPORT_PLANNER=self.plan,
            _time_machine_transport_planner=lambda:self.plan,
            GLib=self.glib,logger=logging.getLogger(__name__),
            LOCAL_PLAYBACK_CONTEXT={},CURRENT_CONTEXT={},
            _is_local_playback_context=lambda:False,
            _queue_current_snapshot=lambda:('123',{'title':'NORMAL QUEUE MUST NOT WIN'}),
            _queue_item_source=lambda *a:'tidal',RADIO_MODE=False,CURRENT_RADIO=None,
            _qobuz_playback_is_active=lambda:False)
        exec(PRIVATE,self.ns)
        self.entries={}
        for name,rid in [('local','local:'+'1'*32),('tidal','123'),('qobuz','qobuz:456')]:
            self.entries[name]=self.store.add(rid,{'title':name+' original','artist':name+' artist',
                'album':'TM album','cover':'cover','duration':150})['entry_id']
    def play(self,req):
        self.player.starts.append((req.entry_id,req.recording_id))
        self.player.playing=True
        return True
    def select(self,name):return self.plan.select(self.entries[name])
    def ticket(self):return self.co.current_ticket()
    def stat(self):return self.ns['_status_playback_context'](self.player)
    def advance(self,delta):return self.ns['_tm_schedule_transport_advance'](self.ticket(),delta)
    def test_01_private_TM_play_remains_disabled(self):
        source=(SRC/'main_headless.py').read_text()
        self.assertNotIn('"/api/time-machine/play"',source)
        self.assertIn('"/api/time-machine/transport"',source)
    def test_02_committed_generation_present(self):
        self.select('local'); snap=self.plan.snapshot()
        self.assertEqual(snap['pending_generation'],snap['committed_generation'])
        self.assertEqual(snap['committed_generation'],self.ticket().generation)
    def test_03_pending_generation_not_committed(self):
        self.pending.add('123');self.select('tidal')
        self.assertIsNone(self.plan.snapshot()['committed_generation'])
    def test_04_pending_status_not_fake_playing(self):
        self.pending.add('123');self.select('tidal')
        status=self.stat()
        self.assertEqual(status['playback_state'],'loading')
        self.assertFalse(status['current_track_valid'])
        self.assertEqual(status['source'],'tidal')
        self.assertEqual(status['context']['context_type'],'time_machine')
    def test_05_pending_old_audio_playing_still_not_claimed(self):
        self.player.playing=True;self.pending.add('123');self.select('tidal')
        self.assertFalse(self.stat()['current_track_valid'])
    def test_06_committed_local_uses_original_not_queue(self):
        self.select('local'); s=self.stat()
        self.assertTrue(s['current_track_valid']);self.assertEqual(s['source'],'local')
        self.assertEqual(s['current_track_id'],'local:'+'1'*32)
        self.assertEqual(s['context']['title'],'local original')
        self.assertEqual(s['context']['context_id'],self.entries['local'])
    def test_07_committed_tidal(self):
        self.select('tidal');self.assertEqual(self.stat()['source'],'tidal')
    def test_08_committed_qobuz(self):
        self.select('qobuz');self.assertEqual(self.stat()['source'],'qobuz')
    def test_09_committed_paused_status(self):
        self.select('qobuz');self.player.playing=False
        self.assertEqual(self.stat()['playback_state'],'paused')
    def test_10_real_matching_context_beats_persisted_meta(self):
        self.select('tidal');self.ns['CURRENT_CONTEXT']={
            'track_id':'123','context_id':self.entries['tidal'],
            'context_type':'time_machine','title':'Resolved Tidal',
            'artist':'Resolved Artist','duration':177}
        s=self.stat();self.assertEqual(s['context']['title'],'Resolved Tidal')
        self.assertEqual(s['context']['duration'],177)
    def test_11_inactive_normal_context_not_accepted(self):
        self.select('tidal');self.ns['CURRENT_CONTEXT']={
            'track_id':'123','context_id':'queue','context_type':'normal',
            'title':'Wrong inactive normal'}
        self.assertEqual(self.stat()['context']['title'],'tidal original')
    def test_12_local_context_stored_metadata_fallback(self):
        self.select('local');self.ns['_is_local_playback_context']=lambda:True
        self.ns['LOCAL_PLAYBACK_CONTEXT']={'track_id':'local:'+'1'*32,
            'context_id':self.entries['local'],'context_type':'time_machine',
            'title':'Local FLAC'}
        self.assertEqual(self.stat()['context']['title'],'Local FLAC')
    def test_13_no_TM_does_not_eagerly_open_store(self):
        self.co.begin_other(Origin.RADIO,'radio:test')
        self.ns['_TM_TRANSPORT_PLANNER']=None
        self.assertIsNone(self.ns['_tm_authoritative_status_context'](self.player))
    def test_14_private_TM_without_planner_fails_closed(self):
        self.select('local');self.ns['_TM_TRANSPORT_PLANNER']=None
        self.assertFalse(self.stat()['current_track_valid'])
    def test_15_snapshot_mismatch_fails_closed(self):
        self.select('local');self.ns['_TM_TRANSPORT_PLANNER']=types.SimpleNamespace(
            snapshot=lambda:{'pending_generation':0,'committed_generation':0,
                             'playback_generation':0},store=self.store)
        self.assertFalse(self.stat()['current_track_valid'])
    def test_16_missing_source_record_cannot_claim_playing(self):
        self.select('local')
        self.ns['_TM_TRANSPORT_PLANNER']=types.SimpleNamespace(
            snapshot=self.plan.snapshot,store=types.SimpleNamespace(resolve=lambda eid:None))
        self.assertFalse(self.stat()['current_track_valid'])
    def test_17_store_exception_fails_closed(self):
        self.select('local')
        self.ns['_TM_TRANSPORT_PLANNER']=types.SimpleNamespace(
            snapshot=self.plan.snapshot,store=types.SimpleNamespace(
                resolve=lambda eid:(_ for _ in ()).throw(OSError('io'))))
        self.assertFalse(self.stat()['current_track_valid'])
    def test_18_next_schedules_without_preempting_request(self):
        self.select('local');old=self.ticket();res=self.advance(1)
        self.assertEqual(res['result'],'next');self.assertTrue(res['scheduled'])
        self.assertEqual(self.ticket(),old);self.assertEqual(len(self.glib.callbacks),1)
        self.glib.flush();self.assertNotEqual(self.ticket(),old)
        self.assertEqual(self.ticket().origin,Origin.TIME_MACHINE)
        self.assertEqual(self.ticket().entry_id,self.entries['qobuz'])
    def test_19_prev_wraps_in_tm_collection(self):
        self.select('local');res=self.advance(-1)
        self.assertEqual(res['result'],'prev');self.glib.flush()
        self.assertEqual(self.ticket().entry_id,self.entries['tidal'])
    def test_20_stale_next_after_other_source_no_preemption(self):
        self.select('tidal');self.advance(1);self.co.begin_other(Origin.RADIO,'station')
        self.glib.flush();self.assertEqual(self.ticket().origin,Origin.RADIO)
    def test_21_stale_prev_after_new_tm_selection(self):
        self.select('tidal');self.advance(-1);self.select('qobuz')
        t=self.ticket();self.glib.flush();self.assertEqual(self.ticket(),t)
    def test_22_next_cannot_run_for_normal_owner(self):
        t=self.co.begin_normal('123')
        self.assertEqual(self.ns['_tm_schedule_transport_advance'](t,1)['result'],'stale')
        self.assertEqual(self.glib.callbacks,[])
    def test_23_invalid_direction_does_not_schedule(self):
        self.select('local');self.assertEqual(self.advance(0)['result'],'stale')
        self.assertEqual(self.glib.callbacks,[])
    def test_24_private_stop_delayed_and_generation_fenced(self):
        self.select('local');t=self.ticket();r=self.ns['_tm_schedule_transport_stop'](t)
        self.assertTrue(r['scheduled']);self.assertEqual(self.stops,[])
        self.glib.flush();self.assertEqual(self.stops,['stop'])
        self.assertEqual(self.co.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.store.snapshot()['count'],3)
    def test_25_private_stop_stale_after_radio_does_not_stop(self):
        self.select('local');t=self.ticket();self.ns['_tm_schedule_transport_stop'](t)
        self.co.begin_other(Origin.RADIO,'station');self.glib.flush()
        self.assertEqual(self.stops,[]);self.assertEqual(self.co.snapshot()['playback_origin'],'radio')
    def test_26_private_stop_invalid_ticket_fails_closed(self):
        self.assertEqual(self.ns['_tm_schedule_transport_stop'](None)['result'],'stale')
    def test_27_real_tidal_next_dispatches_TM_without_touching_normal(self):
        self.select('local');ret=self.ns['_tidal_next_payload']()
        self.assertEqual(ret['source'],'time_machine')
        self.glib.flush();self.assertEqual(self.ticket().entry_id,self.entries['qobuz'])
    def test_28_real_tidal_prev_dispatches_TM_without_touching_normal(self):
        self.select('tidal');ret=self.ns['_tidal_prev_payload']()
        self.assertEqual(ret['source'],'time_machine')
        self.glib.flush();self.assertEqual(self.ticket().entry_id,self.entries['qobuz'])
    def test_29_tidal_next_does_not_issue_normal_invalidations_when_TM_active(self):
        self.select('local');self.ns['_invalidate_tidal_stream_resolution']=lambda _:self.fail('normal invalidation')
        self.ns['_cancel_qobuz_for_queue_transition']=lambda _:self.fail('normal cancellation')
        self.ns['_tidal_next_payload']()
    def test_30_status_after_TM_relinquished_is_not_TM(self):
        self.select('local');self.co.begin_normal('123')
        self.assertIsNone(self.ns['_tm_authoritative_status_context'](self.player))
    def test_31_uncommitted_failure_does_not_create_playable_status(self):
        self.pending.add('123');self.select('tidal');t=self.ticket()
        self.plan.complete_unavailable(t)
        self.assertIsNone(self.ns['_tm_authoritative_status_context'](self.player))
    def test_33_tm_pause_fails_closed_without_side_effects(self):
        self.select('local')
        self.ns['_invalidate_tidal_stream_resolution']=lambda _:self.fail('invalidated')
        ret=self.ns['_tidal_pause_payload']()
        self.assertEqual(ret['result'],'unsupported')
        self.assertEqual(self.stops,[])
        self.assertTrue(self.player.playing)
    def test_34_tm_resume_fails_closed_without_queue_restart(self):
        self.select('local')
        self.assertEqual(self.ns['_tidal_resume_payload']()['result'],'unsupported')
        self.assertEqual(self.glib.callbacks,[])
    def test_35_tm_seek_fails_closed_without_player_seek(self):
        self.select('local')
        self.assertEqual(self.ns['_tidal_seek_payload'](15)['result'],'unsupported')
    def test_36_tm_guard_paths_preserve_active_generation(self):
        self.select('qobuz');t=self.ticket()
        self.ns['_tidal_pause_payload']();self.ns['_tidal_resume_payload']()
        self.ns['_tidal_seek_payload'](9)
        self.assertEqual(self.ticket(),t)
    def test_32_same_recording_new_generation_needs_new_commit(self):
        self.select('local');old=self.ticket().generation
        self.pending.add('local:'+'1'*32);self.select('local')
        self.assertGreater(self.ticket().generation,old)
        self.assertFalse(self.stat()['current_track_valid'])

if __name__=='__main__':unittest.main()
