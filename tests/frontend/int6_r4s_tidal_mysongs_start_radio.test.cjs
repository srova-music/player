"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const crypto = require("node:crypto");
const root = path.resolve(__dirname, "../..");
const source = fs.readFileSync(path.join(root, "src/ui_web/ui.js"), "utf8");
function section(start, end) {
  const a = source.indexOf(start);
  assert.ok(a >= 0, "missing " + start);
  const b = source.indexOf(end, a + start.length);
  assert.ok(b > a, "missing " + end);
  return source.slice(a, b);
}
const tidal = section("function renderSongsList(container, items) {", "\n\n// --- My Playlists ---");
const qobuz = section("function renderQobuzSavedTracksList(", "\nfunction showQobuzMyTracks(");
function functionSection(name) {
  const match = new RegExp("^function\\s+" + name + "\\s*\\(", "m").exec(source);
  assert.ok(match, "missing function " + name);
  const rest = source.slice(match.index + match[0].length);
  const next = /^(?:(?:async\s+)?function\s+|const\s+\w+\s*=)/m.exec(rest);
  return source.slice(match.index, next ? match.index + match[0].length + next.index : source.length);
}
function el(tag) {
  return {tag, children: [], className: "", innerHTML: "", attributes: {},
    appendChild(child) {this.children.push(child); return child;},
    setAttribute(k,v) {this.attributes[k] = v;}};
}
function fixture() {
  const calls = {tidal: [], qobuz: [], direct: []};
  const container = el("div");
  const context = {
    document: {createElement: el},
    formatTime: () => "03:00",
    applyArtworkViewModeClass: () => {},
    renderPlaylistsState: () => {throw Error("unexpected empty list");},
    qobuzLibraryQualityDataValue: () => "cd",
    handleItemClick: (...x) => calls.direct.push(x),
    showTidalTrackArtworkMenu: (...x) => calls.tidal.push(x),
    showQobuzTrackArtworkMenu: (...x) => calls.qobuz.push(x)
  };
  vm.createContext(context);
  vm.runInContext(tidal + "\n" + qobuz, context);
  return {container, calls, context};
}
test("TIDAL My Songs forwards explicit Start Radio availability", () => {
  assert.match(tidal, /showTidalTrackArtworkMenu\(row, it, e, true\)/);
  assert.doesNotMatch(tidal, /handleItemClick\(it, "mysongs"\)/);
});
test("each selected TIDAL track reaches the existing helper with its own identity", () => {
  const f = fixture();
  const tracks = [
    {id:"tidal-111", name:"First", sub_title:"Artist A", image_url:"", duration:180},
    {id:"tidal-222", name:"Second", sub_title:"Artist B", image_url:"", duration:220}
  ];
  f.context.renderSongsList(f.container, tracks);
  const list = f.container.children[0];
  assert.equal(list.children.length, 2);
  tracks.forEach((track, i) => {
    const event = {type:"click", targetTrack:track.id};
    const row = list.children[i];
    row.onclick(event);
    const captured = f.calls.tidal[i];
    assert.strictEqual(captured[0], row);
    assert.strictEqual(captured[1], track);
    assert.strictEqual(captured[2], event);
    assert.strictEqual(captured[3], true);
  });
  assert.equal(f.calls.direct.length, 0);
  assert.equal(f.calls.qobuz.length, 0);
});
test("established TIDAL Start Radio and existing menu actions are retained", () => {
  const h = functionSection("showTidalTrackArtworkMenu");
  assert.match(h, /allowRadio/);
  assert.match(h, /start\s*radio|startRadio|start_radio/i);
  assert.match(h, /item/);
  assert.match(h, /play\s*now|play\s*next|add\s*to\s*queue|add\s*to\s*playlist/i);
});
test("Qobuz My Tracks keeps its selected track and Start Radio contract", () => {
  const f = fixture();
  const item = {id:"qobuz-333", name:"Track", sub_title:"Artist", image_url:"", duration:180};
  f.context.renderQobuzSavedTracksList(f.container, [item]);
  const row = f.container.children[0].children[0];
  const event = {type:"click"};
  row.onclick(event);
  assert.equal(f.calls.qobuz.length, 1);
  assert.strictEqual(f.calls.qobuz[0][1], item);
  assert.strictEqual(f.calls.qobuz[0][2], event);
  assert.equal(f.calls.tidal.length, 0);
  const h = functionSection("showQobuzTrackArtworkMenu");
  assert.match(h, /start\s*radio|startRadio|start_radio/i);
});
test("accepted INT-6 TIDAL and context-menu regions remain byte-identical", () => {
  const protectedRegions = [
    {
      name: "TIDAL saved tracks",
      begin: "function renderSongsList(container, items) {",
      end: "\n\n// --- My Playlists ---",
      sha256: "e88c739f1c3c8d94da85c6ea11c1ce6e0e81fabcdc56a0a001bbd4fd139573f0"
    },
    {
      name: "TIDAL track menu",
      begin: "function showTidalTrackArtworkMenu(",
      end: "\nfunction ",
      sha256: "0f87bfbbf51b2222aba06c3cf1d32e2007f5eaa2d41c4b2edc7d145e12f12742"
    },
    {
      name: "Context-menu positioning",
      begin: "function positionQueuePopover(",
      end: "\nfunction showQueuePopover(",
      sha256: "32477b0e8d2c3099c0d080330b690619de7bc90c03afa8207ff4130670e97c35"
    },
    {
      name: "Context-menu dismissal",
      begin: "function closeActivePopover() {",
      end: "\nfunction queueTracksContainLocal(",
      sha256: "1af58d75bd2f3803836ed874ac8c2c2b995248d12552474684b1a54f9395e17e"
    }
  ];

  for (const region of protectedRegions) {
    let sourceRegion = section(region.begin, region.end);
    if (region.name === "TIDAL track menu") {
      // Remove *only* the authorized V2.2 single-track TLR addition.
      // The INT-6 original remains subject to the historical exact SHA lock.
      const addition = [
        '    addMenuButton("bookmark_add", "Add to The Listening Room", function() {',
        '        tlrAddTrack(payload[0]);',
        '    });',
        ''
      ].join("\n");
      assert.equal(sourceRegion.split(addition).length, 2,
        "TLR TIDAL addition must occur exactly once");
      sourceRegion = sourceRegion.replace(addition, "");
    }
    const actual = crypto.createHash("sha256")
      .update(sourceRegion, "utf8")
      .digest("hex");

    assert.equal(
      actual,
      region.sha256,
      region.name + " differs from accepted INT-6"
    );
  }

  const tests = fs.readdirSync(__dirname);
  assert.ok(tests.some(n => /geometry|positioning/i.test(n)));
  assert.ok(tests.some(n => /lifecycle/i.test(n)));
});


// R4-S4: execute the real TIDAL menu helper, not a menu stub.
function realTidalMenuFixture(tracks) {
  const calls = {
    positions: [], radio: [], play: [],
    queue: [], playlist: [], closes: 0
  };
  const container = el("div");
  const context = {
    document: {createElement: el},
    formatTime: () => "03:00",
    applyArtworkViewModeClass: () => {},
    renderPlaylistsState: () => {},
    requireOnlineSource: () => true,
    closeActivePopover: () => { calls.closes += 1; },
    buildTidalWallTrackPayload: item => ({
      id: item.id, name: item.name
    }),
    normalizeTidalTrackIds: payload =>
      payload.map(item => item.id),
    playTrackDirect: item => calls.play.push(item),
    submitQueueTracks: (payload, mode) =>
      calls.queue.push({payload, mode}),
    showAddToTidalPlaylistModal: ids =>
      calls.playlist.push(ids),
    startTidalRadioFromSeed: (...args) =>
      calls.radio.push(args),
    tlrAddTrack: track => {calls.tlr = track;},
    positionQueuePopover: (...args) =>
      calls.positions.push(args)
  };
  const realHelper = section(
    "function showTidalTrackArtworkMenu(",
    "\nfunction playTrackDirect("
  );
  vm.createContext(context);
  vm.runInContext(tidal + "\n" + realHelper, context);
  context.renderSongsList(container, tracks);
  return {calls, container, context};
}

function openRealTidalMenu(f, index) {
  const row = f.container.children[0].children[index];
  let stopped = 0;
  row.onclick({
    stopPropagation() { stopped += 1; }
  });
  assert.equal(stopped, 1);
  assert.equal(f.calls.positions.length, 1);
  assert.strictEqual(f.calls.positions[0][0], row);
  const popover = f.calls.positions[0][1];
  const labels = popover.children.map(
    button => button.innerHTML
  );
  return {row, popover, labels};
}

test("real TIDAL My Songs menu exposes radio using shared positioning", () => {
  const item = {
    id: "tidal-454", name: "Menu track", duration: 200
  };
  const f = realTidalMenuFixture([item]);
  const menu = openRealTidalMenu(f, 0);
  const expected = [
    "Play Now", "Play Next", "Add to Queue",
    "Add to The Listening Room", "Add to Playlist", "Start Radio"
  ];
  assert.equal(menu.popover.children.length, expected.length);
  expected.forEach((label, i) => {
    assert.ok(menu.labels[i].includes(label), label);
  });
  assert.equal(f.calls.closes, 1);
});

test("real Start Radio button passes the selected TIDAL track", () => {
  const first = {
    id: "tidal-501", name: "First seed", duration: 181
  };
  const second = {
    id: "tidal-902", name: "Second seed", duration: 207
  };
  const f = realTidalMenuFixture([first, second]);
  const menu = openRealTidalMenu(f, 1);
  const radio = menu.popover.children.find(
    btn => btn.innerHTML.includes("Start Radio")
  );
  assert.ok(radio);
  let stopped = 0;
  radio.onclick({
    stopPropagation() { stopped += 1; }
  });
  assert.equal(stopped, 1);
  assert.equal(f.calls.closes, 2);
  assert.equal(f.calls.radio.length, 1);
  assert.strictEqual(f.calls.radio[0][0], second);
  assert.strictEqual(f.calls.radio[0][1], "track");
  assert.strictEqual(f.calls.radio[0][2], "tidalsource");
  assert.equal(f.calls.play.length, 0);
  assert.equal(f.calls.queue.length, 0);
  assert.equal(f.calls.playlist.length, 0);
});

test("real TIDAL helper preserves playback queue and playlist actions", () => {
  const item = {
    id: "tidal-728", name: "Actions", duration: 234
  };
  const actions = [
    "Play Now", "Play Next",
    "Add to Queue", "Add to Playlist"
  ];
  for (const label of actions) {
    const f = realTidalMenuFixture([item]);
    const menu = openRealTidalMenu(f, 0);
    const button = menu.popover.children.find(
      btn => btn.innerHTML.includes(label)
    );
    assert.ok(button, label);
    button.onclick({stopPropagation() {}});
    assert.equal(f.calls.radio.length, 0);
    if (label === "Play Now") {
      assert.strictEqual(f.calls.play[0], item);
    }
    if (label === "Play Next") {
      assert.equal(f.calls.queue[0].mode, "next");
    }
    if (label === "Add to Queue") {
      assert.equal(f.calls.queue[0].mode, "queue");
    }
    if (label === "Add to Playlist") {
      assert.equal(f.calls.playlist[0][0], item.id);
    }
    assert.equal(f.calls.closes, 2);
  }
});

test("real TIDAL helper without opt-in omits Start Radio", () => {
  const item = {
    id: "tidal-333",
    name: "Unchanged global-search-style menu"
  };
  const f = realTidalMenuFixture([item]);
  const anchor = el("div");
  f.context.showTidalTrackArtworkMenu(
    anchor, item, {stopPropagation() {}}
  );
  assert.equal(f.calls.positions.length, 1);
  const menu = f.calls.positions[0][1];
  assert.equal(menu.children.length, 5);
  assert.ok(menu.children.some(btn =>
    btn.innerHTML.includes("Add to The Listening Room")
  ));
  assert.ok(!menu.children.some(
    btn => btn.innerHTML.includes("Start Radio")
  ));
  assert.equal(f.calls.radio.length, 0);
});
