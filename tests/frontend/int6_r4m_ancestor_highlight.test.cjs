"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");

const css = fs.readFileSync(
    path.join(root, "src/ui_web/srova.css"),
    "utf8"
);

const js = fs.readFileSync(
    path.join(root, "src/ui_web/ui.js"),
    "utf8"
);

test("saved-track ancestor suppresses native highlight", () => {
    const rules = [...css.matchAll(
        /#mySongsGrid > \.tidalSongList \{([^}]+)\}/g
    )];

    assert.equal(rules.length, 1);

    const body = rules[0][1];

    for (const expected of [
        "cursor: default !important",
        "-webkit-tap-highlight-color: transparent !important",
        "-webkit-touch-callout: none !important",
        "-webkit-user-select: none !important",
        "user-select: none !important"
    ]) {
        assert.ok(body.includes(expected), expected);
    }

    assert.match(
        css,
        /#mySongsGrid \.tidalSongList \.librarySongRow,\s*#mySongsGrid \.tidalSongList \.librarySongRow \*/
    );

    assert.match(
        js,
        /showTidalTrackArtworkMenu\(row, it, e(?:,\s*true)?\)/
    );

    assert.match(
        js,
        /showQobuzTrackArtworkMenu\(\s*row,\s*item,\s*e\s*\)/
    );
});
