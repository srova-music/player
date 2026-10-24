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

function extract(begin, end) {
    const start = source.indexOf(begin);
    assert.ok(start >= 0, `Missing ${begin}`);

    const finish = source.indexOf(
        end, start + begin.length
    );
    assert.ok(finish > start, `Missing ${end}`);

    return source.slice(start, finish);
}

const renderer = extract(
    "function renderPlaylistsState(",
    "function playlistsProviderAvailability("
);

const statusHelper = extract(
    "function setLocalMusicStatus(",
    "function searchLocalMusic("
);

const loader = extract(
    "function loadLocalMusicBrowse(",
    "function renderLocalMusicStats("
);

const originalBrowseRenderer = extract(
    "function renderLocalMusicBrowse(",
    "function localMusicSection("
);

function element(tag) {
    let html = "";
    const node = {
        tag,
        className: "",
        textContent: "",
        children: [],
        attributes: {},
        setAttribute(name, value) {
            this.attributes[name] = String(value);
        },
        appendChild(child) {
            this.children.push(child);
            return child;
        }
    };

    Object.defineProperty(node, "innerHTML", {
        get() {
            return html;
        },
        set(value) {
            html = String(value);
            node.children.length = 0;
        }
    });

    return node;
}

function harness(options = {}) {
    const browse = element("div");
    const status = element("div");
    const fetched = [];
    const rendered = [];

    let request = null;
    let maintenanceCalls = 0;
    let maintenance = !!options.maintenance;

    const context = {
        Promise,
        document: {
            createElement: element,
            getElementById(id) {
                if (id === "localMusicBrowse") {
                    return browse;
                }
                if (id === "localMusicStatus") {
                    return status;
                }
                return null;
            }
        },
        localMusicAlbumSort: "latest",
        setLocalMusicSortControlsVisible() {},
        setLocalMusicSourceBackMode() {},
        isLocalLibraryMaintenance() {
            return maintenance;
        },
        renderLocalMusicMaintenanceLockout() {
            maintenanceCalls++;
        },
        renderLocalMusicBrowse(data) {
            rendered.push(data);
            browse.innerHTML = "rendered-albums";
        },
        fetch(url) {
            fetched.push(url);
            return new Promise((resolve, reject) => {
                request = { resolve, reject };
            });
        }
    };

    vm.runInNewContext(
        renderer + "\n" +
        statusHelper + "\n" +
        loader,
        context
    );

    return {
        context,
        browse,
        status,
        fetched,
        rendered,
        request: () => request,
        maintenanceCalls: () => maintenanceCalls,
        setMaintenance: value => {
            maintenance = !!value;
        }
    };
}

function stateOf(container) {
    assert.equal(container.children.length, 1);
    const state = container.children[0];
    assert.equal(state.className, "playlistsState");
    return state;
}

async function settlePromiseChain() {
    await new Promise(resolve => setImmediate(resolve));
}

test("browse loading uses existing SROVA Playlists emblem", () => {
    const h = harness();

    h.context.loadLocalMusicBrowse();

    assert.equal(h.status.textContent, "");
    assert.equal(
        h.fetched[0],
        "/api/local/library/albums?limit=500&sort=latest"
    );

    const state = stateOf(h.browse);

    assert.equal(state.attributes["data-state"], "loading");
    assert.equal(state.attributes.role, "status");
    assert.equal(state.attributes["aria-busy"], "true");
    assert.equal(state.attributes["aria-live"], "polite");
    assert.equal(state.children.length, 2);

    const mark = state.children[0];
    assert.equal(mark.className, "playlistsStateMark");
    assert.equal(mark.attributes["aria-hidden"], "true");

    const core = mark.children[0];
    assert.equal(core.className, "playlistsStateCore");
    assert.equal(core.children.length, 5);

    assert.equal(
        state.children[1].textContent,
        "Loading music library..."
    );
});

test("successful album response clears loading and renders albums", async () => {
    const h = harness();

    h.context.loadLocalMusicBrowse();

    h.request().resolve({
        json: async () => ({
            albums: [{ album: "Example album" }]
        })
    });

    await settlePromiseChain();

    assert.equal(h.rendered.length, 1);
    assert.equal(h.rendered[0].albums.length, 1);
    assert.equal(h.status.textContent, "");
    assert.equal(h.browse.innerHTML, "rendered-albums");
    assert.equal(h.browse.children.length, 0);
});

test("failed album response replaces loading with semantic error", async () => {
    const h = harness();

    h.context.loadLocalMusicBrowse();
    h.request().reject(new Error("Simulated network failure"));

    await settlePromiseChain();

    assert.equal(h.status.textContent, "");
    assert.equal(h.rendered.length, 0);

    const state = stateOf(h.browse);
    assert.equal(state.attributes["data-state"], "error");
    assert.equal(state.attributes.role, "alert");
    assert.equal(state.attributes["aria-busy"], "false");
    assert.equal(state.attributes["aria-live"], "assertive");
    assert.equal(
        state.children[1].textContent,
        "Could not load My Music."
    );
});

test("maintenance lockout bypasses normal library loading", () => {
    const h = harness({ maintenance: true });

    h.context.loadLocalMusicBrowse();

    assert.equal(h.maintenanceCalls(), 1);
    assert.equal(h.fetched.length, 0);
    assert.equal(h.browse.children.length, 0);
});

test("empty-library renderer and unrelated status paths stay intact", () => {
    assert.match(
        originalBrowseRenderer,
        /Run a local library scan to populate My Music\./
    );
    assert.match(
        originalBrowseRenderer,
        /if \(!albums\.length\)/
    );
    assert.match(
        source,
        /setLocalMusicStatus\("Searching local library\.\.\."\)/
    );
    assert.match(
        source,
        /setLocalMusicStatus\("Rebuilding local library\.\.\."\)/
    );
    assert.match(
        source,
        /setLocalMusicStatus\("Loading artist\.\.\."\)/
    );
    assert.match(
        source,
        /setLocalMusicStatus\("Loading album\.\.\."\)/
    );
});
