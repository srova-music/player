"""G5: test actual Radio handler functions without importing live app or DAC."""
import ast
import threading
from pathlib import Path
import sys
import types
import unittest

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket


class Logger:
    def info(self, *args): pass
    def warning(self, *args): pass
    def debug(self, *args): pass


class Player:
    def __init__(self, exclusive=False):
        self.exclusive_lock_mode = exclusive
        self.calls = []
        self.playing = False
    def is_playing(self): return self.playing
    def set_live_radio_mode(self, value): self.calls.append(('live', value))
    def stop(self):
        self.calls.append(('stop',))
        self.playing = False
    def load(self, url): self.calls.append(('load', url))
    def play(self):
        self.calls.append(('play',))
        self.playing = True


class GLib:
    def __init__(self): self.idle = []; self.timer = []
    def idle_add(self, fn, *args):
        self.idle.append(lambda: fn(*args)); return len(self.idle)
    def timeout_add(self, duration, fn, *args):
        self.timer.append((duration, lambda: fn(*args))); return len(self.timer)
    def run_idle(self): return self.idle.pop(0)()
    def run_timer(self, duration):
        match = next(i for i,(d,_) in enumerate(self.timer) if d==duration)
        return self.timer.pop(match)[1]()


class Registry:
    def __init__(self): self.attached=[]; self.detached=0
    def detach(self): self.detached+=1
    def attach(self,url,cb,station): self.attached.append((url,cb,station))


class ThreadQueue:
    def __init__(self): self.queue=[]
    def Thread(self, target, args=(), **kwargs):
        def start(): self.queue.append((target,args))
        return types.SimpleNamespace(start=start)
    def run(self):
        target,args=self.queue.pop(0)
        return target(*args)


def real_functions(names):
    path=SRC/'main_headless.py'
    tree=ast.parse(path.read_text(encoding='utf-8'))
    selected=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert {n.name for n in selected} == set(names), set(names)-{n.name for n in selected}
    return compile(ast.Module(body=selected,type_ignores=[]), str(path),'exec')


CODE=real_functions({
    '_radio_station_key','_current_radio_key','_radio_player_is_playing',
    '_request_radio_station_start','_finish_radio_start',
    '_cancel_pending_radio_start','play_radio_station',
    'stop_radio','_radio_standby_payload','_set_player_live_radio_mode',
})


class RadioGenerationTests(unittest.TestCase):
    def setUp(self):
        self.coord=PlaybackCoordinator()
        self.glib=GLib()
        self.player=Player()
        self.registry=Registry()
        self.threads=ThreadQueue()
        self.log=[]
        self.prepare_failure=False
        self.radio={'id':'test-1','url':'https://radio.example/test.flac','name':'Test Radio', 'icon':'logo'}
        self.ns={
            '_TM_COORDINATOR':self.coord,'Origin':Origin,'PlaybackTicket':PlaybackTicket,
            'logger':Logger(),'GLib':self.glib,'threading':types.SimpleNamespace(
                RLock=threading.RLock,Thread=self.threads.Thread),
            'time':__import__('time'), 'APP_INSTANCE':types.SimpleNamespace(player=self.player),
            '_RADIO_START_LOCK':threading.RLock(),'_RADIO_STARTING':False,'_RADIO_START_TOKEN':0,
            '_RADIO_LAST_START_AT':0.0,'_RADIO_MIN_RESTART_INTERVAL':3.0,
            '_RADIO_SCROBBLE_CURRENT_KEY':None,'RADIO_MODE':False,
            'CURRENT_RADIO':None,'CURRENT_RADIO_METADATA':{},'CURRENT_STREAM_INFO':{},
            'CURRENT_CONTEXT':{},'PLAYBACK_START_TIME':None,
            'PAUSED_PLAYBACK_POSITION':0.0,'PAUSED_PLAYBACK_TRACK_ID':None,
            'PAUSED_PIPELINE_RELEASED':False,
            '_require_audio_output_for_playback':self.require_audio,
            '_ensure_audio_output_for_playback':self.require_audio,
            'AudioOutputUnavailable':type('AudioOutputUnavailable',(Exception,),{
                'to_payload':lambda self:{'ok':False,'error':'dac_unavailable'}}),
            '_invalidate_tidal_stream_resolution':lambda x:self.log.append(('tidal-invalidate',x)),
            '_invalidate_qobuz_playback':lambda x:self.log.append(('qobuz-invalidate',x)),
            '_disarm_queue_auto_advance':lambda x:self.log.append(('disarm',x)),
            '_clear_local_playback_context':lambda:self.log.append(('clear-local',)),
            'cancel_scrobble':lambda:self.log.append(('cancel-scrobble',)),
            '_set_radio_switching_guard':lambda:self.log.append(('switch-guard',)),
            '_set_current_radio_artwork':lambda a:self.log.append(('artwork',a)),
            '_cancel_idle_release':lambda:self.log.append(('cancel-release',)),
            '_schedule_idle_release':lambda x:self.log.append(('release',x)),
            '_METADATA_REGISTRY':self.registry,
            '_is_radio_paradise_metadata_stream':lambda url:False,
            'probe_flac_technical_info':lambda url:{'codec':'FLAC','sample_rate':48000,'bit_depth':24},
            '_schedule_radio_artwork_lookup':lambda meta:self.log.append(('lookup-art',meta)),
            'handle_radio_scrobble_metadata':lambda meta:self.log.append(('radio-scrobble',meta)),
            '_reset_idle_playback_context':lambda:self.log.append(('idle-reset',)),
            '_status_playback_context':lambda player:{'source':'radio','playback_state':'playing' if player.is_playing() else 'paused'},
        }
        exec(CODE,self.ns)

    def require_audio(self, reason):
        if self.prepare_failure:
            raise self.ns['AudioOutputUnavailable']('no-dac')
        self.log.append(('require-audio',reason))
        return False

    def request(self,station=None,**kw):
        return self.ns['_request_radio_station_start'](station or self.radio,**kw)

    def begin(self,exclusive=False):
        self.player.exclusive_lock_mode=exclusive
        result=self.request()
        self.assertTrue(result.get('ok'),result)
        self.assertFalse(result.get('duplicate'))
        return self.coord.current_ticket()

    def settle(self):
        self.glib.run_idle()
        if not self.player.exclusive_lock_mode:
            self.glib.run_idle()
            self.glib.run_timer(1500)

    def test_direct_radio_claim_before_async_start(self):
        ticket=self.begin()
        self.assertEqual(ticket.origin,Origin.RADIO)
        self.assertEqual(ticket.recording_id,'id:test-1')
        self.assertEqual(self.coord.snapshot()['phase'],'resolving')
        self.assertEqual(self.player.calls,[])
        self.assertEqual(len(self.glib.idle),1)

    def test_nonexclusive_radio_commits(self):
        ticket=self.begin(); self.settle()
        self.assertTrue(self.coord.is_current(ticket))
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
        self.assertIn(('load',self.radio['url']),self.player.calls)
        self.assertEqual(self.player.calls[-1],('play',))
        self.assertEqual(len(self.registry.attached),1)

    def test_exclusive_radio_commits(self):
        ticket=self.begin(exclusive=True); self.settle()
        self.assertTrue(self.coord.is_current(ticket))
        self.assertEqual(self.coord.snapshot()['phase'],'playing')
        self.assertIn(('load',self.radio['url']),self.player.calls)

    def test_stale_initial_idle_refused(self):
        self.begin()
        newer=self.coord.begin_normal('tidal:new')
        self.glib.run_idle()  # rejected before any second-stage timer exists
        self.assertTrue(self.coord.is_current(newer))
        self.assertNotIn(('load',self.radio['url']),self.player.calls)
        self.assertEqual(self.registry.attached,[])

    def test_stale_delayed_load_refused(self):
        self.begin(); self.glib.run_idle()
        newer=self.coord.begin_normal('tidal:new')
        self.glib.run_idle(); self.glib.run_timer(1500)
        self.assertTrue(self.coord.is_current(newer))
        self.assertFalse(any(x[0]=='load' for x in self.player.calls))

    def test_stale_exclusive_before_idle_refused(self):
        self.begin(exclusive=True)
        newer=self.coord.begin_normal('tidal:new')
        self.glib.run_idle()
        self.assertTrue(self.coord.is_current(newer))
        self.assertEqual(self.registry.attached,[])
        self.assertFalse(any(x[0]=='load' for x in self.player.calls))

    def test_second_radio_switch_invalidates_first_callbacks(self):
        first=self.begin(); self.glib.run_idle()
        new_station=dict(self.radio,id='test-2',url='https://radio.example/two.flac',name='Two')
        result=self.request(new_station)
        self.assertTrue(result['ok']); self.assertFalse(result['duplicate'])
        second=self.coord.current_ticket()
        self.assertNotEqual(first,second)
        self.glib.run_idle()  # first delayed prep
        self.glib.run_timer(1500)  # first audio load rejected
        self.settle() # second start, delayed prep, final load
        self.assertTrue(self.coord.is_current(second))
        self.assertEqual([c for c in self.player.calls if c[0]=='load'],[('load',new_station['url'])])

    def test_duplicate_radio_does_not_claim(self):
        ticket=self.begin()
        result=self.request()
        self.assertTrue(result['duplicate'])
        self.assertTrue(self.coord.is_current(ticket))
        self.assertEqual(len(self.glib.idle),1)

    def test_throttle_radio_does_not_claim(self):
        ticket=self.begin(exclusive=True);self.settle()
        self.player.playing=False
        result=self.request()
        self.assertTrue(result['duplicate'])
        self.assertTrue(self.coord.is_current(ticket))

    def test_missing_identity_fails_closed(self):
        result=self.ns['_request_radio_station_start']({})
        self.assertFalse(result['ok'])
        self.assertIsNone(self.coord.current_ticket())

    def test_dac_failure_does_not_claim(self):
        normal=self.coord.begin_normal('tidal:a')
        self.prepare_failure=True
        result=self.request()
        self.assertFalse(result['ok'])
        self.assertTrue(self.coord.is_current(normal))

    def test_prebound_queued_radio_preserved(self):
        ticket=self.coord.begin_other(Origin.RADIO,'radio:station:1')
        result=self.request(_tm_ticket=ticket)
        self.assertTrue(result['ok'])
        self.assertTrue(self.coord.is_current(ticket))
        self.settle()
        self.assertTrue(self.coord.is_current(ticket))

    def test_stale_prebound_ticket_rejected(self):
        ticket=self.coord.begin_other(Origin.RADIO,'radio:station:1')
        current=self.coord.begin_normal('tidal:new')
        result=self.request(_tm_ticket=ticket)
        self.assertFalse(result['ok'])
        self.assertEqual(result['error'],'superseded_generation')
        self.assertTrue(self.coord.is_current(current))

    def test_unrelated_ticket_type_rejected(self):
        ticket=self.coord.begin_normal('tidal:one')
        result=self.request(_tm_ticket=ticket)
        self.assertFalse(result['ok'])
        self.assertTrue(self.coord.is_current(ticket))

    def test_radio_stop_active_retired_and_releases(self):
        ticket=self.begin(exclusive=True); self.settle()
        stopped=self.ns['stop_radio'](_tm_ticket=ticket)
        self.assertTrue(stopped)
        self.assertIsNone(self.coord.current_ticket())
        self.assertIn(('stop',),self.player.calls)
        self.assertIn(('release',5),self.log)
        self.assertFalse(self.ns['RADIO_MODE'])

    def test_radio_stop_stale_after_normal_cannot_stop(self):
        ticket=self.begin(exclusive=True);self.settle()
        newer=self.coord.begin_normal('tidal:new')
        before=list(self.player.calls)
        self.assertFalse(self.ns['stop_radio'](_tm_ticket=ticket))
        self.assertEqual(self.player.calls,before)
        self.assertTrue(self.coord.is_current(newer))

    def test_radio_stop_stale_after_tm_cannot_stop(self):
        ticket=self.begin(exclusive=True);self.settle()
        newer=self.coord.begin_other(Origin.DIRECT,'local:x')
        before=list(self.player.calls)
        self.assertFalse(self.ns['stop_radio'](_tm_ticket=ticket))
        self.assertEqual(self.player.calls,before)
        self.assertTrue(self.coord.is_current(newer))

    def test_radio_stop_without_ticket_fails_closed(self):
        self.begin(exclusive=True);self.settle()
        before=list(self.player.calls)
        self.assertFalse(self.ns['stop_radio']())
        self.assertEqual(self.player.calls,before)

    def test_radio_stop_twice_no_new_stop(self):
        t=self.begin(exclusive=True);self.settle()
        self.assertTrue(self.ns['stop_radio'](_tm_ticket=t))
        before=list(self.player.calls)
        self.assertFalse(self.ns['stop_radio'](_tm_ticket=t))
        self.assertEqual(before,self.player.calls)

    def test_radio_standby_paused_stops(self):
        self.begin(exclusive=True);self.settle()
        self.player.playing=False
        result=self.ns['_radio_standby_payload']()
        self.assertTrue(result['cleared'])
        self.assertIsNone(self.coord.current_ticket())
        self.assertIn(('idle-reset',),self.log)

    def test_radio_standby_while_playing_no_stop(self):
        ticket=self.begin(exclusive=True);self.settle()
        result=self.ns['_radio_standby_payload']()
        self.assertFalse(result['cleared'])
        self.assertTrue(self.coord.is_current(ticket))

    def test_radio_standby_non_radio_owner_no_stop(self):
        ticket=self.begin(exclusive=True);self.settle()
        new=self.coord.begin_normal('tidal:new')
        self.player.playing=False
        before=list(self.player.calls)
        result=self.ns['_radio_standby_payload']()
        self.assertFalse(result['cleared'])
        self.assertTrue(self.coord.is_current(new))
        self.assertEqual(self.player.calls,before)

    def test_radio_probe_current_updates_metadata(self):
        self.begin(exclusive=True);self.settle()
        self.threads.run()
        self.assertEqual(self.ns['CURRENT_STREAM_INFO']['sample_rate'],48000)

    def test_radio_probe_stale_does_not_update_metadata(self):
        self.begin(exclusive=True);self.settle()
        self.coord.begin_normal('tidal:new')
        self.threads.run()
        # Radio prep sets it to None, no stale probe may fill a value.
        self.assertIsNone(self.ns['CURRENT_STREAM_INFO'].get('sample_rate'))

    def test_radio_metadata_current_updates(self):
        self.begin(exclusive=True);self.settle()
        self.registry.attached[0][1]({'raw':'station','artist':'A','title':'B'})
        self.assertEqual(self.ns['CURRENT_RADIO_METADATA']['title'],'B')
        self.assertTrue(any(x[0]=='radio-scrobble' for x in self.log))

    def test_radio_metadata_stale_no_side_effect(self):
        self.begin(exclusive=True);self.settle()
        callback=self.registry.attached[0][1]
        self.coord.begin_normal('tidal:new')
        before=list(self.log)
        callback({'raw':'stale'})
        self.assertEqual(self.log,before)
        self.assertEqual(self.ns['CURRENT_RADIO_METADATA'],{})

    def test_stale_radio_flag_does_not_block_new_claim(self):
        original=self.begin(exclusive=True);self.settle()
        self.coord.begin_normal('tidal:new')
        # An old radio context may remain briefly while a new provider resolves.
        self.player.playing=False
        result=self.request()
        self.assertTrue(result['ok'])
        self.assertFalse(result['duplicate'])
        self.assertNotEqual(self.coord.current_ticket(),original)
        self.assertEqual(self.coord.current_ticket().origin,Origin.RADIO)

    def test_radio_stop_route_does_not_invalidate_unrelated_provider(self):
        path=(SRC/'main_headless.py').read_text(encoding='utf-8')
        block=path.split('if self.path == "/api/radio/stop":',1)[1].split('if self.path == "/api/radio/standby":',1)[0]
        self.assertNotIn('_invalidate_tidal_stream_resolution(',block)
        self.assertIn('ticket=_radio_stop_ticket',block)

    def test_radio_standby_route_does_not_invalidate_unrelated_provider(self):
        path=(SRC/'main_headless.py').read_text(encoding='utf-8')
        block=path.split('if self.path == "/api/radio/standby":',1)[1].split('if self.path == "/tidal/pause":',1)[0]
        self.assertNotIn('_invalidate_tidal_stream_resolution(',block)

    def test_queue_not_changed_by_radio_stop(self):
        playlist=['tidal:a','tidal:b']
        self.ns['PLAY_QUEUE']=playlist
        ticket=self.begin(exclusive=True);self.settle()
        self.assertTrue(self.ns['stop_radio'](_tm_ticket=ticket))
        self.assertEqual(playlist,['tidal:a','tidal:b'])


if __name__=='__main__':unittest.main()
