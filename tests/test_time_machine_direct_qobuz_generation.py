"""G7 DIRECT Q4 Qobuz admission, stop, EOS, and final handover regressions.

Actual production functions are AST-extracted. All player, provider, GLib and
thread scheduling are mocked: no DAC, network, persistence, or live backend.
"""
from __future__ import annotations

import ast
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
sys.path.insert(0,str(ROOT/'tests'))
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket
from time_machine_eos import NativeEOSGate
from test_time_machine_qobuz_generation import (
    QobuzCommitTests, Logger, GLib,
)
from test_time_machine_eos_binding import FakePlayer, _real_hook_ns
from test_time_machine_rust_eos_provenance import expose_receipt

MAIN=ROOT/'src/main_headless.py'
TREE=ast.parse(MAIN.read_text(encoding='utf-8'))

def extract(*names):
    actual=[node for node in TREE.body if isinstance(node,ast.FunctionDef) and node.name in names]
    assert {x.name for x in actual}==set(names)
    return compile(ast.Module(body=actual,type_ignores=[]),str(MAIN),'exec')

class Provider:
    CMAF_FORMAT_IDS={27}
    def __init__(self,usable=True):self.usable=usable
    def status(self):return {'usable':self.usable}

class Slots:
    def __init__(self,available=True):self.available=available;self.acquired=0;self.released=0
    def acquire(self,**kw):self.acquired+=1;return self.available
    def release(self):self.released+=1

class DirectIngressTests(unittest.TestCase):
    def setUp(self):
        self.coordinator=PlaybackCoordinator()
        self.player=mock.Mock()
        self.slots=Slots()
        self.provider=Provider()
        self.glib=GLib()
        self.events=[]
        self.pending=[]
        def thread_factory(**kw):
            entry=types.SimpleNamespace(start=lambda:self.pending.append(kw['target']))
            return entry
        self.ns={
            '_TM_COORDINATOR':self.coordinator,'PlaybackTicket':PlaybackTicket,'Origin':Origin,
            'logger':Logger(), 'APP_INSTANCE':types.SimpleNamespace(qobuz_backend=self.provider,player=self.player),
            '_QOBUZ_RESOLUTION_SLOTS':self.slots,
            '_QOBUZ_PLAYBACK_BRIDGE_LOCK':threading.RLock(),
            '_qobuz_playback_is_active':lambda:False,
            '_prepare_qobuz_replacement_pending':lambda *a:self.events.append(('replacement',a)) or None,
            '_invalidate_tidal_stream_resolution':lambda *a:self.events.append(('tidal',a)),
            '_invalidate_qobuz_playback':lambda *a,**kw:self.events.append(('qobuz',a)) or True,
            '_begin_qobuz_stream_resolution':lambda *a:9,
            '_qobuz_stream_resolution_matches':lambda *a,**kw:True,
            '_qobuz_queue_context_matches':lambda _:True,
            '_bind_qobuz_replacement_generation':lambda *a:None,
            '_ensure_audio_output_for_playback':lambda *a:False,
            '_QOBUZ_DELIVERY_HTTP_LOCK':threading.Lock(),
            'AudioOutputUnavailable':RuntimeError,
            'GLib':self.glib,'time':mock.Mock(),'threading':types.SimpleNamespace(Thread=thread_factory),
        }
        exec(extract('_tm_qobuz_queue_ticket_current','_qobuz_test_play_payload'),self.ns)
        self._real_helper=self.ns['_tm_qobuz_queue_ticket_current']

    def admit(self,tid=21, ctx=None):
        return self.ns['_qobuz_test_play_payload']({'track_id':tid,'format_id':27},_queue_context=ctx)

    def test_direct_http_admission_creates_one_direct_ticket(self):
        r=self.admit()
        self.assertTrue(r['ok']);self.assertEqual(r['state'],'resolving')
        ticket=self.coordinator.current_ticket()
        self.assertEqual(ticket.origin,Origin.DIRECT)
        self.assertEqual(ticket.recording_id,'qobuz:21')
        self.assertEqual(len(self.pending),1)
        self.assertEqual(self.slots.acquired,1)
        self.assertIn(('qobuz',('qobuz-track-replacement',)),self.events)

    def test_direct_does_not_change_normal_queue_owner_when_invalid(self):
        prior=self.coordinator.begin_normal('tidal:22')
        self.ns['_qobuz_test_play_payload']({'track_id':'broken','format_id':27})
        self.assertEqual(self.coordinator.current_ticket(),prior)
        self.assertEqual(self.events,[])

    def test_auth_failure_does_not_claim_audio_or_resolver(self):
        self.provider.usable=False
        prior=self.coordinator.begin_other(Origin.RADIO,'radio:test')
        self.assertEqual(self.admit()['error'],'qobuz_authentication_required')
        self.assertEqual(self.coordinator.current_ticket(),prior)
        self.assertEqual(self.slots.acquired,0)

    def test_busy_resolver_does_not_claim_new_generation(self):
        self.slots.available=False
        prior=self.coordinator.begin_normal('qobuz:previous')
        self.assertEqual(self.admit()['error'],'qobuz_resolution_busy')
        self.assertEqual(self.coordinator.current_ticket(),prior)
        self.assertEqual(self.events,[])

    def test_direct_replay_same_track_invalidates_prior_ticket(self):
        self.admit()
        old=self.coordinator.current_ticket()
        self.admit()
        new=self.coordinator.current_ticket()
        self.assertNotEqual(old,new)
        self.assertEqual(new.generation,old.generation+1)

    def test_queued_qobuz_preserves_normal_ticket_and_no_direct_claim(self):
        old=self.coordinator.begin_normal('qobuz:21')
        ctx={'queue_id':'qobuz:21','queue_index':0,'_tm_ticket':old,'_tm_generation_required':True}
        self.admit(ctx=ctx)
        self.assertEqual(self.coordinator.current_ticket(),old)
        self.assertEqual(len(self.pending),1)

    def test_stale_queued_request_does_not_invalidate_provider(self):
        old=self.coordinator.begin_normal('qobuz:21')
        self.coordinator.begin_other(Origin.RADIO,'radio:new')
        ctx={'queue_id':'qobuz:21','queue_index':0,'_tm_ticket':old,'_tm_generation_required':True}
        self.assertEqual(self.admit(ctx=ctx)['error'],'superseded_generation')
        self.assertEqual(self.events,[])

    def test_direct_context_validation_passes_only_current_exact_identity(self):
        ticket=self.coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        ctx={'_tm_ticket':ticket,'_tm_generation_required':True,
             '_tm_direct_proof':True,'_tm_direct_recording_id':'qobuz:21'}
        self.assertTrue(self._real_helper(ctx))
        self.assertFalse(self._real_helper(dict(ctx,_tm_direct_recording_id='qobuz:22')))
        self.assertFalse(self._real_helper(dict(ctx,queue_id='qobuz:21')))
        self.assertFalse(self._real_helper(dict(ctx,queue_index=3)))
        self.assertFalse(self._real_helper(dict(ctx,_tm_ticket=None)))
        self.assertFalse(self._real_helper(dict(ctx,_tm_ticket='forge')))
        self.coordinator.begin_other(Origin.DIRECT,'local:other')
        self.assertFalse(self._real_helper(ctx))

    def test_direct_context_cannot_use_normal_ticket(self):
        ticket=self.coordinator.begin_normal('qobuz:21')
        ctx={'_tm_ticket':ticket,'_tm_generation_required':True,
             '_tm_direct_proof':True,'_tm_direct_recording_id':'qobuz:21'}
        self.assertFalse(self._real_helper(ctx))

    def test_direct_context_rejects_invalid_recording_ids(self):
        for rid in ['qobuz:', 'qobuz:invalid', 'qobuz:0','qobuz:-3','Qobuz:21']:
            ticket=self.coordinator.begin_other(Origin.DIRECT,rid)
            ctx={'_tm_ticket':ticket,'_tm_generation_required':True,
                 '_tm_direct_proof':True,'_tm_direct_recording_id':rid}
            self.assertFalse(self._real_helper(ctx),rid)

    def test_direct_queue_match_bypasses_normal_queue_lock(self):
        exec(extract('_qobuz_queue_context_matches'),self.ns)
        ticket=self.coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        ctx={'_tm_ticket':ticket,'_tm_generation_required':True,
             '_tm_direct_proof':True,'_tm_direct_recording_id':'qobuz:21'}
        self.assertTrue(self.ns['_qobuz_queue_context_matches'](ctx))
        self.coordinator.begin_other(Origin.RADIO,'new:station')
        self.assertFalse(self.ns['_qobuz_queue_context_matches'](ctx))

class DirectHandoverTests(unittest.TestCase):
    fake_source = QobuzCommitTests.fake_source
    run_commit = QobuzCommitTests.run_commit
    tearDown = QobuzCommitTests.tearDown
    """Reuse the accepted real Qobuz commit fixture for DIRECT Q4 contexts."""
    def setUp(self):
        QobuzCommitTests.setUp(self)
        # Extract both real source guards so the test uses production checks.
        exec(extract('_tm_qobuz_queue_ticket_current','_qobuz_queue_context_matches'),self.ns)
        self.ticket=self.coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        self.ctx={'_tm_ticket':self.ticket,'_tm_generation_required':True,
                  '_tm_direct_proof':True,'_tm_direct_recording_id':'qobuz:21'}
        self.ns['_TM_EOS_GATE']=mock.Mock()

    def test_direct_handover_commits_with_no_queue_assignment(self):
        self.run_commit()
        self.assertEqual(self.player.plays,1)
        self.assertIsNone(self.ns['_QOBUZ_ACTIVE_QUEUE_ID'])
        self.assertEqual(self.ns['CURRENT_CONTEXT']['context_type'],'qobuz_q4_test')
        self.assertEqual(self.coordinator.snapshot()['phase'],'playing')
        self.ns['_TM_EOS_GATE'].bind.assert_called_once_with(self.player,self.ticket)

    def test_direct_stale_context_before_dac_has_no_side_effect(self):
        self.coordinator.begin_other(Origin.RADIO,'radio:new')
        self.run_commit()
        self.assertEqual(self.player.plays,0)
        self.assertEqual(self.server.published,[])
        self.assertEqual(self.revocations,[])

    def test_direct_stale_dac_retry_cannot_publish(self):
        self.ns['_ensure_audio_output_for_playback']=lambda *a:True
        with self.fake_source():
            self.commit(9,21,27,self.delivered,None,_queue_context=self.ctx)
        self.assertEqual(len(self.glib.timeout),1)
        self.coordinator.begin_normal('tidal:7')
        with self.fake_source():self.glib.run_timeout()
        self.assertEqual(self.player.loads,[])
        self.assertEqual(self.server.published,[])

    def test_direct_stale_during_resource_creation_cannot_publish(self):
        from test_time_machine_qobuz_generation import Resource
        Resource.hook=lambda:self.coordinator.begin_normal('local:new')
        self.run_commit()
        self.assertEqual(self.server.published,[])
        self.assertEqual(self.player.loads,[])

    def test_direct_queue_id_remains_unset_with_metadata(self):
        self.run_commit()
        self.assertIsNone(self.ns['_QOBUZ_ACTIVE_QUEUE_ID'])
        self.assertIsNone(self.ns['CURRENT_CONTEXT']['context_id'])
        self.assertEqual(self.ns['CURRENT_CONTEXT']['context_title'],'Qobuz Q4 Playback Proof')

class DirectStopTests(unittest.TestCase):
    def setUp(self):
        self.coordinator=PlaybackCoordinator()
        self.player=mock.Mock()
        self.events=[]
        self.was_active=False
        self.resolving=False
        self.ns={'Origin':Origin,'PlaybackTicket':PlaybackTicket,'_TM_COORDINATOR':self.coordinator,
           'logger':Logger(),'APP_INSTANCE':mock.Mock(player=self.player),
           '_qobuz_playback_is_active':lambda:self.was_active,
           '_qobuz_playback_state':lambda:{'resolving':self.resolving},
           '_invalidate_qobuz_playback':lambda *a:self.events.append('invalidate'),
           '_reset_idle_playback_context':lambda:self.events.append('idle'),
           '_schedule_idle_release':lambda *a:self.events.append('release'),}
        exec(extract('_qobuz_test_stop_payload'),self.ns)

    def test_direct_active_stop_retires_generation_and_audio(self):
        ticket=self.coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        self.was_active=True
        result=self.ns['_qobuz_test_stop_payload']()
        self.assertTrue(result['stopped']);self.assertFalse(result['cancelled_resolution'])
        self.assertIsNone(self.coordinator.current_ticket())
        self.player.stop.assert_called_once()
        self.assertEqual(self.events,['invalidate','idle','release'])

    def test_direct_pending_stop_cancels_resolver_without_player_stop(self):
        ticket=self.coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        self.resolving=True
        result=self.ns['_qobuz_test_stop_payload']()
        self.assertTrue(result['cancelled_resolution']);self.assertFalse(result['stopped'])
        self.assertIsNone(self.coordinator.current_ticket())
        self.player.stop.assert_not_called();self.assertEqual(self.events,['invalidate'])

    def test_stale_test_stop_does_not_stop_normal_qobuz(self):
        ticket=self.coordinator.begin_normal('qobuz:21')
        self.was_active=True
        self.assertFalse(self.ns['_qobuz_test_stop_payload']()['stopped'])
        self.assertEqual(self.events,[])
        self.assertEqual(self.coordinator.current_ticket(),ticket)
        self.player.stop.assert_not_called()

    def test_stale_test_stop_does_not_stop_radio(self):
        self.coordinator.begin_other(Origin.RADIO,'station:other')
        self.was_active=True
        self.ns['_qobuz_test_stop_payload']()
        self.player.stop.assert_not_called()
        self.assertEqual(self.events,[])

    def test_direct_local_stop_does_not_stop_qobuz(self):
        ticket=self.coordinator.begin_other(Origin.DIRECT,'local:1')
        self.was_active=True
        self.ns['_qobuz_test_stop_payload']()
        self.assertEqual(self.coordinator.current_ticket(),ticket)
        self.assertEqual(self.events,[])

    def test_stop_after_source_transition_is_noop(self):
        self.coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        next_owner=self.coordinator.begin_normal('tidal:7')
        self.ns['_qobuz_test_stop_payload']()
        self.assertEqual(self.coordinator.current_ticket(),next_owner)
        self.assertEqual(self.events,[])

class DirectEOSTests(unittest.TestCase):
    def test_authenticated_direct_proof_eos_stops_and_retires_without_original_or_queue(self):
        coordinator=PlaybackCoordinator()
        gate=NativeEOSGate(coordinator)
        player=FakePlayer(31)
        original=mock.Mock()
        player._on_eos_callback=original
        ns=_real_hook_ns()
        ns.update(_TM_COORDINATOR=coordinator,_TM_EOS_GATE=gate,
                  APP_INSTANCE=mock.Mock(player=player),
                  _qobuz_playback_is_active=lambda:True,
                  _qobuz_active_queue_id=lambda:'',
                  _qobuz_next_replacement_target_queue_id=lambda:None,
                  _invalidate_qobuz_playback=mock.Mock(),
                  _reset_idle_playback_context=mock.Mock(),
                  _schedule_idle_release=mock.Mock())
        ns['install_eos_hook']()
        ticket=coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        self.assertTrue(gate.bind(player,ticket))
        expose_receipt(player, 31)
        player._on_eos_callback()
        self.assertEqual(player.stop_calls,1)
        self.assertIsNone(coordinator.current_ticket())
        self.assertEqual(coordinator.snapshot()['phase'],'idle')
        original.assert_not_called()
        ns['play_next_track'].assert_not_called()
        ns['_invalidate_qobuz_playback'].assert_called_once_with('qobuz-direct-eos')
        ns['_reset_idle_playback_context'].assert_called_once_with()
        ns['_schedule_idle_release'].assert_called_once_with(1, _tm_idle_generation=ticket.generation + 1)

    def test_direct_unbound_eos_is_ignored(self):
        coordinator=PlaybackCoordinator()
        gate=NativeEOSGate(coordinator)
        player=FakePlayer(31)
        player._on_eos_callback=mock.Mock()
        ns=_real_hook_ns()
        ns.update(_TM_COORDINATOR=coordinator,_TM_EOS_GATE=gate,
                  APP_INSTANCE=mock.Mock(player=player),
                  _qobuz_playback_is_active=lambda:True)
        ns['install_eos_hook']()
        coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        expose_receipt(player, 31)
        player._on_eos_callback()
        self.assertEqual(player.stop_calls,0)
        ns['play_next_track'].assert_not_called()

    def test_direct_stale_eos_after_radio_begins_ignored(self):
        coordinator=PlaybackCoordinator()
        gate=NativeEOSGate(coordinator)
        player=FakePlayer(31)
        player._on_eos_callback=mock.Mock()
        ns=_real_hook_ns()
        ns.update(_TM_COORDINATOR=coordinator,_TM_EOS_GATE=gate,
                  APP_INSTANCE=mock.Mock(player=player),
                  _qobuz_playback_is_active=lambda:True)
        ns['install_eos_hook']()
        ticket=coordinator.begin_other(Origin.DIRECT,'qobuz:21')
        gate.bind(player,ticket)
        new=coordinator.begin_other(Origin.RADIO,'radio:other')
        expose_receipt(player, 31)
        player._on_eos_callback()
        self.assertEqual(coordinator.current_ticket(),new)
        self.assertEqual(player.stop_calls,0)
        ns['play_next_track'].assert_not_called()

if __name__=='__main__':unittest.main()
