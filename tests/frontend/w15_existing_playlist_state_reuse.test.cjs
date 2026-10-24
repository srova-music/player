"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const source = fs.readFileSync(
    path.join(root, "src/ui_web/ui.js"), "utf8"
);
const css = fs.readFileSync(
    path.join(root, "src/ui_web/srova.css"), "utf8"
);

test("uses existing Playlists state renderer", () => {
    assert.match(
        source,
        /function renderPlaylistsState\(target, mode, message\)/
    );
    assert.match(source, /state\.className = "playlistsState"/);
    assert.match(source, /mark\.className = "playlistsStateMark"/);
    assert.match(source, /core\.className = "playlistsStateCore"/);
    assert.match(css, /\.playlistsState\[data-state="loading"\]/);
    assert.match(css, /\.playlistsState\[data-state="empty"\]/);
    assert.match(css, /\.playlistsState\[data-state="error"\]/);
});

test("all standalone library statuses reuse that renderer", () => {
    assert.doesNotMatch(source, /libraryLoading/);
    const calls = source.match(
        /renderPlaylistsState\((?:grid|container),/g
    ) || [];
    assert.equal(calls.length, 14);
    for (const state of ["loading", "empty", "error"]) {
        assert.match(
            source,
            new RegExp(
                'renderPlaylistsState\\((?:grid|container), "' +
                state + '"'
            )
        );
    }
});

test("empty Play Queue retains toolbar and uses static empty state", () => {
    const queueAnchor = source.indexOf("queueView.appendChild(bar);");
    assert.ok(queueAnchor >= 0);

    const start = source.indexOf(
        "if (tracks.length === 0) {",
        queueAnchor
    );
    assert.ok(start >= 0);
    assert.ok(start - queueAnchor < 100);
    const block = source.slice(start, start + 260);
    assert.match(
        block,
        /renderPlaylistsState\(\s*empty,\s*"empty",\s*"Queue is empty\."/
    );
    assert.ok(
        source.indexOf("queueView.appendChild(bar)") < start
    );
});
