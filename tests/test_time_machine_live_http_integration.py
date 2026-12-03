"""TM-INT-1: real loopback HTTP tests using production TLR handler branches.

The full main_headless module is never imported or started.
No GI, DAC, provider, production data path or service is initialized.

Actual GET/POST route branches and JSON serializer are compiled from
the accepted production ControlHandler AST. Collection, coordinator,
transport planner and both HTTP bridges are actual production classes.

Only HTTP server setup and media-loop scheduling are test substitutes.
"""

from __future__ import annotations

import ast
import concurrent.futures
import json
import logging
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from time_machine import TimeMachineStore, TimeMachineError
from time_machine_coordinator import PlaybackCoordinator
from time_machine_transport import TimeMachineTransportPlanner
from time_machine_http import (
    TimeMachineHTTPBridge,
    TimeMachineTransportHTTPBridge,
    TimeMachineRequestError,
)

MAIN_SOURCE = SRC / "main_headless.py"

ROUTES_GET = {
    "/api/time-machine/state",
    "/api/time-machine/transport",
}

ROUTES_POST = {
    "/api/time-machine/action",
    "/api/time-machine/transport",
}


def compile_production_handler():
    """Compile exact route branches without executing application imports."""
    tree = ast.parse(MAIN_SOURCE.read_text())
    handler = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "ControlHandler"
    )

    selected = []

    serializer = next(
        node for node in handler.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_send_json"
    )
    selected.append(serializer)

    for method_name, routes in (
        ("do_GET", ROUTES_GET),
        ("do_POST", ROUTES_POST),
    ):
        method = next(
            node for node in handler.body
            if isinstance(node, ast.FunctionDef)
            and node.name == method_name
        )

        branches = []

        for route in sorted(routes):
            matches = [
                node for node in ast.walk(method)
                if isinstance(node, ast.If)
                and ast.unparse(node.test) == f"self.path == {route!r}"
            ]
            if len(matches) != 1:
                raise AssertionError(
                    f"Expected one production route: {method_name} {route}; "
                    f"found {len(matches)}"
                )
            branches.append(matches[0])

        selected.append(
            ast.FunctionDef(
                name=method_name,
                args=method.args,
                body=branches + [
                    ast.Return(value=ast.Constant(value=None))
                ],
                decorator_list=[],
                returns=None,
                type_comment=None,
            )
        )

    module = ast.fix_missing_locations(
        ast.Module(body=selected, type_ignores=[])
    )

    return compile(module, str(MAIN_SOURCE), "exec")


HANDLER_CODE = compile_production_handler()


class LiveHTTPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.path = Path(self.temp.name) / "tlr.json"

        self.store = TimeMachineStore(self.path)
        self.coordinator = PlaybackCoordinator()

        self.stops = []
        self.scheduled = []
        self.runner_requests = []

        def request_original(request, commit):
            self.runner_requests.append(request)
            return "pending"

        self.planner = TimeMachineTransportPlanner(
            self.store,
            self.coordinator,
            request_original,
            lambda: self.stops.append("planner_stop"),
        )

        self.collection_bridge = TimeMachineHTTPBridge(
            self.store,
            self.coordinator,
            lambda: self.stops.append("collection_stop"),
        )

        def schedule(operation, generation, entry_id, revision,
                     position, ticket):
            self.scheduled.append(
                (operation, generation, entry_id, revision, position, ticket)
            )
            return True

        self.transport_bridge = TimeMachineTransportHTTPBridge(
            self.store,
            self.coordinator,
            self.planner,
            schedule,
        )

        namespace = {
            "json": json,
            "logger": logging.getLogger(__name__),
            "TimeMachineError": TimeMachineError,
            "TimeMachineRequestError": TimeMachineRequestError,
            "_time_machine_http_bridge": lambda: self.collection_bridge,
            "_time_machine_transport_http_bridge":
                lambda: self.transport_bridge,
        }

        exec(HANDLER_CODE, namespace)

        get_branch = namespace["do_GET"]
        post_branch = namespace["do_POST"]
        serializer = namespace["_send_json"]

        class WireHandler(BaseHTTPRequestHandler):
            _send_json = serializer

            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path not in ROUTES_GET:
                    self.send_error(404)
                    return
                return get_branch(self)

            def do_POST(self):
                if self.path not in ROUTES_POST:
                    self.send_error(404)
                    return
                return post_branch(self)

        class LoopbackServer(ThreadingHTTPServer):
            daemon_threads = True

        self.server = LoopbackServer(
            ("127.0.0.1", 0),
            WireHandler,
        )

        bound_host, bound_port = self.server.server_address
        self.assertEqual(bound_host, "127.0.0.1")
        self.assertNotEqual(bound_port, 8081)

        self.base = f"http://127.0.0.1:{bound_port}"

        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="tm-int1-test-only-http",
            daemon=True,
        )
        self.thread.start()

        self.addCleanup(self.stop_server)

        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def http(self, path, body=None, media="application/json",
             method=None):
        if method is None:
            method = "GET" if body is None else "POST"

        if body is None:
            encoded = None
        elif isinstance(body, bytes):
            encoded = body
        else:
            encoded = json.dumps(body).encode("utf-8")

        headers = {}
        if method == "POST":
            headers["Content-Type"] = media

        request = urllib.request.Request(
            self.base + path,
            data=encoded,
            headers=headers,
            method=method,
        )

        try:
            response = self.opener.open(request, timeout=5)
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

        with response:
            return (
                response.status,
                dict(response.headers),
                response.read(),
            )

    def api(self, path, body=None, media="application/json",
            method=None):
        status, headers, raw = self.http(
            path, body, media, method
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            headers.get("Content-Type"),
            "application/json",
        )
        self.assertIn(
            "no-store",
            headers.get("Cache-Control", ""),
        )
        return json.loads(raw)

    def context(self):
        state = self.api("/api/time-machine/state")
        transport = self.api("/api/time-machine/transport")
        return {
            "expected_revision":
                state["collection"]["collection_revision"],
            "expected_generation":
                transport["playback_generation"],
        }

    def action(self, operation, **kwargs):
        return self.api(
            "/api/time-machine/action",
            {
                "operation": operation,
                **self.context(),
                **kwargs,
            },
        )

    def add(self, number):
        return self.action(
            "add",
            track_id=str(200000 + number),
            metadata={"title": f"TLR fixture {number}"},
        )

    def test_01_real_network_get_and_no_store(self):
        state = self.api("/api/time-machine/state")
        transport = self.api("/api/time-machine/transport")

        self.assertTrue(state["ok"])
        self.assertEqual(state["collection"]["count"], 0)
        self.assertTrue(transport["ok"])
        self.assertFalse(transport["tm_active"])
        self.assertFalse(
            transport["authoritative_transport_state_available"]
        )

    def test_02_real_network_add_and_persistence(self):
        added = self.add(1)
        self.assertTrue(added["ok"])
        self.assertEqual(added["outcome"], "added")

        state = self.api("/api/time-machine/state")
        self.assertEqual(state["collection"]["count"], 1)

        reopened = TimeMachineStore(self.path)
        self.assertEqual(reopened.snapshot()["count"], 1)

        self.assertEqual(self.stops, [])
        self.assertEqual(self.scheduled, [])

    def test_03_keep_reorder_and_clear_over_http(self):
        first = self.add(1)["entry_id"]
        second = self.add(2)["entry_id"]

        kept = self.action(
            "keep",
            entry_id=first,
            kept=True,
        )
        self.assertEqual(kept["outcome"], "applied")

        reordered = self.action(
            "reorder",
            entry_id=first,
            index=0,
        )
        self.assertEqual(reordered["outcome"], "applied")

        cleared = self.action("clear")
        self.assertTrue(cleared["ok"])

        entries = self.api(
            "/api/time-machine/state"
        )["collection"]["entries"]

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["entry_id"], first)
        self.assertNotEqual(entries[0]["entry_id"], second)

    def test_04_stale_revision_is_rejected(self):
        old = self.context()
        self.add(1)

        response = self.api(
            "/api/time-machine/action",
            {
                "operation": "add",
                "track_id": "234567",
                **old,
            },
        )

        self.assertEqual(response["outcome"], "stale")
        self.assertEqual(self.store.snapshot()["count"], 1)

    def test_05_invalid_http_payloads_fail_closed(self):
        cases = [
            (b"", "application/json"),
            (b"{invalid", "application/json"),
            (b'{"operation":"clear"}', "text/plain"),
            (b"{" + b"x" * 17000 + b"}", "application/json"),
        ]

        for raw, media in cases:
            with self.subTest(size=len(raw), media=media):
                response = self.api(
                    "/api/time-machine/action",
                    raw,
                    media,
                    method="POST",
                )
                self.assertFalse(response["ok"])

        self.assertEqual(self.store.snapshot()["count"], 0)

    def test_06_transport_play_is_scheduled_not_executed(self):
        entry = self.add(1)["entry_id"]
        context = self.context()

        response = self.api(
            "/api/time-machine/transport",
            {
                "operation": "play",
                "entry_id": entry,
                **context,
            },
        )

        self.assertEqual(response["outcome"], "scheduled")
        self.assertEqual(len(self.scheduled), 1)

        self.assertEqual(
            self.coordinator.snapshot()["playback_generation"],
            context["expected_generation"],
        )
        self.assertEqual(self.runner_requests, [])
        self.assertEqual(self.stops, [])

    def test_07_transport_stale_generation_is_rejected(self):
        entry = self.add(1)["entry_id"]
        old = self.context()

        self.coordinator.begin_normal("normal-test-recording")

        response = self.api(
            "/api/time-machine/transport",
            {
                "operation": "play",
                "entry_id": entry,
                **old,
            },
        )

        self.assertEqual(response["outcome"], "stale")
        self.assertEqual(self.scheduled, [])
        self.assertEqual(self.runner_requests, [])

        status = self.api("/api/time-machine/transport")
        self.assertEqual(status["playback_origin"], "normal")
        self.assertFalse(status["tm_active"])

    def test_08_invalid_transport_request_rejected(self):
        response = self.api(
            "/api/time-machine/transport",
            {
                "operation": "play",
                "expected_generation": False,
                "expected_revision": 0,
                "entry_id": "tm:" + "a" * 32,
            },
        )

        self.assertFalse(response["ok"])
        self.assertEqual(self.scheduled, [])

    def test_09_concurrent_http_revision_conflict(self):
        revision = self.context()

        def send(number):
            return self.api(
                "/api/time-machine/action",
                {
                    "operation": "add",
                    "track_id": str(300000 + number),
                    **revision,
                },
            )

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=2
        ) as pool:
            futures = [
                pool.submit(send, 1),
                pool.submit(send, 2),
            ]
            results = [future.result() for future in futures]

        self.assertEqual(
            sum(r["outcome"] == "added" for r in results),
            1,
        )
        self.assertEqual(
            sum(r["outcome"] == "stale" for r in results),
            1,
        )
        self.assertEqual(self.store.snapshot()["count"], 1)

    def test_10_collection_never_starts_audio(self):
        self.add(1)
        self.action("keep_all")
        self.action("automatic_updates", enabled=False)

        self.assertEqual(self.runner_requests, [])
        self.assertEqual(self.scheduled, [])
        self.assertEqual(self.stops, [])

        self.assertEqual(
            self.coordinator.snapshot()["playback_generation"],
            0,
        )


if __name__ == "__main__":
    unittest.main()
