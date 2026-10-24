"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.resolve(__dirname, "../..");

const source = fs.readFileSync(
    path.join(root, "src/ui_web/ui.js"), "utf8"
);

const css = fs.readFileSync(
    path.join(root, "src/ui_web/srova.css"), "utf8"
);

function section(start, end) {
    const a = source.indexOf(start);
    assert.ok(a >= 0, `Missing ${start}`);

    const b = source.indexOf(end, a + start.length);
    assert.ok(b > a, `Missing ${end}`);

    return source.slice(a, b);
}

const tidal = section(
    "function renderSongsList(container, items) {",
    "\n\n// --- My Playlists ---"
);

const qobuz = section(
    "function renderQobuzSavedTracksList(",
    "\nfunction showQobuzMyTracks("
);

function element(tag) {
    return {
        tag,
        className: "",
        innerHTML: "",
        children: [],
        attributes: {},

        appendChild(child) {
            this.children.push(child);
            return child;
        },

        setAttribute(name, value) {
            this.attributes[name] = value;
        }
    };
}

function fixture() {
    const calls = {
        tidal: [],
        qobuz: [],
        direct: []
    };

    const container = element("div");

    const context = {
        document: {
            createElement: element
        },
        formatTime: () => "03:00",
        applyArtworkViewModeClass: () => {},
        renderPlaylistsState: () => {
            throw new Error("Unexpected empty state");
        },
        qobuzLibraryQualityDataValue: () => "cd",

        handleItemClick: (...args) => {
            calls.direct.push(args);
        },

        showTidalTrackArtworkMenu: (...args) => {
            calls.tidal.push(args);
        },

        showQobuzTrackArtworkMenu: (...args) => {
            calls.qobuz.push(args);
        }
    };

    vm.createContext(context);
    vm.runInContext(tidal + "\n" + qobuz, context);

    return {context, container, calls};
}

test("TIDAL saved track opens menu without direct play", () => {
    const f = fixture();

    const item = {
        id: "123",
        name: "TIDAL Test",
        sub_title: "Artist",
        image_url: "",
        duration: 180
    };

    f.context.renderSongsList(f.container, [item]);

    const row = f.container.children[0].children[0];
    const event = {type: "click"};

    row.onclick(event);

    assert.equal(f.calls.tidal.length, 1);
    assert.strictEqual(f.calls.tidal[0][0], row);
    assert.strictEqual(f.calls.tidal[0][1], item);
    assert.strictEqual(f.calls.tidal[0][2], event);

    assert.equal(f.calls.direct.length, 0);
    assert.equal(f.calls.qobuz.length, 0);
});

test("Qobuz saved track retains its menu route", () => {
    const f = fixture();

    const item = {
        id: "qobuz:321",
        name: "Qobuz Test",
        sub_title: "Artist",
        image_url: "",
        duration: 180
    };

    f.context.renderQobuzSavedTracksList(
        f.container, [item]
    );

    const row = f.container.children[0].children[0];
    const event = {type: "click"};

    row.onclick(event);

    assert.equal(f.calls.qobuz.length, 1);
    assert.strictEqual(f.calls.qobuz[0][0], row);
    assert.strictEqual(f.calls.qobuz[0][1], item);
    assert.strictEqual(f.calls.qobuz[0][2], event);

    assert.equal(f.calls.tidal.length, 0);
    assert.equal(f.calls.direct.length, 0);
});

test("touch styles target shared saved-track rows", () => {
    const match = css.match(
        /#mySongsGrid \.tidalSongList \.librarySongRow,\s*#mySongsGrid \.tidalSongList \.librarySongRow \*\s*\{([^}]+)\}/
    );

    assert.ok(match);

    for (const rule of [
        "-webkit-tap-highlight-color: transparent",
        "-webkit-touch-callout: none",
        "-webkit-user-select: none",
        "user-select: none"
    ]) {
        assert.ok(match[1].includes(rule), rule);
    }

    assert.match(
        tidal,
        /showTidalTrackArtworkMenu\(row, it, e(?:,\s*true)?\)/
    );

    assert.doesNotMatch(
        tidal,
        /handleItemClick\(it, "mysongs"\)/
    );
});
