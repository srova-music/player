"""Opt-in software playback and application EOS qualification."""
import ast
import hashlib
import logging
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import wave

import pytest

if os.environ.get("PI63A_APPLICATION_MATRIX") != "1":
    pytest.skip("requires the PI6-3A isolated audio namespace", allow_module_level=True)

for namespace in ("mnt", "pid", "net", "ipc"):
    assert os.readlink(f"/proc/self/ns/{namespace}") != os.environ[f"HOST_NS_{namespace}"]
assert not Path("/dev/snd").exists()
assert not Path("/dev/cpu_dma_latency").exists()
assert not list(Path("/proc/asound").iterdir())
assert os.statvfs("/source").f_flag & os.ST_RDONLY
assert Path(os.environ["ALSA_CONFIG_PATH"]).read_text() == "pcm.dr7null {\n    type null\n}\n"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from _rust import audio
from gi.repository import GLib
from time_machine import TimeMachineStore
from time_machine_coordinator import Origin, PlaybackCoordinator, PlaybackTicket
from time_machine_eos import NativeEOSGate
from time_machine_qualification import FullListenQualifier
from time_machine_transport import TimeMachineTransportPlanner

NAMES = {
    "install_eos_hook", "play_next_track", "_tm_schedule_normal_queue_transition",
    "_tm_schedule_normal_queue_end", "_finalize_end_of_queue_playback",
    "_tm_schedule_natural_queue_effect", "_tm_natural_queue_destination_locked",
    "_admit_manual_queue_selection_locked",
    "_tm_infinite_play_seed_current_locked",
    "_autofill_queue", "_coordinated_infinite_play_refill",
    "_append_infinite_play_recommendations", "_tm_full_listen_complete",
    "_tm_full_listen_matches", "_qobuz_next_replacement_target_queue_id",
    "_prepare_qobuz_replacement_pending", "_qobuz_playback_is_active",
    "_bind_qobuz_replacement_generation", "_finish_qobuz_eos_dispatch",
    "_qobuz_active_queue_id", "_clear_qobuz_replacement_pending",
    "_local_playback_queue_position", "_play_local_context_index", "play_next_local_track",
}
MAIN = ROOT / "src/main_headless.py"
tree = ast.parse(MAIN.read_text())
nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
assert {n.name for n in nodes} == NAMES
replace, = (n for n in ast.walk(tree) if isinstance(n, ast.If)
            and ast.unparse(n.test) == "self.path == '/tidal/queue/replace'")
route = ast.parse("def replace_queue(self, payload):\n    global QUEUE_INDEX, RADIO_MODE\n    pass\n").body[0]
route.body[-1] = replace
nodes.append(ast.fix_missing_locations(route))
APP = compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN), "exec")


class MediaLoop:
    def __init__(self):
        self.context = GLib.MainContext.new()
        self.pending = []
        self.errors = []

    def __getattr__(self, name):
        return getattr(GLib, name)

    def idle_add(self, fn, *args):
        def dispatch(_data):
            self.pending.remove(fn)
            try:
                assert fn(*args) is False
            except BaseException as error:
                self.errors.append(error)
            return False

        source = GLib.idle_source_new()
        source.set_callback(dispatch)
        self.pending.append(fn)
        return source.attach(self.context)

    def step(self):
        assert self.context.iteration(False)
        if self.errors:
            raise self.errors.pop(0)

    def drain(self):
        for _ in range(12):
            if not self.pending:
                return
            self.step()
        pytest.fail("unbounded deferred EOS")


CASES = [
    "tm-valid", "tm-inside-planner", "tm-retire", "tm-retire-stop-failed",
    "before-first", "between-idles", "effect-boundary",
    "pause", "paused-seek", "seek-only", "rebind", "stop", "uri",
    "duplicate-terminal", "duplicate-deferred", "successor", "normal",
    "infinite", "infinite-stale", "infinite-after-append", "end",
    "tlr", "tlr-stale", "committed", "qobuz", "qobuz-external-cut", "engine-replaced",
    "tlr-mmap-slot7", "tlr-cut-before-slot7", "tlr-cut-after-slot7", "tlr-cut-before-preparation",
    "qobuz-stop-failed", "qobuz-no-stop-epoch", "qobuz-direct-grant",
    "qobuz-cut-before-stop-grant", "qobuz-retarget-after-stop", "qobuz-tail-single-stop",
    "normal-cut-before-grant", "normal-cut-after-grant",
    "infinite-cut-before-append-grant", "infinite-cut-after-append-grant",
    "local-cut-before-grant", "local-cut-after-grant",
]
STALE = {
    "before-first", "between-idles", "effect-boundary", "pause", "paused-seek",
    "seek-only", "rebind", "stop", "uri", "successor", "infinite-stale",
    "infinite-after-append", "qobuz-external-cut", "engine-replaced", "tlr-stale",
    "normal-cut-before-grant", "infinite-cut-before-append-grant",
    "infinite-cut-after-append-grant", "local-cut-before-grant",
    "tlr-cut-before-slot7", "tlr-cut-after-slot7", "tlr-cut-before-preparation",
    "qobuz-cut-before-stop-grant", "qobuz-retarget-after-stop",
}


@pytest.mark.parametrize("case", CASES)
def test_native_application_completion(case, tmp_path, monkeypatch):
    loop = MediaLoop()
    monkeypatch.setattr(audio, "GLib", loop)
    use_mmap = case in {"rebind", "paused-seek", "pause", "tm-valid", "tm-retire",
                        "qobuz", "qobuz-direct-grant", "tlr-mmap-slot7"}
    if not use_mmap:
        monkeypatch.setenv("HIRESTI_RUST_AUDIO_FAKE_SINK", "1")
    wav = tmp_path / "media.wav"
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((2, 4, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\x00\x10\x00\x00" * 24000)

    app_deliveries, submitted, starts, requests, saved, workers, releases = (
        [], [], [], [], [], [], [],
    )
    player = audio.RustAudioPlayerAdapter(on_eos_callback=lambda: app_deliveries.append(1))
    core = player._rust
    replacement = None
    try:
        image = Path(core.lib._name)
        assert image == ROOT / "src_rust/rust_audio_core/target/release/librust_audio_core.so"
        expected = Path("/evidence/expected-native.sha256").read_text().split()[0]
        assert hashlib.sha256(image.read_bytes()).hexdigest() == expected
        info = image.stat()
        rows = [row for row in Path("/proc/self/maps").read_text().splitlines()
                if row.split(maxsplit=5)[-1] == str(image) and "x" in row.split()[1]]
        assert len(rows) == 1
        _, _, _, dev, ino, _ = rows[0].split(maxsplit=5)
        major, minor = [int(part, 16) for part in dev.split(":")]
        assert (major, minor, int(ino)) == (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        print(case, rows[0])

        def rebind():
            assert core.set_output("alsa_mmap", "dr7null", exclusive=True) == 0

        if use_mmap:
            assert core.set_mmap_realtime_priority(0) == 0
            assert core.set_preferred_output_format("S32LE") == 0
            rebind()
        assert core.set_uri(wav.as_uri()) == 0
        epoch = core.get_media_epoch()
        assert core.play() == 0
        assert core.get_completion_receipt() == 0

        co = PlaybackCoordinator()
        gate = NativeEOSGate(co)
        proof = FullListenQualifier()
        store = TimeMachineStore(tmp_path / "tm.json")
        qobuz = case.startswith("qobuz")
        infinite = case.startswith("infinite")
        ids = ["qobuz:22", "qobuz:23"] if qobuz else ["101", "102"]
        local = case.startswith("local-")
        queue = [] if local else ids[:1] if infinite or case in {"end", "qobuz-tail-single-stop"} else ids[:]
        provider = "qobuz" if qobuz else "tidal"
        tracked = {
            "APP_INSTANCE": SimpleNamespace(player=player), "GLib": loop,
            "logger": logging.getLogger("pi63a.application"), "time": time,
            "threading": SimpleNamespace(Thread=lambda *, target, args, kwargs, daemon:
                                         SimpleNamespace(start=lambda: workers.append(
                                             lambda: target(*args, **kwargs)))),
            "Origin": Origin, "PlaybackTicket": PlaybackTicket,
            "_TM_COORDINATOR": co, "_TM_EOS_GATE": gate, "_TM_FULL_LISTEN": proof,
            "_TM_FULL_LISTEN_OWNER": None,
            "_TM_FULL_LISTEN_STORE_EXECUTOR": SimpleNamespace(submit=submitted.append),
            "_time_machine_http_bridge": lambda: SimpleNamespace(store=store),
            "_QUEUE_LOCK": threading.Lock(), "_INFINITE_PLAY_GENERATION_LOCK": threading.Lock(),
            "QUEUE_INDEX": 0, "PLAY_QUEUE": queue, "ORIGINAL_QUEUE": queue[:],
            "PLAY_QUEUE_META_CACHE": {key: {"source": provider} for key in queue},
            "_queue_item_source": lambda key, meta: meta["source"],
            "REPEAT_MODE": "off", "RADIO_MODE": False, "INFINITE_PLAY_HISTORY": [],
            "_radio_eos_should_ignore": lambda: False,
            "_is_local_album_playback_context": lambda: local,
            "_is_local_playback_context": lambda: local,
            "LOCAL_PLAYBACK_CONTEXT": {"track_id": ids[0], "track_ids": ids, "current_index": 0},
            "_APP_SETTINGS_LOCK": threading.Lock(),
            "_APP_SETTINGS": dict(tidal_infinite_play=infinite,
                                  tidal_infinite_play_mode="same_artist",
                                  infinite_play_last_streaming_provider=provider),
            "_tidal_infinite_play_enabled": lambda: infinite,
            "_effective_infinite_play_provider": lambda: provider,
            "_tidal_infinite_play_mode": lambda: "same_artist",
            "_normalise_tidal_infinite_play_mode": str,
            "_normalise_infinite_play_provider": str,
            "_select_infinite_play_diverse_tracks": lambda tracks, **kw: tracks,
            "_infinite_play_queue_meta": lambda track, provider: dict(track),
            "_record_infinite_play_history_tracks": lambda tracks: tracked[
                "INFINITE_PLAY_HISTORY"].extend(tracks),
            "_infinite_play_history_entry_from_track": dict, "INFINITE_PLAY_HISTORY_LIMIT": 50,
            "save_queue": lambda: saved.append(tracked["PLAY_QUEUE"][:]),
            "_QOBUZ_ACTIVE_TRACK_ID": "22" if qobuz else None,
            "_QOBUZ_ACTIVE_QUEUE_ID": ids[0] if qobuz and case != "qobuz-direct-grant" else None,
            "_QOBUZ_REPLACEMENT_SERIAL": 0, "_QOBUZ_REPLACEMENT_PENDING": None,
            "_QOBUZ_REPLACEMENT_LOCK": threading.RLock(),
            "_QOBUZ_DEFERRED_RESOLUTION_LOCK": threading.Lock(),
            "_QOBUZ_DEFERRED_RESOLUTION": None,
            "_QOBUZ_PLAYBACK_BRIDGE_LOCK": threading.RLock(),
            "_invalidate_tidal_stream_resolution": lambda reason: None,
            "_invalidate_qobuz_playback": lambda reason, **kw: None,
            "_disarm_queue_auto_advance": lambda reason: None,
            "_reset_idle_playback_context": lambda: tracked.update(QUEUE_INDEX=-1),
            "_schedule_idle_release": lambda seconds, **kw: releases.append(kw),
        }

        def queue_start(index, *, _tm_ticket, _qobuz_eos_request=None):
            assert co.is_current(_tm_ticket)
            assert tracked["PLAY_QUEUE"][index] == _tm_ticket.recording_id
            if _qobuz_eos_request is not None:
                assert tracked["_QOBUZ_REPLACEMENT_PENDING"]["eos_successor"] is _tm_ticket
                assert tracked["_bind_qobuz_replacement_generation"](
                    _qobuz_eos_request, _tm_ticket.recording_id, 71,
                )
            starts.append(_tm_ticket)
            return False

        def recommend(*args, **kwargs):
            assert not core._call_lock._is_owned()
            if case == "infinite-stale":
                assert core.pause() == 0
            return [{"id": "102", "source": provider}]

        def local_start(payload, *, _tm_ticket):
            assert co.is_current(_tm_ticket) and _tm_ticket.origin is Origin.DIRECT
            assert payload["id"] == _tm_ticket.recording_id == ids[1]
            starts.append(_tm_ticket)
            return {"ok": True}

        tracked.update(play_queue_index=queue_start, _recommended_tracks_for_seed=recommend,
                       _local_library_play_payload=local_start)
        exec(APP, tracked)

        retire = case in {"tm-retire", "tm-retire-stop-failed"}
        retirement_results = []
        if case in {"tm-valid", "tm-inside-planner"} or retire:
            first = store.add("101", {"title": "A"})["entry_id"]
            second = store.add("102", {"title": "B"})["entry_id"]

            def dispatch(request, commit):
                assert not core._call_lock._is_owned()
                assert not store._thread_lock._is_owned()
                requests.append(request.entry_id)
                if len(requests) == 1:
                    assert commit(request.ticket, lambda: gate.bind(player, request.ticket))
                    return "playing"
                return "pending"

            def settle(**options):
                assert retire and options == {"_stop_issued": True}
                assert not core._call_lock._is_owned() and not store._thread_lock._is_owned()
                tracked["_finalize_end_of_queue_playback"](
                    "TM natural retirement",
                    _tm_idle_generation=co.snapshot()["playback_generation"],
                    **options,
                )

            planner = TimeMachineTransportPlanner(store, co, dispatch, settle)
            assert planner.select(first)["outcome"] == "playing"
            if retire:
                advance = planner.advance

                def record_advance(*args, **kwargs):
                    result = advance(*args, **kwargs)
                    retirement_results.append(result)
                    return result

                monkeypatch.setattr(planner, "advance", record_advance)
            tracked["_time_machine_transport_planner"] = lambda: planner
            ticket = co.current_ticket()
        else:
            ticket = (co.begin_other(Origin.DIRECT, ids[0]) if case == "qobuz-direct-grant"
                      else co.begin_normal(ids[0]))
            assert gate.bind(player, ticket)

        tracked["install_eos_hook"]()
        seen = []
        native_handler = player._on_rust_event

        def observe_bridge(event, msg, receipt=None):
            if receipt is not None:
                assert not core._call_lock._is_owned()
                seen.append((event, msg, receipt))
            native_handler(event, msg, receipt)

        core.set_event_callback(observe_bridge)
        until = time.monotonic() + 5
        while not seen and time.monotonic() < until:
            assert core.pump_events() >= 0
            time.sleep(.005)
        assert len(seen) == len(loop.pending) == 1 and player._tm_error_serial == 0
        terminal = core.get_completion_receipt()
        assert terminal > 0 and seen[0][2].receipt_id == terminal
        assert not app_deliveries and not starts

        if case in {"tlr", "tlr-stale", "committed", "tlr-mmap-slot7",
                    "tlr-cut-before-slot7", "tlr-cut-after-slot7", "tlr-cut-before-preparation"}:
            anchor = time.monotonic()
            serials = dict(seek_serial=player._tm_seek_serial, error_serial=player._tm_error_serial)
            assert proof.arm(ticket, native_epoch=epoch, source="tidal", end=.25,
                             metadata={"title": "isolated", "source": "tidal"}, **serials)
            for offset in (0, .1, .2):
                assert proof.observe(ticket, native_epoch=epoch, position=offset, duration=.25,
                                     playing=True, now=anchor - .2 + offset, **serials)
            tracked["_TM_FULL_LISTEN_OWNER"] = (gate.snapshot(), core)

        if case == "tlr-cut-before-preparation":
            complete = tracked["_tm_full_listen_complete"]

            def cut_before_preparation(*args, **kwargs):
                assert core.get_completion_receipt() == terminal
                assert core.pause() == 0
                return complete(*args, **kwargs)

            def unexpected_preparation(*args, **kwargs):
                pytest.fail("invalid receipt reached qualification preparation")

            tracked["_tm_full_listen_complete"] = cut_before_preparation
            monkeypatch.setattr(proof, "complete", unexpected_preparation)

        slot7 = []
        if case in {"tlr-mmap-slot7", "tlr-cut-before-slot7", "tlr-cut-after-slot7"}:
            claim = core.claim_completion_effect

            def observe_slot7(identity, slot):
                if slot != 7:
                    return claim(identity, slot)
                assert identity == terminal and not proof.inspect()["sealed"]
                assert core.get_completion_receipt() == terminal
                if case == "tlr-cut-before-slot7":
                    assert core.pause() == 0
                granted = claim(identity, slot)
                if case == "tlr-cut-after-slot7":
                    assert core.pause() == 0
                slot7.append(granted)
                return granted

            monkeypatch.setattr(core, "claim_completion_effect", observe_slot7)

        if case == "duplicate-terminal":
            with monkeypatch.context() as injection:
                injection.setattr(core.lib, "rac_pump_events", lambda handle:
                                  core._event_cb_fn(3, seen[0][1].encode(), None) or 1)
                assert core.pump_events() == 1
            assert len(seen) == len(loop.pending) == 1
            native_handler(*seen[0])
        if case == "before-first":
            assert core.stop() == 0
        if case == "tlr-stale":
            assert core.pause() == 0
        if case == "engine-replaced":
            core.close()
            replacement = audio._RustAudioCore()
            player._rust = replacement
            assert replacement.available

        qobuz_grants = []
        if case == "qobuz-cut-before-stop-grant":
            claim = core.claim_completion_effect

            def cut_before_stop(identity, slot):
                if slot == 6:
                    assert tracked["_QOBUZ_REPLACEMENT_PENDING"] is None
                    assert core.get_completion_receipt() == terminal
                    assert core.pause() == 0
                    granted = claim(identity, slot)
                    qobuz_grants.append(granted)
                    return granted
                return claim(identity, slot)

            monkeypatch.setattr(core, "claim_completion_effect", cut_before_stop)

        with monkeypatch.context() as injection:
            if case in {"tm-retire-stop-failed", "qobuz-stop-failed"}:
                injection.setattr(core.lib, "rac_stop", lambda handle: -4)
            if case == "qobuz-no-stop-epoch":
                stop = player.stop

                def stop_without_epoch(*, _from_eos=False):
                    stopped = stop(_from_eos=_from_eos)
                    assert stopped
                    injection.setattr(core, "get_media_epoch", lambda: None)
                    return stopped

                injection.setattr(player, "stop", stop_without_epoch)
            loop.step()
            if case in {"qobuz-stop-failed", "qobuz-no-stop-epoch"}:
                assert seen[0][2].after_stop is None
                assert tracked["_QOBUZ_REPLACEMENT_PENDING"] is None
                assert not loop.pending and not starts and not submitted
                assert co.is_current(ticket) and saved == [] and queue == ids
                assert app_deliveries == [1]
                return
            if case == "tm-retire-stop-failed":
                assert store.delete(first)["removed_entry_ids"] == [first]
                loop.drain()
                assert retirement_results == [{"outcome": "no_successor", "stopped": False}]
                assert co.current_ticket() is None and planner.snapshot()["pending_generation"] is None
                assert requests == [first] and not starts and not submitted
                assert core.get_media_epoch() == epoch
                return
        if case == "qobuz-cut-before-stop-grant":
            assert qobuz_grants == [False] and core.get_media_epoch() == epoch
            assert tracked["_QOBUZ_REPLACEMENT_PENDING"] is None
            assert not loop.pending and seen[0][2].after_stop is None
        if case == "qobuz-retarget-after-stop":
            post_stop = seen[0][2].after_stop
            assert post_stop == (epoch + 1, core._completion_cut)
            assert core.get_completion_receipt() == 0 and len(loop.pending) == 1
            original = tracked["_QOBUZ_REPLACEMENT_PENDING"]
            assert original["target_queue_id"] == ids[1] and original["generation"] is None

            requests, responses = [], []
            tracked.update(
                GLib=SimpleNamespace(idle_add=lambda callback: requests.append(callback) or 1),
                _all_tracks_are_local=lambda tracks: False,
                _online_state_payload=lambda **kw: {"online": True},
                _require_audio_output_for_playback=lambda reason: None,
                local_library_rebuild_running=lambda: False,
                _queue_prune_after_first_radio_locked=lambda reason: None,
                SHUFFLE_ON=False,
            )
            handler = SimpleNamespace(path="/tidal/queue/replace", _send_json=responses.append)
            try:
                tracked["replace_queue"](
                    handler, {"tracks": [{"id": rid, "source": "qobuz"}
                                         for rid in (ids[0], "qobuz:99")], "start_index": 1},
                )
            finally:
                tracked["GLib"] = loop
            assert responses == [{"result": "ok", "queue_length": 2}] and len(requests) == 1
            newer = tracked["_QOBUZ_REPLACEMENT_PENDING"]
            assert newer["request_id"] != original["request_id"]
            assert newer["target_queue_id"] == "qobuz:99" and newer["generation"] is None
        if case in {"between-idles", "pause", "qobuz-external-cut", "committed"}:
            assert core.pause() == 0
        elif case == "paused-seek":
            assert core.pause() == 0
            assert core.get_completion_receipt() == 0
            assert core.seek(.05) == 0
        elif case == "seek-only":
            assert core.get_completion_receipt() == terminal
            assert core.seek(.05) == 0
        elif case == "rebind":
            rebind()
        elif case == "stop":
            assert core.stop() == 0
        elif case == "uri":
            assert core.set_uri(wav.as_uri()) == 0
        elif case == "successor":
            successor = co.begin_normal("999")
        if case == "effect-boundary":
            run_if_current = co.run_if_current

            def invalidate_when_admitted(candidate, effect):
                def after_coordinator_lock():
                    assert core.pause() == 0
                    effect()
                return run_if_current(candidate, after_coordinator_lock)

            monkeypatch.setattr(co, "run_if_current", invalidate_when_admitted)
        if case in {"pause", "paused-seek", "seek-only", "rebind", "between-idles"}:
            assert core.get_media_epoch() == epoch and co.is_current(ticket)
            assert core.get_completion_receipt() == 0
        if case == "qobuz" or case == "qobuz-external-cut":
            assert core.get_media_epoch() != epoch and core.get_completion_receipt() == 0
            assert tracked["_QOBUZ_REPLACEMENT_PENDING"]["target_queue_id"] == "qobuz:23"

        if case == "tm-inside-planner":
            read = store._read
            before_plan = planner.snapshot()
            before_ticket = co.snapshot()
            before_next = co._planned_next_entry_id
            injected = []

            def read_during_next():
                assert not core._call_lock._is_owned()
                state = read()
                if not injected:
                    assert core.get_completion_receipt() == terminal
                    assert core.pause() == 0
                    assert core.get_completion_receipt() == 0
                    assert core.get_media_epoch() == epoch
                    injected.append(True)
                return state

            monkeypatch.setattr(store, "_read", read_during_next)
            loop.drain()
            assert injected == [True] and core.get_completion_receipt() == 0
            assert requests == [first] and co.current_ticket() is ticket
            assert planner.snapshot() == before_plan
            assert co.snapshot() == before_ticket and co._planned_next_entry_id == before_next
            assert not starts and not releases and not submitted and not app_deliveries
            return

        grant_cases = {
            "normal-cut-before-grant": ("advance", False),
            "normal-cut-after-grant": ("advance", True),
            "local-cut-before-grant": ("advance", False),
            "local-cut-after-grant": ("advance", True),
            "infinite-cut-before-append-grant": ("append", False),
            "infinite-cut-after-append-grant": ("append", True),
        }
        if case in grant_cases:
            stage, after_grant = grant_cases[case]
            claim = core.claim_completion_effect
            cuts = []

            def cut_at_claim(identity, slot):
                if slot != audio._CompletionReceipt._EFFECT_SLOTS[stage]:
                    return claim(identity, slot)
                assert identity == terminal and co.current_ticket() is ticket
                assert core.get_completion_receipt() == terminal
                if not after_grant:
                    assert core.pause() == 0
                    granted = claim(identity, slot)
                    assert not granted
                else:
                    granted = claim(identity, slot)
                    assert granted
                    assert core.pause() == 0
                cuts.append(granted)
                return granted

            monkeypatch.setattr(core, "claim_completion_effect", cut_at_claim)

        if case == "tm-retire":
            assert store.delete(first)["removed_entry_ids"] == [first]

        if case == "duplicate-deferred":
            loop.idle_add(loop.pending[0])
        if infinite:
            assert len(workers) == 1
            workers.pop()()
            if case == "infinite-after-append":
                assert len(saved) == 1 and tracked["PLAY_QUEUE"] == ids
                assert core.pause() == 0
        loop.drain()
        if case == "qobuz-retarget-after-stop":
            assert tracked["_QOBUZ_REPLACEMENT_PENDING"] is newer
            assert newer["generation"] is None and not newer.get("eos_handoff")
            replacement_ticket = co.current_ticket()
            assert replacement_ticket is not ticket and replacement_ticket.recording_id == "qobuz:99"
            assert not starts
            assert (core.get_media_epoch(), core._completion_cut) == post_stop
        if case in grant_cases:
            assert cuts == [after_grant]
            assert core.get_completion_receipt() == 0
        if case in {"tlr-mmap-slot7", "tlr-cut-before-slot7", "tlr-cut-after-slot7"}:
            assert slot7 == [case != "tlr-cut-before-slot7"]
        if case in {"tlr", "committed", "tlr-mmap-slot7", "tlr-cut-after-slot7"}:
            assert len(submitted) == 1 and proof.inspect()["sealed"]
            assert store.snapshot()["count"] == 0
            submitted.pop()()
            durable = TimeMachineStore(store.path).snapshot()
            assert durable["collection_revision"] == 1
            assert durable["entries"][0]["recording_id"] == ids[0]
        else:
            assert not submitted
            if case in {"tlr-stale", "tlr-cut-before-slot7", "tlr-cut-before-preparation"}:
                assert not proof.inspect()["sealed"] and store.snapshot()["count"] == 0

        if case in STALE or case == "committed":
            assert not starts and not releases
            if case == "successor":
                assert co.current_ticket() is successor
            elif case == "qobuz-retarget-after-stop":
                assert co.current_ticket() is replacement_ticket
            else:
                assert co.is_current(ticket)
        elif case == "tm-valid":
            assert requests == [first, second]
            assert co.current_ticket().entry_id == second and not starts
        elif case in {"end", "tm-retire", "qobuz-direct-grant", "qobuz-tail-single-stop"}:
            assert co.current_ticket() is None and not starts
            if case in {"qobuz-direct-grant", "qobuz-tail-single-stop"}:
                assert releases == [{"_tm_idle_generation": ticket.generation + 1}]
                assert core.get_media_epoch() == epoch + 1
            if case == "tm-retire":
                assert retirement_results == [{"outcome": "no_successor", "stopped": True}]
                assert requests == [first] and planner.snapshot()["pending_generation"] is None
                assert co.snapshot()["playback_generation"] == ticket.generation + 1
                assert releases == [{"_tm_idle_generation": ticket.generation + 1}]
            assert tracked["QUEUE_INDEX"] == -1 and len(releases) == 1
            assert core.get_media_epoch() != epoch
        else:
            assert len(starts) == 1 and co.current_ticket() is starts[0]
            assert starts[0].generation == ticket.generation + 1
        if case in {"infinite", "infinite-after-append", "infinite-cut-after-append-grant"}:
            assert saved == [ids] and tracked["ORIGINAL_QUEUE"] == ids
            assert len(tracked["INFINITE_PLAY_HISTORY"]) == 1
        elif case in {"infinite-stale", "infinite-cut-before-append-grant"}:
            assert tracked["PLAY_QUEUE"] == ids[:1] and not saved and not tracked["INFINITE_PLAY_HISTORY"]
        if case in {"before-first", "engine-replaced", "tm-valid", "tm-retire", "tlr-stale",
                    "qobuz-direct-grant"}:
            assert app_deliveries == []
        else:
            assert app_deliveries == [1]
    finally:
        player.cleanup()
        if replacement is not None:
            core.close()
