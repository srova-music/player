"""TLR-VIS-TRANS-1: real ui.js showView and real shared shell."""
from pathlib import Path
import re
import unittest

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "src/ui_web"
FIXTURE = ROOT / "tests/frontend/fixtures/tlr_eng5_integration.html"


class RealNavigationPlayerBarTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.runtime = sync_playwright().start()
        cls.browser = cls.runtime.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )

        html = FIXTURE.read_text()
        html = re.sub(r'<script src="[^"]+"></script>', '', html)
        cls.html = re.sub(
            r'<link rel="stylesheet" href="[^"]+">', '', html
        )

        cls.css = (
            (UI / "srova.css").read_text()
            + "\n"
            + (UI / "tlr.css").read_text()
        )
        cls.markup = (UI / "index.html").read_text()
        cls.tlr = (UI / "tlr.js").read_text()

        source = (UI / "ui.js").read_text()
        start = source.index("function showView(name) {")
        end = source.index(
            "\nfunction getSrovaDocumentScrollElement()", start
        )
        cls.showview = source[start:end].strip()

        assert 'playerBar.classList.add("hidden")' in cls.showview

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.runtime.stop()

    def make_page(self, width, height, playing, owner):
        context = self.browser.new_context(
            viewport={"width": width, "height": height}
        )
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        page.set_content(self.html)
        page.add_style_tag(content=self.css)

        page.evaluate("""html => {
            const parsed = new DOMParser().parseFromString(
                html, "text/html"
            );
            for (const selector of ["header", "#playerBar"]) {
                const replacement = parsed.querySelector(selector);
                if (!replacement) {
                    throw new Error("Missing accepted shell");
                }
                const old = document.querySelector(selector);
                if (old) { old.replaceWith(replacement); }
                else { document.body.appendChild(replacement); }
            }
            for (const id of [
                "homeView", "searchView", "albumView",
                "queueView", "playlistsView", "settingsView",
                "myAlbumsView", "mySongsView",
                "localMusicView", "tlrView"
            ]) {
                if (!document.getElementById(id)) {
                    const n = document.createElement("div");
                    n.id = id;
                    n.style.display = "none";
                    document.body.appendChild(n);
                }
            }
        }""", self.markup)

        page.add_script_tag(content="""
var homeView = document.getElementById("homeView");
var searchView = document.getElementById("searchView");
var albumView = document.getElementById("albumView");
var queueView = document.getElementById("queueView");
var playlistsView = document.getElementById("playlistsView");
var settingsView = document.getElementById("settingsView");
var myAlbumsView = document.getElementById("myAlbumsView");
var mySongsView = document.getElementById("mySongsView");
var localMusicView = document.getElementById("localMusicView");
var playerBar = document.getElementById("playerBar");
var queueBtn = document.getElementById("queueBtn");
var playlistsBtn = document.getElementById("playlistsBtn");
var settingsBtn = document.getElementById("settingsBtn");
var albumTechInfo = null;
var homeSections = null;
var currentSrovaView = "home";
var currentPlayingId = null;
var playing = false;
var lastTechText = "";
var lastTechClass = "";
function syncStreamingLibraryHeadings() {}
function setHomeGatewayAppPanel() {}
function _cancelHomeSlotPolls() {}
function restoreOwnedAlbumDetailTechInfo() { return false; }
function closeActivePopover() {}
function syncHeaderHomeNavigationState() {}
function syncPlayerBarRadioProgressState() {}
function syncRadioSourceSectionState() {}
function syncNativePlaybackBlockerPresentation() {}
""")

        page.add_script_tag(content=self.showview)
        page.add_script_tag(content=self.tlr)

        page.wait_for_function(
            "() => window.tlrTest && tlrTest.getState().view"
        )

        page.evaluate("""arg => {
            window.playing = arg.playing;
            window.currentPlayingId = null;
            Object.assign(window.__transport, {
                playback_origin:
                    arg.owner ? "time_machine" : "idle",
                tm_active: arg.owner,
                phase: arg.owner ?
                    (arg.playing ? "playing" : "paused") :
                    "inactive"
            });
            const bar = document.getElementById("playerBar");
            bar.classList.toggle("hidden", !arg.owner);
            window.__barIdentity = bar;
            window.__artIdentity =
                bar.querySelector("#playerArt");
            window.__headerIdentity =
                document.querySelector("header");
        }""", {"playing": playing, "owner": owner})

        return context, page, errors

    def assert_shell(self, page, visible):
        result = page.evaluate("""() => {
            const bar = document.getElementById("playerBar");
            return {
                visible: getComputedStyle(bar).display !== "none",
                identity: bar === window.__barIdentity &&
                    bar.querySelector("#playerArt") ===
                        window.__artIdentity &&
                    document.querySelector("header") ===
                        window.__headerIdentity
            };
        }""")
        self.assertEqual(result["visible"], visible)
        self.assertTrue(result["identity"])

    def test_paused_tlr_navigation_preserves_bar(self):
        for width, height in [(1280, 800), (390, 844)]:
            with self.subTest(viewport=(width, height)):
                context, page, errors = self.make_page(
                    width, height, playing=False, owner=True
                )
                try:
                    self.assert_shell(page, True)

                    page.evaluate("showListeningRoom()")
                    page.wait_for_function("""() => {
                        const s = tlrTest.getState();
                        return s.visualTransportKnown &&
                            s.transport &&
                            s.transport.playback_origin ===
                                "time_machine";
                    }""")

                    self.assert_shell(page, True)
                    page.wait_for_timeout(90)
                    self.assert_shell(page, True)

                    page.evaluate("showView('queue')")
                    self.assert_shell(page, True)

                    page.evaluate("showView('home')")
                    self.assert_shell(page, True)

                    self.assertTrue(page.evaluate("""() =>
                        document.body.classList.contains(
                            "tlrPlaybackOrigin"
                        )
                    """))
                    self.assertEqual(errors, [])
                finally:
                    context.close()

    def test_playing_tlr_navigation_preserves_bar(self):
        for width, height in [(1280, 800), (390, 844)]:
            with self.subTest(viewport=(width, height)):
                context, page, errors = self.make_page(
                    width, height, playing=True, owner=True
                )
                try:
                    page.evaluate("showListeningRoom()")
                    self.assert_shell(page, True)

                    page.evaluate("showView('queue')")
                    self.assert_shell(page, True)

                    self.assertEqual(errors, [])
                finally:
                    context.close()

    def test_idle_hidden_bar_is_not_artificially_shown(self):
        context, page, errors = self.make_page(
            1280, 800, playing=False, owner=False
        )
        try:
            self.assert_shell(page, False)

            page.evaluate("showListeningRoom()")
            self.assert_shell(page, False)

            page.evaluate("showView('queue')")
            self.assert_shell(page, False)

            self.assertEqual(errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
