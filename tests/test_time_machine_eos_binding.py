"""G6/R2 native epoch to playback-coordinator binding and real EOS handler tests.

All tests use the extracted actual source functions with mock player/GLib; no
real native library, service HOME, network, DAC or installed runtime is touched.
"""
from __future__ import annotations

import ast
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from time_machine_coordinator import Origin, PlaybackCoordinator
from time_machine_eos import NativeEOSGate
from test_time_machine_rust_eos_provenance import synthetic_receipt, expose_receipt

MAIN = ROOT / 'src/main_headless.py'
AUDIO = ROOT / 'src/_rust/audio.py'


class FakeCore:
    def __init__(self, epoch=1):
        self.epoch = epoch
    def get_media_epoch(self):
        return self.epoch


class FakePlayer:
    def __init__(self, epoch=1):
        self._rust = FakeCore(epoch)
        self._on_eos_callback = None
        self._tm_verified_eos_media_epoch = None
        self.stop_calls = 0
    def stop(self, *, _from_eos=False):
        self.stop_calls += 1
        self._rust.epoch += 1
        self._rust._completion_cut = getattr(self._rust, "_completion_cut", 0) + 1
        return True if _from_eos else None


class NativeEOSBindingTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = PlaybackCoordinator()
        self.gate = NativeEOSGate(self.coordinator)
        self.player = FakePlayer(10)
        self.events = []

    def select(self, key='1'):
        return self.coordinator.begin_normal(key)

    def dispatch(self, epoch=10):
        return self.gate.dispatch(self.player, epoch, lambda ticket: self.events.append(ticket))

    def test_valid_epoch_and_ticket(self):
        ticket = self.select()
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.assertTrue(self.dispatch())
        self.assertEqual(self.events, [ticket])

    def test_old_event_after_new_ticket_selection(self):
        ticket = self.select('1')
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.select('2')
        self.assertFalse(self.dispatch())
        self.assertEqual(self.events, [])

    def test_old_event_during_new_resolution_even_before_native_load(self):
        ticket = self.select('old')
        self.assertTrue(self.gate.bind(self.player, ticket))
        successor = self.select('new')
        self.assertEqual(successor.recording_id, 'new')
        self.assertEqual(self.player._rust.epoch, 10)
        self.assertFalse(self.dispatch())

    def test_old_media_epoch_after_new_native_load_same_recording(self):
        ticket = self.select('same')
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.player._rust.epoch = 11
        successor = self.select('same')
        self.assertTrue(self.gate.bind(self.player, successor))
        self.assertFalse(self.dispatch(10))
        self.assertTrue(self.dispatch(11))
        self.assertEqual(self.events, [successor])

    def test_old_event_after_stop(self):
        ticket = self.select('1')
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.assertTrue(self.coordinator.stop_if_current(ticket, self.player.stop))
        self.assertFalse(self.dispatch())

    def test_old_native_epoch_after_stop_without_coordinator_transition(self):
        ticket = self.select()
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.player.stop()
        self.assertFalse(self.dispatch())

    def test_non_native_player_cannot_bind(self):
        ticket = self.select()
        self.assertFalse(self.gate.bind(object(), ticket))
        self.assertFalse(self.dispatch())

    def test_missing_native_epoch_fails_closed(self):
        ticket = self.select()
        self.player._rust.epoch = None
        self.assertFalse(self.gate.bind(self.player, ticket))
        self.assertFalse(self.dispatch())

    def test_invalid_epoch_inputs(self):
        ticket = self.select()
        self.assertTrue(self.gate.bind(self.player, ticket))
        for bad in [None, False, 0, -3, '10', 9, 11]:
            with self.subTest(bad=bad):
                self.assertFalse(self.dispatch(bad))
        self.assertEqual(self.events, [])

    def test_wrong_player_identity(self):
        ticket = self.select()
        self.assertTrue(self.gate.bind(self.player, ticket))
        other = FakePlayer(10)
        self.assertFalse(self.gate.dispatch(other, 10, self.events.append))

    def test_race_change_generation_before_dispatch_effect(self):
        ticket = self.select()
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.select('replacement')
        self.assertFalse(self.dispatch())

    def test_direct_and_radio_tickets_can_be_bound(self):
        for origin in (Origin.DIRECT, Origin.RADIO):
            ticket = self.coordinator.begin_other(origin, 'track')
            self.assertTrue(self.gate.bind(self.player, ticket))
            self.assertTrue(self.dispatch())
        self.assertEqual([e.origin for e in self.events], [Origin.DIRECT, Origin.RADIO])

    def test_reentrant_coordinator_checks_are_safe(self):
        ticket = self.select()
        self.assertTrue(self.coordinator.commit_if_current(ticket,
            lambda: self.gate.bind(self.player, ticket)))
        self.assertTrue(self.dispatch())


def _real_hook_ns():
    tree = ast.parse(MAIN.read_text(encoding='utf-8'))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'install_eos_hook')
    ns = {
        'Origin': Origin, 'logger': mock.Mock(),
        '_radio_eos_should_ignore': lambda: False,
        '_qobuz_playback_is_active': lambda: False,
        'play_next_track': mock.Mock(),
    }
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(MAIN),'exec'),ns)
    return ns


class RealEOSHookTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = PlaybackCoordinator()
        self.gate = NativeEOSGate(self.coordinator)
        self.player = FakePlayer(42)
        self.original = mock.Mock()
        self.player._on_eos_callback = self.original
        self.ns = _real_hook_ns()
        self.ns.update(_TM_COORDINATOR=self.coordinator, _TM_EOS_GATE=self.gate,
                       APP_INSTANCE=mock.Mock(player=self.player))
        self.ns['install_eos_hook']()

    def event(self, epoch=None):
        exposed = getattr(self.player, "_tm_completion_receipt", None)
        if exposed is None or exposed.epoch != epoch:
            expose_receipt(self.player, epoch)
        self.player._on_eos_callback()

    def test_normal_eos_uses_captured_ticket(self):
        ticket = self.coordinator.begin_normal('id1')
        self.assertTrue(self.gate.bind(self.player, ticket))
        self.event(42)
        self.ns['play_next_track'].assert_called_once_with(_tm_ticket=ticket, _eos=mock.ANY)
        self.original.assert_called_once()

    def test_missing_epoch_disallows_advance(self):
        ticket = self.coordinator.begin_normal('id1')
        self.gate.bind(self.player, ticket)
        self.event(None)
        self.ns['play_next_track'].assert_not_called()
        self.original.assert_not_called()

    def test_unbound_epoch_disallows_advance(self):
        self.coordinator.begin_normal('id1')
        self.event(42)
        self.ns['play_next_track'].assert_not_called()

    def test_old_epoch_during_new_provider_resolution_disallows_advance(self):
        ticket = self.coordinator.begin_normal('id1')
        self.gate.bind(self.player, ticket)
        self.coordinator.begin_normal('id2')
        self.event(42)
        self.ns['play_next_track'].assert_not_called()
        self.original.assert_not_called()

    def test_radio_has_no_queue_successor(self):
        ticket = self.coordinator.begin_other(Origin.RADIO,'station1')
        self.gate.bind(self.player, ticket)
        self.event(42)
        self.ns['play_next_track'].assert_not_called()
        self.original.assert_not_called()

    def test_direct_qobuz_has_no_unbound_legacy_eos_side_effect(self):
        self.coordinator.begin_other(Origin.DIRECT, 'qobuz:42')
        self.event(42)
        self.ns['play_next_track'].assert_not_called()
        self.original.assert_not_called()

    def test_qobuz_queue_replacement_path_preserved(self):
        ticket = self.coordinator.begin_normal('qobuz:22')
        self.gate.bind(self.player, ticket)
        self.ns.update({
            '_qobuz_playback_is_active': lambda: True,
            '_qobuz_active_queue_id': lambda: 'qobuz:22',
            '_QUEUE_LOCK': __import__('threading').Lock(),
            '_QOBUZ_PLAYBACK_BRIDGE_LOCK': __import__('threading').RLock(),
            'QUEUE_INDEX': 0, 'REPEAT_MODE': 'off',
            'PLAY_QUEUE': ['qobuz:22', 'qobuz:23'], 'PLAY_QUEUE_META_CACHE': {},
            '_queue_item_source': lambda *args: 'qobuz',
            '_prepare_qobuz_replacement_pending': mock.Mock(
                side_effect=lambda target, reason, *, admit: (admit(), 1)),
            '_tm_schedule_normal_queue_transition': mock.Mock(return_value=True),
            '_invalidate_qobuz_playback': mock.Mock(),
        })
        self.event(42)
        self.ns['_prepare_qobuz_replacement_pending'].assert_called_once_with(
            'qobuz:23', 'qobuz-queue-eos', admit=mock.ANY)
        self.ns['_invalidate_qobuz_playback'].assert_called_once_with('qobuz-queue-eos',preserve_replacement=True)
        self.ns['_tm_schedule_normal_queue_transition'].assert_called_once_with(
            1, ticket, expected_target_id='qobuz:23', _eos=mock.ANY)
        self.assertEqual(self.player.stop_calls,1)

    def test_no_double_eos_for_stopped_qobuz(self):
        ticket = self.coordinator.begin_normal('qobuz:22')
        self.gate.bind(self.player, ticket)
        self.ns.update({'_qobuz_playback_is_active': lambda: True,
            '_qobuz_active_queue_id': lambda: 'qobuz:22',
            '_QUEUE_LOCK': threading.Lock(),
            '_QOBUZ_PLAYBACK_BRIDGE_LOCK': threading.RLock(),
            'QUEUE_INDEX': 0, 'REPEAT_MODE': 'off',
            'PLAY_QUEUE': ['qobuz:22'], 'PLAY_QUEUE_META_CACHE': {},
            '_prepare_qobuz_replacement_pending': mock.Mock(
                side_effect=lambda target, reason, *, admit: (admit() is True, None)),
            '_invalidate_qobuz_playback':mock.Mock()})
        self.event(42)
        self.event(42)
        self.assertEqual(self.player.stop_calls,1)
        self.ns['play_next_track'].assert_called_once()
        self.ns['play_next_track'].assert_called_once_with(_tm_ticket=ticket, _eos=mock.ANY)
        self.ns['_prepare_qobuz_replacement_pending'].assert_called_once_with(
            '', 'qobuz-queue-eos', admit=mock.ANY)
        self.ns['_invalidate_qobuz_playback'].assert_called_once_with('qobuz-queue-eos')
        self.assertEqual(self.player._rust.epoch, 43)
        self.assertEqual(self.player._rust._completion_cut, 1)


def _actual_adapter_handler():
    tree = ast.parse(AUDIO.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='RustAudioPlayerAdapter')
    node=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='_on_rust_event')
    ns = {'_RustAudioCore':type('Events',(),{'EVENT_EOS':3,'EVENT_ERROR':2,'EVENT_STATE':1,'EVENT_TAG':4}),
          'GLib':mock.Mock(),'logger':mock.Mock()}
    effect = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_commit_eos_delivery")
    exec(compile(ast.Module(body=[node, effect],type_ignores=[]),str(AUDIO),'exec'),ns)
    return ns


class AdapterProvenanceHandoffTests(unittest.TestCase):
    def test_eos_callback_receives_scoped_epoch_and_cleans_up(self):
        ns=_actual_adapter_handler()
        queued=[]
        ns['GLib'].idle_add.side_effect=lambda cb:queued.append(cb)
        player=FakePlayer(77)
        seen=[]
        player._cached_is_playing=True
        player._release_pipewire_clock_override=mock.Mock()
        player._on_eos_callback=lambda:seen.append(player._tm_verified_eos_media_epoch)
        player._commit_eos_delivery = lambda: ns['_commit_eos_delivery'](player)
        ns['_on_rust_event'](player,3,'eos:epoch:77', synthetic_receipt(player, 77))
        self.assertEqual(len(queued),1)
        self.assertIsNone(player._tm_verified_eos_media_epoch)
        self.assertFalse(queued[0]())
        self.assertEqual(seen,[77])
        self.assertIsNone(player._tm_verified_eos_media_epoch)

    def test_scope_cleans_up_on_callback_exception(self):
        ns=_actual_adapter_handler()
        queued=[]
        ns['GLib'].idle_add.side_effect=lambda cb:queued.append(cb)
        player=FakePlayer(77)
        player._cached_is_playing=True
        player._release_pipewire_clock_override=mock.Mock()
        player._on_eos_callback=mock.Mock(side_effect=RuntimeError('handler failed'))
        player._commit_eos_delivery = lambda: ns['_commit_eos_delivery'](player)
        ns['_on_rust_event'](player,3,'eos:epoch:77', synthetic_receipt(player, 77))
        with self.assertRaisesRegex(RuntimeError,'handler failed'):
            queued[0]()
        self.assertIsNone(player._tm_verified_eos_media_epoch)

    def test_wrong_native_epoch_never_exposes_callback(self):
        ns=_actual_adapter_handler()
        queued=[]
        ns['GLib'].idle_add.side_effect=lambda cb:queued.append(cb)
        player=FakePlayer(77)
        player._cached_is_playing=True
        player._release_pipewire_clock_override=mock.Mock()
        callback=mock.Mock()
        player._on_eos_callback=callback
        player._commit_eos_delivery = lambda: ns['_commit_eos_delivery'](player)
        ns['_on_rust_event'](player,3,'eos:epoch:77', synthetic_receipt(player, 77))
        player._rust.epoch=78
        self.assertFalse(queued[0]())
        callback.assert_not_called()
        self.assertIsNone(player._tm_verified_eos_media_epoch)


class SourceIntegrationTests(unittest.TestCase):
    def test_existing_media_commits_have_binding(self):
        tree=ast.parse(MAIN.read_text(encoding='utf-8'))
        functions={n.name:n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef)}
        bindings={
            '_commit_local':'_tm_ticket',
            '_tm_apply_qobuz_handover':'_tm_qobuz_ticket',
            '_tm_apply_tidal_handover':'_tm_ticket',
            '_tm_commit_radio_player':'_tm_ticket',
        }
        for name,ticket_name in bindings.items():
            with self.subTest(name=name):
                n=functions[name]
                binds=[call for call in ast.walk(n) if isinstance(call,ast.Call) and isinstance(call.func,ast.Attribute)
                       and call.func.attr=='bind' and isinstance(call.func.value,ast.Name) and call.func.value.id=='_TM_EOS_GATE']
                self.assertEqual(len(binds),1)
                self.assertIsInstance(binds[0].args[1],ast.Name)
                self.assertEqual(binds[0].args[1].id,ticket_name)

    def test_no_additional_native_or_dac_path(self):
        self.assertNotIn('player2',MAIN.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
