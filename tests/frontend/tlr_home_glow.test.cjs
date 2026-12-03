"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.resolve(__dirname, "../..");
const css = fs.readFileSync(
    path.join(root, "src/ui_web/tlr.css"), "utf8"
);
const js = fs.readFileSync(
    path.join(root, "src/ui_web/tlr.js"), "utf8"
);

function rule(selector) {
    const start = css.indexOf(selector);

    assert.notEqual(start, -1, "Expected selector missing");
    assert.equal(
        css.indexOf(selector, start + selector.length),
        -1,
        "Selector must not be duplicated"
    );

    const open = css.indexOf("{", start);
    const close = css.indexOf("}", open);

    assert.ok(open >= 0 && close > open);

    return css.slice(open + 1, close).trim();
}

const upperTLR =
    "body.tlrViewing > header::before,\n" +
    "body.tlrPlaybackOrigin > header::before";

const lowerTLR =
    "body.tlrViewing #playerBar:not(.hidden),\n" +
    "body.tlrPlaybackOrigin #playerBar:not(.hidden)";

test("upper leather band shares the accepted TLR declaration", () => {
    const declaration = rule(upperTLR);

    assert.match(
        declaration,
        /border-bottom-color:\s*rgba\(201,168,76,\.46\)/
    );

    assert.match(
        declaration,
        /0 4px 30px var\(--tlr-glow-gold\)/
    );

    assert.match(
        declaration,
        /0 4px 86px var\(--tlr-glow-gold\)/
    );
});

test("lower leather band shares the accepted TLR declaration", () => {
    const declaration = rule(lowerTLR);

    assert.match(
        declaration,
        /border-top-color:\s*rgba\(201,168,76,\.46\)/
    );

    assert.match(
        declaration,
        /0 -4px 30px var\(--tlr-glow-gold\)/
    );

    assert.match(
        declaration,
        /0 -4px 86px var\(--tlr-glow-gold\)/
    );
});

test("the established gold variable remains unchanged", () => {
    assert.match(
        css,
        /--tlr-glow-gold:\s*rgba\(201,\s*168,\s*76,\s*0\.24\)/
    );
});

test("existing artwork glow selectors remain present", () => {
    assert.match(
        css,
        /body\.tlrPlaybackOrigin #playerBar:not\(\.hidden\) #playerArt/
    );

    assert.match(
        css,
        /body\.tlrPlaybackOrigin #srovaGateway #srovaGatewayLogo/
    );
});

function classList() {
    const values = new Set();

    return {
        toggle(name, enabled) {
            if (enabled) values.add(name);
            else values.delete(name);
        },
        contains(name) {
            return values.has(name);
        }
    };
}

const body = {classList: classList()};

const browser = {
    document: {
        readyState: "loading",
        body,
        addEventListener() {}
    }
};

browser.window = browser;

vm.runInNewContext(
    js,
    {window: browser},
    {filename: "tlr.js"}
);

const api = browser.tlrTest;
const state = api.getState();

state.view = {style: {display: "none"}};

function owner(phase, source) {
    state.visualTransportKnown = true;

    state.transport = {
        playback_origin: "time_machine",
        tm_active: true,
        playback_generation: 42,
        phase,
        source
    };

    api.syncVisualState();

    return body.classList.contains("tlrPlaybackOrigin");
}

for (const source of ["tidal", "qobuz", "local"]) {
    test(source + " TLR ownership enables Homepage glow", () => {
        assert.equal(owner("playing", source), true);
        assert.equal(
            body.classList.contains("tlrViewing"),
            false
        );
    });

    test(source + " TLR Pause and Resume retain glow", () => {
        assert.equal(owner("paused", source), true);
        assert.equal(owner("playing", source), true);
    });
}

test("ordinary playback removes Homepage glow", () => {
    owner("playing", "tidal");

    state.transport = {
        playback_origin: "normal",
        tm_active: false,
        phase: "playing"
    };

    api.syncVisualState();

    assert.equal(
        body.classList.contains("tlrPlaybackOrigin"),
        false
    );
});

test("TLR Stop removes Homepage glow", () => {
    owner("playing", "qobuz");

    state.transport = {
        playback_origin: "idle",
        tm_active: false,
        phase: "inactive"
    };

    api.syncVisualState();

    assert.equal(
        body.classList.contains("tlrPlaybackOrigin"),
        false
    );
});

test("stale authoritative state fails closed", () => {
    owner("playing", "local");

    state.visualTransportKnown = false;
    api.syncVisualState();

    assert.equal(
        body.classList.contains("tlrPlaybackOrigin"),
        false
    );
});

test("TLR collection membership cannot enable glow", () => {
    state.visualTransportKnown = true;

    state.transport = {
        playback_origin: "normal",
        tm_active: false,
        collection_member: true
    };

    api.syncVisualState();

    assert.equal(
        body.classList.contains("tlrPlaybackOrigin"),
        false
    );
});
