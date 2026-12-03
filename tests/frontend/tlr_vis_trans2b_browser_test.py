"""Permanent TLR immediate-navigation Chromium regressions."""
from pathlib import Path
import re
import unittest

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/frontend/fixtures/tlr_eng5_integration.html"


class ImmediateNavigationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.runtime = sync_playwright().start()
        cls.browser = cls.runtime.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )
        cls.js = (ROOT / "src/ui_web/tlr.js").read_text()
        cls.tlr_css = (ROOT / "src/ui_web/tlr.css").read_text()
        cls.css = (
            (ROOT / "src/ui_web/srova.css").read_text()
            + "\n" + cls.tlr_css
        )
        html = FIXTURE.read_text()
        html = re.sub(
            r'<script src="[^"]+"></script>', '', html
        )
        cls.html = re.sub(
            r'<link rel="stylesheet" href="[^"]+">', '', html
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.runtime.stop()

    def setUp(self):
        self.context = self.browser.new_context(
            viewport={"width": 1280, "height": 800}
        )
        self.page = self.context.new_page()
        self.errors = []
        self.page.on(
            "pageerror",
            lambda error: self.errors.append(str(error))
        )
        self.page.set_content(self.html)
        self.page.add_style_tag(content=self.css)
        self.page.evaluate("""() => {
            window.__navAnimations = [];
            const native = Element.prototype.animate;
            Element.prototype.animate = function(frames, options) {
                if ([
                    'tlrView', 'queueView', 'homeView',
                    'searchView', 'albumView'
                ].includes(this.id)) {
                    window.__navAnimations.push(this.id);
                }
                return native.call(this, frames, options);
            };
            window.__header = document.querySelector("header");
            window.__player = document.getElementById("playerBar");
        }""")
        self.page.add_script_tag(content=self.js)
        self.page.wait_for_function(
            "() => window.tlrTest && tlrTest.getState().view"
        )

    def tearDown(self):
        try:
            self.assertEqual(self.errors, [])
        finally:
            self.context.close()

    def state(self):
        return self.page.evaluate("""() => {
            const home = document.getElementById("homeView");
            const queue = document.getElementById("queueView");
            const tlr = document.getElementById("tlrView");
            const s = getComputedStyle(tlr);
            return {
                home: getComputedStyle(home).display,
                queue: getComputedStyle(queue).display,
                tlr: s.display,
                opacity: s.opacity,
                mask: s.maskImage,
                inlineMask: tlr.style.maskImage,
                animations: window.__navAnimations.length,
                activeAnimations:
                    tlr.getAnimations({subtree: false}).length,
                layers: document.querySelectorAll(
                    ".tlrVisOutgoing"
                ).length,
                viewing: document.body.classList.contains(
                    "tlrViewing"
                ),
                headerStable:
                    document.querySelector("header") === window.__header,
                playerStable:
                    document.getElementById("playerBar") ===
                    window.__player
            };
        }""")

    def assert_immediate(self):
        state = self.state()
        self.assertEqual(state["animations"], 0, state)
        self.assertEqual(state["activeAnimations"], 0, state)
        self.assertEqual(state["layers"], 0, state)
        self.assertEqual(state["mask"], "none", state)
        self.assertEqual(state["inlineMask"], "", state)
        self.assertTrue(state["headerStable"], state)
        self.assertTrue(state["playerStable"], state)
        return state

    def test_01_home_to_tlr_without_animation(self):
        self.page.evaluate("showListeningRoom()")
        result = self.assert_immediate()
        self.assertEqual(result["tlr"], "block")
        self.assertEqual(result["home"], "none")
        self.assertTrue(result["viewing"])

    def test_02_tlr_to_queue_without_animation(self):
        self.page.evaluate("showListeningRoom()")
        self.page.evaluate("showView('queue')")
        result = self.assert_immediate()
        self.assertEqual(result["tlr"], "none")
        self.assertEqual(result["queue"], "block")
        self.assertFalse(result["viewing"])

    def test_03_tlr_to_home_without_animation(self):
        self.page.evaluate("showListeningRoom()")
        self.page.evaluate("showView('home')")
        result = self.assert_immediate()
        self.assertEqual(result["tlr"], "none")
        self.assertEqual(result["home"], "block")

    def test_04_rapid_navigation(self):
        states = self.page.evaluate("""() => {
            const out = [];
            for (const name of [
                'tlr', 'queue', 'home', 'tlr', 'queue', 'tlr'
            ]) {
                showView(name);
                const id = name === 'tlr' ? 'tlrView' :
                    name === 'queue' ? 'queueView' : 'homeView';
                out.push(getComputedStyle(
                    document.getElementById(id)
                ).display);
            }
            return out;
        }""")
        self.assertEqual(states, ["block"] * 6)
        self.assertEqual(self.assert_immediate()["tlr"], "block")

    def test_05_reduced_motion_same_result(self):
        self.page.emulate_media(reduced_motion="reduce")
        self.page.evaluate("showListeningRoom()")
        self.assertEqual(self.assert_immediate()["tlr"], "block")
        self.page.evaluate("showView('queue')")
        self.assertEqual(self.assert_immediate()["queue"], "block")

    def test_06_missing_animation_api_same_result(self):
        self.page.evaluate("Element.prototype.animate = undefined")
        self.page.evaluate("showListeningRoom()")
        self.assertEqual(self.assert_immediate()["tlr"], "block")
        self.page.evaluate("showView('queue')")
        self.assertEqual(self.assert_immediate()["queue"], "block")

    def test_07_no_radial_or_opacity_fallback(self):
        self.assertNotIn("tlrVisOutgoing", self.js)
        self.assertNotIn("tlrVisOutgoing", self.tlr_css)
        self.assertNotIn("maskSize", self.js)
        self.assertNotIn("radial-gradient(", self.js)
        self.assertNotIn(".animate(", self.js)
        self.page.evaluate("showListeningRoom()")
        result = self.assert_immediate()
        self.assertEqual(result["opacity"], "1")

    def test_08_modal_and_drag_not_animation_gates(self):
        self.page.evaluate("""() => {
            tlrTest.getState().dragging = true;
            const m = document.createElement("div");
            m.className = "tlrModal";
            document.body.appendChild(m);
            showView("tlr");
        }""")
        self.assertEqual(self.assert_immediate()["tlr"], "block")
        self.page.evaluate("showView('queue')")
        self.assertEqual(self.assert_immediate()["queue"], "block")

    def test_09_queue_back_destination_remains_home(self):
        self.page.evaluate("showListeningRoom()")
        self.page.evaluate("showView('queue')")
        self.page.evaluate("goBackFromQueue()")
        result = self.assert_immediate()
        self.assertEqual(result["home"], "block")
        self.assertEqual(result["tlr"], "none")

    def test_10_all_required_viewports(self):
        for width, height in [
            (1280, 800), (1024, 768), (768, 1024),
            (844, 390), (390, 844)
        ]:
            with self.subTest(viewport=(width, height)):
                self.page.set_viewport_size({
                    "width": width, "height": height
                })
                self.page.evaluate("showListeningRoom()")
                self.assertEqual(
                    self.assert_immediate()["tlr"], "block"
                )
                self.page.evaluate("showView('queue')")
                self.assertEqual(
                    self.assert_immediate()["queue"], "block"
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
