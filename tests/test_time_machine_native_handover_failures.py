"""C14J: verify real TLR handovers refuse explicit native failure."""

import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

import test_time_machine_local_runner as local_mod
import test_time_machine_tidal_runner as tidal_mod
import test_time_machine_qobuz_runner as qobuz_mod

from time_machine_coordinator import Origin


def fixture(cls, name):
    obj = cls(name)
    obj.setUp()
    return obj


def finish(obj):
    obj.doCleanups()


def test_01_local_native_load_false_cannot_commit():
    f = fixture(
        local_mod.TimeMachineLocalRealRunnerTests,
        "test_02_select_pending_then_commits_actual_local_handover",
    )
    try:
        before = list(f.ns["PLAY_QUEUE"])
        f.player.load = (
            lambda uri: f.player.events.append(("load", uri)) or False
        )
        assert f.select()["outcome"] == "pending"
        f.run_local()
        assert f.coord.snapshot()["playback_origin"] == "idle"
        assert not any(e[0] == "play" for e in f.player.events)
        assert f.ns["PLAY_QUEUE"] == before
        assert f.store.snapshot()["count"] == 1
    finally:
        finish(f)


def test_02_local_native_play_false_cannot_commit():
    f = fixture(
        local_mod.TimeMachineLocalRealRunnerTests,
        "test_02_select_pending_then_commits_actual_local_handover",
    )
    try:
        f.player.play = (
            lambda: f.player.events.append(("play",)) or False
        )
        f.select()
        f.run_local()
        assert f.coord.snapshot()["playback_origin"] == "idle"
        assert f.store.snapshot()["count"] == 1
    finally:
        finish(f)


def test_03_tidal_native_load_false_cannot_commit():
    f = fixture(
        tidal_mod.TMTidalRunnerTests,
        "test_04_real_handover_player_metadata_native_ticket",
    )
    try:
        f.player.load = (
            lambda uri: f.player.events.append(("load", uri)) or False
        )
        f.select()
        f.complete()
        assert f.coord.snapshot()["playback_origin"] == "idle"
        assert not f.native_binds
        assert not any(e[0] == "play" for e in f.player.events)
        assert f.store.snapshot()["count"] == 1
    finally:
        finish(f)


def test_04_tidal_native_play_false_cannot_commit():
    f = fixture(
        tidal_mod.TMTidalRunnerTests,
        "test_04_real_handover_player_metadata_native_ticket",
    )
    try:
        f.player.play = (
            lambda: f.player.events.append(("play",)) or False
        )
        f.select()
        f.complete()
        assert f.coord.snapshot()["playback_origin"] == "idle"
        assert not f.native_binds
        assert f.store.snapshot()["count"] == 1
    finally:
        finish(f)


def settle_qobuz(f):
    for _ in range(8):
        if not f.glib.idle:
            break
        f.glib.idle.pop(0)()
    assert not f.glib.idle


def test_05_qobuz_native_load_false_cannot_commit():
    f = fixture(
        qobuz_mod.TMQobuzRunnerTests,
        "test_04_exact_original_commits_through_real_shared_player",
    )
    try:
        f.player.load = (
            lambda uri: f.player.loads.append(uri) or False
        )
        ctx = f.prepare()
        f.finish(ctx)
        settle_qobuz(f)
        assert f.coord.snapshot()["playback_origin"] == "idle"
        assert f.player.plays == 0
        assert f.q.server.invalidations == 0
        assert f.store.snapshot()["count"] == 1
    finally:
        finish(f)


def test_06_qobuz_native_play_false_cannot_commit():
    f = fixture(
        qobuz_mod.TMQobuzRunnerTests,
        "test_04_exact_original_commits_through_real_shared_player",
    )
    try:
        def false_play():
            f.player.plays += 1
            return False

        f.player.play = false_play
        ctx = f.prepare()
        f.finish(ctx)
        settle_qobuz(f)
        assert f.coord.snapshot()["playback_origin"] == "idle"
        assert f.q.server.invalidations == 0
        assert f.store.snapshot()["count"] == 1
    finally:
        finish(f)


def test_07_stale_qobuz_exception_preserves_new_owner():
    f = fixture(
        qobuz_mod.TMQobuzRunnerTests,
        "test_04_exact_original_commits_through_real_shared_player",
    )
    try:
        ctx = f.prepare()

        def supersede_and_raise():
            f.coord.begin_other(Origin.RADIO, "radio:new-owner")
            f.ns["_QOBUZ_ACTIVE_TRACK_ID"] = "new-owner"
            f.q.server.publish(object())
            raise RuntimeError("synthetic-new-owner-transition")

        f.player.play = supersede_and_raise
        f.finish(ctx)

        assert f.coord.snapshot()["playback_origin"] == "radio"
        assert f.q.server.invalidations == 0
        assert f.ns["_QOBUZ_ACTIVE_TRACK_ID"] == "new-owner"
    finally:
        finish(f)
