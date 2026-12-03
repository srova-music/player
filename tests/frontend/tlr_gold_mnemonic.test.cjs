// TLR gold mnemonic: authoritative ownership and view-context tests.
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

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

const js = fs.readFileSync(
    path.resolve(__dirname, "../../src/ui_web/tlr.js"),
    "utf8"
);

vm.runInNewContext(js, {window: browser}, {filename: "tlr.js"});

const api = browser.tlrTest;
const state = api.getState();
state.view = {style: {display: "none"}};

const idle = {
    playback_origin: "idle",
    tm_active: false,
    phase: "inactive"
};
const normal = {
    playback_origin: "normal",
    tm_active: false,
    phase: "playing"
};
const tlrPlaying = {
    playback_origin: "time_machine",
    tm_active: true,
    phase: "playing",
    playback_generation: 21
};
const tlrPaused = {
    playback_origin: "time_machine",
    tm_active: true,
    phase: "paused",
    playback_generation: 21
};

function render(visible, transport, fresh = true) {
    state.view.style.display = visible ? "block" : "none";
    state.transport = transport;
    state.visualTransportKnown = fresh;
    api.syncVisualState();
    return {
        page: body.classList.contains("tlrViewing"),
        origin: body.classList.contains("tlrPlaybackOrigin")
    };
}

const matrix = [
    ["idle outside TLR", false, idle, false, false],
    ["idle inside TLR", true, idle, true, false],
    ["normal playing outside TLR", false, normal, false, false],
    ["normal playing inside TLR", true, normal, true, false],
    ["TLR playing inside TLR", true, tlrPlaying, true, true],
    ["TLR playing outside TLR", false, tlrPlaying, false, true],
    ["TLR paused inside TLR", true, tlrPaused, true, true],
    ["TLR paused outside TLR", false, tlrPaused, false, true]
];

for (const [name, visible, transport, page, origin] of matrix) {
    test(name, () => {
        assert.deepEqual(
            render(visible, transport),
            {page, origin}
        );
    });
}

test("stopping TLR removes playback glow but keeps page glow", () => {
    render(true, tlrPlaying);
    assert.deepEqual(render(true, idle), {
        page: true,
        origin: false
    });
});

test("handover to normal source removes playback glow", () => {
    render(false, tlrPlaying);
    assert.deepEqual(render(false, normal), {
        page: false,
        origin: false
    });
});

test("unavailable authoritative status fails closed", () => {
    assert.deepEqual(render(true, tlrPlaying, false), {
        page: true,
        origin: false
    });
});

test("origin alone cannot establish ownership", () => {
    assert.deepEqual(render(false, {
        playback_origin: "time_machine",
        tm_active: false
    }), {
        page: false,
        origin: false
    });
});

test("page context alone cannot establish playback ownership", () => {
    assert.deepEqual(render(true, normal), {
        page: true,
        origin: false
    });
});

test("visual integration is called from navigation and status", () => {
    assert.match(
        js,
        /function syncSharedControls\(\)\s*\{\s*var owner = isTMOwner\(state\.transport\);\s*syncNavigation\(\);/
    );
    assert.match(
        js,
        /button\.classList\.toggle\("tlrDestination", toTLR\);\s*syncVisualState\(\);/
    );
    assert.match(
        js,
        /var toTLR = onQueue \|\| \(!onTLR && verifiedOwner\);/
    );
    assert.match(
        js,
        /var verifiedOwner = state\.visualTransportKnown &&\s*isTMOwner\(state\.transport\);/
    );
    assert.match(
        js,
        /if \(typeof global\.updatePlayerInfinitePlayControl === "function"\)/
    );
});

test("CSS scopes page and playback states independently", () => {
    const css = fs.readFileSync(
        path.resolve(__dirname, "../../src/ui_web/tlr.css"),
        "utf8"
    );
    assert.match(css, /body\.tlrViewing > header/);
    assert.match(css, /body\.tlrViewing #playerBar:not\(\.hidden\)/);
    assert.match(css, /body\.tlrPlaybackOrigin #playerBar:not\(\.hidden\) #playerArt/);
    assert.match(css, /body\.tlrPlaybackOrigin #srovaGateway #srovaGatewayLogo/);
    assert.doesNotMatch(css, /body\.tlrPlaybackOrigin\s+#srovaGateway\.srovaHomeHeroNowPlaying/);
});
