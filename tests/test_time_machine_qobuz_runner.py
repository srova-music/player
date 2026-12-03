"""G10: internal original-Qobuz TM selection reuses the real Q4 final handover.

Actual production functions are AST-extracted into a closed fake device/provider
namespace. Real TimeMachineStore, PlaybackCoordinator, TransportPlanner are used.
No installed runtime, loopback listener, network or external DAC is accessed.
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
MAIN=ROOT/'src/main_headless.py'
sys.path.insert(0,str(ROOT/'src'))
sys.path.insert(0,str(ROOT/'tests'))
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin,PlaybackCoordinator,PlaybackTicket
from time_machine_transport import TimeMachineTransportPlanner
import test_time_machine_qobuz_generation as qfixtures
import test_time_machine_direct_qobuz_generation as directfixtures
from time_machine_transport import SourceRequest

FUNCTIONS={
 '_time_machine_transport_planner','_tm_request_original_source',
 '_tm_resolve_original_qobuz','_tm_qobuz_settle_unavailable',
 '_tm_qobuz_queue_ticket_current','_qobuz_queue_context_matches',
 '_complete_qobuz_test_play',
}
TREE=ast.parse(MAIN.read_text())
BODY=[n for n in TREE.body if isinstance(n,ast.FunctionDef) and n.name in FUNCTIONS]
assert {n.name for n in BODY}==FUNCTIONS
REAL=compile(ast.Module(body=BODY,type_ignores=[]),str(MAIN),'exec')

class TMQobuzRunnerTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.store=TimeMachineStore(Path(self.tmp.name)/'tm.json')
  self.entry=self.store.add('qobuz:21',{'title':'Original Master','artist':'Qobuz Artist',
                                       'album':'Original Edition','cover':'cover.jpg'})['entry_id']
  self.q=qfixtures.QobuzCommitTests('test_queued_valid_handover_commits_audio_and_context')
  self.q.setUp();self.addCleanup(self.q.tearDown)
  self.ns=self.q.ns
  self.coord=self.q.coordinator
  self.glib=self.q.glib
  self.player=self.q.player
  self.events=self.q.revocations
  self.admitted=[]
  self.stop_calls=[]
  self.ns.update({
   'TimeMachineTransportPlanner':TimeMachineTransportPlanner,
   '_TM_TRANSPORT_PLANNER':None,
   '_TM_TRANSPORT_LOCK':threading.Lock(),
   '_time_machine_http_bridge':lambda:types.SimpleNamespace(store=self.store),
   '_finalize_end_of_queue_playback':lambda reason, _tm_idle_generation=None:self.stop_calls.append(reason),
   '_qobuz_test_play_payload':self.admit,
   'PLAY_QUEUE':['qobuz:9999','tidal:17'], 'ORIGINAL_QUEUE':['qobuz:9999','tidal:17'],
   'QUEUE_INDEX':1,'SHUFFLE_ON':True,'REPEAT_MODE':'all',
   '_QUEUE_LOCK':threading.Lock(),
   '_TM_EOS_GATE':types.SimpleNamespace(bind=lambda p,t:self.events.append(('eos_bind',t))),
  })
  exec(REAL,self.ns)
  qfixtures.Resource.created.clear();qfixtures.Resource.hook=None

 def admit(self,payload,*,_queue_context):
  self.admitted.append((dict(payload),dict(_queue_context)))
  return {'ok':True,'state':'resolving'}

 def select(self,entry=None):
  return self.ns['_time_machine_transport_planner']().select(entry or self.entry)

 def prepare(self):
  result=self.select()
  self.assertEqual(result['outcome'],'pending')
  self.assertEqual(len(self.glib.idle),1)
  self.glib.idle.pop(0)()
  self.assertEqual(len(self.admitted),1)
  return self.admitted[0][1]

 def finish(self,ctx):
  with self.q.fake_source():
   return self.ns['_complete_qobuz_test_play'](9,21,27,self.q.delivered,None,
          _queue_context=ctx,_audio_overlap={'already_ready':True})

 def test_01_tm_dispatch_pending_and_no_audio_side_effects(self):
  result=self.select()
  self.assertEqual(result['outcome'],'pending')
  self.assertEqual(self.coord.snapshot()['phase'],'resolving')
  self.assertEqual(self.player.loads,[])
  self.assertEqual(self.player.plays,0)

 def test_02_original_provider_id_and_q4_format_are_exact(self):
  self.prepare()
  self.assertEqual(self.admitted[0][0],{'track_id':'21','format_id':27})

 def test_03_private_admission_reuses_tm_ticket_no_direct_reclaim(self):
  ctx=self.prepare();ticket=self.coord.current_ticket()
  self.assertEqual(ticket.origin,Origin.TIME_MACHINE)
  self.assertIs(ctx['_tm_ticket'],ticket)
  self.assertIs(ctx['_tm_original_request'].ticket,ticket)
  self.assertNotIn('queue_id',ctx)
  self.assertNotIn('queue_index',ctx)
  self.assertNotIn('_tm_direct_proof',ctx)

 def test_04_exact_original_commits_through_real_shared_player(self):
  ctx=self.prepare();self.finish(ctx)
  self.assertEqual(self.player.loads,['http://127.0.0.1:30000/audio'])
  self.assertEqual(self.player.plays,1)
  self.assertEqual(self.coord.snapshot()['phase'],'playing')

 def test_05_current_context_tm_entry_identity_and_original_id(self):
  ctx=self.prepare();self.finish(ctx)
  self.assertEqual(self.ns['CURRENT_CONTEXT']['track_id'],'qobuz:21')
  self.assertEqual(self.ns['CURRENT_CONTEXT']['context_id'],self.entry)
  self.assertEqual(self.ns['CURRENT_CONTEXT']['context_type'],'time_machine')
  self.assertEqual(self.ns['CURRENT_CONTEXT']['context_title'],'The Listening Room')
  self.assertEqual(self.ns['CURRENT_CONTEXT']['title'],'Original Master')
  self.assertEqual(self.ns['CURRENT_CONTEXT']['artist'],'Qobuz Artist')

 def test_06_qobuz_bridge_has_no_normal_queue_id(self):
  ctx=self.prepare();self.finish(ctx)
  self.assertEqual(self.ns['_QOBUZ_ACTIVE_TRACK_ID'],'21')
  self.assertIsNone(self.ns['_QOBUZ_ACTIVE_QUEUE_ID'])

 def test_07_inactive_normal_queue_and_preferences_preserved(self):
  before=(list(self.ns['PLAY_QUEUE']),list(self.ns['ORIGINAL_QUEUE']),
          self.ns['QUEUE_INDEX'],self.ns['SHUFFLE_ON'],self.ns['REPEAT_MODE'])
  ctx=self.prepare();self.finish(ctx)
  after=(list(self.ns['PLAY_QUEUE']),list(self.ns['ORIGINAL_QUEUE']),
          self.ns['QUEUE_INDEX'],self.ns['SHUFFLE_ON'],self.ns['REPEAT_MODE'])
  self.assertEqual(before,after)

 def test_08_native_eos_binds_exact_tm_ticket(self):
  ctx=self.prepare();self.finish(ctx)
  self.assertIn(('eos_bind',self.coord.current_ticket()),self.events)

 def test_09_scrobble_hardware_armed_false_for_private_tm(self):
  ctx=self.prepare();self.finish(ctx)
  self.assertIn(('hardware_arm',(9,'qobuz:21')),self.events)
  self.assertNotIn(('eos_bind','normal'),self.events)

 def test_10_stale_glib_selection_never_calls_q4(self):
  self.select();self.coord.begin_other(Origin.RADIO,'station')
  self.glib.idle.pop(0)()
  self.assertEqual(self.admitted,[])
  self.assertEqual(self.player.loads,[])

 def test_11_stale_q4_completion_refuses_player_and_loopback(self):
  ctx=self.prepare();self.coord.begin_normal('tidal:next')
  self.finish(ctx)
  self.assertEqual(self.player.loads,[])
  self.assertEqual(self.q.server.published,[])

 def test_12_replay_same_original_does_not_accept_prior_ticket(self):
  first=self.prepare();old=self.coord.current_ticket()
  self.select();self.glib.idle.pop(0)()
  self.finish(first)
  self.assertEqual(self.player.plays,0)
  self.assertNotEqual(old,self.coord.current_ticket())

 def test_13_stale_after_resource_created_unpublished(self):
  ctx=self.prepare();qfixtures.Resource.hook=lambda:self.coord.begin_other(Origin.RADIO,'new')
  self.finish(ctx)
  self.assertTrue(qfixtures.Resource.created[-1].invalidated)
  self.assertEqual(self.q.server.published,[])

 def test_14_invalid_context_cannot_borrow_normal_queue_ticket(self):
  ctx=self.prepare();wrong=self.coord.begin_normal('qobuz:21')
  self.assertFalse(self.ns['_tm_qobuz_queue_ticket_current'](dict(ctx,_tm_ticket=wrong)))

 def test_15_wrong_tm_entry_rejected_by_real_guard(self):
  ctx=self.prepare();self.assertFalse(self.ns['_tm_qobuz_queue_ticket_current'](
       dict(ctx,_tm_original_request=types.SimpleNamespace(ticket=ctx['_tm_ticket'],
          entry_id='tm:not-ours',recording_id='qobuz:21',source='qobuz'))))

 def test_16_wrong_original_id_rejected(self):
  ctx=self.prepare();self.assertFalse(self.ns['_tm_qobuz_queue_ticket_current'](
       dict(ctx,_tm_original_request=types.SimpleNamespace(ticket=ctx['_tm_ticket'],
          entry_id=self.entry,recording_id='qobuz:22',source='qobuz'))))

 def test_17_tm_context_does_not_consult_normal_queue_lock(self):
  ctx=self.prepare();self.ns['_QUEUE_LOCK']=types.SimpleNamespace(
    __enter__=lambda:(_ for _ in ()).throw(AssertionError('queue touched')))
  self.assertTrue(self.ns['_qobuz_queue_context_matches'](ctx))

 def test_18_immediate_q4_auth_or_capacity_error_settles_planner(self):
  self.ns['_qobuz_test_play_payload']=lambda *a,**kw:{'ok':False,'error':'auth'}
  self.select();self.glib.idle.pop(0)()
  self.assertEqual(len(self.glib.idle),1)
  self.glib.idle.pop(0)()
  self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
  self.assertEqual(len(self.stop_calls),1)
  self.assertEqual(self.store.snapshot()['count'],1)

 def test_19_immediate_q4_exception_settles_without_leak(self):
  def fail(*a,**kw):raise RuntimeError('secret')
  self.ns['_qobuz_test_play_payload']=fail
  self.select();self.glib.idle.pop(0)();self.glib.idle.pop(0)()
  self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')

 def test_20_stale_immediate_failure_does_not_stop_newer_source(self):
  self.ns['_qobuz_test_play_payload']=lambda *a,**kw: self.coord.begin_other(Origin.RADIO,'new') or {'ok':False}
  self.select();self.glib.idle.pop(0)()
  self.assertEqual(self.glib.idle,[])
  self.assertEqual(self.coord.snapshot()['playback_origin'],'radio')
  self.assertEqual(self.stop_calls,[])

 def test_21_resolution_error_marks_unavailable_without_loopback(self):
  ctx=self.prepare()
  with self.q.fake_source():
   self.ns['_complete_qobuz_test_play'](9,21,27,None,RuntimeError('network'),_queue_context=ctx)
  self.assertEqual(self.player.plays,0)
  self.assertEqual(len(self.glib.idle),1)
  self.glib.idle.pop(0)()
  self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')

 def test_22_dac_overlap_error_marks_unavailable(self):
  ctx=self.prepare()
  with self.q.fake_source():
   self.ns['_complete_qobuz_test_play'](9,21,27,self.q.delivered,None,
      _queue_context=ctx,_audio_overlap={'error':RuntimeError('device')})
  self.assertEqual(len(self.glib.idle),1)
  self.glib.idle.pop(0)()
  self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')

 def test_23_stale_async_failure_must_not_retire_new_owner(self):
  ctx=self.prepare();self.coord.begin_normal('next')
  with self.q.fake_source():
   self.ns['_complete_qobuz_test_play'](9,21,27,None,RuntimeError('network'),_queue_context=ctx)
  self.assertEqual(self.glib.idle,[])
  self.assertEqual(self.coord.snapshot()['playback_origin'],'normal')

 def test_24_late_failure_does_not_stop_already_committed_tm(self):
  ctx=self.prepare();self.finish(ctx)
  self.ns['_tm_qobuz_settle_unavailable'](ctx)
  self.assertEqual(len(self.glib.idle),1)
  self.glib.idle.pop(0)()
  self.assertEqual(self.coord.snapshot()['phase'],'playing')
  self.assertEqual(self.player.plays,1)

 def test_25_duplicate_handover_rejected_by_planner(self):
  ctx=self.prepare();self.finish(ctx);self.finish(ctx)
  self.assertEqual(self.player.plays,1)

 def test_26_qobuz_tm_kept_recording_unmodified_after_failure(self):
  self.ns['_qobuz_test_play_payload']=lambda *a,**kw:{'ok':False}
  self.select();self.glib.idle.pop(0)();self.glib.idle.pop(0)()
  self.assertEqual(self.store.resolve(self.entry)['recording_id'],'qobuz:21')

 def test_27_bounded_unavailable_fallback_stops_after_one_pass(self):
  second=self.store.add('qobuz:22', {'title':'Other exact original'})['entry_id']
  self.ns['_qobuz_test_play_payload']=lambda *a,**kw:{'ok':False}
  planner=self.ns['_time_machine_transport_planner']()
  self.select();prior=self.coord.current_ticket()
  self.assertEqual(planner.advance(prior)['outcome'],'pending')
  self.assertEqual(self.coord.current_ticket().entry_id,second)
  # Old selection's GLib callback must not start a provider.
  self.glib.idle.pop(0)()
  self.assertEqual(len(self.glib.idle),1)
  # Qobuz 22 fails; bounded successor fallback tries Qobuz 21 once.
  self.glib.idle.pop(0)()
  self.glib.idle.pop(0)()
  self.assertEqual(self.coord.current_ticket().entry_id,self.entry)
  self.glib.idle.pop(0)()
  self.glib.idle.pop(0)()
  self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
  self.assertEqual(self.store.snapshot()['count'],2)
  self.assertEqual(len(self.stop_calls),1)

 def test_28_public_tm_play_routes_remain_disabled(self):
  src=MAIN.read_text()
  self.assertNotIn('/api/time-machine/play',src)
  self.assertIn('/api/time-machine/transport',src)

 def test_29_original_id_validation_blocks_invalid_source_ids(self):
  for bad_id in ('qobuz:0','qobuz:-3','qobuz:x','qobuz:','qobuz:3:4'):
   bad=types.SimpleNamespace(ticket=types.SimpleNamespace(
       origin=Origin.TIME_MACHINE,entry_id='tm:test',recording_id=bad_id),
       entry_id='tm:test',recording_id=bad_id,source='qobuz',metadata={})
   self.assertEqual(self.ns['_tm_request_original_source'](bad,None),'unavailable')
  self.assertEqual(self.glib.idle,[])

 def _real_q4_probe(self):
  # The full existing Q4 preflight/slot/resolver scheduling runs here; only
  # actual provider network and thread execution are mocked.
  obj=directfixtures.DirectIngressTests('test_direct_http_admission_creates_one_direct_ticket')
  obj.setUp()
  exec(compile(ast.Module(body=[n for n in TREE.body if isinstance(n,ast.FunctionDef)
       and n.name in {'_tm_qobuz_queue_ticket_current','_qobuz_queue_context_matches'}],
       type_ignores=[]),str(MAIN),'exec'),obj.ns)
  ticket=obj.coordinator.begin_tm(self.store,self.entry)
  request=SourceRequest(ticket,self.entry,'qobuz:21','qobuz',{'title':'Exact'})
  ctx={'_tm_generation_required':True,'_tm_original_request':request,'_tm_ticket':ticket,
       'meta':{'title':'Exact'}}
  return obj,ctx,ticket

 def test_31_real_q4_admission_retains_tm_ticket_without_direct_claim(self):
  obj,ctx,ticket=self._real_q4_probe()
  result=obj.admit(ctx=ctx)
  self.assertTrue(result['ok'])
  self.assertEqual(obj.coordinator.current_ticket(),ticket)
  self.assertEqual(obj.slots.acquired,1)
  self.assertEqual(len(obj.pending),1)
  self.assertEqual(len(obj.glib.idle),1)

 def test_32_real_q4_auth_failure_does_not_invalidate_tm_ticket(self):
  obj,ctx,ticket=self._real_q4_probe();obj.provider.usable=False
  result=obj.admit(ctx=ctx)
  self.assertEqual(result['error'],'qobuz_authentication_required')
  self.assertEqual(obj.coordinator.current_ticket(),ticket)
  self.assertEqual(obj.slots.acquired,0)

 def test_33_real_q4_busy_slot_does_not_change_tm_generation(self):
  obj,ctx,ticket=self._real_q4_probe();obj.slots.available=False
  result=obj.admit(ctx=ctx)
  self.assertEqual(result['error'],'qobuz_resolution_busy')
  self.assertEqual(obj.coordinator.current_ticket(),ticket)
  self.assertEqual(obj.events,[])

 def test_34_real_q4_stale_entry_rejected_before_provider_mutation(self):
  obj,ctx,ticket=self._real_q4_probe()
  obj.coordinator.begin_other(Origin.RADIO,'later')
  result=obj.admit(ctx=ctx)
  self.assertEqual(result['error'],'superseded_generation')
  self.assertEqual(obj.events,[])
  self.assertEqual(obj.slots.acquired,0)

 def test_30_no_http_or_hardware_update_from_uncommitted_tm(self):
  self.select()
  self.assertEqual(self.ns['CURRENT_CONTEXT'],{})
  self.assertEqual(self.ns['CURRENT_STREAM_INFO'],{})
  self.assertEqual(self.q.server.published,[])

if __name__=='__main__':unittest.main()
