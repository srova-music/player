"""Production Local/CUE callback generation tests, without service or audio hardware."""
import ast
import pathlib
import sys
import tempfile
import threading
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / 'src'
sys.path.insert(0, str(SRC))
from time_machine_coordinator import Origin, PlaybackCoordinator


class Logger:
    def debug(self, *a, **kw): pass
    def info(self, *a, **kw): pass
    def warning(self, *a, **kw): pass


class Scheduler:
    def __init__(self):
        self.idles = []
        self.timeouts = []
    def idle_add(self, callback, *args):
        self.idles.append(lambda: callback(*args))
        return 1
    def timeout_add(self, delay, callback, *args):
        self.timeouts.append((delay, lambda: callback(*args)))
        return 1
    def idle(self):
        return self.idles.pop(0)()
    def run_delay(self, delay):
        index = next(i for i, (d, fn) in enumerate(self.timeouts) if d == delay)
        _, call = self.timeouts.pop(index)
        return call()


class Player:
    def __init__(self):
        self.events = []
        self.playing = False
        self.position = 0.0
    def load(self, path): self.events.append(('load', path))
    def play(self):
        self.events.append(('play',))
        self.playing = True
    def pause(self):
        self.events.append(('pause',))
        self.playing = False
    def stop(self):
        self.events.append(('stop',))
        self.playing = False
    def seek(self, pos):
        self.events.append(('seek', float(pos)))
        self.position = float(pos)
    def is_playing(self): return self.playing
    def get_position(self): return self.position


def compile_functions(names):
    path = SRC/'main_headless.py'
    tree = ast.parse(path.read_text())
    matches = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if {x.name for x in matches} != set(names):
        raise AssertionError('Production function missing')
    return compile(ast.Module(body=matches, type_ignores=[]), str(path), 'exec')


LOCAL_METHODS = compile_functions({
    'play_local_test_file', '_seek_local_cue_start',
    '_monitor_local_cue_boundary', '_local_library_play_payload',
})


class LocalGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.real = pathlib.Path(self.temp.name)/'sample.flac'
        self.real.write_bytes(b'FLAC-test-not-real-audio')
        self.glib = Scheduler()
        self.player = Player()
        self.coord = PlaybackCoordinator()
        self.track_id = 'local:11112222'
        self.direct_id = 'local-test:abcd1234'
        self.scrobbles = []
        self.invalidations = []
        self.auto_advance = []
        self.setup_wait = False
        self.ns = {
            'logger': Logger(),
            'PlaybackTicket': __import__('time_machine_coordinator').PlaybackTicket,
            'Origin': Origin,
            '_TM_COORDINATOR': self.coord,
            'GLib': self.glib,
            'APP_INSTANCE': types.SimpleNamespace(player=self.player),
            'LOCAL_CUE_BOUNDARY_TOKEN': 0,
            'LOCAL_PLAYBACK_CONTEXT': {},
            'RADIO_MODE': False,
            'CURRENT_RADIO': None,
            'CURRENT_RADIO_METADATA': {},
            '_RADIO_SCROBBLE_CURRENT_KEY': None,
            'CURRENT_STREAM_INFO': {},
            'PLAYBACK_START_TIME': None,
            'PAUSED_PLAYBACK_POSITION': 0,
            'PAUSED_PLAYBACK_TRACK_ID': None,
            'PLAY_QUEUE': ['cloud'],
            'ORIGINAL_QUEUE': ['cloud'],
            'PLAY_QUEUE_META_CACHE': {},
            'PLAY_QUEUE_PENDING_AFTER_CONTEXT': False,
            'QUEUE_INDEX': 0,
            '_QUEUE_LOCK': threading.Lock(),
            'SHUFFLE_ON': False,
            '_ensure_audio_output_for_playback': lambda reason: self.setup_wait,
            '_require_audio_output_for_playback': lambda reason: None,
            'AudioOutputUnavailable': type('AudioOutputUnavailable', (Exception,), {}),
            '_local_test_metadata': lambda path: dict(track_id=self.direct_id, title='Test',
                     artist='Artist', codec='FLAC', sample_rate=44100, bit_depth=16),
            '_local_test_codec': lambda path: 'FLAC',
            '_set_player_live_radio_mode': lambda *a, **kw: None,
            'cancel_scrobble': lambda: None,
            '_set_local_playback_context': lambda meta: self.ns['LOCAL_PLAYBACK_CONTEXT'].update(meta),
            '_cancel_idle_release': lambda: None,
            '_arm_active_queue_auto_advance': lambda: self.auto_advance.append(1),
            '_set_playback_clock_position': lambda pos: None,
            '_seek_resume_position': lambda pos: self.player.seek(pos),
            'start_current_scrobble': lambda *a: self.scrobbles.append(a),
            'build_current_scrobble_track': lambda source: {'source': source},
            'time': types.SimpleNamespace(time=lambda:123.0),
            '_radio_context_active': lambda: False,
            '_player_position_seconds': lambda player: player.get_position(),
            '_is_local_playback_context': lambda: True,
            '_local_cue_has_continuation': lambda: False,
            '_reset_idle_playback_context': lambda: self.invalidations.append('idle-reset'),
            'play_next_track': lambda: self.auto_advance.append('next'),
            '_local_test_roots': lambda: [self.temp.name],
            'local_library_rebuild_running': lambda: False,
            '_path_inside_root': lambda path, root: path.startswith(root+'/'),
            'LocalLibraryIndex': lambda roots: types.SimpleNamespace(
                track_by_id=lambda track_id: {
                    'id':track_id,'path':str(self.real), 'title':'Test',
                    'artist':'Artist','album':'Album','duration':33,
                    'codec':'FLAC','sample_rate':44100,'bit_depth':16,
                    'channels':2,
                },
                album_detail=lambda **kw: {'artwork_url': ''},
            ),
            'LocalLibraryBusyError': type('LocalLibraryBusyError',(Exception,),{}),
            '_local_test_file_uri': lambda path: 'file://'+path,
            '_invalidate_tidal_stream_resolution': lambda reason: self.invalidations.append('tidal'),
            '_invalidate_qobuz_playback': lambda reason: self.invalidations.append('qobuz'),
            'save_queue': lambda: None,
            'os': __import__('os'),
            'Path': pathlib.Path,
        }
        exec(LOCAL_METHODS,self.ns)

    def start(self, source='queue', metadata=None):
        ticket = (self.coord.begin_normal(self.track_id) if source == 'queue'
                  else self.coord.begin_other(Origin.DIRECT, self.direct_id))
        meta = {'track_id':ticket.recording_id, 'title':'Song'}
        if metadata: meta.update(metadata)
        self.ns['play_local_test_file'](
            str(self.real), self.real.as_uri(), playback_meta=meta, _tm_ticket=ticket
        )
        return ticket

    def test_valid_normal_local_start(self):
        ticket = self.start()
        self.assertEqual(self.player.events[:3],[('stop',),('load','file://'+str(self.real)),('play',)])
        self.assertEqual(self.coord.snapshot()['playback_origin'],'normal')
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
        self.assertEqual(len(self.scrobbles),1)
        self.assertEqual(self.ns['LOCAL_PLAYBACK_CONTEXT']['track_id'],ticket.recording_id)

    def test_valid_direct_local_start(self):
        self.start('direct')
        self.assertEqual(self.coord.snapshot()['playback_origin'],'direct')
        self.assertEqual(self.player.events[-1],('play',))

    def test_stale_local_request_no_stop_or_context_write(self):
        old=self.coord.begin_normal(self.track_id)
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.ns['play_local_test_file'](str(self.real), self.real.as_uri(),
                                       playback_meta={'track_id':self.track_id},_tm_ticket=old)
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.ns['LOCAL_PLAYBACK_CONTEXT'],{})

    def test_stale_local_pending_dac_callback(self):
        self.setup_wait=True
        ticket=self.start()
        self.assertEqual(len(self.glib.timeouts),1)
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run_delay(1500)
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.scrobbles,[])
        self.assertEqual(self.coord.snapshot()['playback_origin'],'radio')

    def test_valid_local_pending_dac_callback(self):
        self.setup_wait=True
        self.start()
        self.glib.run_delay(1500)
        self.assertEqual(self.player.events[-1],('play',))

    def test_wrong_recording_identity_rejected(self):
        ticket=self.coord.begin_normal('local:wrong')
        self.ns['play_local_test_file'](str(self.real), self.real.as_uri(),
                                       playback_meta={'track_id':self.track_id},_tm_ticket=ticket)
        self.assertEqual(self.player.events,[])

    def test_delayed_resume_seek_superseded(self):
        self.start(metadata={'_resume_position':13})
        self.assertEqual(len(self.glib.timeouts),1)
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run_delay(700)
        self.assertNotIn(('seek',13),self.player.events)

    def test_delayed_resume_seek_valid(self):
        self.start(metadata={'_resume_position':13})
        self.glib.run_delay(700)
        self.assertIn(('seek',13),self.player.events)

    def test_cue_stale_seek_start(self):
        self.start(metadata={'cue_start_seconds':20,'cue_end_seconds':40})
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run_delay(80)
        self.assertNotIn(('pause',),self.player.events)
        self.assertFalse(any(ev[0]=='seek' for ev in self.player.events))

    def test_cue_stale_between_pause_and_seek(self):
        self.start(metadata={'cue_start_seconds':20,'cue_end_seconds':40})
        self.glib.run_delay(80)
        self.assertIn(('pause',),self.player.events)
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run_delay(150)
        self.assertFalse(any(ev[0]=='seek' for ev in self.player.events))

    def test_cue_stale_between_seek_and_resume(self):
        self.start(metadata={'cue_start_seconds':20,'cue_end_seconds':40})
        self.glib.run_delay(80)
        self.glib.run_delay(150)
        self.assertIn(('seek',20),self.player.events)
        count=sum(ev[0]=='play' for ev in self.player.events)
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run_delay(700)
        self.assertEqual(sum(ev[0]=='play' for ev in self.player.events),count)

    def test_cue_position_observation_failure_preserves_seek(self):
        self.start(metadata={'cue_start_seconds':20,'cue_end_seconds':40})
        def unavailable_position(player):
            raise RuntimeError('no position from device')
        self.ns['_player_position_seconds']=unavailable_position
        for delay in (80,150,700):self.glib.run_delay(delay)
        self.assertIn(('seek',20),self.player.events)
        self.assertEqual(sum(ev[0]=='play' for ev in self.player.events),2)

    def test_cue_valid_seek_and_resume(self):
        self.start(metadata={'cue_start_seconds':20,'cue_end_seconds':40})
        for delay in (80,150,700): self.glib.run_delay(delay)
        self.assertIn(('seek',20),self.player.events)
        self.assertEqual(sum(ev[0]=='play' for ev in self.player.events),2)

    def test_cue_stale_boundary_no_stop(self):
        self.start(metadata={'cue_start_seconds':0,'cue_end_seconds':40})
        self.player.position=40.0
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.run_delay(500)
        self.assertEqual(sum(ev[0]=='stop' for ev in self.player.events),1)
        self.assertEqual(self.invalidations,[])

    def test_cue_boundary_stop_current(self):
        self.start(metadata={'cue_end_seconds':40})
        self.player.position=40.0
        self.glib.run_delay(500)
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(sum(ev[0]=='stop' for ev in self.player.events),2)
        self.assertEqual(self.invalidations,['idle-reset'])

    def test_cue_boundary_continues_current(self):
        self.start(metadata={'cue_end_seconds':40})
        self.player.position=40.0
        self.ns['_local_cue_has_continuation']=lambda:True
        self.glib.run_delay(500)
        self.assertEqual(self.auto_advance[-1],'next')

    def test_local_library_queue_ticket_preserves_normal_queue(self):
        original=list(self.ns['PLAY_QUEUE'])
        ticket=self.coord.begin_normal(self.track_id)
        result=self.ns['_local_library_play_payload']({'id':self.track_id,
                    'context_type':'local_queue'},_tm_ticket=ticket)
        self.assertTrue(result['ok'])
        self.assertEqual(self.ns['PLAY_QUEUE'],original)
        self.assertEqual(self.coord.snapshot()['playback_origin'],'normal')
        self.assertEqual(len(self.glib.idles),1)
        self.glib.idle()
        self.assertEqual(self.player.events[-1],('play',))

    def test_local_library_stale_queue_ticket_no_schedule(self):
        ticket=self.coord.begin_normal(self.track_id)
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        result=self.ns['_local_library_play_payload']({'id':self.track_id,
                    'context_type':'local_queue'},_tm_ticket=ticket)
        self.assertEqual(result['error'],'superseded_playback')
        self.assertEqual(self.glib.idles,[])
        self.assertEqual(self.invalidations,[])

    def test_local_library_direct_claims_origin_before_schedule(self):
        result=self.ns['_local_library_play_payload']({'id':self.track_id,
                    'context_type':'local_queue'})
        self.assertTrue(result['ok'])
        self.assertEqual(self.coord.snapshot()['playback_origin'],'direct')
        self.assertEqual(self.coord.snapshot()['phase'],'resolving')
        self.assertEqual(len(self.glib.idles),1)

    def test_local_library_stale_idle_is_ignored(self):
        result=self.ns['_local_library_play_payload']({'id':self.track_id,
                    'context_type':'local_queue'})
        self.assertTrue(result['ok'])
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.glib.idle()
        self.assertEqual(self.player.events,[])

    def test_direct_file_entry_without_ticket_establishes_direct_origin(self):
        self.ns['play_local_test_file'](str(self.real), self.real.as_uri())
        self.assertEqual(self.coord.snapshot()['playback_origin'],'direct')
        self.assertEqual(self.coord.snapshot()['active_recording_id'],self.direct_id)
        self.assertEqual(self.player.events[-1],('play',))

    def test_audio_ready_without_ticket_is_rejected(self):
        self.ns['play_local_test_file'](str(self.real), self.real.as_uri(),
                                        _audio_ready=True)
        self.assertEqual(self.coord.snapshot()['playback_origin'],'idle')
        self.assertEqual(self.player.events,[])

    def test_metadata_probe_preemption_never_commits(self):
        ticket=self.coord.begin_normal(self.track_id)
        def superseding_probe(path):
            self.coord.begin_other(Origin.RADIO,'radio:station:y')
            return {'track_id':self.track_id,'title':'Late'}
        self.ns['_local_test_metadata']=superseding_probe
        self.ns['play_local_test_file'](str(self.real), self.real.as_uri(),
                                       playback_meta={'track_id':self.track_id},
                                       _tm_ticket=ticket)
        self.assertEqual(self.player.events,[])
        self.assertEqual(self.ns['CURRENT_STREAM_INFO'],{})

    def test_local_library_preempted_before_provider_invalidation(self):
        ticket=self.coord.begin_normal(self.track_id)
        def superseding_audio_check(reason):
            self.coord.begin_other(Origin.RADIO,'radio:station:y')
        self.ns['_require_audio_output_for_playback']=superseding_audio_check
        result=self.ns['_local_library_play_payload'](
            {'id':self.track_id,'context_type':'local_queue'},_tm_ticket=ticket)
        self.assertEqual(result['error'],'superseded_playback')
        self.assertEqual(self.invalidations,[])
        self.assertEqual(self.glib.idles,[])

    def test_run_if_current_does_not_mark_paused_or_playing(self):
        ticket=self.coord.begin_normal(self.track_id)
        ran=[]
        self.assertTrue(self.coord.run_if_current(ticket,lambda:ran.append(True)))
        self.assertEqual(ran,[True])
        self.assertEqual(self.coord.snapshot()['phase'],'resolving')
        self.coord.begin_other(Origin.RADIO,'radio:station:x')
        self.assertFalse(self.coord.run_if_current(ticket,lambda:ran.append(False)))
        self.assertEqual(ran,[True])


if __name__=='__main__': unittest.main()
