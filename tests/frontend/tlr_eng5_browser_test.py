"""Isolated Chromium fixture tests for TM-ENG-5 UI; no service/network/provider access.

Run from repository root with Python Playwright and Chromium installed:
    python3 tests/frontend/tlr_eng5_browser_test.py
"""
from pathlib import Path
import re
import shutil
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/frontend/fixtures/tlr_eng5_integration.html"


@unittest.skipUnless(sync_playwright is not None, "Python Playwright not installed")
class ListeningRoomBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = sync_playwright().start()
        cls.browser = cls.runtime.chromium.launch(headless=True, args=["--no-sandbox"],
            executable_path=shutil.which("chromium") or shutil.which("google-chrome") or None)
        cls.source = (ROOT / "src/ui_web/tlr.js").read_text()
        cls.css = (ROOT / "src/ui_web/srova.css").read_text() + "\n" + (ROOT / "src/ui_web/tlr.css").read_text()
        html = FIXTURE.read_text()
        html = re.sub(r'<script src="[^"]+"></script>', '', html)
        cls.html = re.sub(r'<link rel="stylesheet" href="[^"]+">', '', html)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.runtime.stop()

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 1200, "height": 800})
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.set_content(self.html)
        self.page.add_style_tag(content=self.css)
        self.page.add_script_tag(content=self.source)
        self.page.evaluate("showListeningRoom()")
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 3")

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.context.close()

    def test_navigation_keeps_single_player_and_gold_art_ref(self):
        self.assertEqual(self.page.locator("#tlrView .queueHeaderTitle").inner_text().lower(), "the listening room")
        self.assertEqual(self.page.locator("#playerBar").count(), 1)
        self.assertEqual(self.page.locator("#queueBtn").get_attribute("title"), "Play Queue")
        self.page.locator("#queueBtn").click()
        self.assertEqual(self.page.locator("#tlrView").evaluate("e => e.style.display"), "none")
        self.assertEqual(self.page.locator("#queueBtn").get_attribute("title"), "The Listening Room")
        self.assertIn("TLR_CROWN_GOLD_APPROVED.svg", self.page.locator("#queueBtn img").get_attribute("src"))
        self.page.locator("#queueBtn").click()
        self.assertEqual(self.page.locator("#tlrView").evaluate("e => e.style.display"), "block")

    def test_keep_and_find_in_place(self):
        self.assertIn("Tracks: 3 / 50", self.page.locator("#tlrStats").inner_text())
        self.page.locator(".tlrKeepButton").first.click()
        self.page.wait_for_function("document.querySelector('#tlrStats').textContent.includes('Kept 1')")
        self.page.locator(".tlrFindInput").fill("Song 2")
        self.assertEqual(self.page.locator("#tlrFindStatus").inner_text(), "1 of 1")
        self.assertEqual(self.page.locator(".tlrRow").count(), 3)
        self.page.locator(".tlrFindInput").fill("")
        self.assertEqual(self.page.locator(".tlrFindCurrent").count(), 0)

    def test_manual_add_and_capacity_options(self):
        self.page.evaluate("tlrAddTrack({id: '16402', title:'New TIDAL',artist:'T',album:'A',source:'tidal'})")
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 4")
        self.assertEqual(self.page.locator(".tlrRow").first.locator(".queueTitle").inner_text(), "New TIDAL")
        self.page.locator(".tlrOptionsBtn").click()
        self.page.locator(".tlrCapacityOption", has_text="20").click()
        self.page.wait_for_function("document.querySelector('#tlrStats').textContent.includes('/ 20')")
        self.page.locator(".tlrOptionsBtn").click()
        self.page.locator(".tlrAutoOption").click()
        self.page.wait_for_function("document.querySelector('#tlrUpdatesOff').hidden === false")
        self.page.evaluate("tlrAddTrack({id: 'qobuz:5008', title:'Manual while off', source:'qobuz'})")
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 5")

    def test_drag_keyboard_reorder_stable_id(self):
        old = self.page.locator(".tlrRow").first.get_attribute("data-entry-id")
        self.page.locator(".tlrRow").first.locator(".tlrDragHandle").focus()
        self.page.keyboard.press("Alt+ArrowDown")
        self.page.wait_for_function("document.querySelectorAll('.tlrRow')[1].dataset.entryId === 'tm:'+'3'.padStart(32,'0')")
        self.assertEqual(self.page.locator(".tlrRow").nth(1).get_attribute("data-entry-id"), old)
        payloads = self.page.evaluate("__commands.filter(c=>typeof c === 'object' && c.operation==='reorder')")
        self.assertEqual(payloads[-1]["entry_id"], old)
        self.assertEqual(payloads[-1]["index"], 1)

    def test_transport_ownership_is_never_guessed_from_view(self):
        self.page.locator(".tlrRow").first.locator(".queueTitle").click()
        self.page.wait_for_function("window.__transport.tm_active === true")
        self.page.evaluate("nextTrack()")
        self.page.wait_for_function("__commands.some(c=>typeof c==='object'&&c.operation==='next')")
        self.assertNotIn("normalNext", self.page.evaluate("__commands"))
        self.page.evaluate("__transport.tm_active=false; __transport.playback_origin='normal'; nextTrack()")
        self.page.wait_for_function("__commands.includes('normalNext')")

    def test_stale_dialog_does_not_delete_entry(self):
        entry = self.page.locator(".tlrRow").first.get_attribute("data-entry-id")
        self.page.locator(".tlrRow").first.locator(".queueRemoveBtn").click()
        self.page.evaluate("__collection.collection_revision += 1")
        self.page.locator(".tlrModal .settingsBtnDanger").click()
        self.page.wait_for_function("__toasts.some(t=>t[0].includes('changed'))")
        self.assertTrue(self.page.evaluate("id=>__collection.entries.some(e=>e.entry_id===id)", entry))

    def test_clear_all_confirmation_and_cancel(self):
        self.page.locator("#tlrView .queueCtrlDanger").click()
        self.page.locator(".tlrModal .settingsBtn", has_text="Cancel").click()
        self.assertEqual(self.page.locator(".tlrRow").count(), 3)
        self.page.locator("#tlrView .queueCtrlDanger").click()
        self.page.locator(".tlrModal .settingsBtnDanger").click()
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 0")
        self.assertEqual(self.page.locator(".tlrEmpty").count(), 1)

    def test_keep_all_tri_state_and_clear_preserves_kept(self):
        box = self.page.locator("#tlrKeepAllCheckbox")
        self.assertFalse(box.is_checked())
        box.check()
        self.page.wait_for_function("__collection.kept_count === 3")
        self.assertTrue(box.is_checked())
        box.uncheck()
        self.page.wait_for_function("__collection.kept_count === 0")
        self.page.locator(".tlrKeepButton").first.click()
        self.page.wait_for_function("__collection.kept_count === 1")
        self.assertTrue(self.page.evaluate("document.querySelector('#tlrKeepAllCheckbox').indeterminate"))
        self.page.locator("#tlrView .queueCtrlBtn", has_text="Clear").first.click()
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 1")
        self.assertEqual(self.page.locator(".tlrKeepButton.is-kept").count(), 1)

    def test_live_top_insertion_retains_visible_recording(self):
        self.page.evaluate("for(let i=4;i<=28;i++)__addSeed(i,'tidal')")
        self.page.evaluate("tlrRefreshCollection(true)")
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 28")
        self.page.evaluate("window.scrollTo(0, 660)")
        self.page.wait_for_timeout(100)
        initial = self.page.evaluate("""() => {
            const row = [...document.querySelectorAll('.tlrRow')].find(r=>r.getBoundingClientRect().bottom>210);
            return {id:row.dataset.entryId, y:row.getBoundingClientRect().top};
        }""")
        self.page.evaluate("__addSeed(29,'tidal'); tlrRefreshCollection(true)")
        self.page.wait_for_function("document.querySelectorAll('.tlrRow').length === 29")
        self.page.wait_for_timeout(100)
        final = self.page.evaluate("id => document.querySelector(`.tlrRow[data-entry-id=\"${id}\"]`).getBoundingClientRect().top", initial['id'])
        self.assertLess(abs(final - initial['y']), 5, (initial, final))

    def test_original_source_unavailable_badge_and_deliberate_retry(self):
        entry = self.page.locator(".tlrRow").first.get_attribute("data-entry-id")
        self.page.evaluate("""id => {
            __transport.unavailable_entry_ids = [id];
            tlrRefreshCollection(true);
        }""", entry)
        self.page.wait_for_function("""id => {
            const r = document.querySelector('.tlrRow[data-entry-id="'+id+'"]');
            return r && !r.querySelector('.tlrUnavailable').hidden;
        }""", arg=entry)
        self.assertEqual(self.page.locator(".tlrRow").count(), 3)
        self.assertTrue(self.page.locator(".tlrRow").first.locator(".tlrUnavailable").is_visible())
        self.page.locator(".tlrRow").first.locator(".queueTitle").click()
        self.page.wait_for_function("""id =>
            __commands.some(x => x && x.operation === 'play' && x.entry_id === id)
        """, arg=entry)
        self.assertEqual(self.page.locator(".tlrRow").count(), 3)
        self.page.evaluate("""() => {
            __transport.unavailable_entry_ids = [];
            tlrRefreshCollection(true);
        }""")
        self.page.wait_for_function("""() =>
            [...document.querySelectorAll('.tlrUnavailable')].every(n => n.hidden)
        """)


    def test_find_match_clear_of_sticky_header_mobile_landscape(self):
        self.page.set_viewport_size({"width": 844, "height": 390})
        self.page.evaluate("""
            async () => {
                for (let i = 4; i <= 33; i++) {
                    __addSeed(i, 'tidal');
                }
                await tlrRefreshCollection(true);
            }
        """)
        self.page.wait_for_function(
            "document.querySelectorAll('.tlrRow').length === 33"
        )
        self.page.evaluate("window.scrollTo(0, 650)")
        self.page.locator(".tlrFindInput").fill("Song 7")
        self.page.wait_for_function("""
            () => {
                const row = document.querySelector(".tlrFindCurrent");
                const sticky = document.querySelector(".tlrStickyHeader");
                const player = document.querySelector("#playerBar");
                if (!row || !sticky || !player) return false;
                const r = row.getBoundingClientRect();
                const upper = sticky.getBoundingClientRect().bottom;
                const lower = player.getBoundingClientRect().top;
                return r.top >= upper - 1 &&
                    r.bottom <= lower + 1;
            }
        """, timeout=4000)
        self.assertEqual(
            self.page.locator("#tlrFindStatus").inner_text(),
            "1 of 1"
        )

    def test_external_tlr_origin_discovered_off_page_and_cleared(self):
        self.page.evaluate("""
            async () => {
                showView("home");
                __transport.playback_origin = "idle";
                __transport.tm_active = false;
                __transport.phase = "inactive";
                await tlrRefreshCollection(true);
            }
        """)
        self.assertFalse(self.page.evaluate(
            "document.body.classList.contains('tlrViewing')"
        ))
        self.page.evaluate("""
            () => {
                __transport.playback_generation += 1;
                __transport.playback_origin = "time_machine";
                __transport.tm_active = true;
                __transport.phase = "playing";
            }
        """)
        self.page.wait_for_function(
            "document.body.classList.contains('tlrPlaybackOrigin')",
            timeout=5000
        )
        self.assertFalse(self.page.evaluate(
            "document.body.classList.contains('tlrViewing')"
        ))
        self.page.evaluate("""
            () => {
                __transport.playback_origin = "idle";
                __transport.tm_active = false;
                __transport.phase = "inactive";
            }
        """)
        self.page.wait_for_function(
            "!document.body.classList.contains('tlrPlaybackOrigin')",
            timeout=5000
        )

    def test_qobuz_object_metadata_is_readable_in_browser(self):
        self.page.evaluate("""
            async () => {
                const entry = __collection.entries.find(
                    item => item.source === "qobuz"
                );
                entry.metadata.artist = {name: "Browser Qobuz Artist"};
                entry.metadata.album = {title: "Browser Qobuz Album"};
                __collection.collection_revision++;
                await tlrRefreshCollection(true);
            }
        """)
        qobuz = self.page.locator(".tlrRow").filter(
            has=self.page.locator(".queueSourcePill", has_text="QOBUZ")
        )
        self.assertIn(
            "Browser Qobuz Artist",
            qobuz.locator(".queueArtist").inner_text()
        )
        self.assertEqual(
            qobuz.locator(".tlrAlbum").inner_text(),
            "Browser Qobuz Album"
        )
        self.assertNotIn(
            "[object Object]",
            qobuz.inner_text()
        )


    def test_home_hero_glow_tracks_tlr_owner_without_hero_activity(self):
        self.page.evaluate("""
            () => {
                const home = document.getElementById("homeView");
                const gateway = document.createElement("div");
                gateway.id = "srovaGateway";

                const logo = document.createElement("img");
                logo.id = "srovaGatewayLogo";
                logo.className = "srovaGatewayLogo";

                gateway.appendChild(logo);
                home.appendChild(gateway);
            }
        """)

        self.page.evaluate("""
            async () => {
                showView("home");
                __transport.playback_origin = "normal";
                __transport.tm_active = false;
                __transport.phase = "playing";
                await tlrRefreshCollection(true);
            }
        """)

        self.page.wait_for_timeout(500)

        def appearance():
            return self.page.evaluate("""
                () => {
                    const gateway = document.getElementById(
                        "srovaGateway"
                    );
                    const logo = document.getElementById(
                        "srovaGatewayLogo"
                    );
                    const style = getComputedStyle(logo);
                    return {
                        owner: document.body.classList.contains(
                            "tlrPlaybackOrigin"
                        ),
                        heroActive: gateway.classList.contains(
                            "srovaHomeHeroNowPlaying"
                        ),
                        selectorMatches: !!document.querySelector(
                            "body.tlrPlaybackOrigin " +
                            "#srovaGateway #srovaGatewayLogo"
                        ),
                        shadow: style.boxShadow,
                        border: style.borderTopColor
                    };
                }
            """)

        baseline = appearance()

        self.assertFalse(baseline["owner"])
        self.assertFalse(baseline["heroActive"])

        self.page.evaluate("""
            async () => {
                __transport.playback_origin = "time_machine";
                __transport.tm_active = true;
                __transport.phase = "paused";
                await tlrRefreshCollection(true);
            }
        """)

        self.page.wait_for_timeout(500)
        paused = appearance()

        self.assertTrue(paused["owner"])
        self.assertFalse(paused["heroActive"])
        self.assertTrue(paused["selectorMatches"])
        self.assertNotEqual(paused["shadow"], baseline["shadow"])
        self.assertNotEqual(paused["border"], baseline["border"])

        self.page.evaluate("""
            async () => {
                __transport.playback_origin = "normal";
                __transport.tm_active = false;
                __transport.phase = "playing";
                await tlrRefreshCollection(true);
            }
        """)

        self.page.wait_for_timeout(500)
        handover = appearance()

        self.assertFalse(handover["owner"])
        self.assertFalse(handover["selectorMatches"])
        self.assertEqual(handover["shadow"], baseline["shadow"])
        self.assertEqual(handover["border"], baseline["border"])


    def test_sticky_mask_covers_scrolling_rows_at_five_viewports(self):
        self.page.evaluate("""
            async () => {
                for (let i = 4; i <= 33; i++) {
                    __addSeed(i, "tidal");
                }
                await tlrRefreshCollection(true);
            }
        """)

        self.page.wait_for_function(
            "document.querySelectorAll('.tlrRow').length === 33"
        )

        for width, height in [
            (1280, 800),
            (1024, 768),
            (768, 1024),
            (844, 390),
            (390, 844),
        ]:
            with self.subTest(viewport=(width, height)):
                self.page.set_viewport_size({
                    "width": width,
                    "height": height,
                })

                # Place a row under the intentional
                # header-to-sticky gap.
                self.page.evaluate("""
                    () => {
                        const row = document.querySelectorAll(
                            ".tlrRow"
                        )[8];

                        const header = document.querySelector(
                            "body > header"
                        );

                        const target =
                            row.getBoundingClientRect().top +
                            window.scrollY -
                            header.getBoundingClientRect().bottom - 3;

                        window.scrollTo(0, target);
                    }
                """)

                self.page.wait_for_timeout(100)

                observation = self.page.evaluate("""
                    () => {
                        const header = document.querySelector(
                            "body > header"
                        );
                        const sticky = document.querySelector(
                            "#tlrView > .tlrStickyHeader"
                        );
                        const hr = header.getBoundingClientRect();
                        const sr = sticky.getBoundingClientRect();

                        const gap = sr.top - hr.bottom;
                        const hit = document.elementFromPoint(
                            42, hr.bottom + gap / 2
                        );

                        const pseudo = getComputedStyle(
                            sticky, "::before"
                        );

                        const rowCount = [
                            ...document.querySelectorAll(".tlrRow")
                        ].filter(row => {
                            const r = row.getBoundingClientRect();
                            return r.top < sr.top &&
                                r.bottom > hr.bottom;
                        }).length;

                        return {
                            gap,
                            rowCount,
                            maskReceivesPointer: !!(
                                hit && (
                                    hit === sticky ||
                                    hit.closest(".tlrStickyHeader")
                                )
                            ),
                            maskContent: pseudo.content,
                            maskTop: pseudo.top,
                            maskHeight: pseudo.height,
                            maskBackground: pseudo.backgroundColor,
                            overflow:
                                document.documentElement.scrollWidth -
                                innerWidth
                        };
                    }
                """)

                # A flush header/sticky boundary is valid.
                # Only negative or oversized gaps are invalid.
                self.assertGreaterEqual(
                    observation["gap"], 0, observation
                )
                self.assertLessEqual(
                    observation["gap"], 36, observation
                )
                self.assertGreater(
                    observation["rowCount"], 0, observation
                )
                self.assertTrue(
                    observation["maskReceivesPointer"],
                    observation
                )
                self.assertEqual(
                    observation["maskContent"], '""'
                )
                self.assertEqual(
                    observation["maskTop"], "-36px"
                )
                self.assertEqual(
                    observation["maskHeight"], "36px"
                )
                self.assertEqual(
                    observation["maskBackground"],
                    "rgb(9, 9, 9)"
                )
                self.assertLessEqual(
                    observation["overflow"], 2
                )

    def test_mobile_tablet_landscape_geometry(self):
        for width, height in [(390,844),(844,390),(768,1024),(1024,768),(1280,800)]:
            with self.subTest(size=(width,height)):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.wait_for_timeout(50)
                overflow = self.page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                self.assertLessEqual(overflow, 2, f"Overflow at {width}x{height}: {overflow}")
                self.assertTrue(self.page.locator(".tlrKeepButton").first.is_visible())
                self.assertTrue(self.page.locator(".tlrDragHandle").first.is_visible())


if __name__ == "__main__":
    unittest.main(verbosity=2)
