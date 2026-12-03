"""G14 real HTTP-branch and coordinator/planner admission regression tests.

All storage is ephemeral; no live service, provider, audio, DAC or network.
The GLib queue is simulated, but the HTTP branch, public request validator,
backend scheduling and real planner/coordinator are executed from production.
"""
from __future__ import annotations

import ast
import io
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SRC=ROOT/'src'
sys.path.insert(0,str(SRC))
from time_machine import TimeMachineStore,TimeMachineError
from time_machine_coordinator import PlaybackCoordinator,Origin,PlaybackTicket
from time_machine_transport import TimeMachineTransportPlanner
from time_machine_http import TimeMachineTransportHTTPBridge,TimeMachineRequestError

MAIN=SRC/'main_headless.py'
MODULE=ast.parse(MAIN.read_text())

def extract_functions(*names):
    defs=[n for n in MODULE.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert set(n.name for n in defs)==set(names)
    return compile(ast.Module(body=defs,type_ignores=[]),str(MAIN),'exec')

CORE=extract_functions('_tm_http_transport_schedule','_time_machine_transport_http_bridge',
                       '_tm_schedule_transport_advance','_tm_schedule_transport_stop')


def handler_branch(method,route):
    handler=next(n for n in MODULE.body if isinstance(n,ast.ClassDef) and n.name=='ControlHandler')
    func=next(n for n in handler.body if isinstance(n,ast.FunctionDef) and n.name==method)
    condition=next(n for n in ast.walk(func) if isinstance(n,ast.If) and ast.unparse(n.test)==f'self.path == {route!r}')
    node=ast.FunctionDef(name='isolated',args=ast.arguments(posonlyargs=[],args=[ast.arg(arg='self')],kwonlyargs=[],kw_defaults=[],defaults=[],vararg=None,kwarg=None),
                         body=[condition,ast.Return(value=ast.Constant(value=None))],decorator_list=[])
    return compile(ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[])),str(MAIN),'exec')

GET=handler_branch('do_GET','/api/time-machine/transport')
POST=handler_branch('do_POST','/api/time-machine/transport')

class Queue:
    def __init__(self):self.events=[]
    def idle_add(self,fn,*args):
        self.events.append(lambda:fn(*args));return len(self.events)
    def run(self):
        fn=self.events.pop(0)
        assert fn() is False
    def flush(self):
        count=0
        while self.events:
            self.run();count+=1
            if count>40:raise AssertionError('unbounded GLib callbacks')

class TransportHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=TimeMachineStore(Path(self.temp.name)/'tm.json')
        self.co=PlaybackCoordinator();self.glib=Queue();self.requests=[];self.stops=[]
        self.plays=[];self.pending=True;self.fail_schedule=False
        self.normal_queue=['normal track must survive'];self.normal_index=0
        def request(req,commit):
            self.requests.append((req,commit))
            if self.pending:return 'pending'
            return 'playing' if commit(req.ticket,lambda:self.play(req)) else 'unavailable'
        self.plan=TimeMachineTransportPlanner(self.store,self.co,request,lambda:self.stops.append('stop'))
        self.ns=dict(Origin=Origin,PlaybackTicket=PlaybackTicket,_TM_COORDINATOR=self.co,_TM_TRANSPORT_PLANNER=self.plan,
                     _TM_TRANSPORT_HTTP_LOCK=__import__('threading').Lock(),
                     _TM_TRANSPORT_HTTP_BRIDGE=None,
                     _time_machine_transport_planner=lambda:self.plan,
                     GLib=self.glib,logger=logging.getLogger(__name__),
                     TimeMachineTransportHTTPBridge=TimeMachineTransportHTTPBridge)
        exec(CORE,self.ns)
        self.ns.update(_tm_schedule_transport_pause=lambda t, **kwargs:self.stops.append('pause'),
                       _tm_schedule_transport_resume=lambda t, **kwargs:self.stops.append('resume'),
                       _tm_schedule_transport_seek=lambda t,pos:self.stops.append(('seek',pos)))
        self.bridge=self.ns['_time_machine_transport_http_bridge']()
        self.ids=[]
        for rid in ('local:'+'1'*32,'123456','qobuz:789'):
            self.ids.append(self.store.add(rid,{'title':rid,'duration':110})['entry_id'])

    def play(self,req):
        self.plays.append(req.recording_id);return True
    def body(self,operation,**kwargs):
        return {'operation':operation,'expected_generation':self.co.snapshot()['playback_generation'],**kwargs}
    def action(self,operation,**kwargs):
        return self.bridge.action(self.body(operation,**kwargs))
    def select(self,entry=None,gen=None,revision=None):
        return self.bridge.action({'operation':'play','entry_id':entry or self.ids[0],
            'expected_generation':self.co.snapshot()['playback_generation'] if gen is None else gen,
            'expected_revision':self.store.snapshot()['collection_revision'] if revision is None else revision})
    def http(self,method='POST',body=None,media='application/json',length=None,path='/api/time-machine/transport'):
        encoded=(json.dumps(body).encode() if isinstance(body,dict) else body) if body is not None else b''
        h=type('Handler',(),{})();h.path=path;h.rfile=io.BytesIO(encoded)
        h.headers={'Content-Type':media,'Content-Length':str(len(encoded) if length is None else length)}
        h.response=None;h.no_store=False
        h._send_json=lambda r,no_store=False:(setattr(h,'response',r),setattr(h,'no_store',no_store))
        ns=dict(_time_machine_transport_http_bridge=lambda:self.bridge,
                TimeMachineRequestError=TimeMachineRequestError,TimeMachineError=TimeMachineError,
                logger=logging.getLogger(__name__),json=json)
        exec(POST if method=='POST' else GET,ns)
        ns['isolated'](h)
        return h
    def activate(self,committed=False):
        self.pending=not committed
        result=self.select();self.assertEqual(result['outcome'],'scheduled')
        self.glib.run();return self.co.current_ticket()

    def test_01_valid_local_play_schedules_not_claims_from_http(self):
        result=self.select()
        self.assertEqual(result['outcome'],'scheduled')
        self.assertEqual(self.co.snapshot()['playback_generation'],0)
        self.assertEqual(self.requests,[])
        self.glib.run();self.assertEqual(self.co.snapshot()['playback_generation'],1)
        self.assertEqual(self.requests[-1][0].source,'local')
    def test_02_duplicate_play_same_generation_only_first_admitted(self):
        gen=self.co.snapshot()['playback_generation'];rev=self.store.snapshot()['collection_revision']
        self.assertEqual(self.select(self.ids[0],gen,rev)['outcome'],'scheduled')
        self.assertEqual(self.select(self.ids[1],gen,rev)['outcome'],'scheduled')
        self.glib.flush();self.assertEqual([r[0].recording_id for r in self.requests],['local:'+'1'*32])
        self.assertEqual(self.co.snapshot()['playback_generation'],1)
    def test_03_new_normal_play_supersedes_delayed_play(self):
        self.select();normal=self.co.begin_normal('unrelated')
        self.glib.flush();self.assertEqual(self.co.current_ticket(),normal)
        self.assertEqual(self.requests,[])
    def test_04_collection_revision_changes_before_glib(self):
        self.select();self.store.add('654321',{'title':'other'})
        self.glib.flush();self.assertEqual(self.requests,[])
        self.assertEqual(self.co.snapshot()['playback_generation'],0)
    def test_05_local_tidal_qobuz_exact_original_ids(self):
        for index,source in enumerate(('local','tidal','qobuz')):
            self.select(self.ids[index]);self.glib.run()
            self.assertEqual(self.requests[-1][0].source,source)
            self.assertEqual(self.requests[-1][0].entry_id,self.ids[index])
    def test_06_no_normal_queue_mutation(self):
        self.activate();self.assertEqual(self.normal_queue,['normal track must survive'])
        self.assertEqual(self.normal_index,0)
    def test_07_play_returns_stale_after_generation_advance(self):
        self.co.begin_other(Origin.RADIO,'station')
        result=self.select(gen=0);self.assertEqual(result['outcome'],'stale');self.assertEqual(self.glib.events,[])
    def test_08_play_returns_stale_on_revision_mismatch(self):
        self.assertEqual(self.select(revision=0)['outcome'],'stale')
    def test_09_play_rejects_unknown_entry(self):
        result=self.select(entry='tm:'+'f'*32);self.assertEqual(result['outcome'],'not_found')
    def test_10_play_requires_exact_payload_fields(self):
        body=self.body('play',entry_id=self.ids[0],expected_revision=3,irrelevant='no')
        with self.assertRaises(TimeMachineRequestError):self.bridge.action(body)
    def test_11_unknown_operation_rejected(self):
        with self.assertRaises(TimeMachineRequestError):self.action('full_listen_confirm')
    def test_12_boolean_generation_rejected(self):
        with self.assertRaises(TimeMachineRequestError):self.bridge.action({'operation':'stop','expected_generation':False})
    def test_13_negative_generation_rejected(self):
        with self.assertRaises(TimeMachineRequestError):self.bridge.action({'operation':'stop','expected_generation':-1})
    def test_14_boolean_revision_rejected(self):
        with self.assertRaises(TimeMachineRequestError):self.bridge.action({'operation':'play','entry_id':self.ids[0], 'expected_generation':0,'expected_revision':True})
    def test_15_nonobject_body_rejected(self):
        for body in ([],None,5,'play'):
            with self.subTest(body=body),self.assertRaises(TimeMachineRequestError):self.bridge.action(body)
    def test_16_get_inactive_cannot_claim_global_idle(self):
        self.co.begin_other(Origin.DIRECT,'proof')
        snap=self.bridge.snapshot();self.assertFalse(snap['authoritative_transport_state_available']);self.assertFalse(snap['tm_active'])
        self.assertEqual(snap['playback_origin'],'direct')
    def test_17_get_pending_is_not_committed(self):
        self.activate();snap=self.bridge.snapshot()
        self.assertTrue(snap['tm_active']);self.assertEqual(snap['phase'],'loading');self.assertFalse(snap['committed'])
    def test_18_get_committed_reports_exact_entry(self):
        self.activate(committed=True);snap=self.bridge.snapshot()
        self.assertTrue(snap['committed']);self.assertEqual(snap['source'],'local')
        self.assertEqual(snap['entry_id'],self.ids[0]);self.assertEqual(snap['phase'],'playing')
    def test_19_stop_rejects_inactive(self):
        self.co.begin_normal('normal')
        self.assertEqual(self.action('stop')['outcome'],'stale')
    def test_20_stop_pending_glib_after_normal_replacement_stale(self):
        self.activate();self.assertEqual(self.action('stop')['outcome'],'scheduled')
        self.co.begin_normal('new');self.glib.flush();self.assertEqual(self.stops,[])
    def test_21_stop_current_retired_only_once(self):
        self.activate();self.assertEqual(self.action('stop')['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.stops,['stop']);self.assertEqual(self.co.snapshot()['playback_origin'],'idle')
    def test_46_http_stop_executes_in_one_glib_dispatch(self):
        ticket = self.activate(committed=True)
        result = self.action("stop")
        self.assertEqual(result["outcome"], "scheduled")
        self.assertEqual(len(self.glib.events), 1)
        self.assertTrue(self.co.is_current(ticket))

        self.glib.run()

        self.assertEqual(len(self.glib.events), 0)
        self.assertEqual(self.stops, ["stop"])
        self.assertEqual(
            self.co.snapshot()["playback_origin"], "idle"
        )

    def test_47_http_stop_cannot_retire_new_normal_playback(self):
        self.activate(committed=True)
        result = self.action("stop")
        self.assertEqual(result["outcome"], "scheduled")

        replacement = self.co.begin_normal("replacement")
        self.glib.run()

        self.assertTrue(self.co.is_current(replacement))
        self.assertEqual(self.stops, [])
        self.assertEqual(len(self.glib.events), 0)

    def test_48_http_next_executes_in_one_glib_dispatch(self):
        old = self.activate(committed=True)
        result = self.action("next")
        self.assertEqual(result["outcome"], "scheduled")
        self.assertEqual(len(self.glib.events), 1)

        self.glib.run()

        self.assertEqual(len(self.glib.events), 0)
        self.assertEqual(self.requests[-1][0].entry_id, self.ids[2])
        self.assertNotEqual(self.co.current_ticket(), old)
        self.assertEqual(self.co.current_ticket().origin, Origin.TIME_MACHINE)
        self.assertEqual(
            self.normal_queue, ["normal track must survive"]
        )

    def test_49_http_previous_executes_in_one_glib_dispatch(self):
        old = self.activate(committed=True)
        result = self.action("previous")
        self.assertEqual(result["outcome"], "scheduled")
        self.assertEqual(len(self.glib.events), 1)

        self.glib.run()

        self.assertEqual(len(self.glib.events), 0)
        self.assertEqual(self.requests[-1][0].entry_id, self.ids[1])
        self.assertNotEqual(self.co.current_ticket(), old)
        self.assertEqual(self.co.current_ticket().origin, Origin.TIME_MACHINE)
        self.assertEqual(
            self.normal_queue, ["normal track must survive"]
        )

    def test_50_stale_http_next_preserves_new_normal_playback(self):
        self.activate(committed=True)
        count = len(self.requests)
        self.assertEqual(self.action("next")["outcome"], "scheduled")

        replacement = self.co.begin_normal("normal-replacement")
        self.glib.run()

        self.assertTrue(self.co.is_current(replacement))
        self.assertEqual(len(self.requests), count)
        self.assertEqual(len(self.glib.events), 0)

    def test_51_stale_http_previous_preserves_new_normal_playback(self):
        self.activate(committed=True)
        count = len(self.requests)
        self.assertEqual(self.action("previous")["outcome"], "scheduled")

        replacement = self.co.begin_normal("normal-replacement")
        self.glib.run()

        self.assertTrue(self.co.is_current(replacement))
        self.assertEqual(len(self.requests), count)
        self.assertEqual(len(self.glib.events), 0)

    def test_22_next_scheduled_advances_tm_only(self):
        self.activate();self.assertEqual(self.action('next')['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.requests[-1][0].entry_id,self.ids[2])
        self.assertEqual(self.normal_queue,['normal track must survive'])
    def test_23_previous_scheduled_wraps(self):
        self.activate();self.assertEqual(self.action('previous')['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.requests[-1][0].entry_id,self.ids[1])
    def test_24_pending_tm_cannot_pause(self):
        self.activate();self.assertEqual(self.action('pause')['outcome'],'not_committed')
    def test_25_committed_pause_uses_glib(self):
        self.activate(committed=True);self.assertEqual(self.action('pause')['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.stops,['pause'])
    def test_26_committed_resume_uses_glib(self):
        self.activate(committed=True);self.assertEqual(self.action('resume')['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.stops,['resume'])
    def test_27_playing_seek_is_blocked(self):
        self.activate(committed=True);self.assertEqual(self.action('seek',position=23)['outcome'],'unsupported_playing_seek')
    def test_28_paused_seek_schedules_position(self):
        ticket=self.activate(committed=True)
        self.co.set_paused_if_current(ticket,True)
        self.assertEqual(self.action('seek',position=23)['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.stops,[('seek',23.0)])
    def test_29_seek_rejects_boolean_nonfinite_negative(self):
        self.activate(committed=True)
        for value in (True,float('nan'),float('inf'),-1,'25'):
            with self.subTest(value=value),self.assertRaises(TimeMachineRequestError):self.action('seek',position=value)
    def test_30_control_stale_after_active_delete(self):
        ticket=self.activate(committed=True)
        self.co.mutate_tm(self.store,'delete',entry_id=ticket.entry_id,confirmed=True,
            expected_generation=ticket.generation,expected_revision=self.store.snapshot()['collection_revision'],
            stop_transport=lambda:self.stops.append('removed'))
        self.assertEqual(self.bridge.action({'operation':'stop','expected_generation':ticket.generation})['outcome'],'stale')
    def test_31_http_post_real_branch(self):
        r=self.http(body={'operation':'play','entry_id':self.ids[1],
            'expected_generation':0,'expected_revision':self.store.snapshot()['collection_revision']})
        self.assertTrue(r.no_store);self.assertEqual(r.response['outcome'],'scheduled')
        self.assertEqual(self.requests,[]);self.glib.flush();self.assertEqual(self.requests[0][0].source,'tidal')
    def test_32_http_get_real_branch(self):
        h=self.http(method='GET');self.assertTrue(h.no_store);self.assertTrue(h.response['ok'])
        self.assertFalse(h.response['tm_active'])
    def test_33_http_post_content_type_rejected(self):
        r=self.http(body={'operation':'stop','expected_generation':0},media='text/plain')
        self.assertEqual(r.response['error'],'invalid_request');self.assertEqual(self.glib.events,[])
    def test_34_http_post_empty_or_oversize_rejected(self):
        for body in (b'',b' '*4097):
            with self.subTest(length=len(body)):
                self.assertFalse(self.http(body=body).response['ok'])
    def test_35_http_post_malformed_json_rejected(self):
        self.assertEqual(self.http(body=b'{no-json').response['error'],'invalid_tm_transport')
    def test_36_http_post_rejects_unknown_or_boolean(self):
        for body in ({'operation':'play','expected_generation':False,'expected_revision':0,'entry_id':self.ids[0]},
                     {'operation':'next','expected_generation':0,'admin':True}):
            with self.subTest(body=body):self.assertEqual(self.http(body=body).response['error'],'invalid_tm_transport')
    def test_37_http_errors_sanitized(self):
        self.bridge.action=lambda _:(_ for _ in ()).throw(RuntimeError('secret'))
        self.assertEqual(self.http(body={'operation':'play'}).response['error'],'tm_transport_failed')
    def test_38_http_get_storage_exception_sanitized(self):
        self.bridge.snapshot=lambda:(_ for _ in ()).throw(RuntimeError('secret'))
        self.assertEqual(self.http(method='GET').response['error'],'tm_transport_unavailable')
    def test_39_scheduler_failure_does_not_claim_playing(self):
        self.bridge.schedule=lambda *args:False
        self.assertEqual(self.select()['error'],'transport_schedule_unavailable')
        self.assertEqual(self.requests,[])
    def test_40_public_routes_exactly_once_without_play_alias(self):
        source=MAIN.read_text()
        self.assertEqual(source.count('if self.path == "/api/time-machine/transport":'),2)
        self.assertNotIn('if self.path == "/api/time-machine/play"',source)
    def test_41_atomic_coordinator_claim_second_fails(self):
        rev=self.store.snapshot()['collection_revision']
        first=self.co.begin_tm(self.store,self.ids[0],expected_revision=rev,expected_generation=0)
        with self.assertRaisesRegex(ValueError,'stale_playback_generation'):
            self.co.begin_tm(self.store,self.ids[1],expected_revision=rev,expected_generation=0)
        self.assertTrue(self.co.is_current(first))
    def test_42_planner_select_stale_claim_no_source_dispatch(self):
        self.assertEqual(self.plan.select(self.ids[0],expected_generation=9)['outcome'],'stale_playback_generation')
        self.assertEqual(self.requests,[])
    def test_43_replay_same_recording_requires_new_generation(self):
        self.activate();gen=self.co.snapshot()['playback_generation']
        self.assertEqual(self.select(self.ids[0],gen=gen)['outcome'],'scheduled')
        self.glib.flush();self.assertEqual(self.co.snapshot()['playback_generation'],gen+1)
    def test_44_http_post_invalid_length(self):
        self.assertEqual(self.http(body=b'{}',length=-1).response['error'],'invalid_request')
        self.assertEqual(self.http(body=b'{}',length='NaN').response['error'],'invalid_request')
    def test_45_status_does_not_require_player_access(self):
        self.activate(committed=True)
        self.assertIn(self.bridge.snapshot()['phase'],('playing','paused'))
        self.assertEqual(self.normal_index,0)

if __name__=='__main__':unittest.main()
