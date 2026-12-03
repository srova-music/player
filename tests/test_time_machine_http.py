"""Production Time Machine HTTP collection seam tests (isolated real storage)."""
import ast
import io
import json
import logging
from pathlib import Path
import tempfile
import unittest
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from time_machine import TimeMachineStore, canonical_recording, RecoveryRequired
from time_machine_coordinator import PlaybackCoordinator, Origin
from time_machine_http import TimeMachineHTTPBridge, TimeMachineRequestError


def tid(n):
    return str(100000 + n)


class RealHTTPBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = TimeMachineStore(Path(self.temp.name) / "tm.json")
        self.coordinator = PlaybackCoordinator()
        self.stops = []
        self.bridge = TimeMachineHTTPBridge(self.store, self.coordinator,
                                            lambda: self.stops.append("stop"))

    def action(self, operation, **kwargs):
        return self.bridge.action({
            "operation": operation,
            "expected_generation": self.coordinator.snapshot()["playback_generation"],
            "expected_revision": self.store.snapshot()["collection_revision"],
            **kwargs,
        })

    def add(self, n, **extra):
        return self.action("add", track_id=tid(n), metadata={"title": "t" + str(n)}, **extra)

    def test_lazy_legacy_transport_not_reported_idle(self):
        snap = self.bridge.snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["playback_integration"], "transport_api_ready")
        self.assertFalse(snap["authoritative_transport_state_available"])
        self.assertNotIn("playback_origin", snap)
        self.assertEqual(snap["collection"]["count"], 0)

    def test_full_manual_collection_mutation_roundtrip(self):
        a = self.add(1)
        b = self.add(2)
        self.assertEqual(a["outcome"], "added")
        self.assertEqual(b["outcome"], "added")
        self.assertEqual(self.action("keep", entry_id=a["entry_id"], kept=True)["outcome"], "applied")
        self.assertEqual(self.action("reorder", entry_id=a["entry_id"], index=0)["outcome"], "applied")
        self.assertEqual(self.action("keep_all")["outcome"], "applied")
        snap = self.store.snapshot()
        self.assertEqual(snap["keep_all_state"], "all")
        self.assertEqual([r["entry_id"] for r in snap["entries"]], [a["entry_id"], b["entry_id"]])
        self.assertEqual(self.action("automatic_updates", enabled=False)["outcome"], "applied")
        self.assertFalse(self.store.snapshot()["automatic_updates"])
        self.assertEqual(self.action("capacity", capacity=100)["outcome"], "applied")
        self.assertEqual(self.store.snapshot()["capacity"], 100)
        self.assertEqual(self.stops, [])

    def test_active_delete_requires_confirmation_stops_immediately(self):
        entry = self.add(1)["entry_id"]
        ticket = self.coordinator.begin_tm(self.store, entry)
        self.assertTrue(self.coordinator.commit_if_current(ticket, lambda: True))
        unconfirmed = self.action("delete", entry_id=entry, confirmed=False)
        self.assertEqual(unconfirmed["outcome"], "confirmation_required")
        self.assertEqual(len(self.store.snapshot()["entries"]), 1)
        self.assertEqual(self.stops, [])
        confirmed = self.action("delete", entry_id=entry, confirmed=True)
        self.assertTrue(confirmed["playback_stopped"])
        self.assertEqual(self.stops, ["stop"])
        self.assertEqual(self.coordinator.snapshot()["playback_origin"], "idle")
        self.assertEqual(self.store.snapshot()["count"], 0)

    def test_inactive_delete_never_stops_other_audio_same_id(self):
        entry = self.add(1)["entry_id"]
        self.coordinator.begin_normal(tid(1))
        result = self.action("delete", entry_id=entry, confirmed=True)
        self.assertFalse(result["playback_stopped"])
        self.assertEqual(self.stops, [])
        self.assertEqual(self.coordinator.snapshot()["playback_origin"], "normal")

    def test_active_kept_clear_preserves_transport(self):
        a = self.add(1)["entry_id"]
        b = self.add(2)["entry_id"]
        self.action("keep", entry_id=a, kept=True)
        ticket = self.coordinator.begin_tm(self.store, a)
        self.coordinator.commit_if_current(ticket, lambda: True)
        result = self.action("clear")
        self.assertFalse(result["playback_stopped"])
        self.assertTrue(self.coordinator.is_current(ticket))
        self.assertEqual(self.stops, [])
        self.assertEqual(self.store.snapshot()["entries"][0]["entry_id"], a)
        self.assertIsNone(self.store.resolve(b))

    def test_active_unkept_clear_stops_without_successor(self):
        a = self.add(1)["entry_id"]
        self.add(2)
        ticket = self.coordinator.begin_tm(self.store, a)
        self.coordinator.commit_if_current(ticket, lambda: True)
        result = self.action("clear")
        self.assertTrue(result["playback_stopped"])
        self.assertEqual(self.stops, ["stop"])
        self.assertEqual(self.store.snapshot()["count"], 0)

    def test_clear_all_cancel_then_confirm_nonowner(self):
        self.add(1)
        self.coordinator.begin_normal(tid(1))
        cancelled = self.action("clear_all", confirmed=False)
        self.assertEqual(cancelled["outcome"], "cancelled")
        self.assertEqual(self.store.snapshot()["count"], 1)
        result = self.action("clear_all", confirmed=True)
        self.assertEqual(result["outcome"], "applied")
        self.assertFalse(result["playback_stopped"])
        self.assertEqual(self.stops, [])

    def test_delayed_confirmations_fail_closed_after_handover(self):
        entry = self.add(1)["entry_id"]
        old_gen = self.coordinator.snapshot()["playback_generation"]
        old_rev = self.store.snapshot()["collection_revision"]
        self.coordinator.begin_tm(self.store, entry)
        self.coordinator.begin_normal(tid(1))
        result = self.bridge.action({"operation": "delete", "entry_id": entry,
                                     "confirmed": True, "expected_generation": old_gen,
                                     "expected_revision": old_rev})
        self.assertEqual(result["outcome"], "stale")
        self.assertIsNotNone(self.store.resolve(entry))
        self.assertEqual(self.stops, [])

    def test_delayed_revision_fails_closed(self):
        a = self.add(1)["entry_id"]
        stale_rev = self.store.snapshot()["collection_revision"]
        self.add(2)
        result = self.bridge.action({"operation": "delete", "entry_id": a,
                                     "confirmed": True,
                                     "expected_generation": self.coordinator.snapshot()["playback_generation"],
                                     "expected_revision": stale_rev})
        self.assertEqual(result["outcome"], "stale")
        self.assertIsNotNone(self.store.resolve(a))

    def test_manual_add_eviction_of_active_stops(self):
        self.action("capacity", capacity=20)
        ids = [self.add(n)["entry_id"] for n in range(20)]
        oldest = ids[0]
        ticket = self.coordinator.begin_tm(self.store, oldest)
        self.coordinator.commit_if_current(ticket, lambda: True)
        result = self.add(99)
        self.assertEqual(result["evicted_entry_id"], oldest)
        self.assertTrue(result["playback_stopped"])
        self.assertEqual(self.stops, ["stop"])
        self.assertIsNone(self.store.resolve(oldest))

    def test_capacity_reduction_of_active_requires_confirmation_and_stops(self):
        self.action("capacity", capacity=100)
        ids = [self.add(n)["entry_id"] for n in range(25)]
        ticket = self.coordinator.begin_tm(self.store, ids[0])
        self.coordinator.commit_if_current(ticket, lambda: True)
        unconfirmed = self.action("capacity", capacity=20, confirmed=False)
        self.assertEqual(unconfirmed["outcome"], "confirmation_required")
        self.assertEqual(self.stops, [])
        confirmed = self.action("capacity", capacity=20, confirmed=True)
        self.assertTrue(confirmed["playback_stopped"])
        self.assertEqual(self.stops, ["stop"])
        self.assertEqual(self.store.snapshot()["count"], 20)

    def test_unrelated_add_during_tm_preserves_next(self):
        ids = [self.add(n)["entry_id"] for n in range(3)]
        ticket = self.coordinator.begin_tm(self.store, ids[2])
        self.coordinator.commit_if_current(ticket, lambda: True)
        self.add(99)
        nxt = self.coordinator.next_tm(self.store, ticket)
        self.assertEqual(nxt.entry_id, ids[1])
        self.assertEqual(self.stops, [])

    def test_invalid_wire_shapes_no_mutation(self):
        bad = [
            None, [], {},
            {"operation": "record_verified_completion", "expected_generation": 0, "expected_revision": 0},
            {"operation": "add", "expected_generation": True, "expected_revision": 0, "track_id": "123"},
            {"operation": "clear_all", "expected_generation": 0, "expected_revision": 0},
            {"operation": "clear", "expected_generation": 0, "expected_revision": 0, "unknown": 1},
            {"operation": "add", "expected_generation": 0, "expected_revision": 0, "track_id": "123", "metadata": "wrong"},
            {"operation": "keep", "expected_generation": 0, "expected_revision": 0, "entry_id": "tm:invalid", "kept": True},
            {"operation": "automatic_updates", "expected_generation": 0, "expected_revision": 0, "enabled": 1},
            {"operation": "delete", "expected_generation": 0, "expected_revision": 0, "entry_id": 5},
        ]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(TimeMachineRequestError):
                self.bridge.action(item)
        self.assertEqual(self.store.snapshot()["collection_revision"], 0)
        self.assertEqual(self.stops, [])

    def test_uncorrupted_backup_required_on_store_failure(self):
        self.add(1)
        path = Path(self.temp.name) / "tm.json"
        path.write_text("not-json")
        # Primary invalid and the previous valid snapshot is still readable.
        recovered = self.store.snapshot()
        self.assertEqual(recovered["recovery_source"], "backup")
        self.assertEqual(self.stops, [])

    def _execute_real_handler_branch(self, method, path, body=None, content_type="application/json"):
        """Execute the actual main_headless handler branch, isolated from GI/ALSA."""
        source = Path(__file__).resolve().parents[1] / "src" / "main_headless.py"
        module = ast.parse(source.read_text())
        handler = next(n for n in module.body if isinstance(n, ast.ClassDef) and n.name == "ControlHandler")
        original = next(n for n in handler.body if isinstance(n, ast.FunctionDef) and n.name == method)
        target = next(n for n in ast.walk(original) if isinstance(n, ast.If)
                      and ast.unparse(n.test) == f"self.path == {path!r}")
        func = ast.FunctionDef(name="isolated_request", args=ast.arguments(
            posonlyargs=[], args=[ast.arg(arg="self")], kwonlyargs=[],
            kw_defaults=[], defaults=[], vararg=None, kwarg=None),
            body=[target, ast.Return(value=ast.Constant(value=None))],
            decorator_list=[])
        tree = ast.fix_missing_locations(ast.Module(body=[func], type_ignores=[]))
        namespace = {
            "_time_machine_http_bridge": lambda: self.bridge,
            "TimeMachineError": __import__("time_machine").TimeMachineError,
            "TimeMachineRequestError": TimeMachineRequestError,
            "logger": logging.getLogger(__name__),
            "json": json,
        }
        exec(compile(tree, str(source), "exec"), namespace)

        class FakeHandler:
            def __init__(me):
                me.path = path
                encoded = body.encode() if isinstance(body, str) else (body or b"")
                me.rfile = io.BytesIO(encoded)
                me.headers = {"Content-Type": content_type, "Content-Length": str(len(encoded))}
                me.response = None
                me.no_store = False
            def _send_json(me, payload, no_store=False):
                me.response = payload
                me.no_store = no_store

        fake = FakeHandler()
        namespace["isolated_request"](fake)
        return fake

    def test_actual_http_state_and_manual_add_route(self):
        state = self._execute_real_handler_branch("do_GET", "/api/time-machine/state")
        self.assertTrue(state.no_store)
        self.assertEqual(state.response["collection"]["count"], 0)
        payload = {
            "operation": "add", "track_id": tid(33),
            "expected_generation": 0, "expected_revision": 0,
        }
        request = self._execute_real_handler_branch("do_POST", "/api/time-machine/action",
                                                     json.dumps(payload))
        self.assertTrue(request.no_store)
        self.assertTrue(request.response["ok"])
        self.assertEqual(request.response["outcome"], "added")
        self.assertEqual(self.store.snapshot()["count"], 1)
        self.assertEqual(self.stops, [])

    def test_actual_http_rejects_non_json_short_and_large_requests(self):
        for data, media in (
            ('{"operation":"clear"}', "text/plain"),
            (b"", "application/json"),
            (b"{" + b"x" * 16400 + b"}", "application/json"),
            (b"{invalid json", "application/json"),
        ):
            with self.subTest(media=media, length=len(data)):
                result = self._execute_real_handler_branch(
                    "do_POST", "/api/time-machine/action", data, media)
                self.assertFalse(result.response["ok"])
                self.assertEqual(self.store.snapshot()["count"], 0)

    def test_real_code_http_routes_are_separate_and_bounded(self):
        source = Path(__file__).resolve().parents[1] / "src" / "main_headless.py"
        text = source.read_text()
        tree = ast.parse(text)
        handlers = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == "ControlHandler")
        names = {n.name for n in handlers.body if isinstance(n, ast.FunctionDef)}
        self.assertIn("do_GET", names)
        self.assertIn("do_POST", names)
        self.assertIn('self.path == "/api/time-machine/state"', text)
        self.assertIn('self.path == "/api/time-machine/action"', text)
        self.assertIn('0 < length <= 16384', text)
        self.assertEqual(text.count('if self.path == "/api/time-machine/action"'), 1)


if __name__ == "__main__":
    unittest.main()
