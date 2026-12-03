"""Bound and abandoned continuations of an authenticated queued Qobuz Stop."""
import ast
from types import SimpleNamespace
import threading
import time

import pytest

from test_pi63a_lc1 import MAIN, Scenario


@pytest.mark.parametrize("boundary", [
    "dispatch-stale", "deferred-stale", "deferred-replaced", "deferred-current",
    "deferred-discarded", "start-refused", "start-refused-after-new-owner",
])
def test_qobuz_eos_reservation_lifetime(boundary):
    s = Scenario(("qobuz:22", "qobuz:23"), qobuz=True)
    ns = s.ns
    names = {
        "play_queue_index", "_qobuz_test_play_payload",
        "_qobuz_queue_native_track_id", "_tm_qobuz_queue_ticket_current",
        "_qobuz_queue_context_matches", "_next_qobuz_resolution_request_serial",
        "_apply_qobuz_queue_resolution_policy", "_defer_qobuz_resolution",
        "_clear_qobuz_deferred_resolution", "_take_qobuz_deferred_resolution",
        "_drain_qobuz_deferred_resolution", "_bind_qobuz_replacement_generation",
    }
    nodes = [node for node in ast.parse(MAIN.read_bytes()).body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {n.name for n in nodes} == names
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN), "exec"), ns)
    play = ns["play_queue_index"]
    tokens, slot_releases = [], []
    gate = {"token": None}
    busy = True

    def matches(token, identity, consume=False):
        assert identity == ("23", 27)
        if token != gate["token"]:
            return False
        if consume:
            gate["token"] = None
        return True

    def start(target):
        if not boundary.startswith("start-refused"):
            s.workers.append(target)
            return
        if boundary == "start-refused-after-new-owner":
            ticket = s.co.begin_normal("qobuz:23")
            request = ns["_prepare_qobuz_replacement_pending"]("qobuz:23", "queue-replace")
            gate["token"] = 72
            assert ns["_bind_qobuz_replacement_generation"](request, "qobuz:23", 72)
            ns["_defer_qobuz_resolution"](
                2, {"track_id": 23, "format_id": 27},
                {"queue_id": "qobuz:23", "_tm_ticket": ticket}, "qobuz:23",
            )
        raise RuntimeError("modeled resolver-start refusal")

    def dispatch(index, **kwargs):
        if boundary == "dispatch-stale":
            s.co.begin_other(ns["Origin"].DIRECT, "local:replacement")
        return play(index, **kwargs)

    def begin(track_id, format_id):
        tokens.append((track_id, format_id))
        gate["token"] = 71
        return 71

    ns["APP_INSTANCE"].qobuz_backend = SimpleNamespace(
        CMAF_FORMAT_IDS={27}, status=lambda: {"usable": True},
    )
    ns.update(
        play_queue_index=dispatch, time=time,
        _QOBUZ_RESOLUTION_REQUEST_SERIAL=0,
        _QOBUZ_DEFERRED_RESOLUTION=None,
        _QOBUZ_DEFERRED_RESOLUTION_LOCK=threading.Lock(),
        _QOBUZ_RESOLUTION_SLOTS=SimpleNamespace(
            acquire=lambda *, blocking: not busy,
            release=lambda: slot_releases.append(True),
        ),
        _begin_qobuz_stream_resolution=begin,
        _QOBUZ_PLAYBACK_GENERATION_GATE=SimpleNamespace(matches=matches),
        _set_player_live_radio_mode=lambda *args: None,
        _clear_local_playback_context=lambda: None,
        cancel_scrobble=lambda: None,
        threading=SimpleNamespace(Thread=lambda *, target, **kw:
                                  SimpleNamespace(start=lambda: start(target))),
    )

    s.eos()
    origin = ns["_QOBUZ_REPLACEMENT_PENDING"]
    assert origin["target_queue_id"] == "qobuz:23" and origin["generation"] is None
    s.step()
    assert s.stops == [17] and s.claims == [(1, True), (6, True)]
    assert not s.starts and not tokens

    if boundary == "dispatch-stale":
        assert ns["_QOBUZ_REPLACEMENT_PENDING"] is None
        assert not s.idles and not s.workers
        return

    ticket = s.co.current_ticket()
    assert ticket.recording_id == "qobuz:23"
    deferred = ns["_QOBUZ_DEFERRED_RESOLUTION"]
    assert deferred["queue_context"]["_tm_ticket"] is ticket
    assert ns["_QOBUZ_REPLACEMENT_PENDING"] is origin and origin["generation"] is None
    if boundary == "deferred-discarded":
        ns["_clear_qobuz_deferred_resolution"]("modeled-deferred-cancellation")
        assert ns["_QOBUZ_DEFERRED_RESOLUTION"] is None
        assert ns["_QOBUZ_REPLACEMENT_PENDING"] is None
        return

    if boundary.startswith("start-refused"):
        busy = False
        with pytest.raises(RuntimeError, match="modeled resolver-start refusal"):
            ns["_drain_qobuz_deferred_resolution"]()
        assert slot_releases == [True] and not s.workers and s.stops == [17]
        if boundary == "start-refused":
            assert ns["_QOBUZ_REPLACEMENT_PENDING"] is None and gate["token"] is None
            assert ns["_QOBUZ_DEFERRED_RESOLUTION"] is None
        else:
            newer = ns["_QOBUZ_REPLACEMENT_PENDING"]
            assert newer is not None and newer["request_id"] != origin["request_id"]
            assert newer["target_queue_id"] == "qobuz:23" and newer["generation"] == gate["token"] == 72
            assert ns["_QOBUZ_DEFERRED_RESOLUTION"]["request_serial"] == 2
        return

    newer = None
    if boundary == "deferred-stale":
        s.co.begin_other(ns["Origin"].DIRECT, "local:replacement")
    elif boundary == "deferred-replaced":
        ns["_prepare_qobuz_replacement_pending"]("qobuz:23", "queue-replace")
        newer = ns["_QOBUZ_REPLACEMENT_PENDING"]

    busy = False
    assert ns["_drain_qobuz_deferred_resolution"]() is False
    assert ns["_QOBUZ_DEFERRED_RESOLUTION"] is None
    if boundary == "deferred-current":
        assert tokens == [(23, 27)] and len(s.workers) == 1 and len(s.idles) == 1
        assert ns["_QOBUZ_REPLACEMENT_PENDING"] is origin
        assert origin["generation"] == 71
        assert not slot_releases
    else:
        assert not tokens and not s.idles and not s.workers
        assert ns["_QOBUZ_REPLACEMENT_PENDING"] is newer
        if newer is not None:
            assert newer["request_id"] != origin["request_id"] and newer["generation"] is None
            assert slot_releases == [True]
