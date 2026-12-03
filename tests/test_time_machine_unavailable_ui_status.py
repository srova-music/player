"""ENG-5 availability adapter: only genuine original-source failures appear.

No live provider, player, systemd service or persistent installation access.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from time_machine import TimeMachineStore
from time_machine_coordinator import PlaybackCoordinator
from time_machine_transport import TimeMachineTransportPlanner
from time_machine_http import TimeMachineTransportHTTPBridge


class UnavailableUIStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TimeMachineStore(Path(self.tmp.name) / "list.json")
        self.co = PlaybackCoordinator()
        self.fail = set()
        self.pending = set()
        self.callbacks = {}
        self.started = []
        self.stopped = []
        self.ids = {}
        for recording in ("101", "qobuz:202", "local:" + "3" * 32):
            self.ids[recording] = self.store.add(recording, {"title": recording})["entry_id"]
        def runner(req, commit):
            self.callbacks[req.ticket] = lambda: commit(req.ticket, lambda: self._start(req))
            if req.recording_id in self.fail:
                return "unavailable"
            if req.recording_id in self.pending:
                return "pending"
            return "playing" if self.callbacks[req.ticket]() else "unavailable"
        self.planner = TimeMachineTransportPlanner(
            self.store, self.co, runner, lambda: self.stopped.append("stop")
        )
        self.bridge = TimeMachineTransportHTTPBridge(
            self.store, self.co, self.planner, lambda *args: True
        )

    def _start(self, req):
        self.started.append(req.recording_id)
        return True

    def badge_ids(self):
        return self.bridge.snapshot()["unavailable_entry_ids"]

    def test_unavailable_source_preserves_recording_and_is_visible_when_idle(self):
        original = self.store.snapshot()["entries"]
        self.fail.add("qobuz:202")
        result = self.planner.select(self.ids["qobuz:202"])
        self.assertEqual(result["outcome"], "unavailable")
        self.assertEqual(self.badge_ids(), [self.ids["qobuz:202"]])
        self.assertEqual(self.bridge.snapshot()["tm_active"], False)
        self.assertEqual(self.store.snapshot()["entries"], original)
        self.assertEqual(self.started, [])

    def test_retry_clears_only_after_original_source_commits(self):
        tid = self.ids["101"]
        self.fail.add("101")
        self.planner.select(tid)
        self.assertEqual(self.badge_ids(), [tid])
        self.fail.remove("101")
        self.pending.add("101")
        self.assertEqual(self.planner.select(tid)["outcome"], "pending")
        self.assertEqual(self.badge_ids(), [tid], "Scheduled is not playing")
        ticket = self.co.current_ticket()
        self.assertTrue(self.callbacks[ticket]())
        self.assertEqual(self.badge_ids(), [])
        self.assertEqual(self.started, ["101"])

    def test_late_failure_cannot_mark_replaced_generation(self):
        self.pending.add("101")
        self.assertEqual(self.planner.select(self.ids["101"])["outcome"], "pending")
        previous = self.co.current_ticket()
        self.assertEqual(self.planner.select(self.ids["qobuz:202"])["outcome"], "playing")
        self.assertEqual(self.planner.complete_unavailable(previous)["outcome"], "stale")
        self.assertEqual(self.badge_ids(), [])

    def test_async_unavailable_is_reported_only_for_original_entry(self):
        self.pending.add("qobuz:202")
        self.assertEqual(self.planner.select(self.ids["qobuz:202"])["outcome"], "pending")
        ticket = self.co.current_ticket()
        self.assertEqual(self.badge_ids(), [])
        self.assertEqual(self.planner.complete_unavailable(ticket)["outcome"], "unavailable")
        self.assertEqual(self.badge_ids(), [self.ids["qobuz:202"]])
        self.assertEqual(len(self.store.snapshot()["entries"]), 3)

    def test_removed_unavailable_entry_is_not_reported(self):
        self.fail.add("101")
        self.planner.select(self.ids["101"])
        self.assertEqual(self.badge_ids(), [self.ids["101"]])
        self.store.delete(self.ids["101"])
        self.assertEqual(self.badge_ids(), [])

if __name__ == "__main__":
    unittest.main()
