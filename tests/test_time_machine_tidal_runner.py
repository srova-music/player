"""G9: real internal Time Machine TIDAL runner, with exact original provider ID.

Exercises AST-extracted production functions, the real store/coordinator/planner
and fake existing player/provider/GLib. No installed service, network or DAC.
"""
from __future__ import annotations

import ast
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin,PlaybackCoordinator
from time_machine_transport import TimeMachineTransportPlanner

class Logger:
    def info(self,*a,**kw):pass
    def warning(self,*a,**kw):pass
    def debug(self,*a,**kw):pass

class GLibFake:
    def __init__(self):self.idles=[];self.timeouts=[]
    def idle_add(self,callback,*a):self.idles.append(lambda:callback(*a));return len(self.idles)
    def timeout_add(self,delay,callback,*a):self.timeouts.append((delay,lambda:callback(*a)));return len(self.timeouts)
    def idle(self):return self.idles.pop(0)()
    def timeout(self):return self.timeouts.pop(0)[1]()

class ThreadQueue:
    def __init__(self):self.jobs=[]
    def Thread(self,*,target,**kw):
        return types.SimpleNamespace(start=lambda:self.jobs.append(target))
    def run(self):return self.jobs.pop(0)()

class FakePlayer:
    def __init__(self):self.events=[];self.fail_load=False;self.fail_play=False
    def load(self,uri):
        self.events.append(('load',uri))
        if self.fail_load:raise RuntimeError('device fail')
    def play(self):
        self.events.append(('play',))
        if self.fail_play:raise RuntimeError('device fail')

NAMES={'_time_machine_transport_planner','_tm_request_original_source',
       '_tm_resolve_original_tidal','_tm_complete_original_tidal',
       '_remember_infinite_play_streaming_start'}
p=ROOT/'src/main_headless.py'
ns=[n for n in ast.parse(p.read_text()).body if isinstance(n,ast.FunctionDef) and n.name in NAMES]
assert {n.name for n in ns} == NAMES
REAL=compile(ast.Module(body=ns,type_ignores=[]),str(p),'exec')

class TMTidalRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=TimeMachineStore(Path(self.tmp.name)/'test.json')
        self.entry=self.store.add('13579',{'title':'Original TIDAL master','source':'tidal'})['entry_id']
        self.coord=PlaybackCoordinator()
        self.glib=GLibFake();self.threads=ThreadQueue();self.player=FakePlayer()
        self.track_requests=[];self.quality=(24,192000)
        self.stream_uri='https://tidal.invalid/original/13579.flac'
        self.provider_error=None;self.missing=False
        self.audio_wait=False;self.audio_errors=False
        self.effects=[];self.scrobbles=[];self.native_binds=[]
        self.native_bind_player_events = []
        self.saved_streaming_starts = []
        def track(tid):
            self.track_requests.append(tid)
            if self.provider_error:raise RuntimeError('tidal unavailable')
            return types.SimpleNamespace(name='Original',duration=245,
                artist=types.SimpleNamespace(name='Composer',id='32'),
                album=types.SimpleNamespace(name='Master',id='a9',cover='a-b'),
                audio_quality='HI_RES_LOSSLESS')
        def stream(t):return '' if self.missing else self.stream_uri
        self.backend=types.SimpleNamespace(session=types.SimpleNamespace(track=track),
            get_stream_url=stream,_last_stream_bit_depth=self.quality[0],
            _last_stream_sample_rate=self.quality[1])
        self.ns={
            'logger':Logger(), 'Origin':Origin,
            '_TM_COORDINATOR':self.coord,'GLib':self.glib,
            'threading':types.SimpleNamespace(Thread=self.threads.Thread),
            'APP_INSTANCE':types.SimpleNamespace(player=self.player,backend=self.backend),
            'AudioOutputUnavailable':type('AudioOutputUnavailable',(Exception,),{}),
            '_ensure_audio_output_for_playback':lambda reason:self._ensure(reason),
            '_require_audio_output_for_playback':lambda reason:self._require(reason),
            '_invalidate_tidal_stream_resolution':lambda reason:self.effects.append(('invalidate_tidal',reason)),
            '_invalidate_qobuz_playback':lambda reason:self.effects.append(('invalidate_qobuz',reason)),
            '_clear_local_playback_context':lambda:self.effects.append(('clear_local',)),
            'cancel_scrobble':lambda:self.effects.append(('cancel_scrobble',)),
            'RADIO_MODE':False,'CURRENT_RADIO':'ignored','CURRENT_RADIO_METADATA':{},
            '_RADIO_SCROBBLE_CURRENT_KEY':None,
            '_cancel_pending_radio_start':lambda:self.effects.append(('cancel_radio',)),
            '_METADATA_REGISTRY':types.SimpleNamespace(detach=lambda:self.effects.append(('detach',))),
            '_set_radio_switching_guard':lambda:self.effects.append(('radio_guard',)),
            '_set_current_radio_artwork':lambda v:self.effects.append(('radio_art',)),
            '_set_player_live_radio_mode':lambda player,val:self.effects.append(('radio_mode',val)),
            '_disarm_queue_auto_advance':lambda reason:self.effects.append(('disarm',reason)),
            '_cancel_idle_release':lambda:self.effects.append(('cancel_release',)),
            'CURRENT_STREAM_INFO':{},'CURRENT_CONTEXT':{},
            'PAUSED_PLAYBACK_POSITION':23.0,'PAUSED_PLAYBACK_TRACK_ID':'old',
            'PLAYBACK_START_TIME':None,
            'parse_quality_from_log':lambda quality:(16,44100),
            '_TM_EOS_GATE':types.SimpleNamespace(bind=self._bind_native),
            'start_current_scrobble':lambda track,ts:self.scrobbles.append((track,ts)),
            'build_current_scrobble_track':lambda source:{'source':source,'id':self.ns['CURRENT_CONTEXT'].get('track_id')},
            'time':types.SimpleNamespace(time=lambda:450.0),
            'TimeMachineTransportPlanner':TimeMachineTransportPlanner,
            '_TM_TRANSPORT_PLANNER':None,
            '_TM_TRANSPORT_LOCK':threading.Lock(),
            '_INFINITE_PLAY_REMEMBER_LOCK': threading.Lock(),
            '_APP_SETTINGS_LOCK': threading.Lock(),
            '_APP_SETTINGS': {'infinite_play_last_streaming_provider': 'qobuz'},
            '_save_app_settings': self._save_app_settings,
            '_time_machine_http_bridge':lambda:types.SimpleNamespace(store=self.store),
            '_finalize_end_of_queue_playback':lambda reason, _tm_idle_generation=None:self.effects.append(('stop_existing',reason)),
            'PLAY_QUEUE':['inactive-normal-track'],'ORIGINAL_QUEUE':['inactive-normal-track'],
            'QUEUE_INDEX':0,'SHUFFLE_ON':True,'REPEAT_MODE':'all',
        }
        exec(REAL,self.ns)

    def _bind_native(self, player, ticket):
        self.assertIs(player, self.player)
        self.native_binds.append(ticket)
        self.native_bind_player_events.append(tuple(player.events))

    def _save_app_settings(self):
        self.saved_streaming_starts.append((
            self.ns['_APP_SETTINGS']['infinite_play_last_streaming_provider'],
            self.coord.current_ticket(), self.coord.snapshot()['phase'],
            tuple(self.native_binds),
        ))
        return True

    def _ensure(self,reason):
        self.effects.append(('ensure',reason))
        if self.audio_errors:raise self.ns['AudioOutputUnavailable']()
        return self.audio_wait

    def _require(self,reason):
        self.effects.append(('require',reason))
        if self.audio_errors:raise self.ns['AudioOutputUnavailable']()

    def select(self,entry=None):return self.ns['_time_machine_transport_planner']().select(entry or self.entry)
    def start_provider(self):
        self.glib.idle()  # scheduled TM source start
        if self.threads.jobs:
            self.threads.run() # worker, posts GLib callback
    def complete(self):
        self.start_provider()
        if self.glib.idles:self.glib.idle()
    def test_01_private_endpoint_still_disabled(self):
        txt=p.read_text()
        self.assertNotIn('/api/time-machine/play',txt)
        self.assertIn('/api/time-machine/transport',txt)
    def test_02_select_is_pending_without_player_mutation(self):
        self.assertEqual(self.select()['outcome'],'pending')
        self.assertEqual(self.coord.snapshot()['phase'],'resolving')
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.threads.jobs,[])
    def test_03_provider_request_exact_original_id_not_normal_queue(self):
        self.select();self.start_provider()
        self.assertEqual(self.track_requests,['13579'])
        self.assertEqual(self.player.events,[])
    def test_04_real_handover_player_metadata_native_ticket(self):
        self.select();self.complete()
        self.assertEqual(self.player.events,[('load',self.stream_uri),('play',)])
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
        self.assertEqual(self.ns['CURRENT_CONTEXT']['track_id'],'13579')
        self.assertEqual(self.ns['CURRENT_CONTEXT']['context_id'],self.entry)
        self.assertEqual(self.ns['CURRENT_CONTEXT']['context_type'],'time_machine')
        self.assertEqual(self.ns['CURRENT_STREAM_INFO']['sample_rate'],192000)
        self.assertEqual(self.ns['CURRENT_STREAM_INFO']['bit_depth'],24)
        self.assertEqual(self.native_binds,[self.coord.current_ticket()])
        ticket = self.coord.current_ticket()
        self.assertEqual(self.saved_streaming_starts, [('tidal', ticket, 'playing', (ticket,))])
    def test_05_normal_queue_and_preferences_unchanged(self):
        before=(list(self.ns['PLAY_QUEUE']),list(self.ns['ORIGINAL_QUEUE']),
                self.ns['QUEUE_INDEX'],self.ns['REPEAT_MODE'],self.ns['SHUFFLE_ON'])
        self.select();self.complete()
        after=(list(self.ns['PLAY_QUEUE']),list(self.ns['ORIGINAL_QUEUE']),
               self.ns['QUEUE_INDEX'],self.ns['REPEAT_MODE'],self.ns['SHUFFLE_ON'])
        self.assertEqual(before,after)
        self.assertIn(('disarm','time-machine-tidal'),self.effects)
    def test_06_stale_initial_glib_callback_cannot_launch_provider(self):
        self.select();self.coord.begin_other(Origin.RADIO,'station')
        self.glib.idle()
        self.assertEqual(self.threads.jobs,[])
        self.assertEqual(self.player.events,[])
    def test_07_stale_provider_completion_cannot_mutate_audio_or_meta(self):
        self.select();self.start_provider()
        self.coord.begin_other(Origin.RADIO,'new')
        self.glib.idle()
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.ns['CURRENT_CONTEXT'],{})
        self.assertEqual(self.effects,[('ensure','time-machine-tidal')])
        self.assertEqual(self.saved_streaming_starts, [])
    def test_08_same_original_reselected_rejects_old_resolver(self):
        self.select();self.start_provider()
        self.select();self.glib.idle()  # stale prior resolution
        self.start_provider();self.glib.idle()
        self.assertEqual(self.player.events,[('load',self.stream_uri),('play',)])
        self.assertEqual(self.coord.snapshot()['playback_generation'],2)
    def test_09_audio_wait_carries_ticket(self):
        self.audio_wait=True;self.select();self.glib.idle()
        self.assertEqual(len(self.glib.timeouts),1)
        self.assertEqual(self.threads.jobs,[])
        self.audio_wait=False;self.glib.timeout()
        self.assertIn(('require','time-machine-tidal'),self.effects)
        self.threads.run();self.glib.idle()
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
    def test_10_stale_audio_wait_does_not_resolve(self):
        self.audio_wait=True;self.select();self.glib.idle()
        self.coord.begin_normal('new-normal');self.glib.timeout()
        self.assertEqual(self.threads.jobs,[])
        self.assertEqual(self.player.events,[])
    def test_11_dac_failure_retires_pending_without_collection_delete(self):
        self.audio_errors=True;self.select();self.glib.idle()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.store.snapshot()['count'],1)
    def test_12_provider_failure_retires_only_own_ticket(self):
        self.provider_error=True;self.select();self.complete()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.store.snapshot()['count'],1)
    def test_13_missing_original_stream_unavailable_not_fake(self):
        self.missing=True;self.select();self.complete()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.player.events,[])
    def test_14_duplicate_completion_never_loads_twice(self):
        self.select();self.start_provider()
        callback=self.glib.idles[0]
        self.glib.idle();callback()
        self.assertEqual(self.player.events.count(('play',)),1)
        self.assertEqual(len(self.saved_streaming_starts), 1)
    def test_15_stale_failure_cannot_stop_newer_radio(self):
        self.provider_error=True;self.select();self.start_provider()
        self.coord.begin_other(Origin.RADIO,'new-station')
        self.glib.idle()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'radio')
        self.assertNotIn(('stop_existing','Time Machine playback settled'),self.effects)
    def test_16_real_player_load_exception_fail_closed(self):
        self.player.fail_load=True;self.select();self.complete()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertFalse(self.native_binds)
        self.assertEqual(self.store.snapshot()['count'],1)
    def test_17_stream_quality_fallback(self):
        self.backend._last_stream_bit_depth=None
        self.backend._last_stream_sample_rate=None
        self.select();self.complete()
        self.assertEqual(self.ns['CURRENT_STREAM_INFO']['bit_depth'],16)
        self.assertEqual(self.ns['CURRENT_STREAM_INFO']['sample_rate'],44100)
    def test_18_scrobble_uses_original_id(self):
        self.select();self.complete()
        self.assertEqual(self.scrobbles[0][0]['id'],'13579')
    def test_19_only_correct_origin_and_original_id_admitted(self):
        f=self.ns['_tm_request_original_source']
        fake=types.SimpleNamespace(ticket=types.SimpleNamespace(origin=Origin.TIME_MACHINE,entry_id=self.entry,recording_id='bad'),
                                   entry_id=self.entry,recording_id='13579',source='tidal')
        self.assertEqual(f(fake,None),'unavailable')
        self.assertEqual(self.glib.idles,[])
    def test_20_private_qobuz_runner_admitted_without_public_endpoint(self):
        # G10 updates the earlier deliberate provider-disabled expectation.
        # This remains an internal GLib dispatch, not an HTTP playback route.
        f=self.ns['_tm_request_original_source']
        fake=types.SimpleNamespace(ticket=types.SimpleNamespace(origin=Origin.TIME_MACHINE,entry_id=self.entry,recording_id='qobuz:3'),
                                   entry_id=self.entry,recording_id='qobuz:3',source='qobuz')
        self.assertEqual(f(fake,None),'pending')
        self.assertEqual(len(self.glib.idles),1)
        self.assertNotIn('/api/time-machine/play',p.read_text())
    def test_21_eos_repeat_all_uses_planner(self):
        second=self.store.add('24680',{'title':'Second','source':'tidal'})['entry_id']
        self.select();self.complete()
        first=self.coord.current_ticket()
        out=self.ns['_time_machine_transport_planner']().advance(first,natural_end=True)
        self.assertEqual(out['outcome'],'pending')
        self.assertEqual(self.coord.current_ticket().entry_id,second)
        self.assertEqual(self.ns['PLAY_QUEUE'],['inactive-normal-track'])
    def test_22_eos_stale_ticket_cannot_advance(self):
        self.select();self.complete();prior=self.coord.current_ticket()
        self.coord.begin_normal('in-normal')
        out=self.ns['_time_machine_transport_planner']().advance(prior,natural_end=True)
        self.assertEqual(out['outcome'],'stale')
        self.assertEqual(self.coord.snapshot()['playback_origin'],'normal')
    def test_23_no_collection_auto_update_from_stream(self):
        before=self.store.snapshot()
        self.select();self.complete()
        after=self.store.snapshot()
        self.assertEqual(before['collection_revision'],after['collection_revision'])
        self.assertEqual(before['automatic_updates'],after['automatic_updates'])
        self.assertEqual(before['entries'],after['entries'])
    def test_24_resolver_does_not_cancel_normal_provider_before_commit(self):
        self.select();self.start_provider()
        self.assertFalse(any(x[0].startswith('invalidate') for x in self.effects))
    def test_25_mixed_source_selection_local_runner_unchanged(self):
        entry=self.store.add('local:'+'a'*32,{'title':'Local','source':'local'})['entry_id']
        self.select(entry)
        self.assertEqual(len(self.glib.idles),1)
    def test_26_metadata_contains_correct_artwork_and_no_secret(self):
        self.select();self.complete()
        self.assertTrue(self.ns['CURRENT_CONTEXT']['cover'].endswith('/a/b/320x320.jpg'))
        self.assertNotIn('stream_url',self.ns['CURRENT_CONTEXT'])
    def test_27_audio_failure_after_newer_generation_does_not_stop_new_one(self):
        self.select();self.start_provider()
        self.player.fail_load=True
        self.coord.begin_normal('new-normal')
        self.glib.idle()
        self.assertEqual(self.player.events,[])
    def test_28_radio_live_mode_cleared_at_final_handover(self):
        self.ns['RADIO_MODE']=True
        self.select();self.complete()
        self.assertIn(('cancel_radio',),self.effects)
        self.assertFalse(self.ns['RADIO_MODE'])
    def test_29_same_provider_resolution_newest_owns(self):
        self.select();self.start_provider()
        self.coord.begin_other(Origin.DIRECT,'direct')
        self.select();self.glib.idle()  # stale completion
        self.start_provider();self.glib.idle()
        self.assertEqual(self.player.events.count(('play',)),1)
    def test_30_native_epoch_bound_only_after_player_play(self):
        self.select();self.complete()
        self.assertEqual(self.player.events[-1],('play',))
        self.assertEqual(len(self.native_binds),1)
        self.assertEqual(self.native_bind_player_events, [(('load', self.stream_uri), ('play',))])
    def test_31_provider_lookup_not_started_by_http_planner_thread(self):
        self.select()
        self.assertEqual(self.track_requests,[])
    def test_32_output_prep_exception_settles_pending(self):
        self.ns['_ensure_audio_output_for_playback']=lambda reason:(_ for _ in ()).throw(RuntimeError('device'))
        self.select();self.glib.idle()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
    def test_33_tidal_invalid_format_identity_rejected(self):
        fake=types.SimpleNamespace(ticket=types.SimpleNamespace(origin=Origin.TIME_MACHINE,entry_id=self.entry,recording_id='tidal:1'),
                                   entry_id=self.entry,recording_id='tidal:1',source='tidal')
        self.assertEqual(self.ns['_tm_request_original_source'](fake,None),'unavailable')

if __name__=='__main__':unittest.main()
