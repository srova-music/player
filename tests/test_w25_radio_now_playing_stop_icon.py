import re
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "src/ui_web/ui.js").read_text(encoding="utf-8")
HTML = (ROOT / "src/ui_web/index.html").read_text(encoding="utf-8")
BACKEND = (ROOT / "src/main_headless.py").read_text(encoding="utf-8")


def section(start, end, text=UI):
    beginning = text.index(start)
    ending = text.index(end, beginning + len(start))
    return text[beginning:ending]


class RadioNowPlayingStopIconTests(unittest.TestCase):

    def test_radio_now_playing_uses_existing_source_identity(self):
        block = section(
            "function syncNowPlayingButtons()",
            "function closeNowPlayingAlbumProviderMenu",
        )
        self.assertIn(
            '_setPlayIconButton(npBtnPlay, playing, '
            'playerBarActivePlaybackSource === "radio");',
            block,
        )
        self.assertEqual(
            UI.count(
                '_setPlayIconButton(npBtnPlay, playing, '
                'playerBarActivePlaybackSource === "radio");'
            ),
            1,
        )

    def test_shared_stop_icon_and_accessible_labels_are_preserved(self):
        helper = section(
            "function _setPlayIconButton(",
            "function updatePlayPauseIcon(",
        )
        self.assertIn(
            'icon.textContent = showStop ? "stop" : '
            '(isPlaying ? "pause" : "play_arrow");',
            helper,
        )
        self.assertIn(
            'var activeLabel = showStop ? "Stop" : "Pause";',
            helper,
        )
        self.assertIn(
            'btn.setAttribute("aria-label", isPlaying ? activeLabel : "Play");',
            helper,
        )
        self.assertIn(
            'btn.title = isPlaying ? activeLabel : "Play";',
            helper,
        )

    def test_player_bar_and_provider_radio_presentation_preserved(self):
        updater = section(
            "function updatePlayPauseIcon(",
            "function updateRepeatIcon(",
        )
        self.assertIn("forceRadioStop === true", updater)
        self.assertIn("s.radio_mode === true", updater)
        self.assertIn(
            "_setPlayIconButton(btnPlayPause, playing, radioStopPresentation);",
            updater,
        )
        self.assertIn(
            "_setPlayIconButton(npBtnPlay, playing, radioStopPresentation);",
            updater,
        )
        self.assertIn(
            'document.getElementById("vpbBtnPlay")',
            updater,
        )
        self.assertIn(
            "TIDAL/Qobuz Radio remains finite-track playback and keeps Pause",
            updater,
        )

    def test_now_playing_open_and_poll_both_refresh_controls(self):
        opening = section(
            "function openNowPlaying()",
            "function closeNowPlaying()",
        )
        polling = section(
            "function pollStatus()",
            "function updatePlayPauseIcon(",
        )
        self.assertIn("syncNowPlayingButtons();", opening)
        self.assertIn("syncNowPlayingButtons();", polling)

    def test_existing_click_handlers_and_radio_pause_path(self):
        for button in ("npBtnPlay", "btnPlayPause", "vpbBtnPlay"):
            self.assertRegex(
                HTML,
                rf'<button id="{button}"[^>]*onclick="togglePlayPause\(\)"',
            )

        handler = section(
            "function togglePlayPause()",
            "function handleTrackChangeResponse(",
        )
        self.assertIn('fetch("/tidal/pause")', handler)
        self.assertIn('fetch("/tidal/resume")', handler)
        self.assertIn("scheduleRadioIdleStandby();", handler)

    def test_p4_queue_and_deferred_standby_contract(self):
        pause = section(
            "def _tidal_pause_payload():",
            "def _tidal_resume_payload():",
            BACKEND,
        )
        self.assertIn("APP_INSTANCE.player.pause()", pause)
        self.assertIn('pause_source == "radio" and RADIO_MODE', pause)
        self.assertIn("_queue_remove_active_index_locked(QUEUE_INDEX)", pause)
        self.assertIn("save_queue()", pause)
        self.assertIn("_schedule_idle_release(5)", pause)
        self.assertNotIn("stop_radio()", pause)

    def test_runtime_radio_and_music_transport_presentation(self):
        helper = section(
            "function _setPlayIconButton(",
            "function updateRepeatIcon(",
        )
        now_playing = section(
            "function syncNowPlayingButtons()",
            "function closeNowPlayingAlbumProviderMenu",
        )

        harness = r"""
const assert = require("node:assert/strict");

function makeButton() {
    const attributes = {};
    const classes = new Set();
    return {
        icon: {textContent: "play_arrow"},
        title: "",
        querySelector(selector) {
            assert.equal(selector, ".material-icons");
            return this.icon;
        },
        setAttribute(name, value) {
            attributes[name] = value;
        },
        getAttribute(name) {
            return attributes[name];
        },
        classList: {
            add(name) { classes.add(name); },
            remove(name) { classes.delete(name); },
            toggle(name, enabled) {
                if (enabled) { classes.add(name); }
                else { classes.delete(name); }
            }
        }
    };
}

var btnPlayPause = makeButton();
var npBtnPlay = makeButton();
var vpbBtnPlay = makeButton();
var npBtnRepeat = makeButton();
var npBtnShuffle = makeButton();

var playerBar = null;
var playing = true;
var repeatMode = "off";
var shuffleOn = false;
var playerBarActivePlaybackSource = "";
var lastKnownPlaybackStatus = {};

var document = {
    getElementById(id) {
        if (id === "vpbBtnPlay") { return vpbBtnPlay; }
        return null;
    }
};

function check(button, expectedIcon, expectedLabel) {
    assert.equal(button.icon.textContent, expectedIcon);
    assert.equal(button.getAttribute("aria-label"), expectedLabel);
    assert.equal(button.title, expectedLabel);
}

function checkAll(icon, label) {
    for (const button of [btnPlayPause, npBtnPlay, vpbBtnPlay]) {
        check(button, icon, label);
    }
}

let scenarios = 0;

function verifyRadio() {
    playerBarActivePlaybackSource = "radio";
    lastKnownPlaybackStatus = {source: "radio", radio_mode: true};
    playing = true;

    updatePlayPauseIcon();

    for (let i = 0; i < 4; i++) {
        syncNowPlayingButtons();
        checkAll("stop", "Stop");
    }
    scenarios++;
}

verifyRadio();

// Radio starts before the next authoritative status poll.
lastKnownPlaybackStatus = {source: "tidal", radio_mode: false};
playerBarActivePlaybackSource = "radio";
playing = true;
updatePlayPauseIcon(true);
syncNowPlayingButtons();
checkAll("stop", "Stop");
scenarios++;

// Switching to music must restore Pause, including repeated refreshes.
for (const source of ["tidal", "qobuz", "local"]) {
    lastKnownPlaybackStatus = {source, radio_mode: false};
    playerBarActivePlaybackSource = source;
    playing = true;
    updatePlayPauseIcon();

    for (let i = 0; i < 3; i++) {
        syncNowPlayingButtons();
        checkAll("pause", "Pause");
    }
    scenarios++;
}

// Qobuz's provider-generated radio is not Internet Radio.
lastKnownPlaybackStatus = {
    source: "qobuz",
    context_type: "radio",
    radio_mode: false
};
playerBarActivePlaybackSource = "qobuz";
updatePlayPauseIcon();
syncNowPlayingButtons();
checkAll("pause", "Pause");
scenarios++;

// A stale Radio status must not override a newer committed music identity
// during the Now Playing-specific refresh.
lastKnownPlaybackStatus = {source: "radio", radio_mode: true};
playerBarActivePlaybackSource = "local";
syncNowPlayingButtons();
check(npBtnPlay, "pause", "Pause");
scenarios++;

// Stopped Radio uses Play, never Stop.
lastKnownPlaybackStatus = {source: "radio", radio_mode: true};
playerBarActivePlaybackSource = "radio";
playing = false;
updatePlayPauseIcon();
syncNowPlayingButtons();
checkAll("play_arrow", "Play");
scenarios++;

// Returning to Internet Radio restores both Stop presentations.
verifyRadio();

console.log("W25_NODE_SCENARIOS=" + scenarios);
"""

        execution = subprocess.run(
            ["node", "-e", helper + "\n" + now_playing + "\n" + harness],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        self.assertEqual(
            execution.returncode,
            0,
            execution.stdout + execution.stderr,
        )
        self.assertIn("W25_NODE_SCENARIOS=9", execution.stdout)


if __name__ == "__main__":
    unittest.main()
