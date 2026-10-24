"""W14: Qobuz artist navigation regression tests.

Uses extracted production JavaScript functions with mocked UI elements.
No backend, network, service, or audio hardware is accessed.
"""

import json
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "src/ui_web/ui.js").read_text(encoding="utf-8")


def function_source(name):
    match = re.search(
        r"\bfunction\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{",
        UI,
    )
    assert match, f"Missing function: {name}"

    start = match.start()
    cursor = match.end() - 1
    depth = 0
    quote = None
    escaped = False

    while cursor < len(UI):
        char = UI[cursor]

        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        else:
            if char in ("'", '"', "`"):
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return UI[start:cursor + 1]

        cursor += 1

    raise AssertionError(f"Unterminated function: {name}")


@pytest.fixture(scope="module")
def navigation_results():
    functions = "\n\n".join(
        function_source(name)
        for name in (
            "buildTrackPayload",
            "_isLocalArtistNavigationStatus",
            "_updateNowPlayingArtistLink",
            "_updateNowPlayingLinks",
            "_updatePlayerBarLinks",
        )
    )

    bootstrap = r'''
const events = [];
const outcomes = {};

const playerArtist = {
    style: {}, title: "", onclick: null
};
const playerTrack = {
    style: {}, title: "", onclick: null
};
const nowPlayingArtist = {
    style: {}, title: "", onclick: null
};

const nowPlayingFrom = null;
const nowPlayingFromView = "home";

var currentContext = {
    artist: "Fallback Artist",
    cover: "fallback"
};
var currentViewEndpoint = "";

function streamingTrackArtworkUrl(t, fallback) {
    return t.cover || fallback || "";
}

function closeNowPlaying() {
    events.push(["close"]);
}

function loadArtistPage(id, name, cover, fromView) {
    events.push(["tidal", id, name, cover, fromView]);
}

function loadQobuzArtistDetail(
    id, name, cover, fromView, returnFn
) {
    events.push(["qobuz", id, name, cover, fromView]);
}

function loadTrackList(context, endpoint, fromView) {
    events.push(["album", endpoint]);
}

function openLocalArtistFromPlayerBar(name, cover) {
    events.push(["local", name, cover]);
}
'''

    scenarios = r'''
const payload = buildTrackPayload({
    id: "qobuz:202",
    source: "qobuz",
    provider_track_id: "202",
    artist_id: "8801",
    title: "Qobuz Track",
    artist: "Qobuz Artist",
    cover: "cover-q",
    duration: 180
}, "");

outcomes.qobuz_provider_preserved =
    payload.source === "qobuz" &&
    payload.provider_track_id === "202";

outcomes.qobuz_payload_artist_id_retained =
    String(payload.artist_id || "") === "8801";

events.length = 0;

_updatePlayerBarLinks({
    source: "tidal",
    artist_id: "101",
    artist: "TIDAL Artist",
    cover: "cover-t"
});

if (typeof playerArtist.onclick === "function") {
    playerArtist.onclick();
}

outcomes.tidal_player_bar_navigation =
    events.some(e => e[0] === "tidal" && e[1] === "101");

events.length = 0;

_updatePlayerBarLinks({
    source: "qobuz",
    artist_id: "8801",
    artist: "Qobuz Artist",
    cover: "cover-q"
});

if (typeof playerArtist.onclick === "function") {
    playerArtist.onclick();
}

outcomes.qobuz_player_bar_navigation =
    events.some(e => e[0] === "qobuz" && e[1] === "8801");

events.length = 0;

_updateNowPlayingLinks({
    source: "tidal",
    artist_id: "101",
    artist: "TIDAL Artist",
    cover: "cover-t"
});

if (typeof nowPlayingArtist.onclick === "function") {
    nowPlayingArtist.onclick();
}

outcomes.tidal_now_playing_navigation =
    events.some(e => e[0] === "tidal" && e[1] === "101");

events.length = 0;

_updateNowPlayingLinks({
    source: "qobuz",
    artist_id: "8801",
    artist: "Qobuz Artist",
    cover: "cover-q"
});

if (typeof nowPlayingArtist.onclick === "function") {
    nowPlayingArtist.onclick();
}

outcomes.qobuz_now_playing_navigation =
    events.some(e => e[0] === "qobuz" && e[1] === "8801");

_updateNowPlayingLinks({
    source: "tidal",
    artist_id: "101",
    artist: "TIDAL Artist"
});

_updateNowPlayingLinks({
    source: "qobuz",
    artist_id: "",
    artist: "Different Artist"
});

outcomes.now_playing_stale_handler_cleared =
    nowPlayingArtist.onclick === null;

_updatePlayerBarLinks({
    source: "qobuz",
    artist_id: "",
    artist: "Different Artist"
});

outcomes.player_bar_missing_id_clears_link =
    playerArtist.onclick === null;

events.length = 0;

_updatePlayerBarLinks({
    source: "local",
    current_track_id: "local:track",
    artist: "Dido",
    cover: "local-cover"
});

if (typeof playerArtist.onclick === "function") {
    playerArtist.onclick();
}

outcomes.local_player_bar_navigation =
    events.some(e => e[0] === "local" && e[1] === "Dido");

process.stdout.write(JSON.stringify(outcomes));
'''

    result = subprocess.run(
        ["node", "-e", bootstrap + functions + scenarios],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr

    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "scenario",
    [
        "qobuz_provider_preserved",
        "qobuz_payload_artist_id_retained",
        "tidal_player_bar_navigation",
        "qobuz_player_bar_navigation",
        "tidal_now_playing_navigation",
        "qobuz_now_playing_navigation",
        "now_playing_stale_handler_cleared",
        "player_bar_missing_id_clears_link",
        "local_player_bar_navigation",
    ],
)
def test_w14_artist_navigation(scenario, navigation_results):
    assert navigation_results[scenario] is True, scenario
