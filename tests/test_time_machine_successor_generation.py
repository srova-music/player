"""G4: real backend successor functions, isolated from installed SROVA and DAC."""
import ast
from pathlib import Path
import sys
import threading
import types
import unittest

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from time_machine_coordinator import Origin, PlaybackCoordinator


class Logger:
    def info(self, *a, **kw): pass
    def warning(self, *a, **kw): pass
    def debug(self, *a, **kw): pass


class GLibSchedule:
    def __init__(self): self.queue=[]
    def idle_add(self, fn, *args):
        self.queue.append(lambda: fn(*args))
        return 1
    def run(self): return self.queue.pop(0)()


def compile_actual(names):
    path = SRC / 'main_headless.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in found} == set(names)
    return compile(ast.Module(body=found, type_ignores=[]), str(path), 'exec')


CODE = compile_actual({
    '_play_local_context_index', 'play_next_local_track',
    'play_previous_local_track', 'play_next_track',
    '_tm_schedule_normal_queue_transition', '_tm_schedule_normal_queue_end',
    '_tidal_next_payload', '_tidal_prev_payload',
})


class SuccessorGenerationTests(unittest.TestCase):
    def setUp(self):
        self.coord=PlaybackCoordinator()
        self.glib=GLibSchedule()
        self.local_calls=[]
        self.queue_calls=[]
        self.stops=[]
        self.invalidations=[]
        self.local=['local:one','local:two','local:three']
        self.queue=['tidal-a','tidal-b']
        self.context={'track_ids':list(self.local), 'track_id':'local:one',
                      'current_index':0, 'context_type':'local_album',
                      'context_id':'local-album:1','context_title':'Album'}
        self.ns={
            '_TM_COORDINATOR':self.coord,'Origin':Origin,
            'PlaybackTicket':__import__('time_machine_coordinator').PlaybackTicket,
            'logger':Logger(), 'GLib':self.glib,
            'LOCAL_PLAYBACK_CONTEXT':self.context,
            'PLAY_QUEUE':self.queue, 'QUEUE_INDEX':0,
            'PLAY_QUEUE_META_CACHE':{},'_QUEUE_LOCK':threading.Lock(),
            'REPEAT_MODE':'off','RADIO_MODE':False,
            'PLAY_QUEUE_PENDING_AFTER_CONTEXT':False,
            '_queue_item_source':lambda track_id,meta: ('qobuz' if str(track_id).startswith('qobuz:') else 'tidal'),
            '_local_library_play_payload':self._local_play,
            'play_queue_index':self._queue_play,
            '_is_local_album_playback_context':lambda:False,
            '_local_playback_has_queue_position':lambda:False,
            '_tidal_infinite_play_enabled':lambda:False,
            '_effective_infinite_play_provider':lambda:'tidal',
            '_valid_qobuz_infinite_play_seed':lambda *args:True,
            '_finalize_end_of_queue_playback':lambda reason:self.stops.append(reason),
            '_invalidate_tidal_stream_resolution':lambda reason:self.invalidations.append(('tidal',reason)),
            '_cancel_qobuz_for_queue_transition':lambda reason:self.invalidations.append(('qobuz',reason)),
            '_require_audio_output_for_playback':lambda reason:None,
            'AudioOutputUnavailable':type('AudioOutputUnavailable',(Exception,),{}),
            '_cancel_pending_radio_start':lambda:None,
            '_METADATA_REGISTRY':types.SimpleNamespace(detach=lambda:None),
            '_set_radio_switching_guard':lambda:None,
            'CURRENT_RADIO_METADATA':{},'CURRENT_RADIO':None,
            '_set_current_radio_artwork':lambda *args:None,
            'APP_INSTANCE':types.SimpleNamespace(player=object()),
            '_set_player_live_radio_mode':lambda *args,**kw:None,
            'threading':types.SimpleNamespace(Thread=lambda **kw:types.SimpleNamespace(start=lambda:None)),
            '_autofill_queue':lambda:None,
        }
        exec(CODE,self.ns)

    def _local_play(self,payload,_tm_ticket=None):
        self.local_calls.append((dict(payload),_tm_ticket))
        self.context['track_id']=payload['id']
        self.context['current_index']=payload['start_index']
        return {'ok':True}

    def _queue_play(self,index,_tm_ticket=None):
        self.queue_calls.append((index,_tm_ticket))
        return False

    def direct(self):
        return self.coord.begin_other(Origin.DIRECT,self.local[0])

    def normal(self):
        return self.coord.begin_normal(self.queue[0])

    def test_next_local_handover(self):
        t=self.direct()
        self.assertTrue(self.ns['play_next_local_track']())
        self.glib.run()
        self.assertEqual(self.local_calls[0][0]['id'],self.local[1])
        self.assertEqual(self.local_calls[0][1].origin,Origin.DIRECT)
        self.assertEqual(self.coord.snapshot()['active_recording_id'],self.local[1])
        self.assertEqual(self.coord.snapshot()['playback_generation'],t.generation+1)

    def test_next_local_stale_callback(self):
        self.direct();self.ns['play_next_local_track']()
        newer=self.coord.begin_other(Origin.RADIO,'radio:new')
        self.glib.run()
        self.assertEqual(self.local_calls,[])
        self.assertTrue(self.coord.is_current(newer))

    def test_previous_local_handover(self):
        self.context['track_id']=self.local[2]
        self.context['current_index']=2
        old=self.coord.begin_other(Origin.DIRECT,self.local[2])
        self.assertTrue(self.ns['play_previous_local_track']())
        self.glib.run()
        self.assertEqual(self.local_calls[0][0]['id'],self.local[1])
        self.assertFalse(self.coord.is_current(old))

    def test_previous_local_stale_callback(self):
        self.direct();self.ns['play_previous_local_track']()
        self.coord.begin_normal('tidal:new')
        self.glib.run()
        self.assertEqual(self.local_calls,[])

    def test_local_next_repeat_all_wraps(self):
        self.context['track_id']=self.local[2]
        self.context['current_index']=2
        self.ns['REPEAT_MODE']='all'
        self.coord.begin_other(Origin.DIRECT,self.local[2])
        self.assertTrue(self.ns['play_next_local_track']())
        self.glib.run()
        self.assertEqual(self.local_calls[0][0]['id'],self.local[0])

    def test_local_next_end_does_not_schedule(self):
        self.context['track_id']=self.local[2]
        self.context['current_index']=2
        self.coord.begin_other(Origin.DIRECT,self.local[2])
        self.assertFalse(self.ns['play_next_local_track']())
        self.assertEqual(self.glib.queue,[])

    def test_local_context_changed_after_schedule(self):
        self.direct();self.ns['play_next_local_track']()
        self.context['track_ids'][1]='local:other'
        self.glib.run()
        self.assertEqual(self.local_calls,[])
        self.assertEqual(self.coord.snapshot()['active_recording_id'],self.local[0])

    def test_double_local_schedules_only_first_wins(self):
        self.direct()
        self.ns['play_next_local_track']();self.ns['play_next_local_track']()
        self.glib.run();self.glib.run()
        self.assertEqual(len(self.local_calls),1)

    def test_no_bound_local_owner_refused(self):
        self.assertFalse(self.ns['play_next_local_track']())
        self.assertFalse(self.ns['play_previous_local_track']())
        self.assertEqual(self.glib.queue,[])

    def test_normal_next_queue_transition(self):
        t=self.normal()
        self.ns['play_next_track']()
        self.assertEqual(len(self.glib.queue),1)
        self.glib.run()
        self.assertEqual(self.queue_calls[0][0],1)
        self.assertEqual(self.queue_calls[0][1].recording_id,self.queue[1])
        self.assertFalse(self.coord.is_current(t))

    def test_normal_next_stale_callback(self):
        self.normal();self.ns['play_next_track']()
        newer=self.coord.begin_other(Origin.RADIO,'radio:other')
        self.glib.run()
        self.assertEqual(self.queue_calls,[])
        self.assertTrue(self.coord.is_current(newer))

    def test_normal_queue_target_mutated_before_callback(self):
        t=self.normal();self.ns['play_next_track']()
        self.queue[1]='tidal-replaced'
        self.glib.run()
        self.assertEqual(self.queue_calls,[])
        self.assertTrue(self.coord.is_current(t))

    def test_normal_repeat_all_wrap(self):
        self.ns['QUEUE_INDEX']=1
        self.ns['REPEAT_MODE']='all'
        self.coord.begin_normal(self.queue[1])
        self.ns['play_next_track']()
        self.glib.run()
        self.assertEqual(self.queue_calls[0][0],0)
        self.assertEqual(self.queue_calls[0][1].recording_id,self.queue[0])

    def test_normal_repeat_one(self):
        t=self.normal();self.ns['REPEAT_MODE']='one'
        self.ns['play_next_track']();self.glib.run()
        self.assertEqual(self.queue_calls[0][0],0)
        self.assertEqual(self.coord.snapshot()['playback_generation'],t.generation+1)

    def test_normal_end_current_ticket_stops(self):
        self.queue[:] = ['tidal-a']
        t=self.normal();self.ns['play_next_track']()
        self.glib.run()
        self.assertEqual(len(self.stops),1)
        self.assertFalse(self.coord.is_current(t))
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')

    def test_normal_end_stale_callback_does_not_stop(self):
        self.queue[:] = ['tidal-a']
        self.normal();self.ns['play_next_track']()
        newer=self.coord.begin_other(Origin.RADIO,'radio:new')
        self.glib.run()
        self.assertEqual(self.stops,[])
        self.assertTrue(self.coord.is_current(newer))

    def test_time_machine_origin_never_uses_normal_queue(self):
        self.normal();self.coord.begin_other(Origin.RADIO,'radio:current')
        self.ns['play_next_track']()
        self.assertEqual(self.glib.queue,[])
        self.assertEqual(self.queue_calls,[])

    def test_manual_next_captures_generation_at_http_ingress(self):
        self.normal();self.ns['_tidal_next_payload']()
        newer=self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run()
        self.assertEqual(self.queue_calls,[])
        self.assertEqual(self.glib.queue,[])
        self.assertTrue(self.coord.is_current(newer))

    def test_manual_next_idle_queue_preserves_first_next(self):
        self.ns['_tidal_next_payload']()
        self.glib.run()
        self.assertEqual(self.queue_calls[0][0],1)
        self.assertIsNone(self.queue_calls[0][1])

    def test_manual_next_idle_queue_does_not_replay_last(self):
        self.ns['QUEUE_INDEX']=1
        self.ns['_tidal_next_payload']()
        self.assertEqual(self.glib.queue,[])

    def test_manual_next_idle_queue_repeat_all(self):
        self.ns['QUEUE_INDEX']=1
        self.ns['REPEAT_MODE']='all'
        self.ns['_tidal_next_payload']()
        self.glib.run()
        self.assertEqual(self.queue_calls[0][0],0)

    def test_manual_previous_captures_ticket(self):
        self.ns['QUEUE_INDEX']=1
        self.coord.begin_normal('tidal-b')
        self.ns['_tidal_prev_payload']()
        self.glib.run()
        self.assertEqual(self.queue_calls[0][0],0)

    def test_manual_previous_stale(self):
        self.ns['QUEUE_INDEX']=1
        self.coord.begin_normal('tidal-b')
        self.ns['_tidal_prev_payload']()
        self.coord.begin_other(Origin.DIRECT,'local:x')
        self.glib.run()
        self.assertEqual(self.queue_calls,[])

    def test_manual_next_local_context(self):
        self.direct()
        self.ns['_is_local_album_playback_context']=lambda:True
        self.ns['_tidal_next_payload']()
        self.glib.run()
        self.assertEqual(self.local_calls[0][0]['id'],self.local[1])

    def test_manual_prev_local_context(self):
        self.context['track_id']=self.local[1];self.context['current_index']=1
        self.coord.begin_other(Origin.DIRECT,self.local[1])
        self.ns['_is_local_album_playback_context']=lambda:True
        self.ns['_tidal_prev_payload']()
        self.glib.run()
        self.assertEqual(self.local_calls[0][0]['id'],self.local[0])

    def test_coordinator_transition_predecessor_check(self):
        t=self.normal()
        newer=self.coord.begin_other(Origin.RADIO,'radio:new')
        self.assertIsNone(self.coord.transition_if_current(t,Origin.NORMAL,'tidal-b'))
        self.assertTrue(self.coord.is_current(newer))

    def test_coordinator_rejects_bad_validation(self):
        t=self.normal()
        self.assertIsNone(self.coord.transition_if_current(t,Origin.NORMAL,'tidal-b',validate=lambda:False))
        self.assertTrue(self.coord.is_current(t))


if __name__=='__main__': unittest.main()
