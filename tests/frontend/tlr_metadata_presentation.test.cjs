// TLR presentation regression: isolated Node VM, no backend or runtime.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const file = path.resolve(__dirname, "../../src/ui_web/tlr.js");
const browser = {
    document: {
        readyState: "loading",
        addEventListener() {}
    }
};
browser.window = browser;

vm.runInNewContext(fs.readFileSync(file, "utf8"), {
    window: browser
}, {filename: "tlr.js"});

const api = browser.tlrTest;

function recording(source, id, metadata) {
    return {
        source,
        recording_id: id,
        entry_id: "test:" + id,
        metadata
    };
}

test("Qobuz object-valued artist and album", () => {
    const entry = recording("qobuz", "qobuz:101", {
        title: "Recorded Title",
        artist: {name: "Recorded Artist"},
        album: {title: "Recorded Album"},
        quality: {unexpected: "opaque"}
    });
    assert.equal(api.entryTitle(entry), "Recorded Title");
    assert.equal(api.entryArtist(entry), "Recorded Artist");
    assert.equal(api.entryAlbum(entry), "Recorded Album");
    assert.equal(api.quality(entry), "");
});

test("Qobuz artist arrays and documented title fields", () => {
    const entry = recording("qobuz", "qobuz:102", {
        title: {title: "Nested Title"},
        artists: [{name: "Artist One"}, {name: "Artist Two"}],
        album: {title: "Nested Album"}
    });
    assert.equal(api.entryTitle(entry), "Nested Title");
    assert.equal(api.entryArtist(entry), "Artist One, Artist Two");
    assert.equal(api.entryAlbum(entry), "Nested Album");
});

test("unsupported metadata objects never render as raw objects", () => {
    const entry = recording("qobuz", "qobuz:103", {
        title: {unexpected: "unknown"},
        artist: {unexpected: "unknown"},
        album: {unexpected: "unknown"}
    });
    assert.equal(api.entryTitle(entry), "qobuz:103");
    assert.equal(api.entryArtist(entry), "");
    assert.equal(api.entryAlbum(entry), "");
    assert.equal(
        api.entryTitle(entry).includes("[object Object]"),
        false
    );
});

test("Local and TIDAL plain-string metadata remains readable", () => {
    for (const source of ["local", "tidal"]) {
        const entry = recording(source, source + ":1", {
            title: "Original Title",
            artist: "Original Artist",
            album: "Original Album",
            quality: "CD"
        });
        assert.equal(api.entryTitle(entry), "Original Title");
        assert.equal(api.entryArtist(entry), "Original Artist");
        assert.equal(api.entryAlbum(entry), "Original Album");
        assert.equal(api.quality(entry), "CD");
    }
});

test("Find matches normalized Qobuz display metadata", () => {
    const state = api.getState();
    const entry = recording("qobuz", "qobuz:104", {
        title: "Track",
        artist: {name: "Actual Performer"},
        album: {title: "Actual Collection"}
    });
    state.collection = {entries: [entry]};
    state.find = "performer";
    assert.equal(api.matchList().length, 1);
    state.find = "collection";
    assert.equal(api.matchList().length, 1);
    state.find = "[object object]";
    assert.equal(api.matchList().length, 0);
});

test("track payload retains original Qobuz object fields", () => {
    const original = {
        id: "qobuz:105",
        source: "qobuz",
        title: "Unmodified",
        artist: {name: "Original"},
        album: {title: "Original Album"}
    };
    const payload = api.trackPayload(original);
    assert.equal(payload.track_id, "qobuz:105");
    assert.equal(payload.metadata.provider_track_id, "105");
    assert.equal(payload.metadata.artist.name, "Original");
    assert.equal(payload.metadata.album.title, "Original Album");
});
