"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../src/ui_web/tlr.js"), "utf8");
let move = 0, owner = null, player = null;
const browser = {
    innerHeight: 800,
    document: {
        readyState: "loading", body: {}, documentElement: {},
        addEventListener() {},
        getElementById(id) { return id === "playerBar" ? player : null; }
    },
    getComputedStyle(el) {
        return {overflowY: el.overflowY || "visible", top: el.stickyRule};
    },
    getSrovaBestScrollContainer() { return owner; },
    getSrovaElementScrollTop(el) { return el.scrollTop; },
    setSrovaElementScrollTop(el, value) { el.scrollTop = value; },
    scrollBy(x, dy) { move += dy; }
};
browser.window = browser;
vm.runInNewContext(source, {window: browser}, {filename: "tlr.js"});
const api = browser.tlrTest, state = api.getState();
const entry = (id, title = id, kept = false) => ({
    entry_id: id, recording_id: id, source: "tidal",
    metadata: {title, artist: "Artist", album: "Album"}, kept
});
test("new admission and existing reposition are recognized, removal and first load are not", () => {
    assert.equal(api.isPromotedHead(null, [entry("a")]), false);
    assert.equal(api.isPromotedHead([entry("a")], [entry("a")]), false);
    assert.equal(api.isPromotedHead([entry("a"), entry("b")],
        [entry("c"), entry("a"), entry("b")]), true);
    assert.equal(api.isPromotedHead([entry("a"), entry("b"), entry("c")],
        [entry("c"), entry("a"), entry("b")]), true);
    assert.equal(api.isPromotedHead([entry("a"), entry("b")],
        [entry("b")]), false);
});
test("initial render, unrelated Keep edit and active Find exclusion do not scroll", () => {
    state.collection = {entries: [entry("c", "Golden Morning", true), entry("a")]};
    state.find = "";
    state.hasRenderedVisibleList = false;
    assert.equal(api.shouldRevealLatest(true, true), false);
    state.hasRenderedVisibleList = true;
    assert.equal(api.shouldRevealLatest(true, false), false);
    assert.equal(api.shouldRevealLatest(false, true), false);
    state.find = "no match";
    assert.equal(api.shouldRevealLatest(true, true), false);
    assert.equal(state.find, "no match");
    state.find = "golden";
    assert.equal(api.shouldRevealLatest(true, true), true);
    assert.equal(state.collection.entries[0].kept, true);
    state.find = "";
});
function setup(height, stickyBottom, rowTop, nested = null, playerTop = null,
        stickyTop = null, stickyRule = null) {
    move = 0; browser.innerHeight = height;
    player = playerTop === null ? null : {
        classList: {contains() { return false; }},
        getBoundingClientRect() { return {top: playerTop}; }
    };
    const row = {isConnected: true, getBoundingClientRect() { return {top: rowTop}; }};
    const header = {stickyRule, getBoundingClientRect() {
        return {bottom: stickyBottom, top: stickyTop};
    }};
    const view = {
        style: {display: "block"}, nodeType: 1,
        contains(el) { return el === row; },
        querySelector() { return header; },
        overflowY: "visible", scrollHeight: 3000, clientHeight: height, scrollTop: 0
    };
    state.view = view; owner = nested || view;
    return {row, view};
}
for (const [label, width, height, bottom, top] of [
    ["desktop", 1440, 900, 200, -240],
    ["tablet portrait", 768, 1024, 240, -20],
    ["tablet landscape", 1024, 768, 200, 500],
    ["mobile portrait", 390, 844, 320, -80],
    ["mobile landscape", 844, 390, 215, -60]
]) {
    test(label + " uses measured sticky-header boundary", () => {
        const {row} = setup(height, bottom, top);
        api.revealNewestRow(row);
        assert.equal(move, top - bottom);
    });
}
test("mobile landscape compensates for the sticky header's end-of-list constraint", () => {
    // B6 live Chrome: at the list end sticky top is 78px (CSS 80px),
    // scrollY 2114, newest row top -1890 and sticky bottom 222.
    const {row} = setup(390, 222, -1890, null, null, 78, "80px");
    api.revealNewestRow(row);
    assert.equal(move, -2114);
    assert.equal(2114 + move, 0);
});
test("sticky header already at or above its desired position needs no extra shift", () => {
    const {row} = setup(844, 376, -1370, null, null, 91, "91px");
    api.revealNewestRow(row);
    assert.equal(move, -1746);
    const initial = setup(844, 384, 450, null, null, 99, "91px");
    api.revealNewestRow(initial.row);
    assert.equal(move, 66);
});
test("nested scrolling belongs to the nested viewport, not window", () => {
    const nested = {nodeType: 1, overflowY: "auto", scrollHeight: 3000,
        clientHeight: 400, scrollTop: 750, getBoundingClientRect() { return {bottom: 650}; }};
    const {row} = setup(800, 265, 70, nested);
    api.revealNewestRow(row);
    assert.equal(nested.scrollTop, 555);
    assert.equal(move, 0);
});
test("hidden page and player-bar occlusion prevent unrelated motion", () => {
    const {row, view} = setup(390, 280, -100);
    view.style.display = "none"; api.revealNewestRow(row);
    assert.equal(move, 0);
    view.style.display = "block";
    player = {classList: {contains() { return false; }},
        getBoundingClientRect() { return {top: 275}; }};
    api.revealNewestRow(row);
    assert.equal(move, 0);
});
test("source guards for manual mutations and page navigation remain", () => {
    assert.match(source, /refresh\(true, operation !== "add"\)/);
    assert.match(source, /frame !== state\.renderFrame/);
    assert.match(source, /state\.hasRenderedVisibleList = false/);
});
