"""Real V2.1 main_headless play_queue_index, isolated without live player/provider.

AST extraction exercises actual production function; all outside globals are fake
callbacks, and no default TimeMachineStore is ever instantiated.
"""
import ast
import importlib.util
import pathlib
import sys
import threading
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / 'src'
sys.path.insert(0, str(SRC))
from time_machine_coordinator import PlaybackCoordinator, Origin, PlaybackTicket


class DummyLogger:
    def info(self, *args, **kwargs): pass
    def warning(self, *args, **kwargs): pass
    def debug(self, *args, **kwargs): pass


class MockPlayer:
    def __init__(self):
        self.loads = []
        self.plays = 0
    def load(self, uri): self.loads.append(uri)
    def play(self): self.plays += 1


class Scheduled:
    def __init__(self):
        self.idle = []
        self.timeout = []
    def idle_add(self, callback, *args):
        self.idle.append(lambda: callback(*args))
        return 1
    def timeout_add(self, delay, callback, *args):
        self.timeout.append((delay, lambda: callback(*args)))
        return 1
    def run_idle(self):
        while self.idle:
            self.idle.pop(0)()
    def run_timeout(self):
        delay, callback = self.timeout.pop(0)
        callback()
        return delay


class ImmediateThread:
    def __init__(self, *, target, **kwargs): self.target = target
    def start(self): self.target()


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.glib = Scheduled()
        self.coordinator = PlaybackCoordinator()
        self.player = MockPlayer()
        self.backend = types.SimpleNamespace(
            session=types.SimpleNamespace(
                track=lambda track_id: types.SimpleNamespace(
                    name='One', duration=23,
                    artist=types.SimpleNamespace(name='Artist', id='2'),
                    album=types.SimpleNamespace(name='Album', id='3', cover=None),
                    audio_quality='LOSSLESS',
                ),
            ),
            get_stream_url=lambda t: 'https://example.invalid/flac',
            _last_stream_bit_depth=16,
            _last_stream_sample_rate=44100,
        )
        self.pending = None
        self.serial = 0
        self.seeks = []
        self.output_setup = False
        self.scrobbles = []
        self.output_checks = []
        tree = ast.parse((SRC / 'main_headless.py').read_text())
        functions = [x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == 'play_queue_index']
        assert len(functions) == 1
        def begin(index, track_id):
            self.serial += 1
            self.pending = (self.serial, index, track_id)
            return self.serial
        def matches(token, index, track_id, consume=False):
            valid = self.pending == (token, index, track_id)
            if valid and consume:
                self.pending = None
            return valid
        def setup(reason):
            return self.output_setup
        def require(reason):
            self.output_checks.append(reason)
        self.ns = {
            'logger': DummyLogger(),
            '_TM_COORDINATOR': self.coordinator,
            'Origin': Origin,
            'PlaybackTicket': PlaybackTicket,
            'PLAY_QUEUE': ['12345'],
            'QUEUE_INDEX': 0,
            'PLAY_QUEUE_META_CACHE': {},
            '_queue_item_source': lambda track_id, meta: 'tidal',
            '_ensure_audio_output_for_playback': setup,
            '_require_audio_output_for_playback': require,
            'AudioOutputUnavailable': type('AudioOutputUnavailable', (Exception,), {}),
            'GLib': self.glib,
            'APP_INSTANCE': types.SimpleNamespace(player=self.player, backend=self.backend),
            '_clear_local_playback_context': lambda: None,
            'cancel_scrobble': lambda: None,
            '_set_player_live_radio_mode': lambda *args: None,
            '_invalidate_qobuz_playback': lambda *args: None,
            '_invalidate_tidal_stream_resolution': lambda *args: None,
            'CURRENT_STREAM_INFO': {},
            'CURRENT_CONTEXT': {},
            '_begin_tidal_stream_resolution': begin,
            '_tidal_stream_resolution_matches': matches,
            '_RADIO_SCROBBLE_CURRENT_KEY': None,
            'PAUSED_PLAYBACK_POSITION': 0,
            'PAUSED_PLAYBACK_TRACK_ID': None,
            'PLAY_QUEUE_PENDING_AFTER_CONTEXT': False,
            'PLAYBACK_START_TIME': None,
            '_cancel_idle_release': lambda: None,
            'threading': types.SimpleNamespace(Thread=ImmediateThread),
            '_arm_active_queue_auto_advance': lambda: None,
            'parse_quality_from_log': lambda _: (16, 44100),
            '_set_playback_clock_position': lambda pos: None,
            '_seek_resume_position': lambda pos: self.seeks.append(pos),
            'start_current_scrobble': lambda *args: self.scrobbles.append(args),
            'build_current_scrobble_track': lambda source: {'source': source},
            'time': types.SimpleNamespace(time=lambda: 1234),
            '_QUEUE_LOCK': threading.Lock(),
        }
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(SRC/'main_headless.py'), 'exec'), self.ns)
        self.run = self.ns['play_queue_index']

    def test_normal_ingress_before_resolver(self):
        self.run(0)
        snap = self.coordinator.snapshot()
        self.assertEqual(snap['playback_origin'], 'normal')
        self.assertEqual(snap['active_recording_id'], '12345')
        self.assertEqual(snap['phase'], 'resolving')
        self.assertEqual(self.player.loads, [])
        self.assertEqual(len(self.glib.idle), 1)

    def test_valid_async_handover_commits_metadata_and_audio(self):
        self.run(0)
        self.glib.run_idle()
        self.assertEqual(self.player.loads, ['https://example.invalid/flac'])
        self.assertEqual(self.player.plays, 1)
        self.assertEqual(self.coordinator.snapshot()['phase'], 'playing')
        self.assertEqual(self.ns['CURRENT_CONTEXT']['track_id'], '12345')
        self.assertEqual(len(self.scrobbles), 1)

    def test_stale_tidal_completion_rejected_after_radio_claim(self):
        self.run(0)
        self.coordinator.begin_other(Origin.RADIO, 'radio:station:x')
        self.glib.run_idle()
        self.assertEqual(self.player.loads, [])
        self.assertEqual(self.player.plays, 0)
        self.assertEqual(self.ns['CURRENT_CONTEXT'], {})

    def test_replay_same_track_stale_first_result(self):
        self.run(0)
        self.run(0)
        self.glib.run_idle()
        self.assertEqual(self.player.plays, 1)
        self.assertEqual(self.coordinator.snapshot()['playback_generation'], 2)

    def test_stale_dac_delay_never_reaches_provider(self):
        self.output_setup = True
        self.run(0)
        self.assertEqual(len(self.glib.timeout), 1)
        self.coordinator.begin_other(Origin.DIRECT, 'local:another')
        self.glib.run_timeout()
        self.assertEqual(self.pending, None)
        self.assertEqual(self.player.loads, [])

    def test_valid_dac_delay_carries_ticket(self):
        self.output_setup = True
        self.run(0)
        self.glib.run_timeout()
        self.assertEqual(len(self.glib.idle), 1)
        self.glib.run_idle()
        self.assertEqual(self.player.plays, 1)
        self.assertEqual(self.coordinator.snapshot()['playback_generation'], 1)

    def test_stale_resume_seek_rejected(self):
        self.run(0, _resume_position=13.0)
        self.glib.run_idle()
        self.assertEqual(len(self.glib.timeout), 1)
        self.coordinator.begin_other(Origin.RADIO, 'radio:new')
        self.glib.run_timeout()
        self.assertEqual(self.seeks, [])

    def test_valid_resume_seek(self):
        self.run(0, _resume_position=13.0)
        self.glib.run_idle()
        self.glib.run_timeout()
        self.assertEqual(self.seeks, [13.0])

    def test_no_negative_or_missing_index_claim(self):
        self.run(-1)
        self.run(9)
        self.assertEqual(self.coordinator.snapshot()['playback_generation'], 0)

    def test_external_completion_without_ticket_fails_closed(self):
        self.run(0, _audio_ready=True)
        self.assertEqual(self.coordinator.snapshot()['playback_generation'], 0)
        self.assertEqual(self.player.plays, 0)

    def test_same_recording_but_wrong_old_ticket_rejected(self):
        self.run(0)
        old = self.coordinator._active
        self.coordinator.begin_normal('12345')
        self.run(0, _audio_ready=True, _tm_ticket=old)
        self.assertEqual(len(self.glib.idle), 1)
        self.glib.run_idle()
        self.assertEqual(self.player.plays, 0)

    def test_structural_boundaries_remain_disabled(self):
        source = (SRC/'main_headless.py').read_text()
        self.assertIn('if self.path == "/api/time-machine/action":', source)
        self.assertNotIn('self.path == "/api/time-machine/play"', source)
        self.assertIn('_qobuz_test_play_payload(', source)
        self.assertIn('_local_library_play_payload(payload)', source)


if __name__ == '__main__':
    unittest.main()
