"""TLR-VIS-TRANS-1: actual TLR frontend in existing Chrome fixture."""
from pathlib import Path
import re
import unittest

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/frontend/fixtures/tlr_eng5_integration.html"


class TLRTransitionTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.runtime = sync_playwright().start()
        cls.browser = cls.runtime.chromium.launch(
            headless=True,
            executable_path="/usr/bin/google-chrome",
            args=["--no-sandbox"],
        )
        cls.source = (ROOT / "src/ui_web/tlr.js").read_text()
        cls.css = (
            (ROOT / "src/ui_web/srova.css").read_text()
            + "\n"
            + (ROOT / "src/ui_web/tlr.css").read_text()
        )
        html = FIXTURE.read_text()
        html = re.sub(r'<script src="[^"]+"></script>', '', html)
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
            "pageerror", lambda error: self.errors.append(str(error))
        )
        self.page.set_content(self.html)
        self.page.add_style_tag(content=self.css)

        # Instrument the browser's real Web Animations API.
        self.page.evaluate("""() => {
            window.__tlrCaptured = [];
            const nativeAnimate = Element.prototype.animate;
            Element.prototype.animate = function(frames, options) {
                const animation = nativeAnimate.call(this, frames, options);
                window.__tlrCaptured.push({
                    target: this.id,
                    duration: options.duration,
                    animation: animation
                });
                return animation;
            };
        }""")

        self.page.add_script_tag(content=self.source)
        self.page.wait_for_function(
            "() => window.tlrTest && tlrTest.getState().view"
        )

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.context.close()

    def captures(self):
        return self.page.evaluate("""() =>
            window.__tlrCaptured.map(a => ({
                target: a.target,
                duration: a.duration,
                state: a.animation.playState
            }))
        """)

    def enter(self):
        self.page.evaluate("showListeningRoom()")
        self.assertEqual(
            self.page.locator("#tlrView").evaluate("e => e.style.display"),
            "block"
        )


    def test_01_immediate_home_entry(self):
        self.enter()
        self.assertEqual(self.captures(), [])
        self.assertEqual(
            self.page.locator("#tlrView").evaluate(
                "e => getComputedStyle(e).display"
            ), "block"
        )
        self.assertEqual(
            self.page.locator("#homeView").evaluate(
                "e => getComputedStyle(e).display"
            ), "none"
        )
        self.assertTrue(self.page.locator("body").evaluate(
            "e => e.classList.contains('tlrViewing')"
        ))

    def test_02_immediate_queue_exit(self):
        self.enter()
        self.page.evaluate("showView('queue')")
        self.assertEqual(self.captures(), [])
        self.assertEqual(
            self.page.locator("#queueView").evaluate(
                "e => getComputedStyle(e).display"
            ), "block"
        )
        self.assertEqual(
            self.page.locator("#tlrView").evaluate(
                "e => getComputedStyle(e).display"
            ), "none"
        )

    def test_03_duplicate_entry_is_immediate(self):
        self.enter()
        self.page.evaluate("showView('tlr')")
        self.assertEqual(self.captures(), [])
        self.assertEqual(
            self.page.locator("#tlrView").evaluate(
                "e => e.style.display"
            ), "block"
        )

    def test_04_rapid_navigation_latest_wins(self):
        result = self.page.evaluate("""() => {
            const states = [];
            for (const name of [
                'tlr', 'queue', 'tlr', 'home', 'queue', 'tlr'
            ]) {
                showView(name);
                const id = name === 'tlr'
                    ? 'tlrView'
                    : name === 'queue' ? 'queueView' : 'homeView';
                states.push(
                    getComputedStyle(
                        document.getElementById(id)
                    ).display
                );
            }
            return states;
        }""")
        self.assertEqual(result, ["block"] * 6)
        self.assertEqual(self.captures(), [])

    def test_05_reduced_motion_same_navigation(self):
        self.page.emulate_media(reduced_motion="reduce")
        self.enter()
        self.page.evaluate("showView('queue')")
        self.assertEqual(self.captures(), [])
        self.assertEqual(
            self.page.locator("#queueView").evaluate(
                "e => e.style.display"
            ), "block"
        )

    def test_06_animation_api_not_required(self):
        self.page.evaluate("Element.prototype.animate = undefined")
        self.enter()
        self.page.evaluate("showView('queue')")
        self.assertEqual(self.captures(), [])
        self.assertEqual(
            self.page.locator("#tlrView").evaluate(
                "e => e.style.display"
            ), "none"
        )

    def test_07_stationary_shell_dom_identity(self):
        # Use the actual accepted header and player-bar markup.
        # Navigation remains the existing isolated fixture controller.
        markup = (ROOT / "src/ui_web/index.html").read_text()

        self.page.evaluate("""html => {
            const parsed = new DOMParser().parseFromString(
                html, "text/html"
            );
            const header = parsed.querySelector("header");
            const bar = parsed.getElementById("playerBar");
            const art = bar && bar.querySelector("#playerArt");

            if (!header || !bar || !art) {
                throw new Error("Accepted shell markup incomplete");
            }

            const previousHeader = document.querySelector("header");
            if (previousHeader) {
                previousHeader.replaceWith(header);
            } else {
                document.body.insertBefore(
                    header, document.body.firstChild
                );
            }

            const previousBar = document.getElementById("playerBar");
            if (previousBar) {
                previousBar.replaceWith(bar);
            } else {
                document.body.appendChild(bar);
            }

            bar.classList.remove("hidden");

            window.__shellHeader = header;
            window.__shellPlayer = bar;
            window.__shellArt = art;
            window.__shellPosition = [
                header.getBoundingClientRect().top,
                bar.getBoundingClientRect().top
            ];
        }""", markup)

        self.enter()
        self.page.evaluate("showView('queue')")

        result = self.page.evaluate("""() => {
            const header = window.__shellHeader;
            const bar = window.__shellPlayer;
            const positions = [
                header.getBoundingClientRect().top,
                bar.getBoundingClientRect().top
            ];
            return {
                identity:
                    document.querySelector("header") === header &&
                    document.getElementById("playerBar") === bar &&
                    bar.querySelector("#playerArt") ===
                        window.__shellArt,
                positionDelta: positions.map(
                    (p, i) => Math.abs(p - window.__shellPosition[i])
                )
            };
        }""")

        self.assertTrue(result["identity"])
        self.assertTrue(
            all(delta < 1 for delta in result["positionDelta"]),
            result["positionDelta"]
        )
        self.assertEqual(self.captures(), [])

    def test_08_playback_origin_independent(self):
        # Supply authoritative transport through the fixture backend.
        self.page.evaluate("""() => {
            Object.assign(window.__transport, {
                playback_origin: "time_machine",
                tm_active: true,
                phase: "paused"
            });
        }""")

        self.enter()

        self.page.wait_for_function("""() => {
            const s = tlrTest.getState();
            return s.visualTransportKnown &&
                s.transport &&
                s.transport.playback_origin === "time_machine" &&
                s.transport.tm_active === true;
        }""")

        self.assertTrue(self.page.locator("body").evaluate(
            "e => e.classList.contains('tlrPlaybackOrigin')"
        ))

        self.page.evaluate("showView('queue')")

        self.assertTrue(self.page.locator("body").evaluate(
            "e => e.classList.contains('tlrPlaybackOrigin')"
        ))
        self.assertFalse(self.page.locator("body").evaluate(
            "e => e.classList.contains('tlrViewing')"
        ))

        # Authoritative idle state must remove playback-origin Gold.
        self.page.evaluate("""() => {
            Object.assign(window.__transport, {
                playback_origin: "idle",
                tm_active: false,
                phase: "inactive"
            });
            return tlrRefreshCollection(true);
        }""")

        self.page.wait_for_function("""() =>
            !document.body.classList.contains('tlrPlaybackOrigin')
        """)

        self.assertFalse(self.page.locator("body").evaluate(
            "e => e.classList.contains('tlrViewing')"
        ))


    def test_09_drag_state_does_not_delay_navigation(self):
        self.page.evaluate("tlrTest.getState().dragging = true")
        self.enter()
        self.assertEqual(self.captures(), [])

    def test_10_modal_does_not_create_cinematic_layer(self):
        self.page.evaluate("""() => {
            const modal = document.createElement('div');
            modal.className = 'tlrModal';
            document.body.appendChild(modal);
        }""")
        self.enter()
        self.assertEqual(self.captures(), [])

    def test_11_unrelated_pages_are_immediate(self):
        self.page.evaluate("""() => {
            showView('queue');
            showView('home');
            showView('queue');
        }""")
        self.assertEqual(self.captures(), [])
        self.assertEqual(
            self.page.locator("#queueView").evaluate(
                "e => getComputedStyle(e).display"
            ), "block"
        )

    def test_12_five_responsive_viewports(self):
        for width, height in [
            (1280, 800), (1024, 768), (768, 1024),
            (844, 390), (390, 844)
        ]:
            with self.subTest(viewport=(width, height)):
                self.page.set_viewport_size({
                    "width": width, "height": height
                })
                self.page.evaluate("showView('queue')")
                self.page.evaluate("showView('tlr')")
                self.assertEqual(
                    self.page.locator("#tlrView").evaluate(
                        "e => getComputedStyle(e).display"
                    ), "block"
                )
                self.assertEqual(self.captures(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
