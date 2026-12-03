"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "..", "..");
const js = fs.readFileSync(
    path.join(root, "src/ui_web/tlr.js"), "utf8"
);
const css = fs.readFileSync(
    path.join(root, "src/ui_web/tlr.css"), "utf8"
);
const ui = fs.readFileSync(
    path.join(root, "src/ui_web/ui.js"), "utf8"
);

test("cinematic TLR machinery is absent", () => {
    for (const obsolete of [
        "tlrDissolve", "tlrEntryDeparture",
        "captureTLRDeparture", "revealTLRDestination",
        "cancelTLRDissolve", "tlrVisOutgoing",
        "maskSize", "webkitMaskSize",
        "radial-gradient(", ".animate("
    ]) {
        assert.equal(js.includes(obsolete), false, obsolete);
    }
    assert.equal(css.includes("tlrVisOutgoing"), false);
});

test("synchronous TLR navigation and Queue route remain", () => {
    assert.match(js, /function showListeningRoom\(\)/);
    assert.match(js, /global\.showQueue\(\);/);
    assert.match(js, /global\.showView\("tlr"\);/);
    assert.match(
        js,
        /originalShowView\(name === "tlr" \? "queue" : name\)/
    );
    assert.match(js, /global\.currentSrovaView = "tlr"/);
    assert.match(js, /syncNavigation\(\);/);
});

test("shared player-bar ownership guards remain", () => {
    assert.match(js, /state\.visualTransportKnown/);
    assert.match(js, /isTMOwner\(state\.transport\)/);
    assert.match(
        js,
        /if \(retainBar\) \{ sharedBar\.classList\.remove\("hidden"\); \}/
    );
    assert.match(ui, /function showView\(name\)/);
    assert.match(ui, /playerBar\.classList\.add\("hidden"\)/);
});

test("Gold presentation and capacity feedback remain", () => {
    assert.match(
        css,
        /--tlr-glow-gold:\s*rgba\(201,\s*168,\s*76,\s*0\.24\)/
    );
    assert.match(
        css,
        /\.tlrMeterKept\s*\{[^}]*transition:\s*width\s*\.15s/
    );
    assert.match(css, /body\.tlrPlaybackOrigin/);
    assert.match(css, /\.tlrStickyHeader/);
});
