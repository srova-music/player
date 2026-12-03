"""G12 private TM pause/resume/paused-seek and DAC release ownership tests.

Exercises actual backend function AST, real coordinator, planner, and isolated
TimeMachineStore. No live HTTP, DAC, GStreamer or persistent service files.
"""
from __future__ import annotations
import ast
import logging
import math
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SRC=ROOT/'src'
sys.path.insert(0,str(SRC))
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket
from time_machine_transport import TimeMachineTransportPlanner

NAMES=(
   '_tm_http_transport_schedule',
    '_tm_control_committed','_tm_schedule_transport_pause',
    '_tm_schedule_transport_resume','_tm_schedule_transport_seek',
    '_tm_authoritative_status_context','_cancel_idle_release',
    '_schedule_idle_release','_player_position_seconds','_set_playback_clock_position',
)
module=ast.parse((SRC/'main_headless.py').read_text())
node_list=[n for n in module.body if isinstance(n,ast.FunctionDef) and n.name in NAMES]
assert {n.name for n in node_list}==set(NAMES)
CODE=compile(ast.Module(body=node_list,type_ignores=[]),str(SRC/'main_headless.py'),'exec')

class Player:
    def __init__(self):
        self.playing=False
        self.position=7.5
        self.events=[]
        self.exclusive_lock_mode=True
        self.bit_perfect_mode=True
        self.active_rate_switch=True
        self.fail_pause=False;self.fail_play=False;self.fail_seek=False
        self.is_cue=False
    def is_playing(self):return self.playing
    def pause(self):
        if self.fail_pause:raise RuntimeError('pause unavailable')
        self.events.append('pause');self.playing=False
    def play(self):
        if self.fail_play:raise RuntimeError('resume unavailable')
        self.events.append('play');self.playing=True
    def get_position(self):return self.position
    def seek(self, seconds):
        if self.fail_seek:raise OSError('seek unavailable')
        self.events.append(('seek',seconds));self.position=seconds
    def stop(self):self.events.append('stop');self.playing=False
    def set_output(self,*args):self.events.append(('output',args))

class MediaLoop:
    def __init__(self):self.calls=[]
    def idle_add(self,callback):self.calls.append(callback);return len(self.calls)
    def flush(self):
        for _ in range(80):
            if not self.calls:return
            callback=self.calls.pop(0)
            assert callback() is False
        raise AssertionError('unbounded callback loop')

class Timer:
    timers=[]
    def __init__(self,delay,callback):
        self.delay=delay;self.callback=callback;self.daemon=False
        self.cancelled=False;self.started=False
        Timer.timers.append(self)
    def start(self):self.started=True
    def cancel(self):self.cancelled=True
    def fire(self,force=False):
        if self.cancelled and not force:return
        self.callback()

class PausedControlsTests(unittest.TestCase):
    def setUp(self):
        Timer.timers=[]
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=TimeMachineStore(Path(self.tmp.name)/'collection.json')
        self.co=PlaybackCoordinator();self.player=Player();self.glib=MediaLoop()
        self.stop_count=0;self.reqs=[];self.scrobble_cancels=0
        def request(req,commit):
            self.reqs.append(req)
            self.player.playing=True
            return 'playing' if commit(req.ticket,lambda:True) else 'unavailable'
        def stop():self.stop_count+=1;self.player.stop()
        self.plan=TimeMachineTransportPlanner(self.store,self.co,request,stop)
        self.local=self.store.add('local:'+'a'*32,{
            'title':'local original','duration':200})['entry_id']
        self.tidal=self.store.add('123',{'title':'tidal original','duration':150})['entry_id']
        self.qobuz=self.store.add('qobuz:456',{'title':'qobuz original','duration':200})['entry_id']
        self.cue=self.store.add('local:'+'c'*32,{
            'title':'cue original','duration':120,'cue_path':'/mnt/music/disc.cue',
            'cue_start_seconds':60,'cue_track_number':2})['entry_id']
        self.ns=dict(
            PlaybackTicket=PlaybackTicket,Origin=Origin,
            _TM_COORDINATOR=self.co,_TM_TRANSPORT_PLANNER=self.plan,
            _time_machine_transport_planner=lambda:self.plan,
            _is_local_playback_context=lambda:False,
            LOCAL_PLAYBACK_CONTEXT={},CURRENT_CONTEXT={},
            APP_INSTANCE=types.SimpleNamespace(player=self.player),
            GLib=self.glib,threading=types.SimpleNamespace(Timer=Timer),
            IDLE_RELEASE_TIMER=None,PAUSED_PIPELINE_RELEASED=False,
            PAUSED_PLAYBACK_POSITION=0.,PAUSED_PLAYBACK_TRACK_ID='',
            PLAYBACK_START_TIME=None,
            ALSA_DRIVER='alsa_mmap',ALSA_DEVICE='hw:1,0',
            math=math,time=time,logger=logging.getLogger(__name__),
            cancel_scrobble=self.cancel_scrobble,
            _require_audio_output_for_playback=lambda _:True,
            AudioOutputUnavailable=type('AudioOutputUnavailable',(Exception,),{}),
        )
        exec(CODE,self.ns)
    def cancel_scrobble(self):self.scrobble_cancels+=1
    def select(self,entry=None):
        self.plan.select(entry or self.local)
        return self.co.current_ticket()
    def pause(self,t=None):return self.ns['_tm_schedule_transport_pause'](t or self.co.current_ticket())
    def resume(self,t=None):return self.ns['_tm_schedule_transport_resume'](t or self.co.current_ticket())
    def seek(self,pos,t=None):return self.ns['_tm_schedule_transport_seek'](t or self.co.current_ticket(),pos)
    def flush(self):self.glib.flush()
    def timer(self):return Timer.timers[-1]
    def test_37_http_pause_one_media_loop_callback(self):
        ticket = self.select()
        scheduled = self.ns["_tm_http_transport_schedule"](
            "pause", ticket.generation, ticket.entry_id,
            None, None, ticket
        )
        self.assertTrue(scheduled)
        self.assertEqual(len(self.glib.calls), 1)
        self.assertTrue(self.player.playing)

        callback = self.glib.calls.pop(0)
        self.assertIs(callback(), False)

        self.assertEqual(len(self.glib.calls), 0)
        self.assertFalse(self.player.playing)
        self.assertEqual(self.co.snapshot()["phase"], "paused")
        self.assertEqual(self.timer().delay, 5)

    def test_38_http_resume_one_media_loop_callback(self):
        ticket = self.select()
        self.pause(ticket)
        self.flush()
        self.assertEqual(self.co.snapshot()["phase"], "paused")

        scheduled = self.ns["_tm_http_transport_schedule"](
            "resume", ticket.generation, ticket.entry_id,
            None, None, ticket
        )
        self.assertTrue(scheduled)
        self.assertEqual(len(self.glib.calls), 1)

        callback = self.glib.calls.pop(0)
        self.assertIs(callback(), False)

        self.assertEqual(len(self.glib.calls), 0)
        self.assertTrue(self.player.playing)
        self.assertEqual(self.co.snapshot()["phase"], "playing")
        self.assertTrue(self.co.is_current(ticket))

    def test_39_stale_http_pause_preserves_new_radio(self):
        ticket = self.select()
        scheduled = self.ns["_tm_http_transport_schedule"](
            "pause", ticket.generation, ticket.entry_id,
            None, None, ticket
        )
        self.assertTrue(scheduled)

        replacement = self.co.begin_other(
            Origin.RADIO, "radio:test"
        )
        callback = self.glib.calls.pop(0)
        self.assertIs(callback(), False)

        self.assertTrue(self.co.is_current(replacement))
        self.assertTrue(self.player.playing)
        self.assertEqual(self.player.events, [])
        self.assertEqual(len(self.glib.calls), 0)

    def test_40_stale_http_resume_preserves_new_owner(self):
        ticket = self.select()
        self.pause(ticket)
        self.flush()

        scheduled = self.ns["_tm_http_transport_schedule"](
            "resume", ticket.generation, ticket.entry_id,
            None, None, ticket
        )
        self.assertTrue(scheduled)

        replacement = self.co.begin_normal(
            "normal-replacement"
        )
        previous_events = list(self.player.events)

        callback = self.glib.calls.pop(0)
        self.assertIs(callback(), False)

        self.assertTrue(self.co.is_current(replacement))
        self.assertEqual(self.player.events, previous_events)
        self.assertEqual(len(self.glib.calls), 0)

    def test_41_http_resume_after_release_reselects_original(self):
        ticket = self.select(self.qobuz)
        self.pause(ticket)
        self.flush()

        self.ns["PAUSED_PIPELINE_RELEASED"] = True
        previous_requests = len(self.reqs)

        scheduled = self.ns["_tm_http_transport_schedule"](
            "resume", ticket.generation, ticket.entry_id,
            None, None, ticket
        )
        self.assertTrue(scheduled)
        self.assertEqual(len(self.glib.calls), 1)

        callback = self.glib.calls.pop(0)
        self.assertIs(callback(), False)

        self.assertEqual(len(self.glib.calls), 0)
        self.assertEqual(len(self.reqs), previous_requests + 1)
        self.assertEqual(self.reqs[-1].entry_id, ticket.entry_id)
        self.assertEqual(
            self.reqs[-1].recording_id, ticket.recording_id
        )
        self.assertGreater(
            self.co.current_ticket().generation,
            ticket.generation
        )
        self.assertEqual(
            self.co.current_ticket().origin,
            Origin.TIME_MACHINE
        )

    def test_01_only_private_controls_no_public_route(self):
        s=(SRC/'main_headless.py').read_text()
        self.assertNotIn('"/api/time-machine/play"',s)
        self.assertIn('"/api/time-machine/transport"',s)
    def test_02_unselected_tm_pause_stale(self):
        self.assertEqual(self.pause(PlaybackTicket(1,Origin.TIME_MACHINE,'x','tm:x'))['result'],'stale')
    def test_03_normal_origin_cannot_pause(self):
        t=self.co.begin_normal('123')
        self.assertEqual(self.pause(t)['result'],'stale')
        self.assertEqual(self.glib.calls,[])
    def test_04_pending_tm_cannot_pause(self):
        t=self.select();self.plan._request_committed=False
        self.assertEqual(self.pause(t)['result'],'stale')
    def test_05_pause_defers_to_media_loop(self):
        t=self.select();out=self.pause(t)
        self.assertEqual(out['result'],'pausing')
        self.assertTrue(self.player.playing)
        self.assertEqual(self.co.current_ticket(),t)
        self.flush();self.assertFalse(self.player.playing)
        self.assertEqual(self.co.snapshot()['phase'],'paused')
        self.assertEqual(self.ns['PAUSED_PLAYBACK_POSITION'],7.5)
        self.assertEqual(self.ns['PAUSED_PLAYBACK_TRACK_ID'],t.recording_id)
        self.assertEqual(self.scrobble_cancels,1)
        self.assertEqual(self.timer().delay,5)
    def test_06_stale_pause_glib_cannot_touch_new_radio(self):
        t=self.select();self.pause(t);self.co.begin_other(Origin.RADIO,'radio:test')
        self.flush();self.assertTrue(self.player.playing)
        self.assertEqual(self.player.events,[])
    def test_07_stale_pause_glib_cannot_touch_new_tm(self):
        t=self.select();self.pause(t);self.select(self.qobuz)
        self.flush();self.assertTrue(self.player.playing)
    def test_08_failed_pause_does_not_claim_paused(self):
        self.select();self.player.fail_pause=True
        self.pause();self.flush()
        self.assertEqual(self.co.snapshot()['phase'],'playing')
        self.assertEqual(Timer.timers,[])
    def test_09_duplicate_pause_does_not_create_timer(self):
        self.select();self.pause();self.pause();self.flush()
        self.assertEqual(len(Timer.timers),1)
    def test_10_timer_release_only_after_five_seconds_dispatch(self):
        self.select();self.pause();self.flush();timer=self.timer()
        self.assertFalse(self.ns['PAUSED_PIPELINE_RELEASED'])
        timer.fire();self.assertNotIn('stop',self.player.events)
        self.flush();self.assertIn('stop',self.player.events)
        self.assertTrue(self.ns['PAUSED_PIPELINE_RELEASED'])
        self.assertIn(('output',('ALSA','default')),self.player.events)
    def test_11_timer_stale_after_normal_switch(self):
        self.select();self.pause();self.flush();timer=self.timer()
        self.co.begin_normal('123');self.player.playing=True
        timer.fire(force=True);self.flush()
        self.assertNotIn('stop',self.player.events)
        self.assertFalse(self.ns['PAUSED_PIPELINE_RELEASED'])
    def test_12_timer_queued_then_other_origin_before_glib(self):
        self.select();self.pause();self.flush();timer=self.timer()
        timer.fire();self.co.begin_other(Origin.DIRECT,'qobuz:789')
        self.player.playing=True;self.flush()
        self.assertNotIn('stop',self.player.events)
    def test_13_timer_rechecked_when_resumed_before_release(self):
        self.select();self.pause();self.flush();timer=self.timer()
        timer.fire();self.resume()
        self.glib.calls.reverse()  # resume on media loop first, then queued release
        self.flush()
        self.assertNotIn('stop',self.player.events)
        self.assertEqual(self.co.snapshot()['phase'],'playing')
    def test_14_short_resume_reuses_ticket_and_loaded_pipeline(self):
        t=self.select();self.pause();self.flush()
        out=self.resume(t);self.assertEqual(out['result'],'resuming')
        self.flush();self.assertTrue(self.player.playing)
        self.assertEqual(self.co.current_ticket(),t)
        self.assertEqual(self.co.snapshot()['phase'],'playing')
        self.assertFalse(self.ns['PAUSED_PIPELINE_RELEASED'])
        self.assertTrue(self.timer().cancelled)
    def test_15_stale_resume_after_normal_switch_no_play(self):
        t=self.select();self.pause();self.flush();self.resume(t)
        self.co.begin_normal('next');self.flush()
        self.assertEqual(self.player.events.count('play'),0)
    def test_16_failed_resume_remains_paused(self):
        self.select();self.pause();self.flush();self.player.fail_play=True
        self.resume();self.flush();self.assertEqual(self.co.snapshot()['phase'],'paused')
    def test_17_resume_rejected_when_dac_unavailable(self):
        self.select();self.pause();self.flush()
        def unavailable(_):raise self.ns['AudioOutputUnavailable']()
        self.ns['_require_audio_output_for_playback']=unavailable
        self.resume();self.flush();self.assertEqual(self.co.snapshot()['phase'],'paused')
    def test_18_long_resume_reselects_original_not_normal(self):
        t=self.select(self.qobuz);self.pause();self.flush()
        self.timer().fire();self.flush();self.assertTrue(self.ns['PAUSED_PIPELINE_RELEASED'])
        self.resume(t);self.flush();n=self.co.current_ticket()
        self.assertNotEqual(n.generation,t.generation)
        self.assertEqual(n.entry_id,self.qobuz)
        self.assertEqual(n.recording_id,t.recording_id)
        self.assertEqual(self.reqs[-1].entry_id,self.qobuz)
    def test_19_released_resume_no_old_pipeline_play(self):
        self.select();self.pause();self.flush();self.timer().fire();self.flush()
        before=self.player.events.count('play');self.resume();self.flush()
        self.assertEqual(self.player.events.count('play'),before)
    def test_20_unpaused_seek_rejected_for_mmap(self):
        self.select();self.assertEqual(self.seek(12)['reason'],'tm_playing_seek_pending_mmap_validation')
        self.assertNotIn(('seek',12),self.player.events)
    def test_21_paused_seek_targets_audio_player(self):
        self.select(self.tidal);self.pause();self.flush()
        out=self.seek(25);self.assertEqual(out['result'],'seeking')
        self.assertNotIn(('seek',25),self.player.events)
        self.flush();self.assertIn(('seek',25.),self.player.events)
        self.assertEqual(self.ns['PAUSED_PLAYBACK_POSITION'],25.)
    def test_22_paused_seek_clamps_to_duration(self):
        self.select(self.tidal);self.pause();self.flush()
        self.assertEqual(self.seek(1000)['position'],150.)
        self.flush();self.assertEqual(self.player.position,150.)
    def test_23_reject_nan_and_infinity_and_negative(self):
        self.select();self.pause();self.flush()
        for v in (float('nan'),float('inf'),-1,'bad',None,True):
            self.assertEqual(self.seek(v)['reason'],'invalid_position')
    def test_24_cue_seek_fails_closed_from_stored_cue_metadata(self):
        self.select(self.cue);self.pause();self.flush()
        self.assertEqual(self.seek(10)['reason'],'seek_unsupported_for_local_cue')
    def test_25_cue_seek_fails_closed_from_live_context(self):
        t=self.select(self.local);self.pause();self.flush()
        self.ns['_is_local_playback_context']=lambda:True
        self.ns['LOCAL_PLAYBACK_CONTEXT']={
            'track_id':t.recording_id,'context_id':t.entry_id,
            'context_type':'time_machine','is_cue_track':1,'duration':50,
        }
        self.assertEqual(self.seek(3)['reason'],'seek_unsupported_for_local_cue')
    def test_26_seek_after_idle_release_rejects_in_callback(self):
        self.select();self.pause();self.flush();self.seek(9)
        self.timer().fire();self.glib.calls.insert(0,self.glib.calls.pop())
        self.flush();self.assertNotIn(('seek',9),self.player.events)
    def test_27_seek_stale_after_successor_no_change(self):
        self.select();self.pause();self.flush();self.seek(9)
        self.select(self.qobuz);self.flush()
        self.assertNotIn(('seek',9),self.player.events)
    def test_28_seek_catches_hardware_failure(self):
        self.select();self.pause();self.flush();self.player.fail_seek=True
        self.seek(9);self.flush();self.assertEqual(self.ns['PAUSED_PLAYBACK_POSITION'],7.5)
    def test_29_seek_refuses_uncommitted_generation(self):
        t=self.select();self.plan._request_committed=False
        self.assertEqual(self.seek(10,t)['result'],'stale')
    def test_30_stale_pause_timer_cannot_retire_new_tidal(self):
        self.select();self.pause();self.flush();old=self.timer()
        self.select(self.tidal);self.player.playing=False
        old.fire(force=True);self.flush()
        self.assertNotIn('stop',self.player.events)
    def test_31_pause_and_resume_do_not_touch_normal_queue(self):
        self.select();self.pause();self.flush();self.resume();self.flush()
        self.assertNotIn('stop',self.player.events)
        self.assertEqual([x.recording_id for x in self.reqs],['local:'+'a'*32])
    def test_32_paused_seek_status_remains_committed(self):
        self.select(self.qobuz);self.pause();self.flush();self.seek(37);self.flush()
        status=self.ns['_tm_authoritative_status_context'](self.player)
        self.assertEqual(status['playback_state'],'paused')
        self.assertTrue(status['current_track_valid'])
    def test_33_after_release_paused_state_does_not_claim_playing(self):
        self.select();self.pause();self.flush();self.timer().fire();self.flush()
        self.assertEqual(self.co.snapshot()['phase'],'paused')
    def test_34_no_provider_reselect_if_stale_released_resume(self):
        self.select();self.pause();self.flush();self.timer().fire();self.flush()
        self.resume();self.co.begin_other(Origin.RADIO,'radio:test');before=len(self.reqs)
        self.flush();self.assertEqual(len(self.reqs),before)
    def test_35_timer_does_not_touch_dac_if_resumed_immediately(self):
        self.select();self.pause();self.flush();timer=self.timer()
        self.resume();self.flush();timer.fire(force=True);self.flush()
        self.assertNotIn(('output',('ALSA','default')),self.player.events)
    def test_36_old_cancelled_timer_same_ticket_new_pause_is_ignored(self):
        t=self.select();self.pause();self.flush();old=self.timer()
        self.resume(t);self.flush()
        self.pause(t);self.flush();new=self.timer()
        self.assertIsNot(new,old)
        self.assertTrue(old.cancelled)
        old.fire(force=True);self.flush()
        self.assertNotIn('stop',self.player.events)
        self.assertIs(self.ns['IDLE_RELEASE_TIMER'],new)
        new.fire();self.flush()
        self.assertIn('stop',self.player.events)

if __name__=='__main__':unittest.main()
