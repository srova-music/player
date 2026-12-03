"""Deterministic application ownership regressions for authenticated EOS."""
import ast
from collections import deque
import logging
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket
from time_machine_eos import NativeEOSGate


ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "src/main_headless.py"
NAMES = {
    "install_eos_hook", "play_next_track", "_tm_schedule_normal_queue_transition",
    "_tm_schedule_normal_queue_end", "_tm_schedule_natural_queue_effect",
    "_admit_manual_queue_selection_locked",
    "_tm_natural_queue_destination_locked", "_tm_infinite_play_seed_current_locked",
    "_autofill_queue", "_coordinated_infinite_play_refill",
    "_append_infinite_play_recommendations", "_queue_item_source",
    "_prepare_qobuz_replacement_pending", "_clear_qobuz_replacement_pending",
    "_bind_qobuz_replacement_generation", "_finish_qobuz_eos_dispatch",
}


def extract_route(tree, predicate, name):
    route, = (node for node in ast.walk(tree)
              if isinstance(node, ast.If) and ast.unparse(node.test) == predicate)
    function = ast.parse(f"def {name}(self, payload=None):\n    pass\n").body[0]
    function.body = [ast.Global(names=[
        "QUEUE_INDEX", "RADIO_MODE", "CURRENT_RADIO", "CURRENT_RADIO_METADATA",
    ]), route]
    return ast.fix_missing_locations(function)


def application():
    tree = ast.parse(MAIN.read_bytes())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in NAMES]
    nodes += [
        extract_route(tree, "self.path == '/tidal/queue/append'", "append_route"),
        extract_route(tree, "self.path.startswith('/tidal/queue/jump/')", "jump_route"),
    ]
    return compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN), "exec")


APP = application()
AUDIO = ROOT / "src/_rust/audio.py"
adapter = ast.parse(AUDIO.read_bytes())
receipt_class, = (n for n in adapter.body
                  if isinstance(n, ast.ClassDef) and n.name == "_CompletionReceipt")
RECEIPT = compile(ast.Module(body=[receipt_class], type_ignores=[]), str(AUDIO), "exec")


class Scenario:
    def __init__(self, ids=("A",), *, index=0, repeat="off", infinite=False, qobuz=False):
        self.idles, self.workers = deque(), deque()
        self.starts, self.stops, self.requests, self.claims, self.saves = [], [], [], [], []
        self.receipt_id = 41
        self.alive = True
        self.slots = set()
        self.epoch = 17
        self.after_fetch = self.after_save = lambda: None
        self.qobuz = qobuz
        self.provider = "qobuz" if qobuz else "tidal"
        self.co = PlaybackCoordinator()
        self.ticket = self.co.begin_normal(ids[index])
        self.gate = NativeEOSGate(self.co)
        self.core = SimpleNamespace(
            _call_lock=threading.RLock(), _closed=False, _completion_cut=3,
            get_media_epoch=lambda: self.epoch, claim_completion_effect=self.claim,
            get_completion_receipt=lambda: self.receipt_id if self.alive else 0,
        )
        self.player = SimpleNamespace(
            _rust=self.core, _on_eos_callback=None, _commit_eos_delivery=lambda: None,
            stop=self.stop,
        )
        assert self.gate.bind(self.player, self.ticket)
        self.ns = dict(
            Origin=Origin, PlaybackTicket=PlaybackTicket, APP_INSTANCE=SimpleNamespace(player=self.player),
            _TM_COORDINATOR=self.co, _TM_EOS_GATE=self.gate,
            _QUEUE_LOCK=threading.Lock(), _INFINITE_PLAY_GENERATION_LOCK=threading.Lock(),
            _QOBUZ_PLAYBACK_BRIDGE_LOCK=threading.RLock(), _QOBUZ_REPLACEMENT_LOCK=threading.RLock(),
            _QOBUZ_REPLACEMENT_PENDING=None, _QOBUZ_REPLACEMENT_SERIAL=0,
            _QOBUZ_DEFERRED_RESOLUTION=None, _QOBUZ_DEFERRED_RESOLUTION_LOCK=threading.Lock(),
            _qobuz_playback_is_active=lambda: self.qobuz,
            _qobuz_active_queue_id=lambda: self.ticket.recording_id if self.qobuz else "",
            _invalidate_qobuz_playback=self.invalidate_qobuz,
            GLib=SimpleNamespace(idle_add=lambda fn, *args: self.idles.append(lambda: fn(*args)) or 1),
            threading=SimpleNamespace(Thread=self.thread), logger=logging.getLogger(__name__),
            QUEUE_INDEX=index, PLAY_QUEUE=list(ids), ORIGINAL_QUEUE=list(ids),
            PLAY_QUEUE_META_CACHE={key: {"id": key} for key in ids},
            REPEAT_MODE=repeat, RADIO_MODE=False, INFINITE_PLAY_HISTORY=[],
            INFINITE_PLAY_HISTORY_LIMIT=50, play_queue_index=self.start,
            _radio_eos_should_ignore=lambda: False, _is_local_album_playback_context=lambda: False,
            _finalize_end_of_queue_playback=self.finalize,
            _APP_SETTINGS_LOCK=threading.Lock(),
            _APP_SETTINGS=dict(tidal_infinite_play=infinite,
                               tidal_infinite_play_mode="same_artist",
                               infinite_play_last_streaming_provider=self.provider),
            _tidal_infinite_play_enabled=lambda: infinite,
            _tidal_infinite_play_mode=lambda: "same_artist",
            _normalise_tidal_infinite_play_mode=str, _normalise_infinite_play_provider=str,
            _effective_infinite_play_provider=lambda: self.provider,
            _valid_qobuz_infinite_play_seed=lambda key, meta: key.startswith("qobuz:"),
            _recommended_tracks_for_seed=self.fetch,
            _select_infinite_play_diverse_tracks=lambda tracks, **kw: tracks,
            _infinite_play_queue_meta=lambda track, provider: dict(track),
            _infinite_play_history_entry_from_track=dict, save_queue=self.save,
            _queue_current_item_is_radio=lambda: False, _all_tracks_are_local=lambda tracks: True,
            local_library_rebuild_running=lambda: False, _queue_ensure_canonical_locked=lambda: None,
            _queue_prune_after_first_radio_locked=lambda reason: None,
            _require_audio_output_for_playback=lambda reason: None,
            _invalidate_tidal_stream_resolution=lambda reason: None,
            _cancel_qobuz_for_queue_transition=lambda reason: None,
        )
        self.finalized = []
        exec(APP, self.ns)
        exec(RECEIPT, self.ns)
        self.player._tm_completion_receipt = self.ns["_CompletionReceipt"](
            self.core, self.epoch, self.receipt_id,
        )
        self.ns["install_eos_hook"]()

    def stop(self, *, _from_eos):
        assert _from_eos and self.core._call_lock._is_owned()
        self.stops.append(self.epoch)
        self.alive = False
        self.epoch += 1
        self.core._completion_cut += 1
        return True

    def invalidate_qobuz(self, reason, preserve_replacement=False):
        self.qobuz = False
        if not preserve_replacement:
            self.ns["_QOBUZ_REPLACEMENT_PENDING"] = None

    def claim(self, receipt_id, slot):
        assert self.core._call_lock._is_owned()
        granted = self.alive and receipt_id == self.receipt_id and slot not in self.slots
        self.claims.append((slot, granted))
        if granted:
            self.slots.add(slot)
        return granted

    def thread(self, *, target, args, daemon, kwargs=None):
        assert daemon
        return SimpleNamespace(start=lambda: self.workers.append(lambda: target(*args, **(kwargs or {}))))

    def start(self, index, *, _tm_ticket=None, _qobuz_eos_request=None):
        recording = self.ns["PLAY_QUEUE"][index]
        current = _tm_ticket if _tm_ticket is not None else self.co.begin_normal(recording)
        assert self.co.is_current(current) and current.recording_id == recording
        assert not self.core._call_lock._is_owned() and not self.ns["_QUEUE_LOCK"].locked()
        if _qobuz_eos_request is not None:
            assert self.ns["_QOBUZ_REPLACEMENT_PENDING"]["eos_successor"] is current
            assert self.ns["_bind_qobuz_replacement_generation"](
                _qobuz_eos_request, recording, 71,
            )
        self.starts.append(recording)
        return False

    def finalize(self, reason, *, _tm_idle_generation, _stop_issued):
        assert _stop_issued and self.co.current_ticket() is None
        self.finalized.append(_tm_idle_generation)

    def save(self):
        assert not self.core._call_lock._is_owned()
        self.saves.append(tuple(self.ns["PLAY_QUEUE"]))
        self.after_save()

    def fetch(self, seed, **options):
        assert not self.core._call_lock._is_owned() and not self.ns["_QUEUE_LOCK"].locked()
        self.requests.append((seed, options["provider"]))
        self.after_fetch()
        return [{"id": "qobuz:R" if self.provider == "qobuz" else "R"}]

    def eos(self):
        self.player._on_eos_callback()

    def append(self, recording):
        result = []
        self.ns["append_route"](SimpleNamespace(path="/tidal/queue/append", _send_json=result.append),
                                {"tracks": [{"id": recording}]})
        assert result[0]["result"] == "ok"

    def jump(self, index):
        result = []
        self.ns["jump_route"](SimpleNamespace(path=f"/tidal/queue/jump/{index}", _send_json=result.append))
        assert result == [{"result": "ok"}]

    def at_next_admission(self, monkeypatch, callback):
        original = self.co.run_if_current
        monkeypatch.setattr(self.co, "run_if_current",
                            lambda ticket, effect: original(ticket, lambda: (callback(), effect())))

    def step(self):
        assert self.idles.popleft()() is False

    def drain(self):
        for _ in range(8):
            if not self.idles:
                return
            self.step()
        pytest.fail("unbounded deferred effects")


def test_current_tail_retires_once():
    s = Scenario()
    s.eos()
    s.idles.append(s.idles[0])
    s.drain()
    assert s.stops == [17] and len(s.finalized) == 1 and s.starts == []
    assert s.claims == [(1, True), (2, True)]


@pytest.mark.parametrize("boundary", ["deferred", "admission"])
def test_append_redirects_retirement(boundary, monkeypatch):
    s = Scenario()
    s.eos()
    if boundary == "deferred":
        s.append("B")
    else:
        s.at_next_admission(monkeypatch, lambda: s.append("B"))
    s.drain()
    assert s.starts == ["B"] and s.stops == [] and s.finalized == []
    assert s.claims == [(1, True), (2, True)]


@pytest.mark.parametrize("repeat, expected", [("off", "B"), ("one", "A")])
def test_current_successor(repeat, expected):
    s = Scenario(("A", "B"), repeat=repeat)
    s.eos()
    s.drain()
    assert s.starts == [expected] and s.stops == []
    assert s.claims == [(1, True), (2, True)]


def test_existing_successor_re_resolves_after_insert():
    s = Scenario(("A", "B"))
    s.eos()
    with s.ns["_QUEUE_LOCK"]:
        s.ns["PLAY_QUEUE"].insert(1, "C")
        s.ns["ORIGINAL_QUEUE"].insert(1, "C")
    s.drain()
    assert s.starts == ["C"] and s.stops == []
    assert s.claims == [(1, True), (2, True)]


def test_repeat_all_append_replaces_wrap():
    s = Scenario(("B", "A"), index=1, repeat="all")
    s.eos()
    s.append("C")
    s.drain()
    assert s.starts == ["C"] and s.stops == []
    assert s.claims == [(1, True), (2, True)]


def test_qobuz_repeat_all_append_retargets_owned_handoff():
    s = Scenario(("qobuz:B", "qobuz:A"), index=1, repeat="all", qobuz=True)
    s.eos()
    pending = s.ns["_QOBUZ_REPLACEMENT_PENDING"]
    assert pending["target_queue_id"] == "qobuz:B" and pending["generation"] is None
    s.append("qobuz:C")
    s.idles.append(s.idles[0])
    s.drain()
    assert s.starts == ["qobuz:C"] and s.stops == [17]
    assert s.claims == [(1, True), (6, True)]
    assert s.ns["_QOBUZ_REPLACEMENT_PENDING"] is pending
    assert pending["target_queue_id"] == "qobuz:C" and pending["request_id"] == 1


def test_qobuz_scoped_handoff_rejects_replacement_and_preserves_new_request():
    s = Scenario(("qobuz:A", "qobuz:B"), qobuz=True)
    s.eos()
    newer = {"target_queue_id": "qobuz:X", "request_id": 9, "generation": None}
    with s.ns["_QOBUZ_REPLACEMENT_LOCK"]:
        s.ns["_QOBUZ_REPLACEMENT_PENDING"] = newer
    s.drain()
    assert s.starts == [] and s.stops == [17] and s.co.is_current(s.ticket)
    assert s.ns["_QOBUZ_REPLACEMENT_PENDING"] is newer


def test_stale_owner_and_duplicate_delivery_do_not_spend_slot_two():
    s = Scenario(("A", "B"))
    s.eos()
    s.eos()
    next_owner = s.co.begin_normal("X")
    s.drain()
    assert s.co.is_current(next_owner) and s.starts == [] and s.stops == []
    assert s.claims == [(1, True), (1, False)]


@pytest.mark.parametrize("qobuz", [False, True], ids=["tidal", "qobuz"])
def test_same_recording_async_refill(qobuz):
    s = Scenario(("qobuz:A" if qobuz else "A",), infinite=True, qobuz=qobuz)
    s.eos()
    assert len(s.workers) == 1 and s.requests == []
    s.workers.popleft()()
    expected = "qobuz:R" if qobuz else "R"
    assert s.requests == [(s.ticket.recording_id, s.provider)]
    assert s.ns["PLAY_QUEUE"] == [s.ticket.recording_id, expected] and len(s.saves) == 1
    assert s.starts == []
    s.drain()
    assert s.starts == [expected]
    assert s.claims == ([(1, True), (6, True)] if qobuz else
                        [(1, True), (4, True), (5, True), (2, True)])


@pytest.mark.parametrize("mutation", ["index", "jump"])
def test_queue_index_cannot_supply_another_recordings_seed(mutation):
    s = Scenario(infinite=True)
    s.eos()
    s.append("B")
    if mutation == "jump":
        s.jump(1)
    else:
        with s.ns["_QUEUE_LOCK"]:
            s.ns["QUEUE_INDEX"] = 1
    if mutation == "jump":
        assert s.co.current_ticket().recording_id == "B"
        assert not s.co.is_current(s.ticket)
    else:
        assert s.co.is_current(s.ticket)
    s.workers.popleft()()
    assert s.requests == [] and s.ns["PLAY_QUEUE"] == ["A", "B"]
    assert s.claims == [(1, True)]
    if mutation == "jump":
        s.step()
        assert s.co.current_ticket().recording_id == "B"


def test_index_changes_at_recommendation_admission(monkeypatch):
    s = Scenario(infinite=True)
    s.eos()

    def change_index():
        s.append("B")
        with s.ns["_QUEUE_LOCK"]:
            s.ns["QUEUE_INDEX"] = 1

    s.at_next_admission(monkeypatch, change_index)
    s.workers.popleft()()
    assert s.co.is_current(s.ticket) and s.requests == [] and s.starts == []
    assert s.claims == [(1, True)]


def test_successor_ticket_during_provider_work_prevents_append():
    s = Scenario(infinite=True)
    s.after_fetch = lambda: s.co.begin_normal("X")
    s.eos()
    s.workers.popleft()()
    assert s.requests == [("A", "tidal")]
    assert s.ns["PLAY_QUEUE"] == ["A"] and s.starts == [] and s.saves == []
    assert s.claims == [(1, True), (4, True)]


def test_user_append_during_provider_work_advances_user_successor():
    s = Scenario(infinite=True)
    s.after_fetch = lambda: s.append("B")
    s.eos()
    s.workers.popleft()()
    s.drain()
    assert s.requests == [("A", "tidal")] and s.ns["PLAY_QUEUE"] == ["A", "B"]
    assert s.starts == ["B"] and s.claims == [(1, True), (4, True), (2, True)]


def test_committed_append_survives_cut_and_grants_are_single_use():
    s = Scenario(infinite=True)
    s.after_save = lambda: setattr(s, "alive", False)
    play = s.ns["play_next_track"]

    def repeat_grants(*, _tm_ticket, _eos):
        def guard(stage, publish, **opts):
            granted = _eos(stage, publish, **opts)
            if granted and stage in {"recommend", "append"}:
                assert not _eos(stage, lambda: pytest.fail("duplicate publication"), **opts)
            return granted
        return play(_tm_ticket=_tm_ticket, _eos=guard)

    s.ns["play_next_track"] = repeat_grants
    s.eos()
    s.workers.popleft()()
    s.drain()
    assert s.requests == [("A", "tidal")] and s.ns["PLAY_QUEUE"] == ["A", "R"]
    assert s.saves == [("A", "R")] and s.starts == []
    assert s.claims == [(1, True), (4, True), (4, False), (5, True), (5, False), (2, False)]
