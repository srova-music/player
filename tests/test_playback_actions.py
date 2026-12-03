import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
from types import SimpleNamespace

from actions import playback_actions


def _make_app():
    app = SimpleNamespace()
    app.MODE_LOOP = 0
    app.MODE_ONE = 1
    app.MODE_SHUFFLE = 2
    app.MODE_SMART = 3
    app.play_mode = app.MODE_LOOP
    app.current_track_list = [1, 2, 3, 4]
    app.current_track_index = 1
    app.shuffle_indices = []
    return app


def test_get_next_index_loop_forward():
    app = _make_app()
    app.play_mode = app.MODE_LOOP
    assert playback_actions.get_next_index(app, 1) == 2


def test_get_next_index_loop_backward_wrap():
    app = _make_app()
    app.play_mode = app.MODE_LOOP
    app.current_track_index = 0
    assert playback_actions.get_next_index(app, -1) == 3


def test_get_next_index_invalid_current_recovers():
    app = _make_app()
    app.current_track_index = -1
    assert playback_actions.get_next_index(app, 1) == 1


def test_get_next_index_shuffle_not_same_track(monkeypatch):
    app = _make_app()
    app.play_mode = app.MODE_SHUFFLE
    app.current_track_index = 2

    def generate_fresh_pool():
        app.shuffle_indices = [
            index for index in range(len(app.current_track_list))
            if index != app.current_track_index
        ]

    choices = iter([0, 1, 3] * 10)

    def choose(pool):
        assert pool == [0, 1, 3]
        return next(choices)

    app._generate_shuffle_list = generate_fresh_pool
    monkeypatch.setattr(playback_actions, "random", SimpleNamespace(choice=choose))
    for expected in [0, 1, 3] * 10:
        next_idx = playback_actions.get_next_index(app, 1)
        assert 0 <= next_idx < len(app.current_track_list)
        assert next_idx != app.current_track_index
        assert next_idx == expected
