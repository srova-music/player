"""Production AST-based EOS tracing tests; no real service or audio."""

import ast
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from time_machine import TimeMachineStore
from time_machine_coordinator import PlaybackCoordinator, Origin
from time_machine_eos import NativeEOSGate
from time_machine_transport import TimeMachineTransportPlanner
from test_time_machine_rust_eos_provenance import synthetic_receipt, expose_receipt


def production_function(path, name):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == name
    ]
    assert len(nodes) == 1, name
    return compile(
        ast.Module(body=nodes, type_ignores=[]),
        str(path), "exec"
    )


class GLibQueue:
    def __init__(self):
        self.events = []

    def idle_add(self, callback, *args):
        self.events.append((callback, args))
        return len(self.events)

    def step(self):
        callback, args = self.events.pop(0)
        assert callback(*args) is False


class Native:
    def __init__(self):
        self.epoch = 40

    def get_media_epoch(self):
        return self.epoch


class Player:
    def __init__(self):
        self._rust = Native()
        self._tm_verified_eos_media_epoch = None
        self._cached_is_playing = True
        self.delivered = []
        self._on_eos_callback = self.on_eos

    def on_eos(self):
        self.delivered.append(
            self._tm_verified_eos_media_epoch
        )

    def _commit_eos_delivery(self):
        self._cached_is_playing = False


class EOSTraceTests(unittest.TestCase):
    def test_native_adapter_ingress_and_delivery_trace(self):
        glib = GLibQueue()
        player = Player()
        ns = {
            "_RustAudioCore": SimpleNamespace(
                EVENT_EOS=1, EVENT_ERROR=2
            ),
            "GLib": glib,
            "logger": logging.getLogger("srova.eos.trace"),
        }
        exec(production_function(
            ROOT / "src/_rust/audio.py",
            "_on_rust_event"
        ), ns)

        with self.assertLogs(
            "srova.eos.trace", level="INFO"
        ) as logs:
            ns["_on_rust_event"](
                player, 1, "eos:epoch:40", synthetic_receipt(player, 40)
            )
            self.assertEqual(len(glib.events), 1)
            glib.step()

        joined = "\n".join(logs.output)
        self.assertIn(
            "Native EOS event accepted by Python adapter",
            joined
        )
        self.assertIn(
            "Native EOS delivered to application",
            joined
        )
        self.assertEqual(player.delivered, [40])
        self.assertIsNone(
            player._tm_verified_eos_media_epoch
        )

    def test_native_adapter_discards_changed_epoch(self):
        glib = GLibQueue()
        player = Player()
        ns = {
            "_RustAudioCore": SimpleNamespace(
                EVENT_EOS=1, EVENT_ERROR=2
            ),
            "GLib": glib,
            "logger": logging.getLogger("srova.eos.trace"),
        }
        exec(production_function(
            ROOT / "src/_rust/audio.py",
            "_on_rust_event"
        ), ns)

        with self.assertLogs(
            "srova.eos.trace", level="INFO"
        ) as logs:
            ns["_on_rust_event"](
                player, 1, "eos:epoch:40", synthetic_receipt(player, 40)
            )
            player._rust.epoch = 41
            glib.step()

        self.assertEqual(player.delivered, [])
        self.assertIn(
            "Queued native EOS dropped after media change",
            "\n".join(logs.output)
        )

    def test_tlr_advance_outcomes_are_logged(self):
        with tempfile.TemporaryDirectory(
            prefix="srova-eos-trace-"
        ) as directory:
            store = TimeMachineStore(
                Path(directory) / "collection.json"
            )
            first = store.add(
                "123456", {"title": "Synthetic A"}
            )["entry_id"]
            second = store.add(
                "234567", {"title": "Synthetic B"}
            )["entry_id"]

            coordinator = PlaybackCoordinator()
            gate = NativeEOSGate(coordinator)
            player = Player()
            glib = GLibQueue()
            requests = []

            def request_original(request, commit):
                def start():
                    player._rust.epoch += 1
                    return gate.bind(
                        player, request.ticket
                    )

                if commit(request.ticket, start):
                    requests.append(request.entry_id)
                    return "playing"
                return "unavailable"

            planner = TimeMachineTransportPlanner(
                store, coordinator, request_original,
                lambda: None
            )
            ns = {
                "Origin": Origin,
                "APP_INSTANCE": SimpleNamespace(
                    player=player
                ),
                "_TM_EOS_GATE": gate,
                "_TM_COORDINATOR": coordinator,
                "_time_machine_transport_planner":
                    lambda: planner,
                "_radio_eos_should_ignore": lambda: False,
                "GLib": glib,
                "logger": logging.getLogger(
                    "srova.eos.trace"
                ),
            }
            exec(production_function(
                ROOT / "src/main_headless.py",
                "install_eos_hook"
            ), ns)
            ns["install_eos_hook"]()

            self.assertEqual(
                planner.select(first)["outcome"],
                "playing"
            )

            def eos():
                expose_receipt(player, player._rust.epoch)
                try:
                    player._on_eos_callback()
                finally:
                    player._tm_completion_receipt = None

            with self.assertLogs(
                "srova.eos.trace", level="INFO"
            ) as logs:
                eos()
                self.assertEqual(len(glib.events), 1)
                glib.step()

                self.assertEqual(
                    coordinator.current_ticket().entry_id,
                    second
                )

                eos()
                coordinator.begin_normal("replacement")
                glib.step()

            joined = "\n".join(logs.output)
            self.assertIn(
                "TM authenticated native EOS queued",
                joined
            )
            self.assertIn(
                "outcome=playing", joined
            )
            self.assertIn(
                "outcome=stale", joined
            )
            self.assertEqual(
                requests, [first, second]
            )


if __name__ == "__main__":
    unittest.main()
