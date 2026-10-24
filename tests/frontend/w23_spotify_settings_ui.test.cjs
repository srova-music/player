"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.resolve(__dirname, "../..");
const source = fs.readFileSync(
    path.join(root, "src/ui_web/ui.js"), "utf8");
const css = fs.readFileSync(
    path.join(root, "src/ui_web/srova.css"), "utf8");
const html = fs.readFileSync(
    path.join(root, "src/ui_web/index.html"), "utf8");

const begin = source.indexOf(
    "var SPOTIFY_SETTINGS_STATE_LABELS = {");
const end = source.indexOf(
    "\nfunction loadAboutVersion(", begin);

assert.ok(begin >= 0 && end > begin);
const section = source.slice(begin, end);

function element(tagName) {
    const listeners = {};
    const classes = new Set();
    const node = {
        tagName,
        children: [],
        attributes: {},
        value: "",
        textContent: "",
        className: "",
        hidden: false,
        disabled: false,
        appendChild(child) {
            child.parentNode = this;
            this.children.push(child);
            return child;
        },
        setAttribute(k, v) {
            this.attributes[k] = String(v);
        },
        addEventListener(k, fn) {
            listeners[k] = fn;
        },
        dispatch(k) {
            if (listeners[k]) listeners[k]();
        },
        focus() {
            this.focused = true;
        },
        classList: {
            add(k) { classes.add(k); },
            toggle(k, enabled) {
                if (enabled) classes.add(k);
                else classes.delete(k);
            },
            contains(k) {
                return classes.has(k);
            }
        }
    };

    let markup = "";
    Object.defineProperty(node, "innerHTML", {
        get() { return markup; },
        set(value) {
            markup = String(value);
            if (!markup) node.children = [];
        }
    });

    return node;
}

function find(parent, token) {
    const queue = [parent];

    while (queue.length) {
        const node = queue.shift();
        if (String(node.className)
                .split(/\s+/).includes(token)) {
            return node;
        }
        queue.push(...node.children);
    }

    throw new Error("Missing element: " + token);
}

function fixture(overrides = {}) {
    const state = {
        status: {
            state: "standby",
            enabled: true,
            key_configured: true,
            native_blocked: false,
            spotify_owner: false
        },
        artifact: {
            installed: true,
            valid: true,
            expired: false,
            version: "1.2.3",
            architecture: "amd64",
            build_date: "20260916",
            expires_at: "2026-12-15T00:00:00Z",
            error_code: "valid"
        },
        device: {
            device_name: "SROVA",
            configured: false
        },
        configReply: {
            ok: true,
            key_configured: true
        },
        calls: [],
        synced: []
    };

    Object.assign(state, overrides);

    const context = {
        document: {createElement: element},
        Blob,
        spotifySoloistUpdateAvailableNow: () => false,
        checkSpotifySoloistUpdate: () => Promise.resolve(null),
        syncUpdateIndicators: () => {},
        syncSpotifyNativeBlockedFromStatus: status => {
            state.synced.push(status);
        },
        showQueueActionToast: () => {},
        fetchWithTimeout(url, options) {
            state.calls.push({url, options});

            if (url === "/api/spotify/config" &&
                options.method === "POST") {
                if (state.configReply.ok) {
                    state.status.key_configured = true;
                }
                return Promise.resolve({
                    ok: true,
                    json: () => Promise.resolve(state.configReply)
                });
            }

            const response =
                url === "/api/spotify/status" ? state.status :
                url === "/api/spotify/device-name" ? state.device :
                url === "/api/spotify/artifact/status" ? state.artifact :
                null;

            if (response === null) {
                return Promise.reject(new Error("Unexpected route"));
            }

            return Promise.resolve({
                ok: true,
                json: () => Promise.resolve(response)
            });
        }
    };

    vm.createContext(context);
    vm.runInContext(section, context, {timeout: 1000});

    const surface = context.buildSpotifySettingsSection();

    return {
        state,
        context,
        surface,
        get: token => find(surface, token),
        keyInput: () => find(
            find(surface, "spotifyApiKeyBlock"),
            "spotifySettingsInput")
    };
}

async function settle() {
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
}

test("Build token formats without timezone conversion", () => {
    const f = fixture();
    const format = f.context.formatSpotifySoloistDate;

    assert.equal(format("20260916", "build"), "16 Sep 2026");
    assert.equal(format("20240229", "build"), "29 Feb 2024");
    assert.equal(format("20260229", "build"), "Unavailable");
    assert.equal(format("20261301", "build"), "Unavailable");
    assert.equal(format("20260100", "build"), "Unavailable");
    assert.equal(format(null, "build"), "Unavailable");
    assert.equal(format("2026-09-16", "build"), "Unavailable");
});

test("Expiry retains exact UTC date and time", () => {
    const f = fixture();
    const format = f.context.formatSpotifySoloistDate;

    assert.equal(
        format("2026-12-15T00:00:00Z", "expires"),
        "15 Dec 2026, 00:00:00 UTC"
    );
    assert.equal(
        format("2026-01-01T00:30:00Z", "expires"),
        "1 Jan 2026, 00:30:00 UTC"
    );
    assert.equal(
        format("2026-12-31T23:59:59Z", "expires"),
        "31 Dec 2026, 23:59:59 UTC"
    );

    for (const value of [
        null, "", 0,
        "2026-02-29T01:00:00Z",
        "2026-12-15T24:00:00Z",
        "2026-12-15T03:60:00Z",
        "2026-12-15T00:00:60Z",
        "2026-12-15T00:00:00+05:30"
    ]) {
        assert.equal(format(value, "expires"), "Unavailable");
    }

    const formatter = section.slice(
        section.indexOf("function formatSpotifySoloistDate"),
        section.indexOf("function buildSpotifySettingsSection")
    );
    assert.doesNotMatch(formatter, /new Date|toLocaleString/);
});

test("Soloist details preserve version and formatted dates", async () => {
    const f = fixture();
    await settle();

    const details = f.get("spotifyArtifactDetails").children;
    const rows = {};

    for (let i = 0; i < details.length; i += 2) {
        rows[details[i].textContent] =
            details[i + 1].textContent;
    }

    assert.equal(rows.Version, "1.2.3");
    assert.equal(rows.Architecture, "amd64");
    assert.equal(rows["Build date"], "16 Sep 2026");
    assert.equal(rows.Expires, "15 Dec 2026, 00:00:00 UTC");
    assert.equal(
        f.get("spotifyArtifactState").textContent,
        "Installed and valid"
    );
});

test("Missing Soloist dates are neutral", async () => {
    const f = fixture({
        artifact: {
            installed: false,
            valid: false,
            expired: null,
            version: null,
            architecture: null,
            build_date: null,
            expires_at: null,
            error_code: "not_installed"
        }
    });

    await settle();

    const details = f.get("spotifyArtifactDetails").children
        .map(node => node.textContent);

    assert.deepEqual(details, [
        "Build date", "Unavailable",
        "Expires", "Unavailable"
    ]);

    assert.equal(
        f.get("spotifyArtifactState").textContent,
        "Not installed"
    );
});

test("Configured key hides editor and exposes Replace", async () => {
    const f = fixture();
    await settle();

    assert.equal(
        f.get("spotifySettingsKeyState").textContent,
        "API KEY: CONFIGURED"
    );

    assert.equal(f.keyInput().hidden, true);
    assert.equal(
        f.get("spotifyApiKeyReplaceBtn").parentNode.hidden,
        false
    );
    assert.equal(
        f.get("spotifyApiKeySaveBtn").parentNode.hidden,
        true
    );
    assert.equal(
        f.get("spotifyApiKeyCancelBtn").hidden,
        true
    );

    assert.equal(
        f.state.calls.filter(c => c.options.method === "POST").length,
        0
    );
});

test("Unconfigured key retains entry and Save", async () => {
    const f = fixture({
        status: {
            state: "disabled",
            enabled: false,
            native_blocked: false,
            key_configured: false
        }
    });

    await settle();

    assert.equal(
        f.get("spotifySettingsKeyState").textContent,
        "API KEY: NOT CONFIGURED"
    );

    assert.equal(f.keyInput().type, "password");
    assert.equal(f.keyInput().hidden, false);
    assert.equal(
        f.get("spotifyApiKeyReplaceBtn").parentNode.hidden,
        true
    );

    const save = f.get("spotifyApiKeySaveBtn");
    assert.equal(save.disabled, true);

    f.keyInput().value = "synthetic-unconfigured-test-key";
    f.keyInput().dispatch("input");

    assert.equal(save.disabled, false);
});

test("Cancel discards replacement without saving", async () => {
    const f = fixture();
    await settle();

    const replace = f.get("spotifyApiKeyReplaceBtn");
    replace.onclick();

    assert.equal(f.keyInput().hidden, false);
    assert.equal(f.keyInput().focused, true);

    f.keyInput().value = "synthetic-cancelled-key";
    f.keyInput().dispatch("input");

    f.get("spotifyApiKeyCancelBtn").onclick();

    assert.equal(f.keyInput().value, "");
    assert.equal(f.keyInput().hidden, true);
    assert.equal(replace.focused, true);

    assert.equal(
        f.state.calls.filter(
            c => c.url === "/api/spotify/config"
        ).length,
        0
    );
});

test("Successful replacement sends only the new key", async () => {
    const f = fixture();
    await settle();

    f.get("spotifyApiKeyReplaceBtn").onclick();
    f.keyInput().value = "synthetic-replacement-only";
    f.keyInput().dispatch("input");

    f.get("spotifyApiKeySaveBtn").onclick();
    await settle();

    const posts = f.state.calls.filter(
        c => c.url === "/api/spotify/config"
    );

    assert.equal(posts.length, 1);
    assert.equal(posts[0].options.method, "POST");
    assert.deepEqual(
        Object.keys(JSON.parse(posts[0].options.body)),
        ["api_key"]
    );

    assert.equal(f.keyInput().value, "");
    assert.equal(f.keyInput().hidden, true);
    assert.equal(
        f.get("spotifySettingsKeyState").textContent,
        "API KEY: CONFIGURED"
    );
    assert.ok(
        f.state.calls.filter(
            c => c.url === "/api/spotify/status"
        ).length >= 2
    );

    const rendered = JSON.stringify(
        f.surface,
        (key, value) =>
            key === "parentNode" ? undefined : value
    );

    assert.equal(
        rendered.includes("synthetic-replacement-only"),
        false
    );
});

test("Rejected key preserves editor and error feedback", async () => {
    const f = fixture({
        status: {
            state: "disabled",
            enabled: false,
            native_blocked: false,
            key_configured: false
        },
        configReply: {
            ok: false,
            error: "invalid_api_key"
        }
    });

    await settle();

    f.keyInput().value = "synthetic-invalid-key";
    f.keyInput().dispatch("input");
    f.get("spotifyApiKeySaveBtn").onclick();

    await settle();

    assert.equal(f.keyInput().hidden, false);
    assert.equal(
        f.get("spotifySettingsKeyState").textContent,
        "API KEY: NOT CONFIGURED"
    );

    const feedback = find(
        f.get("spotifyApiKeyBlock"),
        "spotifySettingsFeedback"
    );

    assert.match(
        feedback.textContent,
        /valid Spotify API key/
    );
});

test("Polling preserves editing and authoritative status", async () => {
    const f = fixture();
    await settle();

    f.get("spotifyApiKeyReplaceBtn").onclick();
    f.keyInput().value = "synthetic-unsent-draft";

    f.context.spotifySettingsStatusSink({
        ...f.state.status,
        state: "owned",
        native_blocked: true
    });

    assert.equal(
        f.keyInput().value,
        "synthetic-unsent-draft"
    );
    assert.equal(f.keyInput().hidden, false);

    const status = find(
        f.get("spotifyStatusBlock"),
        "spotifySettingsPrimaryStatus"
    );

    assert.equal(status.textContent, "Spotify active");

    assert.match(
        f.get("spotifySettingsStatusDetail").textContent,
        /temporarily unavailable/
    );

    assert.equal(
        f.state.synced.at(-1).native_blocked,
        true
    );
});

test("Setup advisory remains present when endpoint healthy", async () => {
    const f = fixture();
    await settle();

    assert.match(
        f.get("spotifySettingsSetupNote").innerHTML,
        /API key and a valid managed Soloist/
    );

    assert.equal(
        f.state.calls.filter(
            c => c.options.method === "POST"
        ).length,
        0
    );
});

test("Unknown key state is not reported as unconfigured", async () => {
    const f = fixture({
        status: {
            state: "disabled",
            enabled: false,
            native_blocked: false
        }
    });

    await settle();

    assert.equal(
        f.get("spotifySettingsKeyState").textContent,
        "API KEY: STATUS UNAVAILABLE"
    );

    assert.equal(f.keyInput().hidden, true);
    assert.equal(
        f.get("spotifyApiKeySaveBtn").disabled,
        true
    );
});

test("Visibility, versioning and safety contracts survive", () => {
    assert.match(
        css,
        /#settingsView \.spotifyApiKeyBlock \[hidden\]\s*\{\s*display:\s*none\s*!important;/
    );

    assert.match(html, /_w23_spotify_settings_css1/);
    assert.match(html, /_w23_spotify_settings_js1/);

    assert.doesNotMatch(
        section,
        /console\.|localStorage|sessionStorage/
    );

    assert.match(
        section,
        /syncSpotifyNativeBlockedFromStatus\(data\)/
    );
});
