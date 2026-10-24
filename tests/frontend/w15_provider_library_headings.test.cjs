"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
    path.resolve(__dirname, "../../src/ui_web/ui.js"),
    "utf8"
);

function section(start, end) {
    const first = source.indexOf(start);
    assert.ok(first >= 0, `Missing ${start}`);
    const last = source.indexOf(end, first + start.length);
    assert.ok(last > first, `Missing ${end}`);
    return source.slice(first, last);
}

const helper = section(
    "function syncStreamingLibraryHeadings()",
    "function showView(name)"
);

test("headings follow the selected provider", () => {
    const albums = { textContent: "" };
    const songs = { textContent: "" };

    const context = {
        currentStreamingProvider: "tidal",
        myAlbumsView: {
            querySelector: () => albums
        },
        mySongsView: {
            querySelector: () => songs
        }
    };

    vm.runInNewContext(helper, context);

    const cases = [
        ["tidal", "TIDAL My Albums", "TIDAL My Songs"],
        ["qobuz", "Qobuz My Albums", "Qobuz My Tracks"],
        ["tidal", "TIDAL My Albums", "TIDAL My Songs"],
        ["qobuz", "Qobuz My Albums", "Qobuz My Tracks"]
    ];

    for (const [provider, album, song] of cases) {
        context.currentStreamingProvider = provider;
        context.syncStreamingLibraryHeadings();
        assert.equal(albums.textContent, album);
        assert.equal(songs.textContent, song);
    }
});

test("shared library views synchronize their headings", () => {
    const view = section(
        "function showView(name)",
        "function sync"
    );

    assert.match(
        view,
        /name === "myalbums" \|\| name === "mysongs"/
    );
    assert.match(
        view,
        /syncStreamingLibraryHeadings\(\)/
    );
});

test("TIDAL entrypoints set identity before opening views", () => {
    const albums = section(
        "function showMyAlbums()",
        "function renderQobuzSavedTracksList("
    );

    const songs = section(
        "function showMySongs()",
        "function renderLibraryGrid("
    );

    assert.match(
        albums,
        /setCurrentStreamingProvider\("tidal"\);\s*showView\("myalbums"\)/
    );

    assert.ok(
        songs.indexOf('setCurrentStreamingProvider("tidal")') <
        songs.indexOf('showView("mysongs")')
    );

    assert.match(songs, /"TIDAL My Songs"/);
});

test("Qobuz retains provider-specific entry headings", () => {
    const albums = section(
        "function showQobuzMyAlbums()",
        "function showMyAlbums()"
    );

    const tracks = section(
        "function showQobuzMyTracks()",
        "function showMySongs()"
    );

    assert.match(albums, /"Qobuz My Albums"/);
    assert.match(tracks, /"Qobuz My Tracks"/);
    assert.match(albums, /setCurrentStreamingProvider\(/);
    assert.match(tracks, /setCurrentStreamingProvider\(/);
});
