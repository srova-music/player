"""Local Now Playing artist navigation, executed against production JS.

All UI interactions use Node.js mock elements. No network, audio device,
service, database, or provider credentials are accessed.
"""

import json
from pathlib import Path
import re
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "src/ui_web/ui.js").read_text(encoding="utf-8")


def function_source(name):
    """Extract a balanced production JS function, ignoring comments."""
    match = re.search(
        r"\bfunction\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{",
        UI,
    )
    if not match:
        raise AssertionError(f"Missing production function: {name}")

    start = match.start()
    cursor = match.end() - 1
    depth = 0
    quote = None
    escaped = False
    line_comment = False
    block_comment = False

    while cursor < len(UI):
        char = UI[cursor]
        ahead = UI[cursor + 1] if cursor + 1 < len(UI) else ""

        if line_comment:
            if char == "\n":
                line_comment = False

        elif block_comment:
            if char == "*" and ahead == "/":
                block_comment = False
                cursor += 1

        elif quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None

        elif char == "/" and ahead == "/":
            line_comment = True
            cursor += 1

        elif char == "/" and ahead == "*":
            block_comment = True
            cursor += 1

        elif char in ("'", '"', "`"):
            quote = char

        elif char == "{":
            depth += 1

        elif char == "}":
            depth -= 1
            if depth == 0:
                return UI[start:cursor + 1]

        cursor += 1

    raise AssertionError(f"Unterminated production function: {name}")



def run_node(script):
    result = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(result.stdout)


CORE = "\n".join(
    function_source(name)
    for name in (
        "_isLocalArtistNavigationStatus",
        "_updateNowPlayingArtistLink",
        "_updateNowPlayingLinks",
        "_updatePlayerBarLinks",
    )
)

MOCKS = r"""
const events = [];
const nowPlayingArtist = {style: {}, title: "", onclick: null};
const playerArtist = {style: {}, title: "", onclick: null};
const playerTrack = {style: {}, title: "", onclick: null};
const nowPlayingFrom = {style: {}, textContent: "", onclick: null};
const nowPlayingFromView = "home";

function closeNowPlaying() { events.push(["close"]); }
function openLocalArtistFromPlayerBar(name, cover) {
    events.push(["local", name, cover]);
}
function loadArtistPage(id, name, cover, origin) {
    events.push(["tidal", id, name, cover, origin]);
}
function loadQobuzArtistDetail(id, name, cover, origin, unused) {
    events.push(["qobuz", id, name, cover, origin, unused]);
}
function loadTrackList() { events.push(["track-list"]); }
function showView(name) { events.push(["view", name]); }
"""


class LocalArtistNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = MOCKS + CORE + r"""
const result = {};

function step(label, status) {
    const begin = events.length;
    _updateNowPlayingLinks(status);
    const enabled = typeof nowPlayingArtist.onclick === "function";
    const title = nowPlayingArtist.title;
    const cursor = nowPlayingArtist.style.cursor;
    if (enabled) { nowPlayingArtist.onclick(); }
    result[label] = {
        enabled: enabled,
        title: title,
        cursor: cursor,
        events: events.slice(begin)
    };
}

function linkedBar(label, status) {
    const begin = events.length;
    _updatePlayerBarLinks(status);
    _updateNowPlayingArtistLink(status);
    const overlay = typeof nowPlayingArtist.onclick === "function";
    const bar = typeof playerArtist.onclick === "function";
    if (overlay) { nowPlayingArtist.onclick(); }
    if (bar) { playerArtist.onclick(); }
    result[label] = {
        overlay: overlay,
        bar: bar,
        events: events.slice(begin)
    };
}

step("qobuz", {
    source:"qobuz", artist_id:"q1", artist:"Q Artist", cover:"q-cover"
});
step("local_after_qobuz", {
    source:"local", artist:"Dido", cover:"local-cover",
    current_track_id:"local:t1", artist_id:"q1"
});
step("tidal", {
    source:"tidal", artist_id:"t1", artist:"T Artist", cover:"t-cover"
});
step("local_after_tidal", {
    source:"local", artist:"Eva Cassidy", cover:"eva-cover",
    current_track_id:"local:t2", artist_id:"t1"
});
step("qobuz_after_local", {
    source:"qobuz", artist_id:"q2", artist:"Q Again", cover:"q2-cover"
});
step("tidal_after_local", {
    source:"tidal", artist_id:"t2", artist:"T Again", cover:"t2-cover"
});
step("missing_local_artist", {
    source:"local", artist:"  ", artist_id:"t2",
    current_track_id:"local:unknown"
});
step("missing_cloud_artist_id", {
    source:"qobuz", artist:"Q Missing", artist_id:""
});
step("empty_status", {});
step("fallback_local_identity", {
    context_type:"local_album", track_id:"local:t3",
    artist:"Bill Withers", cover:"bill-cover", artist_id:"t2"
});
step("explicit_cloud_overrides_stale_local_context", {
    source:"qobuz", context_type:"local_album",
    artist_id:"q3", artist:"Cloud Artist"
});
step("radio_clears_cloud", {
    source:"radio", artist:"Radio", artist_id:"q3"
});
linkedBar("playerbar_local", {
    source:"local", artist:"Dido", cover:"local-cover",
    current_track_id:"local:t1", artist_id:"q1",
    album_id:"old-cloud-album"
});
linkedBar("playerbar_qobuz", {
    source:"qobuz", artist:"Q Artist",
    artist_id:"q1", cover:"q-cover"
});
linkedBar("playerbar_tidal", {
    source:"tidal", artist:"T Artist",
    artist_id:"t1", cover:"t-cover"
});

for (let i=0; i<4; i++) {
    step("repeat_qobuz_" + i, {
        source:"qobuz", artist_id:"q1", artist:"Q Artist"
    });
    step("repeat_local_" + i, {
        source:"local", current_track_id:"local:t1",
        artist:"Dido", artist_id:"q1"
    });
    step("repeat_tidal_" + i, {
        source:"tidal", artist_id:"t1", artist:"T Artist"
    });
}
process.stdout.write(JSON.stringify(result));
"""
        cls.result = run_node(script)

    def test_qobuz_artist_navigation(self):
        self.assertEqual(self.result["qobuz"]["events"][-1][:3],
                         ["qobuz", "q1", "Q Artist"])

    def test_local_now_playing_artist_navigation(self):
        self.assertEqual(self.result["local_after_qobuz"]["events"],
                         [["close"], ["local", "Dido", "local-cover"]])

    def test_tidal_artist_navigation(self):
        self.assertEqual(self.result["tidal"]["events"][-1][:3],
                         ["tidal", "t1", "T Artist"])

    def test_qobuz_to_local(self):
        self.assertEqual(self.result["local_after_qobuz"]["title"], "Dido")
        self.assertEqual(self.result["local_after_qobuz"]["cursor"], "pointer")

    def test_tidal_to_local(self):
        self.assertEqual(self.result["local_after_tidal"]["events"][-1],
                         ["local", "Eva Cassidy", "eva-cover"])

    def test_local_to_qobuz(self):
        self.assertEqual(self.result["qobuz_after_local"]["events"][-1][:3],
                         ["qobuz", "q2", "Q Again"])

    def test_local_to_tidal(self):
        self.assertEqual(self.result["tidal_after_local"]["events"][-1][:3],
                         ["tidal", "t2", "T Again"])

    def test_missing_local_artist_removes_stale_callbacks(self):
        item = self.result["missing_local_artist"]
        self.assertFalse(item["enabled"])
        self.assertEqual(item["events"], [])
        self.assertEqual(item["title"], "")

    def test_missing_cloud_id_removes_stale_callbacks(self):
        self.assertFalse(
            self.result["missing_cloud_artist_id"]["enabled"]
        )
        self.assertFalse(self.result["empty_status"]["enabled"])

    def test_local_identity_without_provider_source(self):
        self.assertEqual(
            self.result["fallback_local_identity"]["events"][-1],
            ["local", "Bill Withers", "bill-cover"],
        )

    def test_cloud_source_wins_over_stale_local_context(self):
        self.assertEqual(
            self.result[
                "explicit_cloud_overrides_stale_local_context"
            ]["events"][-1][:3],
            ["qobuz", "q3", "Cloud Artist"],
        )

    def test_radio_clears_previous_cloud_callback(self):
        self.assertFalse(self.result["radio_clears_cloud"]["enabled"])

    def test_local_player_bar_and_now_playing_parity(self):
        item = self.result["playerbar_local"]
        self.assertTrue(item["overlay"])
        self.assertTrue(item["bar"])
        self.assertEqual(item["events"], [
            ["close"],
            ["local", "Dido", "local-cover"],
            ["local", "Dido", "local-cover"],
        ])

    def test_player_bar_cloud_navigation_preserved(self):
        self.assertEqual(
            self.result["playerbar_qobuz"]["events"][-1][:3],
            ["qobuz", "q1", "Q Artist"],
        )
        self.assertEqual(
            self.result["playerbar_tidal"]["events"][-1][:3],
            ["tidal", "t1", "T Artist"],
        )

    def test_repeated_provider_transitions(self):
        for i in range(4):
            self.assertEqual(
                self.result[f"repeat_qobuz_{i}"]["events"][-1][0],
                "qobuz",
            )
            self.assertEqual(
                self.result[f"repeat_local_{i}"]["events"][-1],
                ["local", "Dido", ""],
            )
            self.assertEqual(
                self.result[f"repeat_tidal_{i}"]["events"][-1][0],
                "tidal",
            )

    def test_overlay_open_rebinds_visible_artist(self):
        source = function_source("openNowPlaying")
        self.assertIn(
            "_updateNowPlayingArtistLink(linkStatus);", source
        )
        self.assertLess(
            source.index("nowPlayingArtist.textContent = artist;"),
            source.index("_updateNowPlayingArtistLink(linkStatus);"),
        )
        self.assertIn('source: "local"', source)
        self.assertIn("lastKnownPlaybackStatus", source)

    def test_immediate_local_playback_rebinds_overlay(self):
        local = function_source("playLocalLibraryTrack")
        bar = function_source("_updatePlayerBarLinks")

        self.assertIn("_updatePlayerBarLinks({", local)
        self.assertIn("_updateNowPlayingArtistLink({", local)
        self.assertLess(
            local.index("_updatePlayerBarLinks({"),
            local.index("_updateNowPlayingArtistLink({"),
        )

        self.assertNotIn("_updateNowPlayingArtistLink(", bar)
        self.assertNotIn("_isLocalArtistNavigationStatus(", bar)

        poll_start = UI.index("function pollStatus()")
        poll_end = UI.index("setInterval(pollStatus", poll_start)
        poll = UI[poll_start:poll_end]

        self.assertIn(
            "_updatePlayerBarLinks(s);\n"
            "            _updateNowPlayingArtistLink(s);",
            poll,
        )

        self.assertRegex(
            UI,
            r"_updatePlayerBarLinks\(\{\}\);\s*"
            r"_updateNowPlayingArtistLink\(\{\}\);",
        )

    def test_reused_local_navigation_contract(self):
        source = function_source("openLocalArtistFromPlayerBar")
        self.assertIn('showView("localmusic");', source)
        self.assertIn('setCurrentSourceSection("music");', source)
        self.assertIn("renderLocalMusicShell();", source)
        self.assertIn("loadLocalArtist(artist, artistCover || \"\");", source)

    def test_no_audio_or_queue_mutation_in_artist_helper(self):
        source = function_source("_updateNowPlayingArtistLink")
        for forbidden in (
            "fetch(",
            "playQueue",
            "pausePlayback",
            "save_queue",
            "stopPlayback",
        ):
            self.assertNotIn(forbidden, source)


    def test_real_overlay_open_provider_transitions(self):
        production = "\n".join(
            function_source(name)
            for name in (
                "_isLocalArtistNavigationStatus",
                "_updateNowPlayingArtistLink",
                "openNowPlaying",
            )
        )

        script = r"""
const calls = [];
let playing = true;
let currentPlayingId = "local:one";
const trackMap = {};
const albumView = {style:{display:"none"}};
const searchView = {style:{display:"none"}};
const playlistsView = null;
const queueView = null;
let nowPlayingFromView = "home";
const playerArt = {src:"local-cover"};
const playerTrack = {textContent:"Local Song"};
const playerArtist = {textContent:"Dido"};
const totalTimeEl = {textContent:"3:00"};
const playbackSource = {type:"local", title:"Local Library"};
const currentContext = {title:"Local Album"};
let playerBarActivePlaybackSource = "local";
const currentRadioPlayingFromName = "";
const document = {
    getElementById: function() {return {textContent:""};},
    body: {classList:{add:function(){}}}
};
const nowPlayingArt = {src:""};
const nowPlayingTrack = {textContent:""};
const nowPlayingArtist = {
    textContent:"", style:{}, title:"",
    onclick:function(){calls.push(["stale"]);}
};
const nowPlayingFrom = {textContent:""};
const nowPlayingTotal = {textContent:""};
const nowPlayingQuality = {textContent:"",className:""};
const nowPlayingView = {classList:{remove:function(){}}};
const lastTechText = "";
const lastTechClass = "";
function formatTime() {return "3:00";}
function renderRadioPlayingFromPresentation(){}
function syncDacNameDisplay(){}
function syncNowPlayingButtons(){}
function updateNpHeart(){}
function syncHeaderHomeNavigationState(){}
function closeNowPlaying(){calls.push(["close"]);}
function openLocalArtistFromPlayerBar(name,cover){
    calls.push(["local",name,cover]);
}
function loadQobuzArtistDetail(id,name,cover,fromView,extra){
    calls.push(["qobuz",id,name,cover,fromView,extra]);
}
function loadArtistPage(id,name,cover,fromView){
    calls.push(["tidal",id,name,cover,fromView]);
}
let lastKnownPlaybackStatus = {
    source:"qobuz",
    artist_id:"old-cloud",
    artist:"Old Cloud",
    current_track_id:"qobuz:old"
};
"""
        script += production + r"""
const result = {};
function exercise(label) {
    const start = calls.length;
    openNowPlaying();
    const clickEnabled = typeof nowPlayingArtist.onclick === "function";
    if (clickEnabled) {nowPlayingArtist.onclick();}
    result[label] = {
        enabled:clickEnabled,
        title:nowPlayingArtist.title,
        events:calls.slice(start)
    };
}
exercise("local_with_stale_qobuz_status");

currentPlayingId = "qobuz:new";
playerBarActivePlaybackSource = "qobuz";
playerArtist.textContent = "New Qobuz Artist";
playerTrack.textContent = "Qobuz Song";
playerArt.src = "qobuz-cover";
lastKnownPlaybackStatus = {
    source:"qobuz", artist_id:"q-42",
    artist:"New Qobuz Artist", cover:"qobuz-cover",
    current_track_id:"qobuz:new"
};
exercise("qobuz_after_local");

currentPlayingId = "tidal:new";
playerBarActivePlaybackSource = "tidal";
playerArtist.textContent = "New Tidal Artist";
playerTrack.textContent = "Tidal Song";
playerArt.src = "tidal-cover";
lastKnownPlaybackStatus = {
    source:"tidal", artist_id:"t-77",
    artist:"New Tidal Artist", cover:"tidal-cover",
    current_track_id:"tidal:new"
};
exercise("tidal_after_qobuz");

currentPlayingId = "local:two";
playerBarActivePlaybackSource = "local";
playerArtist.textContent = "Eva Cassidy";
playerTrack.textContent = "Local Song Two";
playerArt.src = "eva-cover";
exercise("local_with_stale_tidal_status");

currentPlayingId = "local:missing";
playerBarActivePlaybackSource = "local";
playerArtist.textContent = "";
exercise("missing_local_artist");

currentPlayingId = "qobuz:different";
playerBarActivePlaybackSource = "qobuz";
playerArtist.textContent = "Other Qobuz Artist";
lastKnownPlaybackStatus = {
    source:"qobuz", artist_id:"wrong",
    artist:"Old Qobuz Artist",
    current_track_id:"qobuz:previous"
};
exercise("mismatched_cloud_status");

process.stdout.write(JSON.stringify(result));
"""

        result = run_node(script)

        self.assertEqual(
            result["local_with_stale_qobuz_status"]["events"],
            [["close"], ["local", "Dido", "local-cover"]],
        )
        self.assertEqual(
            result["qobuz_after_local"]["events"][-1][:3],
            ["qobuz", "q-42", "New Qobuz Artist"],
        )
        self.assertEqual(
            result["tidal_after_qobuz"]["events"][-1][:3],
            ["tidal", "t-77", "New Tidal Artist"],
        )
        self.assertEqual(
            result["local_with_stale_tidal_status"]["events"],
            [["close"], ["local", "Eva Cassidy", "eva-cover"]],
        )
        self.assertFalse(result["missing_local_artist"]["enabled"])
        self.assertEqual(result["missing_local_artist"]["events"], [])
        self.assertFalse(result["mismatched_cloud_status"]["enabled"])
        self.assertEqual(result["mismatched_cloud_status"]["events"], [])


if __name__ == "__main__":
    unittest.main()
