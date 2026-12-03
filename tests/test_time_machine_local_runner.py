"""G8: real Time Machine Local/CUE runner, not HTTP/physical-DAC acceptance.

Uses the actual backend functions and real ENG2 store/planner against a
TemporaryDirectory, with mocked existing player/GLib and network-free paths.
"""
from __future__ import annotations

import ast
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
sys.path.insert(0, str(ROOT/'tests'))
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin, PlaybackCoordinator
from time_machine_transport import TimeMachineTransportPlanner
from time_machine_eos import NativeEOSGate
from test_time_machine_rust_eos_provenance import expose_receipt
from test_time_machine_local_generation import LocalGenerationTests, SRC


def real_funcs(names):
    f=SRC/'main_headless.py'
    tree=ast.parse(f.read_text(encoding='utf-8'))
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    if len(nodes)!=len(names):raise AssertionError('Missing real production function')
    return compile(ast.Module(body=nodes,type_ignores=[]),str(f),'exec')

RUNNERS=real_funcs({'_time_machine_transport_planner', '_tm_request_original_source',
                    '_tm_resolve_original_local', '_tm_report_local_handover_failure'})
EOS=real_funcs({'install_eos_hook'})

class TimeMachineLocalRealRunnerTests(LocalGenerationTests):
    """Inherit the accepted 25 Local tests plus new TM integration cases."""
    def setUp(self):
        super().setUp()
        self.tmp_store=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_store.cleanup)
        self.store=TimeMachineStore(Path(self.tmp_store.name)/'tm.json')
        self.track_id='local:'+'1'*32
        self.ns['_local_test_metadata']=lambda path: {'track_id':self.direct_id,
              'title':'Original', 'artist':'Test', 'codec':'FLAC', 'sample_rate':44100, 'bit_depth':16}
        self.ns['_disarm_queue_auto_advance']=lambda reason: self.auto_advance.append(('disarm',reason))
        self.ns['_TM_TRANSPORT_LOCK']=threading.Lock()
        self.ns['_TM_TRANSPORT_PLANNER']=None
        self.ns['TimeMachineTransportPlanner']=TimeMachineTransportPlanner
        self.ns['_time_machine_http_bridge']=lambda:types.SimpleNamespace(store=self.store)
        self.ns['_finalize_end_of_queue_playback']=lambda reason, _tm_idle_generation=None:self.invalidations.append(('finalize',reason))
        self.ns['_local_test_roots']=lambda:[self.temp.name]
        self.ns['_tm_report_local_handover_failure']=lambda ticket:None
        exec(RUNNERS,self.ns)
        self.added=self.store.add(self.track_id,{'title':'Exact Original'})
        self.entry_id=self.added['entry_id']

    def select(self):
        return self.ns['_time_machine_transport_planner']().select(self.entry_id)

    def run_local(self):
        self.glib.idle()
        self.glib.idle()

    def test_01_tm_local_dispatch_remains_private_no_public_transport_endpoint(self):
        source=(SRC/'main_headless.py').read_text()
        self.assertIn('/api/time-machine/transport',source)
        self.assertNotIn('/api/time-machine/play',source)
        self.assertIn('TimeMachineTransportPlanner',source)

    def test_02_select_pending_then_commits_actual_local_handover(self):
        self.assertEqual(self.select()['outcome'],'pending')
        self.assertEqual(self.coord.snapshot()['phase'],'resolving')
        self.assertEqual(self.player.events,[])
        self.run_local()
        self.assertEqual(self.player.events[:3],[('stop',),('load','file://'+str(self.real)),('play',)])
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
        self.assertEqual(self.coord.snapshot()['playback_origin'],'time_machine')
        self.assertEqual(self.coord.snapshot()['active_tm_entry_id'],self.entry_id)
        self.assertEqual(self.ns['LOCAL_PLAYBACK_CONTEXT']['context_type'],'time_machine')

    def test_03_tm_never_replaces_normal_queue_or_shuffle(self):
        before=(list(self.ns['PLAY_QUEUE']),list(self.ns['ORIGINAL_QUEUE']),self.ns['QUEUE_INDEX'])
        self.select();self.run_local()
        after=(list(self.ns['PLAY_QUEUE']),list(self.ns['ORIGINAL_QUEUE']),self.ns['QUEUE_INDEX'])
        self.assertEqual(before,after)
        self.assertEqual(self.store.snapshot()['count'],1)

    def test_04_tm_disarms_normal_queue_auto_advance(self):
        self.select();self.run_local()
        self.assertEqual(self.auto_advance,[('disarm','time-machine-local')])

    def test_05_stale_original_local_resolution_cannot_preempt_radio(self):
        self.select()
        self.coord.begin_other(Origin.RADIO,'station')
        self.glib.idle()
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.coord.snapshot()['playback_origin'],'radio')

    def test_06_stale_pending_local_player_callback_rejected(self):
        self.select();self.glib.idle()
        self.assertEqual(len(self.glib.idles),1)
        self.coord.begin_other(Origin.DIRECT,'other')
        self.glib.idle()
        self.assertEqual(self.player.events,[])

    def test_07_stale_dac_retry_rejected(self):
        self.setup_wait=True
        self.select();self.run_local()
        self.assertEqual(len(self.glib.timeouts),1)
        self.coord.begin_other(Origin.RADIO,'new station')
        self.glib.run_delay(1500)
        self.assertEqual(self.player.events,[])

    def test_08_valid_dac_retry_commits(self):
        self.setup_wait=True
        self.select();self.run_local()
        self.glib.run_delay(1500)
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
        self.assertEqual(self.player.events[-1],('play',))

    def test_09_missing_local_original_stops_without_mutating_collection(self):
        self.ns['_local_test_roots']=lambda:[]
        self.select();self.glib.idle()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(len(self.invalidations),1)
        self.assertEqual(self.store.snapshot()['count'],1)
        self.assertEqual(self.player.events,[])

    def test_10_audio_output_failure_settles_pending_tm(self):
        E=self.ns['AudioOutputUnavailable']
        self.ns['_ensure_audio_output_for_playback']=lambda reason:(_ for _ in ()).throw(E())
        self.select();self.run_local()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.store.snapshot()['count'],1)
        self.assertFalse(any(e[0]=='load' for e in self.player.events))

    def test_11_exact_identity_disallows_context_forgery(self):
        ticket=self.coord.begin_tm(self.store,self.entry_id)
        result=self.ns['_local_library_play_payload']({'id':self.track_id,'context_type':'local'},_tm_ticket=ticket)
        self.assertEqual(result['error'],'invalid_time_machine_context')
        self.assertEqual(self.player.events,[])

    def test_12_other_recording_rejected_before_audio(self):
        ticket=self.coord.begin_tm(self.store,self.entry_id)
        result=self.ns['_local_library_play_payload']({'id':'local:'+'2'*32,'context_type':'time_machine','context_id':self.entry_id},_tm_ticket=ticket)
        self.assertEqual(result['error'],'superseded_playback')
        self.assertEqual(self.player.events,[])

    def test_13_local_cue_boundary_tm_uses_planner_not_normal_next(self):
        self.select();self.glib.idle();self.glib.idle()
        ticket=self.coord.current_ticket()
        self.player.position=40.0
        self.ns['LOCAL_PLAYBACK_CONTEXT'].update(cue_end_seconds=40)
        self.ns['LOCAL_CUE_BOUNDARY_TOKEN']=6
        self.ns['_monitor_local_cue_boundary'](6,40,_tm_ticket=ticket)
        self.assertEqual(len(self.glib.idles),1)
        self.glib.idle()
        self.assertNotEqual(ticket,self.coord.current_ticket())
        self.assertEqual(self.coord.snapshot()['playback_origin'],'time_machine')
        self.assertEqual(self.auto_advance.count('next'),0)

    def test_14_old_cue_boundary_does_not_advance_new_selection(self):
        self.select();self.run_local()
        ticket=self.coord.current_ticket()
        self.player.position=40
        self.ns['LOCAL_PLAYBACK_CONTEXT'].update(cue_end_seconds=40)
        self.ns['LOCAL_CUE_BOUNDARY_TOKEN']=6
        self.ns['_monitor_local_cue_boundary'](6,40,_tm_ticket=ticket)
        self.coord.begin_other(Origin.RADIO,'new')
        self.glib.idle()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'radio')

    def test_15_tm_runner_blocks_unimplemented_provider_without_player(self):
        fake=types.SimpleNamespace(source='qobuz',recording_id='qobuz:5',ticket=types.SimpleNamespace(origin=Origin.TIME_MACHINE))
        self.assertEqual(self.ns['_tm_request_original_source'](fake,None),'unavailable')
        self.assertEqual(self.glib.idles,[])
        self.assertEqual(self.player.events,[])

    def test_16_tm_runner_duplicate_local_commit_cannot_start_twice(self):
        self.select();self.run_local()
        ticket=self.coord.current_ticket()
        p=self.ns['_time_machine_transport_planner']()
        self.assertFalse(p.commit_if_current(ticket, lambda:self.player.play()))
        self.assertEqual(sum(e[0]=='play' for e in self.player.events),1)

    def test_17_tm_handover_failure_does_not_stop_newer_source(self):
        self.select()
        t=self.coord.current_ticket()
        self.coord.begin_other(Origin.RADIO,'station2')
        self.ns['_tm_report_local_handover_failure'](t)
        self.assertEqual(self.coord.snapshot()['playback_origin'],'radio')
        self.assertEqual(self.invalidations,[])

    def test_18_cue_timer_stale_cannot_seek_new_owner(self):
        self.select();self.glib.idle()
        self.glib.idle() # start
        ticket=self.coord.current_ticket()
        self.ns['LOCAL_CUE_BOUNDARY_TOKEN']=5
        self.glib.timeout_add(80,lambda:self.ns['_seek_local_cue_start'](5,20,_tm_ticket=ticket))
        self.coord.begin_other(Origin.DIRECT,'local:new')
        self.glib.run_delay(80)
        self.assertFalse(any(e[0]=='seek' for e in self.player.events))

    def test_19_unexpected_local_lookup_failure_settles_pending(self):
        def boom(payload, _tm_ticket=None):
            raise RuntimeError("simulated Local index failure")
        self.ns['_local_library_play_payload']=boom
        self.select();self.glib.idle()
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.store.snapshot()['count'],1)

    def _install_tm_native_eos(self):
        self.player._rust=types.SimpleNamespace(get_media_epoch=lambda:42)
        expose_receipt(self.player, 42)
        self.player._on_eos_callback=mock.Mock()
        self.ns['_TM_EOS_GATE']=NativeEOSGate(self.coord)
        self.ns['_radio_eos_should_ignore']=lambda:False
        self.ns['_qobuz_playback_is_active']=lambda:False
        exec(EOS,self.ns)
        self.ns['install_eos_hook']()

    def test_20_verified_native_tm_eos_advances_planner_not_normal_queue(self):
        self._install_tm_native_eos()
        self.select();self.run_local()
        original=self.coord.current_ticket()
        self.player._on_eos_callback()
        self.assertEqual(self.coord.current_ticket(),original)
        self.assertEqual(len(self.glib.idles),1)
        self.glib.idle()
        self.assertNotEqual(self.coord.current_ticket(),original)
        self.assertEqual(self.coord.snapshot()['playback_origin'],'time_machine')
        self.assertEqual(self.ns['PLAY_QUEUE'],['cloud'])

    def test_21_native_eos_from_stale_tm_ticket_is_discarded(self):
        self._install_tm_native_eos()
        self.select();self.run_local()
        self.coord.begin_normal('cloud')
        self.player._on_eos_callback()
        self.assertEqual(self.glib.idles,[])
        self.assertEqual(self.coord.snapshot()['playback_origin'],'normal')

    def test_22_tm_audio_never_creates_automatic_collection_updates(self):
        before=self.store.snapshot()
        self.select();self.run_local()
        after=self.store.snapshot()
        self.assertEqual([x['entry_id'] for x in before['entries']],
                         [x['entry_id'] for x in after['entries']])
        self.assertEqual(before['automatic_updates'],after['automatic_updates'])
        self.assertEqual(before['collection_revision'],after['collection_revision'])

if __name__=='__main__': unittest.main()
