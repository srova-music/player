"""TM-INT-1: actual Chrome/Playwright to loopback TLR HTTP integration.

Production TLR JavaScript, CSS, collection, coordinator, planner and
HTTP request branches are reused without starting main_headless.

Only the minimal host-page DOM and playback callbacks are simulated.
No fetch replacement is installed. All TLR API traffic uses real HTTP.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

import test_time_machine_live_http_integration as live_http

TLR_JS = (ROOT / "src/ui_web/tlr.js").read_text()
TLR_CSS = (
    (ROOT / "src/ui_web/srova.css").read_text()
    + "\n"
    + (ROOT / "src/ui_web/tlr.css").read_text()
)

HOST_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body { background:#050505; }
#playerBar {
    position:fixed;
    bottom:0;
    height:48px;
    background:#181818;
    color:#eee;
    width:100%;
    z-index:1;
}
#queueView { padding:20px; color:#ccc; }
@media(max-width:640px) and (orientation:portrait) {
    header { min-height:91px !important; box-sizing:border-box; }
}
</style>
</head>
<body>
<header><button id="queueBtn">QUEUE</button></header>
<div id="homeView"></div>
<div id="queueView" style="display:none">Play Queue</div>
<div id="tlrView" style="display:none"></div>
<div id="playerBar">SROVA ORIGINAL PLAYER BAR</div>
</body>
</html>"""

HOST_JS = """
window.__toasts = [];
window.__normalCommands = [];
window.queueView = document.getElementById("queueView");
window.showQueueActionToast = (s, err) => {
    window.__toasts.push([s, !!err]);
};
window.requireNativePlaybackAvailable = () => true;
window.formatTime = sec => {
    const n = Math.floor(sec);
    return Math.floor(n / 60) + ":" + String(n % 60).padStart(2, "0");
};
window.localAlbumArtDataUri = () => "";
window.applyLocalArtworkFallback = () => {};
window.showView = name => {
    document.getElementById("queueView").style.display =
        name === "queue" ? "block" : "none";
    document.getElementById("homeView").style.display =
        name === "home" ? "block" : "none";
};
window.showQueue = () => window.showView("queue");
window.goBackFromQueue = () => window.showView("home");
window.loadQueue = () => window.__normalCommands.push("loadQueue");
window.nextTrack = () => window.__normalCommands.push("next");
window.prevTrack = () => window.__normalCommands.push("previous");
window.togglePlayPause = () => window.__normalCommands.push("playpause");
window.requestSeekTo = () => window.__normalCommands.push("seek");
window.toggleRepeat = () => window.__normalCommands.push("repeat");
window.toggleShuffle = () => window.__normalCommands.push("shuffle");
window.playing = true;
window.pollStatus = () => {};
"""

class TLRRealBrowserHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = sync_playwright().start()
        cls.browser = cls.runtime.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-background-networking",
                "--disable-extensions",
            ],
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.runtime.stop()

    def setUp(self):
        self.harness = live_http.LiveHTTPIntegrationTests(
            methodName="test_01_real_network_get_and_no_store"
        )
        self.harness.setUp()

        for number in (1, 2, 3):
            response = self.harness.add(number)
            self.assertEqual(response["outcome"], "added")

        self.context = self.browser.new_context(
            viewport={"width": 1200, "height": 800},
        )
        self.page = self.context.new_page()
        self.errors = []
        self.api_requests = []
        self.api_payloads = []

        self.page.on(
            "pageerror",
            lambda error: self.errors.append(str(error)),
        )

        expected_origin = urlsplit(self.harness.base).netloc

        def only_loopback(route):
            request = route.request
            parsed = urlsplit(request.url)

            if (
                parsed.scheme != "http"
                or parsed.netloc != expected_origin
            ):
                route.abort()
                return

            if parsed.path == "/__tlr_browser_fixture__":
                route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=HOST_HTML,
                )
                return

            if parsed.path.startswith("/api/time-machine/"):
                self.api_requests.append(
                    (request.method, parsed.path)
                )
                if request.method == "POST":
                    self.api_payloads.append(
                        (parsed.path, request.post_data_json)
                    )
                route.continue_()
                return

            route.abort()

        self.context.route("**/*", only_loopback)

        self.page.goto(
            self.harness.base + "/__tlr_browser_fixture__",
            wait_until="load",
        )
        self.page.add_style_tag(content=TLR_CSS)
        self.page.add_script_tag(content=HOST_JS)
        self.page.add_script_tag(content=TLR_JS)
        self.page.evaluate("showListeningRoom()")

        self.page.wait_for_function(
            "document.querySelectorAll('.tlrRow').length === 3"
        )

    def tearDown(self):
        try:
            self.assertEqual(self.errors, [])
        finally:
            self.context.close()
            self.harness.doCleanups()

    def wait_count(self, count):
        self.page.wait_for_function(
            """count =>
                document.querySelectorAll(".tlrRow").length === count
            """,
            arg=count,
        )

    def test_01_browser_loads_real_http_collection(self):
        self.assertEqual(
            self.page.locator(".tlrRow").count(), 3
        )
        self.assertIn(
            "Tracks: 3 / 50",
            self.page.locator("#tlrStats").inner_text(),
        )
        self.assertEqual(
            self.page.locator("#playerBar").count(), 1
        )
        self.assertIn(
            ("GET", "/api/time-machine/state"),
            self.api_requests,
        )
        self.assertIn(
            ("GET", "/api/time-machine/transport"),
            self.api_requests,
        )

    def test_02_browser_keep_and_clear_persist(self):
        first = self.page.locator(".tlrRow").first.get_attribute(
            "data-entry-id"
        )

        self.page.locator(".tlrKeepButton").first.click()
        self.page.wait_for_function(
            """() => document.querySelector("#tlrStats")
                .textContent.includes("Kept 1")"""
        )

        self.assertTrue(
            self.harness.store.resolve(first)["kept"]
        )

        self.page.locator(
            "#tlrView .queueCtrlBtn",
            has_text="Clear",
        ).first.click()

        self.wait_count(1)

        persisted = self.harness.store.snapshot()
        self.assertEqual(persisted["count"], 1)
        self.assertEqual(
            persisted["entries"][0]["entry_id"], first
        )

    def test_03_browser_manual_add_reaches_real_store(self):
        self.page.evaluate(
            """tlrAddTrack({
                id: "16402",
                title: "Real HTTP TIDAL Add",
                artist: "Integration",
                album: "Test",
                source: "tidal"
            })"""
        )

        self.wait_count(4)

        self.assertEqual(
            self.harness.store.snapshot()["count"], 4
        )
        self.assertEqual(
            self.page.locator(
                ".tlrRow"
            ).first.locator(".queueTitle").inner_text(),
            "Real HTTP TIDAL Add",
        )

    def test_04_stale_confirmation_preserves_entry(self):
        entry = self.page.locator(
            ".tlrRow"
        ).first.get_attribute("data-entry-id")

        self.page.locator(
            ".tlrRow"
        ).first.locator(".queueRemoveBtn").click()

        self.assertEqual(
            self.page.locator(".tlrModal").count(), 1
        )

        changed = self.harness.add(8)
        self.assertEqual(changed["outcome"], "added")

        self.page.locator(
            ".tlrModal .settingsBtnDanger"
        ).click()

        self.page.wait_for_function(
            """() => window.__toasts.some(x =>
                String(x[0]).includes("changed"))"""
        )

        self.assertIsNotNone(
            self.harness.store.resolve(entry)
        )
        self.assertEqual(
            self.harness.store.snapshot()["count"], 4
        )

    def test_05_browser_play_schedules_without_audio(self):
        entry = self.page.locator(
            ".tlrRow"
        ).first.get_attribute("data-entry-id")

        self.page.locator(
            ".tlrRow"
        ).first.locator(".queueTitle").click()

        self.page.wait_for_function(
            """() => document.querySelector(".tlrRow")
                !== null"""
        )

        # The action is asynchronous; poll the real test-side queue.
        import time
        deadline = time.monotonic() + 5

        while time.monotonic() < deadline:
            if self.harness.scheduled:
                break
            self.page.wait_for_timeout(50)

        self.assertEqual(len(self.harness.scheduled), 1)
        self.assertEqual(
            self.harness.scheduled[0][0], "play"
        )
        self.assertEqual(
            self.harness.scheduled[0][2], entry
        )
        self.assertEqual(
            self.harness.runner_requests, []
        )
        self.assertEqual(self.harness.stops, [])
        self.assertEqual(
            self.harness.coordinator.snapshot()[
                "playback_generation"
            ],
            0,
        )

    def test_06_browser_responsive_without_overflow(self):
        for width, height in (
            (390, 844),
            (844, 390),
            (768, 1024),
            (1024, 768),
            (1280, 800),
        ):
            with self.subTest(viewport=(width, height)):
                self.page.set_viewport_size({
                    "width": width,
                    "height": height,
                })
                overflow = self.page.evaluate(
                    """() => document.documentElement.scrollWidth
                        - window.innerWidth"""
                )
                self.assertLessEqual(
                    overflow, 2,
                    (width, height, overflow),
                )
                self.assertTrue(
                    self.page.locator(
                        ".tlrKeepButton"
                    ).first.is_visible()
                )


    def test_06b_latest_recording_visibility_under_sticky_find(self):
        # Mount the actual SROVA header, not the one-button HTTP fixture.
        # Its measured height differs from the fixed TLR sticky offset.
        page_html = (ROOT / "src/ui_web/index.html").read_text()
        start = page_html.index("<header>")
        end = page_html.index("</header>", start) + len("</header>")
        self.page.evaluate("""markup => {
            const parsed = new DOMParser().parseFromString(markup, "text/html");
            const fullHeader = parsed.querySelector("header");
            const oldHeader = document.querySelector("header");
            const liveQueue = oldHeader.querySelector("#queueBtn");
            if (!fullHeader || !fullHeader.querySelector("#queueBtn") || !liveQueue)
                throw new Error("Production header mounting failed");
            fullHeader.querySelector("#queueBtn").replaceWith(liveQueue);
            oldHeader.replaceWith(fullHeader);
        }""", page_html[start:end])
        self.assertEqual(self.page.locator("header > #headerHomeBtn").count(), 1)
        # A genuinely long list is required to expose browser scroll anchoring.
        for number in range(4, 28):
            self.assertEqual(self.harness.add(number)["outcome"], "added")
        self.page.evaluate("async () => await tlrRefreshCollection(true)")
        self.wait_count(27)

        viewports = (
            ("desktop", 1440, 900),
            ("tablet portrait", 768, 1024),
            ("tablet landscape", 1024, 768),
            ("mobile portrait", 390, 844),
            ("mobile landscape", 844, 390),
        )
        for offset, (label, width, height) in enumerate(viewports):
            with self.subTest(viewport=label):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.evaluate(
                    "window.scrollTo(0, document.documentElement.scrollHeight)"
                )
                self.assertGreater(self.page.evaluate("window.scrollY"), 0)
                added = self.harness.add(28 + offset)
                self.assertEqual(added["outcome"], "added")
                self.page.evaluate("async () => await tlrRefreshCollection(true)")
                self.wait_count(28 + offset)
                self.page.evaluate(
                    "async () => await new Promise(requestAnimationFrame)"
                )
                metrics = self.page.evaluate("""() => {
                    const row = document.querySelector(".tlrRow");
                    const sticky = document.querySelector(".tlrStickyHeader");
                    const player = document.querySelector("#playerBar");
                    const bottom = player && !player.classList.contains("hidden")
                        ? player.getBoundingClientRect().top : innerHeight;
                    return {
                        id: row.dataset.entryId,
                        rowTop: row.getBoundingClientRect().top,
                        stickyBottom: sticky.getBoundingClientRect().bottom,
                        visibleBottom: bottom,
                        active: document.activeElement.className || ""
                    };
                }""")
                self.assertEqual(metrics["id"], added["entry_id"])
                self.assertGreater(
                    metrics["visibleBottom"], metrics["stickyBottom"] + 1,
                    (label, metrics),
                )
                # The entire first row must remain below the sticky Find,
                # including at the document scrollY=0 clamp.
                self.assertGreaterEqual(
                    metrics["rowTop"] + 0.5, metrics["stickyBottom"],
                    (label, metrics),
                )
                self.assertLessEqual(
                    metrics["rowTop"] - metrics["stickyBottom"], 3,
                    (label, metrics),
                )
                if label == "mobile landscape":
                    # B6: if the temporary end-of-list sticky clamp is
                    # omitted, Chrome lands at scrollY=2, clipping 2px.
                    self.assertEqual(self.page.evaluate("window.scrollY"), 0)

        # An already-listed recording promoted to the head follows the same rule.
        self.page.set_viewport_size({"width": 1200, "height": 800})
        self.page.evaluate(
            "window.scrollTo(0, document.documentElement.scrollHeight)"
        )
        moved = self.harness.add(4)
        self.assertEqual(moved["outcome"], "moved_to_top")
        self.page.evaluate("async () => await tlrRefreshCollection(true)")
        self.page.evaluate("async () => await new Promise(requestAnimationFrame)")
        placement = self.page.evaluate("""() => {
            const first = document.querySelector(".tlrRow");
            const sticky = document.querySelector(".tlrStickyHeader");
            return {
                id: first.dataset.entryId,
                top: first.getBoundingClientRect().top,
                bottom: sticky.getBoundingClientRect().bottom
            };
        }""")
        self.assertEqual(placement["id"], moved["entry_id"])
        self.assertGreaterEqual(placement["top"] + 0.5, placement["bottom"])
        self.assertLessEqual(placement["top"] - placement["bottom"], 3)

        # Active Find is kept intact and must not reveal an excluded admission.
        find = self.page.locator(".tlrFindInput")
        find.fill("TLR fixture 7")
        self.page.evaluate(
            "window.scrollTo(0, document.documentElement.scrollHeight)"
        )
        outside = self.harness.add(45)
        self.assertEqual(outside["outcome"], "added")
        self.page.evaluate("async () => await tlrRefreshCollection(true)")
        self.page.evaluate("async () => await new Promise(requestAnimationFrame)")
        self.assertEqual(find.input_value(), "TLR fixture 7")
        self.assertTrue(find.evaluate("(node) => node === document.activeElement"))
        self.assertEqual(
            self.page.locator(".tlrRow").first.get_attribute("data-entry-id"),
            outside["entry_id"],
        )
        # Find is a navigator (not a hidden-row filter); off-screen position
        # shows that the excluded latest entry did not hijack the viewport.
        self.assertLess(
            self.page.locator(".tlrRow").first.evaluate(
                "(row) => row.getBoundingClientRect().top"
            ),
            self.page.locator(".tlrStickyHeader").evaluate(
                "(header) => header.getBoundingClientRect().bottom"
            ),
        )

    def test_07_browser_play_payload_matches_live_generation(self):
        entry_id = self.page.locator(
            ".tlrRow"
        ).first.get_attribute("data-entry-id")

        before = self.page.evaluate(
            """async () => {
                const [collection, transport] = await Promise.all([
                    fetch("/api/time-machine/state").then(r => r.json()),
                    fetch("/api/time-machine/transport").then(r => r.json())
                ]);
                return {
                    revision: collection.collection.collection_revision,
                    generation: transport.playback_generation
                };
            }"""
        )

        with self.page.expect_response(
            lambda r:
                urlsplit(r.url).path == "/api/time-machine/transport"
                and r.request.method == "POST"
        ) as result:
            self.page.locator(
                ".tlrRow"
            ).first.locator(".queueTitle").click()

        self.assertTrue(result.value.ok)

        payloads = [
            body for path, body in self.api_payloads
            if path == "/api/time-machine/transport"
        ]

        self.assertEqual(len(payloads), 1)
        body = payloads[0]

        self.assertEqual(body["operation"], "play")
        self.assertEqual(body["entry_id"], entry_id)
        self.assertEqual(
            body["expected_generation"], before["generation"]
        )
        self.assertEqual(
            body["expected_revision"], before["revision"]
        )

        self.assertEqual(
            self.harness.store.snapshot()["count"], 3
        )
        self.assertEqual(self.page.locator("#playerBar").count(), 1)
        self.assertEqual(self.page.evaluate("window.__normalCommands"), [])


    def test_08_normal_transport_controls_remain_delegated(self):
        self.page.evaluate(
            """async () => {
                await window.nextTrack();
                await window.prevTrack();
                await window.togglePlayPause();
                await window.requestSeekTo();
            }"""
        )

        self.page.wait_for_function(
            "window.__normalCommands.length === 4"
        )

        self.assertEqual(
            self.page.evaluate("window.__normalCommands"),
            ["next", "previous", "playpause", "seek"]
        )

        self.assertEqual(self.harness.scheduled, [])
        self.assertEqual(self.harness.runner_requests, [])
        self.assertEqual(self.harness.stops, [])

        posts = [
            path for method, path in self.api_requests
            if method == "POST"
            and path == "/api/time-machine/transport"
        ]
        self.assertEqual(posts, [])


    def test_09_duplicate_play_scheduled_without_claim(self):
        row = self.page.locator(".tlrRow").first
        title = row.locator(".queueTitle")

        def transport_post(response):
            return (
                urlsplit(response.url).path
                == "/api/time-machine/transport"
                and response.request.method == "POST"
            )

        with self.page.expect_response(transport_post):
            title.click()

        with self.page.expect_response(transport_post):
            title.click()

        posts = [
            body for path, body in self.api_payloads
            if path == "/api/time-machine/transport"
        ]

        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["operation"], "play")
        self.assertEqual(posts[1]["operation"], "play")

        self.assertEqual(
            posts[0]["expected_generation"],
            posts[1]["expected_generation"],
        )

        # Both requests may be admitted to the deferred scheduler.
        # Neither has executed, so neither owns playback.
        self.assertEqual(len(self.harness.scheduled), 2)
        self.assertEqual(
            [item[0] for item in self.harness.scheduled],
            ["play", "play"],
        )
        self.assertEqual(
            [item[1] for item in self.harness.scheduled],
            [posts[0]["expected_generation"]] * 2,
        )
        self.assertEqual(
            self.harness.coordinator.snapshot()[
                "playback_generation"
            ],
            0,
        )
        self.assertFalse(
            self.harness.transport_bridge.snapshot()["tm_active"]
        )
        self.assertEqual(self.harness.runner_requests, [])
        self.assertEqual(self.harness.stops, [])
        self.assertEqual(
            self.harness.store.snapshot()["count"], 3
        )


    def test_10_native_guard_blocks_browser_play_request(self):
        self.page.evaluate(
            "window.requireNativePlaybackAvailable = () => false"
        )

        self.page.locator(
            ".tlrRow"
        ).first.locator(".queueTitle").click()

        self.page.wait_for_timeout(100)

        posts = [
            path for method, path in self.api_requests
            if method == "POST"
            and path == "/api/time-machine/transport"
        ]

        self.assertEqual(posts, [])
        self.assertEqual(self.harness.scheduled, [])
        self.assertEqual(self.harness.runner_requests, [])
        self.assertEqual(self.harness.stops, [])
        self.assertEqual(self.harness.store.snapshot()["count"], 3)


    def enable_deferred_transport(self):
        """Use real production scheduling with a deterministic media queue."""
        import ast
        import logging
        from time_machine_coordinator import Origin, PlaybackTicket

        production = ROOT / "src/main_headless.py"
        tree = ast.parse(production.read_text())

        wanted = {
            "_tm_http_transport_schedule",
            "_tm_schedule_transport_advance",
            "_tm_schedule_transport_stop",
        }

        methods = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in wanted
        ]

        self.assertEqual({node.name for node in methods}, wanted)

        class MediaQueue:
            def __init__(self):
                self.events = []

            def idle_add(self, callback, *args):
                self.events.append(
                    lambda: callback(*args)
                )
                return len(self.events)

            def flush(self):
                count = 0
                while self.events:
                    callback = self.events.pop(0)
                    assert callback() is False
                    count += 1
                    assert count <= 40, "Unbounded media callbacks"

        self.media_queue = MediaQueue()
        self.pending_originals = []
        self.synthetic_play_effects = []
        self.synthetic_controls = []

        coordinator = self.harness.coordinator
        planner = self.harness.planner

        def request_original(request, commit):
            self.harness.runner_requests.append(request)
            self.pending_originals.append((request, commit))
            return "pending"

        self.assertTrue(hasattr(planner, "_request_original"))
        planner._request_original = request_original

        namespace = {
            "Origin": Origin,
            "PlaybackTicket": PlaybackTicket,
            "_TM_COORDINATOR": coordinator,
            "_time_machine_transport_planner": lambda: planner,
            "GLib": self.media_queue,
            "logger": logging.getLogger(__name__),
        }

        code = compile(
            ast.Module(body=methods, type_ignores=[]),
            str(production),
            "exec",
        )
        exec(code, namespace)

        # These are synthetic media effects, not real audio operations.
        # The production coordinator still validates the ticket.
        def synthetic_phase(ticket, paused):
            if coordinator.is_current(ticket):
                if coordinator.set_paused_if_current(ticket, paused):
                    self.synthetic_controls.append(
                        ("pause" if paused else "resume",
                         ticket.generation)
                    )
            return {"source": "time_machine"}

        def unsupported_seek(ticket, position):
            raise AssertionError(
                "Seek media effect is outside this test stage"
            )

        namespace["_tm_schedule_transport_pause"] = (
            lambda ticket, _already_on_glib=False: synthetic_phase(ticket, True)
        )
        namespace["_tm_schedule_transport_resume"] = (
            lambda ticket, _already_on_glib=False: synthetic_phase(ticket, False)
        )
        namespace["_tm_schedule_transport_seek"] = unsupported_seek

        self.harness.transport_bridge.schedule = namespace[
            "_tm_http_transport_schedule"
        ]

    def browser_play_and_expect_schedule(self, index=0):
        def is_transport_post(response):
            return (
                urlsplit(response.url).path
                == "/api/time-machine/transport"
                and response.request.method == "POST"
            )

        with self.page.expect_response(is_transport_post) as result:
            self.page.locator(
                ".tlrRow"
            ).nth(index).locator(".queueTitle").click()

        response = result.value.json()
        self.assertTrue(response["ok"])
        self.assertEqual(response["outcome"], "scheduled")
        return response

    def commit_pending_original(self):
        self.assertTrue(self.pending_originals)

        request, commit = self.pending_originals[-1]

        def synthetic_effect():
            self.synthetic_play_effects.append(
                request.recording_id
            )
            return True

        self.assertTrue(
            commit(request.ticket, synthetic_effect)
        )

        return request.ticket

    def test_11_duplicate_play_deferred_generation_fence(self):
        self.enable_deferred_transport()

        first = self.page.locator(
            ".tlrRow"
        ).first.get_attribute("data-entry-id")

        self.browser_play_and_expect_schedule(0)
        self.browser_play_and_expect_schedule(1)

        self.assertEqual(len(self.media_queue.events), 2)
        self.assertEqual(self.harness.runner_requests, [])

        self.media_queue.flush()

        snapshot = self.harness.coordinator.snapshot()

        self.assertEqual(snapshot["playback_generation"], 1)
        self.assertEqual(snapshot["playback_origin"], "time_machine")
        self.assertEqual(
            len(self.harness.runner_requests), 1
        )
        self.assertEqual(
            self.harness.runner_requests[0].entry_id,
            first,
        )
        self.assertEqual(
            self.harness.transport_bridge.snapshot()["phase"],
            "loading",
        )
        self.assertEqual(self.synthetic_play_effects, [])
        self.assertEqual(self.harness.stops, [])

    def test_12_normal_play_supersedes_delayed_tlr_play(self):
        self.enable_deferred_transport()

        self.browser_play_and_expect_schedule()

        normal = self.harness.coordinator.begin_normal(
            "unrelated-normal-recording"
        )

        self.media_queue.flush()

        self.assertEqual(
            self.harness.coordinator.current_ticket(),
            normal,
        )
        self.assertEqual(
            self.harness.coordinator.snapshot()["playback_origin"],
            "normal",
        )
        self.assertEqual(self.harness.runner_requests, [])
        self.assertEqual(self.synthetic_play_effects, [])
        self.assertEqual(self.harness.stops, [])
        self.assertFalse(
            self.harness.transport_bridge.snapshot()["tm_active"]
        )

    def test_13_collection_change_fences_delayed_browser_play(self):
        self.enable_deferred_transport()

        self.browser_play_and_expect_schedule()

        changed = self.harness.add(91)
        self.assertEqual(changed["outcome"], "added")

        self.media_queue.flush()

        self.assertEqual(
            self.harness.coordinator.snapshot()[
                "playback_generation"
            ],
            0,
        )
        self.assertEqual(self.harness.runner_requests, [])
        self.assertEqual(self.synthetic_play_effects, [])
        self.assertEqual(
            self.harness.store.snapshot()["count"],
            4,
        )

    def test_14_committed_browser_pause_and_resume(self):
        self.enable_deferred_transport()

        self.browser_play_and_expect_schedule()
        self.media_queue.flush()

        ticket = self.commit_pending_original()

        state = self.harness.transport_bridge.snapshot()
        self.assertTrue(state["tm_active"])
        self.assertTrue(state["committed"])
        self.assertEqual(state["phase"], "playing")

        self.page.evaluate(
            "async () => await window.togglePlayPause()"
        )
        self.media_queue.flush()

        paused = self.harness.transport_bridge.snapshot()

        self.assertTrue(paused["committed"])
        self.assertEqual(paused["phase"], "paused")

        self.page.evaluate(
            "async () => await window.togglePlayPause()"
        )
        self.media_queue.flush()

        resumed = self.harness.transport_bridge.snapshot()

        self.assertTrue(resumed["committed"])
        self.assertEqual(resumed["phase"], "playing")
        self.assertEqual(
            self.synthetic_controls,
            [("pause", ticket.generation),
             ("resume", ticket.generation)],
        )

        operations = [
            body["operation"]
            for path, body in self.api_payloads
            if path == "/api/time-machine/transport"
        ]

        self.assertEqual(
            operations,
            ["play", "pause", "resume"],
        )
        self.assertEqual(
            self.page.evaluate("window.__normalCommands"),
            [],
        )

    def test_15_browser_next_previous_use_tlr_planner(self):
        self.enable_deferred_transport()

        self.browser_play_and_expect_schedule()
        self.media_queue.flush()

        first = self.harness.coordinator.current_ticket()
        self.assertIsNotNone(first)

        self.page.evaluate(
            "async () => await window.nextTrack()"
        )
        self.media_queue.flush()

        second = self.harness.coordinator.current_ticket()

        self.assertNotEqual(first.entry_id, second.entry_id)
        self.assertGreater(
            second.generation, first.generation
        )

        self.page.evaluate(
            "async () => await window.prevTrack()"
        )
        self.media_queue.flush()

        third = self.harness.coordinator.current_ticket()

        self.assertEqual(third.entry_id, first.entry_id)
        self.assertGreater(
            third.generation, second.generation
        )
        self.assertEqual(
            len(self.harness.runner_requests), 3
        )
        self.assertEqual(
            self.page.evaluate("window.__normalCommands"),
            [],
        )
        self.assertEqual(self.harness.stops, [])

    def test_16_browser_http_stop_retires_only_tlr(self):
        self.enable_deferred_transport()

        self.browser_play_and_expect_schedule()
        self.media_queue.flush()
        self.commit_pending_original()

        generation = self.harness.coordinator.snapshot()[
            "playback_generation"
        ]

        response = self.page.evaluate(
            """async generation => {
                const result = await fetch(
                    "/api/time-machine/transport", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({
                            operation: "stop",
                            expected_generation: generation
                        })
                    }
                );
                return result.json();
            }""",
            generation,
        )

        self.assertTrue(response["ok"])
        self.assertEqual(response["outcome"], "scheduled")

        self.media_queue.flush()

        state = self.harness.transport_bridge.snapshot()

        self.assertFalse(state["tm_active"])
        self.assertEqual(state["playback_origin"], "idle")
        self.assertEqual(
            state["playback_generation"],
            generation + 1,
        )
        self.assertEqual(
            self.harness.stops,
            ["planner_stop"],
        )
        self.assertEqual(
            len(self.synthetic_play_effects), 1
        )
        self.assertEqual(
            self.page.evaluate("window.__normalCommands"),
            [],
        )
        self.assertEqual(
            self.harness.store.snapshot()["count"], 3
        )

    def test_17_stale_next_cannot_displace_new_normal(self):
        self.enable_deferred_transport()

        self.browser_play_and_expect_schedule()
        self.media_queue.flush()
        self.commit_pending_original()

        self.page.evaluate(
            "async () => await window.nextTrack()"
        )

        self.assertTrue(self.media_queue.events)

        normal = self.harness.coordinator.begin_normal(
            "newer-normal-recording"
        )

        self.media_queue.flush()

        self.assertEqual(
            self.harness.coordinator.current_ticket(),
            normal,
        )
        self.assertEqual(
            len(self.harness.runner_requests), 1
        )
        self.assertEqual(
            len(self.synthetic_play_effects), 1
        )
        self.assertEqual(self.harness.stops, [])
        self.assertFalse(
            self.harness.transport_bridge.snapshot()["tm_active"]
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
