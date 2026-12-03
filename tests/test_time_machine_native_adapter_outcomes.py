"""C14G: native success reporting, without accessing the DAC."""

import ast
import logging
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src/_rust/audio.py"
TREE = ast.parse(SRC.read_text(encoding="utf-8"))

CLASSES = [
    node for node in TREE.body
    if isinstance(node, ast.ClassDef)
    and node.name == "RustAudioPlayerAdapter"
]
assert len(CLASSES) == 1

NAMES = {"load", "play"}

METHODS = [
    node for node in CLASSES[0].body
    if isinstance(node, ast.FunctionDef)
    and node.name in NAMES
]
assert {node.name for node in METHODS} == NAMES

NS = {
    "logger": logging.getLogger("srova.c14g"),
    "time": time,
}

exec(
    compile(
        ast.Module(body=METHODS, type_ignores=[]),
        str(SRC),
        "exec",
    ),
    NS,
)


class Native:
    available = True

    def __init__(self, uri_rc=0, play_rc=0):
        self.uri_rc = uri_rc
        self.play_rc = play_rc
        self.uri_calls = 0
        self.play_calls = 0

    def set_uri(self, uri):
        self.uri_calls += 1
        return self.uri_rc

    def play(self):
        self.play_calls += 1
        return self.play_rc


class Player:
    def __init__(self, native):
        self._rust = native
        self._last_loaded_uri = ""
        self._pending_source_rate = 0
        self._pending_source_depth = 0
        self._pipewire_rate_blocked = False
        self._cached_is_playing = False
        self.stream_info = {}
        self.output_state = "idle"
        self.output_error = None
        self._on_tag_callback = None
        self.failures = []
        self.deny_at = None
        self.preadjust_ok = True

    def _effective_output_selection(self):
        return "alsa_mmap", "synthetic"

    def _reset_rust_visual_sync_state(self):
        pass

    def _maybe_pre_adjust_pipewire_rate(self, uri):
        return self.preadjust_ok

    def _native_audio_operation_allowed(self, action, *, source):
        return source != self.deny_at

    def _mark_transport_error(self, operation, rc):
        self.failures.append((operation, rc))
        self.output_state = "error"
        self.output_error = f"rust {operation} rc={rc}"

    def _release_pipewire_clock_override(self, **kwargs):
        pass

    def _refresh_rust_cache(self, **kwargs):
        pass

    def _retune_idle_timers(self):
        pass


URI = "file:///synthetic/c14g.flac"


class NativeOutcomeTests(unittest.TestCase):

    def test_01_failed_native_load_returns_false(self):
        player = Player(Native(uri_rc=-17))
        self.assertIs(NS["load"](player, URI), False)
        self.assertEqual(
            player.failures, [("set_uri", -17)]
        )
        self.assertEqual(player._rust.uri_calls, 1)

    def test_02_failed_native_play_returns_false(self):
        player = Player(Native(play_rc=-4))
        self.assertIs(NS["play"](player), False)
        self.assertEqual(
            player.failures, [("play", -4)]
        )
        self.assertFalse(player._cached_is_playing)

    def test_03_ownership_guard_denial_returns_false(self):
        player = Player(Native())
        player.deny_at = "play"
        self.assertIs(NS["play"](player), False)
        self.assertEqual(player._rust.play_calls, 0)

    def test_04_successful_native_load_returns_true(self):
        player = Player(Native())
        self.assertIs(NS["load"](player, URI), True)
        self.assertEqual(player._rust.uri_calls, 1)
        self.assertIsNone(player.output_error)

    def test_05_successful_native_play_returns_true(self):
        player = Player(Native())
        self.assertIs(NS["play"](player), True)
        self.assertTrue(player._cached_is_playing)
        self.assertEqual(player.output_state, "active")

    def test_06_pipewire_load_block_returns_false(self):
        player = Player(Native())
        player.preadjust_ok = False
        self.assertIs(NS["load"](player, URI), False)
        self.assertEqual(player._rust.uri_calls, 0)

    def test_07_second_ownership_guard_returns_false(self):
        player = Player(Native())
        player.deny_at = "play-rust-call"
        self.assertIs(NS["play"](player), False)
        self.assertEqual(player._rust.play_calls, 0)


if __name__ == "__main__":
    unittest.main()
