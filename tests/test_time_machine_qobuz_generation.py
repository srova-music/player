"""Real production Qobuz queue handover under isolated fake player/provider.

No SROVA import, service-state file, DAC, network or live TimeMachineStore.
Only AST-extracted real production functions are executed.
"""
import ast
from contextlib import contextmanager
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket

class Logger:
    def info(self, *args, **kwargs): pass
    def warning(self, *args, **kwargs): pass
    def debug(self, *args, **kwargs): pass

class Player:
    def __init__(self):
        self.loads = []
        self.plays = 0
    def load(self, uri):
        self.loads.append(uri)
    def play(self):
        self.plays += 1

class Server:
    port = 30000
    def __init__(self):
        self.published = []
        self.invalidations = 0
    def publish(self, resource):
        self.published.append(resource)
        return 'http://127.0.0.1:30000/audio'
    def invalidate(self):
        self.invalidations += 1

class Resource:
    created = []
    hook = None
    def __init__(self, delivery, fetch):
        self.invalidated = False
        self.__class__.created.append(self)
        if callable(self.__class__.hook):
            self.__class__.hook()
    def invalidate(self):
        self.invalidated = True

class GLib:
    def __init__(self):
        self.timeout = []
        self.idle = []
    def timeout_add(self, millis, cb, *args):
        self.timeout.append(lambda: cb(*args))
        return 1
    def idle_add(self, cb, *args):
        self.idle.append(lambda: cb(*args))
        return 1
    def run_timeout(self):
        self.timeout.pop(0)()

MAIN = SRC / 'main_headless.py'
TREE = ast.parse(MAIN.read_text())

def extract(*names):
    body = [node for node in TREE.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    if {x.name for x in body} != set(names):
        raise AssertionError('missing backend function')
    return compile(ast.Module(body=body, type_ignores=[]), str(MAIN), 'exec')

class QobuzCommitTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = PlaybackCoordinator()
        self.player = Player()
        self.server = Server()
        self.glib = GLib()
        self.revocations = []
        self.dac_calls = []
        self.local_clear = 0
        self.delivered = types.SimpleNamespace(sample_rate=44100, bit_depth=16, channels=2,
                                               total_samples=441000, n_segments=1)
        self.ns = {
            'logger': Logger(),
            '_TM_COORDINATOR': self.coordinator,
            'PlaybackTicket': PlaybackTicket,
            'Origin': Origin,
            'GLib': self.glib,
            'APP_INSTANCE': types.SimpleNamespace(player=self.player, qobuz_backend=object()),
            '_qobuz_stream_resolution_matches': lambda *args, **kwargs: True,
            '_qobuz_queue_context_matches': lambda ctx: True,
            '_qobuz_bridge_components': lambda **kw: (None, self.server),
            '_clear_qobuz_replacement_pending': lambda *a, **kw: self.revocations.append(('replacement', a)),
            '_clear_qobuz_hardware_clock_pending': lambda *a, **kw: self.revocations.append(('hardware', a)),
            '_ensure_audio_output_for_playback': lambda why: self.dac_calls.append('ensure') or False,
            '_require_audio_output_for_playback': lambda why: self.dac_calls.append('require'),
            'AudioOutputUnavailable': type('AudioOutputUnavailable', (Exception,), {}),
            '_invalidate_tidal_stream_resolution': lambda why: self.revocations.append(('tidal', why)),
            '_disarm_queue_auto_advance': lambda why: self.revocations.append(('auto', why)),
            '_clear_local_playback_context': lambda: self.revocations.append(('local', True)),
            'cancel_scrobble': lambda: self.revocations.append(('scrobble', True)),
            '_set_player_live_radio_mode': lambda *a, **k: None,
            '_arm_qobuz_hardware_clock_commit': lambda *a, **k: self.revocations.append(('hardware_arm', a)),
            '_cancel_idle_release': lambda: None,
            '_arm_active_queue_auto_advance': lambda: None,
            'CURRENT_STREAM_INFO': {}, 'CURRENT_CONTEXT': {},
            'CURRENT_RADIO_METADATA': {}, 'CURRENT_RADIO': None, 'RADIO_MODE': False,
            'PAUSED_PLAYBACK_POSITION': 0.0, 'PAUSED_PLAYBACK_TRACK_ID': None,
            'PAUSED_PIPELINE_RELEASED': False, 'PLAYBACK_START_TIME': None,
            '_QOBUZ_PLAYBACK_BRIDGE_LOCK': threading.RLock(),
            '_QOBUZ_ACTIVE_TRACK_ID': None, '_QOBUZ_ACTIVE_FORMAT_ID': None, '_QOBUZ_ACTIVE_QUEUE_ID': None,
            '_METADATA_REGISTRY': types.SimpleNamespace(detach=lambda: None),
            '_cancel_pending_radio_start': lambda: None,
            '_set_radio_switching_guard': lambda: None,
            '_set_current_radio_artwork': lambda val: None,
            'time': types.SimpleNamespace(monotonic=lambda: 7),
        }
        exec(extract('_tm_qobuz_queue_ticket_current', '_complete_qobuz_test_play'), self.ns)
        self.commit = self.ns['_complete_qobuz_test_play']
        self.ticket = self.coordinator.begin_normal('qobuz:21')
        self.ctx = {'queue_index': 0, 'queue_id':'qobuz:21', '_tm_ticket':self.ticket,
                    '_tm_generation_required': True, 'meta': {'title':'One','artist':'Artist'}}
        Resource.created.clear()
        Resource.hook = None
        self.resource_mod = types.ModuleType('backend.qobuz_stream')
        self.resource_mod.QobuzVirtualFlacResource = Resource
        self.backend_mod = types.ModuleType('backend')
        self.backend_mod.__path__ = []

    def tearDown(self):
        Resource.hook = None

    @contextmanager
    def fake_source(self):
        with patch.dict(sys.modules, {'backend':self.backend_mod,'backend.qobuz_stream':self.resource_mod}):
            yield

    def run_commit(self, ctx=None, *, overlap=None):
        with self.fake_source():
            return self.commit(9, 21, 27, self.delivered, None,
                               _queue_context=self.ctx if ctx is None else ctx,
                               _audio_overlap=overlap if overlap is not None else {'already_ready': True})

    def test_queued_valid_handover_commits_audio_and_context(self):
        self.run_commit()
        self.assertEqual(len(self.server.published), 1)
        self.assertEqual(self.player.loads,['http://127.0.0.1:30000/audio'])
        self.assertEqual(self.player.plays,1)
        self.assertEqual(self.coordinator.snapshot()['phase'], 'playing')
        self.assertEqual(self.ns['_QOBUZ_ACTIVE_QUEUE_ID'], 'qobuz:21')
        self.assertEqual(self.ns['CURRENT_CONTEXT']['track_id'], 'qobuz:21')
        self.assertIn(('local', True),self.revocations)

    def test_stale_completion_has_no_provider_or_dac_side_effects(self):
        self.coordinator.begin_other(Origin.RADIO,'radio:station:test')
        self.run_commit()
        self.assertEqual(self.server.published,[])
        self.assertEqual(self.player.loads,[])
        self.assertEqual(self.player.plays,0)
        self.assertEqual(self.revocations,[])
        self.assertEqual(self.dac_calls,[])
        self.assertEqual(Resource.created,[])

    def test_stale_commit_after_resource_created_never_publishes(self):
        Resource.hook = lambda: self.coordinator.begin_other(Origin.DIRECT, 'local:elsewhere')
        self.run_commit()
        self.assertEqual(len(Resource.created),1)
        self.assertTrue(Resource.created[0].invalidated)
        self.assertEqual(self.server.published,[])
        self.assertEqual(self.server.invalidations,0)
        self.assertEqual(self.player.loads,[])
        self.assertEqual(self.revocations,[])
        self.assertEqual(self.ns['CURRENT_CONTEXT'],{})

    def test_delayed_dac_wait_rejects_stale_at_reentry(self):
        # Existing wait path schedules a callback, which must retain the ticket.
        self.ns['_ensure_audio_output_for_playback'] = lambda why: self.dac_calls.append('configure') or True
        with self.fake_source():
            self.commit(9, 21, 27, self.delivered, None, _queue_context=self.ctx)
        self.assertEqual(len(self.glib.timeout),1)
        self.coordinator.begin_normal('qobuz:22')
        with self.fake_source():
            self.glib.run_timeout()
        self.assertEqual(self.server.published,[])
        self.assertEqual(self.player.loads,[])
        self.assertEqual(Resource.created,[])

    def test_legacy_direct_qobuz_still_uses_original_handover(self):
        with self.fake_source():
            self.commit(9, 21, 27, self.delivered, None, _queue_context=None,
                        _audio_overlap={'already_ready':True})
        self.assertEqual(self.player.plays,1)
        self.assertIsNone(self.ns['_QOBUZ_ACTIVE_QUEUE_ID'])

    def test_malformed_queued_ticket_rejected(self):
        bad = dict(self.ctx, _tm_ticket='not_a_ticket')
        self.run_commit(bad)
        self.assertEqual(self.server.published,[])
        self.assertEqual(self.player.loads,[])

    def test_required_ticket_missing_rejected_before_publication(self):
        bad = dict(self.ctx)
        bad.pop('_tm_ticket')
        self.run_commit(bad)
        self.assertEqual(self.server.published, [])
        self.assertEqual(self.player.loads, [])

    def test_valid_ticket_with_wrong_queue_id_rejected(self):
        bad = dict(self.ctx, queue_id='qobuz:22')
        self.run_commit(bad)
        self.assertEqual(self.player.plays,0)

class QobuzDispatchTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = PlaybackCoordinator()
        self.ticket = self.coordinator.begin_normal('qobuz:21')
        self.ctx = {'queue_index':0, 'queue_id':'qobuz:21', '_tm_ticket':self.ticket, '_tm_generation_required': True, 'meta':{}}
        self.glib = GLib()
        self.cancelled = []
        self.ns = {
            '_TM_COORDINATOR':self.coordinator,
            'PlaybackTicket':PlaybackTicket, 'Origin':Origin,
            'logger':Logger(),
            '_qobuz_queue_context_matches':lambda context:True,
            '_clear_qobuz_replacement_pending':lambda *a,**kw:self.cancelled.append(a),
            'APP_INSTANCE':types.SimpleNamespace(qobuz_backend=types.SimpleNamespace(status=lambda:{'usable': True},CMAF_FORMAT_IDS={27})),
        }
        exec(extract('_tm_qobuz_queue_ticket_current','_qobuz_test_play_payload'),self.ns)

    def test_stale_dispatch_does_not_acquire_slots_or_invalidate_provider(self):
        self.coordinator.begin_other(Origin.RADIO,'radio:test')
        result = self.ns['_qobuz_test_play_payload']({'track_id':21,'format_id':27},_queue_context=self.ctx)
        self.assertEqual(result['error'],'superseded_generation')
        self.assertEqual(self.cancelled,[])

    def test_invalid_ticket_type_fails_closed_without_backend_calls(self):
        result = self.ns['_qobuz_test_play_payload']({'track_id':21,'format_id':27},_queue_context=dict(self.ctx,_tm_ticket=3))
        self.assertEqual(result['error'],'superseded_generation')

    def test_valid_ticket_passes_initial_guard_to_existing_provider_checks(self):
        calls = []
        self.ns['_QOBUZ_RESOLUTION_SLOTS'] = types.SimpleNamespace(
            acquire=lambda **kw: calls.append('acquire') or False
        )
        result = self.ns['_qobuz_test_play_payload'](
            {'track_id':21,'format_id':27},_queue_context=self.ctx
        )
        self.assertEqual(result['error'],'qobuz_resolution_busy')
        self.assertEqual(calls,['acquire'])


class QobuzQueueIngressTests(unittest.TestCase):
    def setUp(self):
        # Reuse the accepted G1 real-function extraction fixture; tests below
        # alter only the mocked provider classification and queue identity.
        from test_time_machine_tidal_queue_generation import GenerationTests
        self.fixture = GenerationTests('test_normal_ingress_before_resolver')
        self.fixture.setUp()
        self.fixture.ns['PLAY_QUEUE'] = ['qobuz:21']
        self.fixture.ns['_queue_item_source'] = lambda *a: 'qobuz'
        self.fixture.ns['_qobuz_queue_native_track_id'] = lambda tid,meta: 21
        self.fixture.ns['_next_qobuz_resolution_request_serial'] = lambda: 5
        self.fixture.ns['_clear_qobuz_replacement_pending'] = lambda *a, **k: None
        self.contexts = []
        def dispatch(payload, *, _queue_context):
            self.contexts.append(dict(_queue_context))
            return {'ok': True, 'source': 'qobuz'}
        self.fixture.ns['_qobuz_test_play_payload'] = dispatch
        self.fixture.ns['_apply_qobuz_queue_resolution_policy'] = lambda result,*args:result

    def test_queue_dispatch_carries_same_generation_as_coordinator(self):
        self.fixture.run(0)
        self.assertEqual(len(self.contexts),1)
        ctx = self.contexts[0]
        self.assertEqual(ctx['queue_id'],'qobuz:21')
        self.assertEqual(ctx['_tm_ticket'].recording_id,'qobuz:21')
        self.assertEqual(ctx['_tm_ticket'].origin,Origin.NORMAL)
        self.assertTrue(ctx['_tm_generation_required'])
        self.assertTrue(self.fixture.coordinator.is_current(ctx['_tm_ticket']))
        self.assertEqual(self.fixture.ns['PLAY_QUEUE'],['qobuz:21'])

    def test_replay_same_qobuz_track_issues_distinct_tickets(self):
        self.fixture.run(0)
        first = self.contexts[0]['_tm_ticket']
        self.fixture.run(0)
        second = self.contexts[1]['_tm_ticket']
        self.assertNotEqual(first, second)
        self.assertFalse(self.fixture.coordinator.is_current(first))
        self.assertEqual(second.generation,2)

class QobuzDeferredTests(unittest.TestCase):
    def test_deferred_old_request_does_not_restart_old_provider(self):
        coordinator = PlaybackCoordinator()
        old = coordinator.begin_normal('qobuz:21')
        coordinator.begin_other(Origin.RADIO,'radio:station:new')
        invoked = []
        queue_context = {'queue_id':'qobuz:21','queue_index':0,
                         '_tm_ticket':old,'_tm_generation_required': True, 'meta':{}}
        ns = {
            '_TM_COORDINATOR':coordinator,
            'Origin':Origin, 'PlaybackTicket':PlaybackTicket,
            'logger':Logger(),
            '_take_qobuz_deferred_resolution':lambda:{
                'payload':{'track_id':21, 'format_id':27},
                'queue_context':queue_context,
                'target_queue_id':'qobuz:21',
                'request_serial':3,
            },
            '_qobuz_queue_context_matches':lambda _:True,
            '_qobuz_test_play_payload':lambda *a,**kw: invoked.append('dispatch'),
            '_clear_qobuz_replacement_pending':lambda *a,**kw:invoked.append('clear'),
        }
        exec(extract('_tm_qobuz_queue_ticket_current','_drain_qobuz_deferred_resolution'),ns)
        self.assertFalse(ns['_drain_qobuz_deferred_resolution']())
        self.assertEqual(invoked,[])

if __name__ == '__main__':
    unittest.main()
