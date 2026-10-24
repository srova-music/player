"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const source = fs.readFileSync(
    path.resolve(__dirname, "../../src/ui_web/ui.js"),
    "utf8"
);

function region(start, end) {
    const a = source.indexOf(start);
    assert.ok(a >= 0, `Missing ${start}`);
    const b = source.indexOf(end, a + start.length);
    assert.ok(b > a, `Missing ${end}`);
    return source.slice(a, b);
}

test("search empty results reuse existing emblem", () => {
    const section = region(
        "function renderSearchResults(",
        "function renderSearchTrack("
    );
    assert.match(
        section,
        /renderPlaylistsState\(\s*searchResults,\s*"empty",\s*"No results found\."/
    );
    assert.doesNotMatch(section, /searchLoading/);
});

test("queue load failure uses error presentation", () => {
    assert.match(
        source,
        /renderPlaylistsState\(\s*queueView,\s*"error",\s*"Could not load queue\."/
    );
    assert.doesNotMatch(
        source,
        /class="queueEmpty">Could not load queue/
    );
});

test("playlist and album empty content reuses emblem", () => {
    assert.match(
        source,
        /renderPlaylistsState\(\s*trackList,\s*"error",\s*"Could not load playlist\."/
    );
    const emptyCalls = source.match(
        /renderPlaylistsState\(\s*trackList,\s*"empty",\s*"No tracks found\."/g
    ) || [];
    assert.equal(emptyCalls.length, 3);
    assert.match(source, /renderQobuzAlbumActions\(\[\], album\)/);
});

test("album track errors remain distinct from empty results", () => {
    assert.match(
        source,
        /tracksUnavailable\s*\?\s*"error"\s*:\s*"empty"/
    );
    assert.match(
        source,
        /tracksUnavailable\s*\?\s*"Could not load tracks\."\s*:\s*"No tracks found\."/
    );
});
