"""W14 corrective regression: preserve Qobuz track artist identity.

Extracts actual frontend production functions and executes them in Node.
The artist-page and album queue paths are exercised through their
production transformation functions. Playback status is simulated here;
backend status/session interfaces are tested separately.

No backend service, provider network, audio hardware or runtime is used.
"""

import json
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "src/ui_web/ui.js").read_text(encoding="utf-8")


def function_source(name):
    pattern = (
        r"\bfunction\s+"
        + re.escape(name)
        + r"\s*\([^)]*\)\s*\{"
    )
    match = re.search(pattern, UI)
    assert match, f"Missing production function: {name}"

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

    raise AssertionError(f"Unterminated production function: {name}")


@pytest.fixture(scope="module")
def chained_results():
    names = (
        "qobuzAlbumTrackPayload",
        "buildTrackPayload",
        "_playArtistTopTrack",
        "qobuzPlayAlbumTracks",
        "_isLocalArtistNavigationStatus",
        "_updateNowPlayingArtistLink",
        "_updateNowPlayingLinks",
        "_updatePlayerBarLinks",
    )

    functions = "\n\n".join(
        function_source(name) for name in names
    )

    setup = r"""
const events = [];
const queues = [];
const results = {};
const trackMap = {};

const SROVA_STANDBY_ART = "standby";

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
    id: "7777",
    source: "qobuz",
    artist: "Artist Page",
    cover: "artist-cover"
};

var currentViewEndpoint = "qobuz:artist:7777";

function streamingTrackArtworkUrl(t, fallback) {
    return t.cover || t.artwork_url || fallback || "";
}

function requireOnlineSource() {
    return true;
}

function clearRadioIdleStandbyTimer() {}

function resetTidalInfinitePlayGuard() {}

function _setPlaybackSource(type, id, title) {
    events.push(["playback-source", type, id]);
}

function postTidalQueueReplace(payload) {
    queues.push(payload);

    return {
        then: function(callback) {
            if (typeof callback === "function") {
                callback();
            }
            return this;
        },
        catch: function() {
            return this;
        }
    };
}

function loadArtistPage(id) {
    events.push(["tidal-artist", id]);
}

function loadQobuzArtistDetail(id) {
    events.push(["qobuz-artist", id]);
}

function closeNowPlaying() {}

function loadTrackList() {}

function openLocalArtistFromPlayerBar() {}
"""

    scenarios = r"""
const catalogTrack = {
    id: "qobuz:202",
    provider_track_id: "202",
    source: "qobuz",
    title: "Example Recording",
    artist: "Track Performer",
    artist_id: "8801",
    artwork_url: "track-cover",
    duration: 180
};

const album = {
    album_id: "album-22",
    title: "Example Album",
    artist: "Different Album Artist",
    artist_id: "9900",
    artwork_url: "album-cover"
};

// First production transformation: catalog -> normalized track.
const normalized =
    qobuzAlbumTrackPayload(catalogTrack, album);

results.normalized_artist_id_preserved =
    String(normalized.artist_id || "") === "8801";

results.performer_name_preserved =
    normalized.artist === "Track Performer";

results.provider_track_identity_preserved =
    normalized.id === "qobuz:202" &&
    normalized.source === "qobuz" &&
    normalized.provider_track_id === "202";

results.different_album_artist_not_substituted =
    normalized.artist !== album.artist;

// Direct W14 builder control, without normalization.
const direct =
    buildTrackPayload(catalogTrack, "artist-cover");

results.direct_builder_id_preserved =
    String(direct.artist_id || "") === "8801";

// Real Qobuz artist-page playback queue construction.
_playArtistTopTrack(
    normalized,
    0,
    [normalized],
    "Artist Page",
    "artist-cover"
);

const artistQueue =
    queues.length >= 1 ? queues[0] : {};

const artistQueued =
    Array.isArray(artistQueue.tracks)
        ? artistQueue.tracks[0]
        : {};

results.artist_queue_artist_id_preserved =
    String(artistQueued.artist_id || "") === "8801";

results.artist_queue_provider_preserved =
    artistQueue.context_type === "artist" &&
    artistQueued.id === "qobuz:202" &&
    artistQueued.source === "qobuz";

results.artist_queue_performer_name_preserved =
    artistQueued.artist === "Track Performer";

// Simulates status fields from the produced queue metadata.
// Does not claim to execute the backend HTTP handlers.
const artistStatus = {
    source: artistQueued.source || "",
    artist: artistQueued.artist || "",
    artist_id: artistQueued.artist_id || "",
    cover: artistQueued.cover || ""
};

_updatePlayerBarLinks(artistStatus);
_updateNowPlayingLinks(artistStatus);

const fromQueueClickable =
    typeof playerArtist.onclick === "function" &&
    typeof nowPlayingArtist.onclick === "function";

events.length = 0;

if (typeof playerArtist.onclick === "function") {
    playerArtist.onclick();
}

if (typeof nowPlayingArtist.onclick === "function") {
    nowPlayingArtist.onclick();
}

results.artist_queue_navigation_active =
    fromQueueClickable &&
    events.filter(
        e => e[0] === "qobuz-artist" &&
             e[1] === "8801"
    ).length === 2;

results.missing_artist_queue_no_navigation =
    String(artistQueued.artist_id || "") !== "" ||
    (
        !fromQueueClickable &&
        !events.some(e => e[0] === "qobuz-artist")
    );

// Real Qobuz album playback queue construction.
qobuzPlayAlbumTracks(
    [catalogTrack],
    0,
    album
);

const albumQueue =
    queues.length >= 2 ? queues[1] : {};

const albumQueued =
    Array.isArray(albumQueue.tracks)
        ? albumQueue.tracks[0]
        : {};

results.album_queue_artist_id_preserved =
    String(albumQueued.artist_id || "") === "8801";

results.album_queue_contract_preserved =
    albumQueue.context_type === "album" &&
    albumQueued.id === "qobuz:202" &&
    albumQueued.source === "qobuz";

// Existing W14 navigation must still dispatch correctly
// when an unnormalized Qobuz status has a valid artist ID.
events.length = 0;

const validQobuzStatus = {
    source: "qobuz",
    artist: "Track Performer",
    artist_id: "8801",
    cover: "track-cover"
};

_updatePlayerBarLinks(validQobuzStatus);
_updateNowPlayingLinks(validQobuzStatus);

if (typeof playerArtist.onclick === "function") {
    playerArtist.onclick();
}

if (typeof nowPlayingArtist.onclick === "function") {
    nowPlayingArtist.onclick();
}

results.qobuz_navigation_dispatch_with_valid_id =
    events.filter(
        e => e[0] === "qobuz-artist" &&
             e[1] === "8801"
    ).length === 2;

// TIDAL must never dispatch via Qobuz navigation.
events.length = 0;

const validTidalStatus = {
    source: "tidal",
    artist: "TIDAL Performer",
    artist_id: "tidal-101"
};

_updatePlayerBarLinks(validTidalStatus);
_updateNowPlayingLinks(validTidalStatus);

if (typeof playerArtist.onclick === "function") {
    playerArtist.onclick();
}

if (typeof nowPlayingArtist.onclick === "function") {
    nowPlayingArtist.onclick();
}

results.tidal_navigation_isolated =
    events.filter(
        e => e[0] === "tidal-artist" &&
             e[1] === "tidal-101"
    ).length === 2 &&
    !events.some(e => e[0] === "qobuz-artist");

// Missing track ID must not borrow the album artist ID.
const missingTrack =
    qobuzAlbumTrackPayload({
        id: "qobuz:303",
        provider_track_id: "303",
        artist: "Unknown Performer",
        artist_id: ""
    }, album);

results.missing_artist_no_album_substitution =
    String(missingTrack.artist_id || "") === "";

_updatePlayerBarLinks({
    source: "qobuz",
    artist: "Unknown Performer",
    artist_id: ""
});

_updateNowPlayingLinks({
    source: "qobuz",
    artist: "Unknown Performer",
    artist_id: ""
});

results.missing_id_clears_handlers =
    playerArtist.onclick === null &&
    nowPlayingArtist.onclick === null;

process.stdout.write(JSON.stringify(results));
"""

    result = subprocess.run(
        ["node", "-e", setup + "\n\n" + functions + "\n\n" + scenarios],
        cwd=ROOT,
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
        "normalized_artist_id_preserved",
        "artist_queue_artist_id_preserved",
        "artist_queue_navigation_active",
        "album_queue_artist_id_preserved",
    ],
)
def test_w14_corrective_chained_identity(scenario, chained_results):
    assert chained_results[scenario] is True, scenario


@pytest.mark.parametrize(
    "scenario",
    [
        "performer_name_preserved",
        "provider_track_identity_preserved",
        "different_album_artist_not_substituted",
        "direct_builder_id_preserved",
        "artist_queue_provider_preserved",
        "artist_queue_performer_name_preserved",
        "missing_artist_queue_no_navigation",
        "album_queue_contract_preserved",
        "qobuz_navigation_dispatch_with_valid_id",
        "tidal_navigation_isolated",
        "missing_artist_no_album_substitution",
        "missing_id_clears_handlers",
    ],
)
def test_w14_corrective_controls(scenario, chained_results):
    assert chained_results[scenario] is True, scenario
