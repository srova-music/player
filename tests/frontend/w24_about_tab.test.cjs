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

const changelog = fs.readFileSync(
    path.join(root, "CHANGELOG.md"), "utf8"
);

const begin = source.indexOf(
    'var SROVA_ABOUT_RELEASE_ASSET = "/ui_web/about_release.json";'
);

const end = source.indexOf(
    "\nfunction renderSettings()", begin
);

assert.ok(begin >= 0 && end > begin);

const section = source.slice(begin, end);

function element(tagName) {
    const node = {
        tagName,
        className: "",
        textContent: "",
        children: [],
        attributes: {},
        parentNode: null,

        appendChild(child) {
            child.parentNode = this;
            this.children.push(child);
            return child;
        },

        removeChild(child) {
            const index = this.children.indexOf(child);
            if (index >= 0) {
                this.children.splice(index, 1);
                child.parentNode = null;
            }
            return child;
        },

        get firstChild() {
            return this.children[0] || null;
        },

        setAttribute(key, value) {
            this.attributes[key] = String(value);
        },

        remove() {
            if (this.parentNode) {
                this.parentNode.removeChild(this);
            }
        },

        querySelector(selector) {
            if (!selector.startsWith(".")) return null;
            return collect(this, candidate =>
                candidate !== this &&
                candidate.className.split(/\s+/)
                    .includes(selector.slice(1))
            )[0] || null;
        }
    };

    return node;
}

function collect(root, predicate) {
    const results = [];
    const queue = [root];

    while (queue.length) {
        const current = queue.shift();

        if (predicate(current)) {
            results.push(current);
        }

        queue.push(...current.children);
    }

    return results;
}

function byClass(root, name) {
    return collect(root, node =>
        node.className.split(/\s+/).includes(name)
    )[0];
}

function fixture(options = {}) {
    const calls = [];

    const context = {
        document: {
            createElement: element
        },

        srovaUpdateState: options.update || null,

        fetch(url, requestOptions) {
            calls.push({url, requestOptions});

            if (url.startsWith("/api/version?_=")) {
                if (options.reject) {
                    return Promise.reject(
                        new Error("Version unavailable")
                    );
                }

                return Promise.resolve({
                    ok: true,
                    json: () => Promise.resolve({
                        package_version:
                            options.packageVersion === undefined
                                ? "2.0-1"
                                : options.packageVersion,
                        display_version:
                            options.version === undefined
                                ? "2.0"
                                : options.version
                    })
                });
            }

            if (url.startsWith(
                "/ui_web/about_release.json?_="
            )) {
                if (options.releaseReject) {
                    return Promise.reject(
                        new Error("Release data unavailable")
                    );
                }

                const payload =
                    options.releasePayload === undefined
                        ? {
                            schema: 1,
                            package_version: "2.0-1",
                            display_version: "2.0",
                            release_date: "2026-09-25",
                            highlights: [
                                "Full Qobuz integration alongside TIDAL.",
                                "Optional Spotify Connect integration through Soloist.",
                                "Provider-aware Radio, Infinite Play and Auto-Mix.",
                                "Unified provider-aware search, discovery and navigation.",
                                "Playback, DAC selection and interface refinements."
                            ]
                        }
                        : options.releasePayload;

                return Promise.resolve({
                    ok: !options.releaseHttpError,
                    json: () => Promise.resolve(payload)
                });
            }

            return Promise.reject(
                new Error("Unexpected route: " + url)
            );
        }
    };

    vm.createContext(context);
    vm.runInContext(section, context, {timeout: 1000});

    const surface = context.buildAboutSection();

    return {context, surface, calls};
}

async function settle() {
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
}

test("About preserves version API and existing website link", async () => {
    const f = fixture();
    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutVersion").textContent,
        "Ver 2.0"
    );

    assert.equal(
        byClass(f.surface, "settingsSectionText").textContent,
        "About SROVA 2.0"
    );

    assert.equal(f.calls.length, 2);
    assert.match(f.calls[0].url, /^\/api\/version\?_=/);
    assert.match(
        f.calls[1].url,
        /^\/ui_web\/about_release\.json\?_=/,
    );
    assert.equal(f.calls[0].requestOptions.cache, "no-store");
    assert.equal(f.calls[1].requestOptions.cache, "no-store");

    const links = collect(f.surface, node =>
        node.tagName === "a"
    );

    assert.equal(links.length, 1);
    assert.equal(links[0].href, "https://srova.music");
    assert.equal(links[0].target, "_blank");
    assert.equal(links[0].rel, "noopener");
});

test("Approved sections and Cast presentation remain discoverable", () => {
    const f = fixture();

    const content = collect(f.surface, () => true)
        .map(node => node.textContent)
        .join("\n");

    for (const required of [
        "Pure Sound. No Compromise.",
        "The Listening Experience",
        "The SROVA Suite",
        "SROVA Player",
        "SROVA Remote",
        "SROVA Cast — Now Playing, Reimagined",
        "SROVA Clock",
        "Only the visuals are cast. Never the audio.",
        "A Beyond Money Endeavour",
        "Built on Open Source",
        "What's New",
        "Version & Project"
    ]) {
        assert.ok(
            content.includes(required),
            "Missing About content: " + required
        );
    }
});

test("Version 2.0 highlights load from the local release asset", async () => {
    const f = fixture({version: "2.0"});
    await settle();

    const release = byClass(f.surface, "settingsAboutRelease");
    const list = byClass(release, "settingsAboutHighlights");

    assert.ok(list);
    assert.equal(list.children.length, 5);

    const highlights = list.children.map(item => item.textContent);

    assert.ok(highlights.some(value => value.includes("Qobuz")));
    assert.ok(highlights.some(value => value.includes("Soloist")));
    assert.ok(highlights.some(value => value.includes("Auto-Mix")));

    assert.match(changelog, /## 2\.0/);
    assert.match(changelog, /Qobuz authentication/);
    assert.match(changelog, /Spotify Connect/);
    assert.match(changelog, /Infinite Play and Auto-Mix/);
});

test("Unpublished or unlisted versions receive no invented notes", async () => {
    const f = fixture({version: "2.1", packageVersion: "2.1-1"});
    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutVersion").textContent,
        "Ver 2.1"
    );

    assert.equal(
        byClass(f.surface, "settingsSectionText").textContent,
        "About SROVA 2.1"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );

    assert.match(
        byClass(f.surface, "settingsAboutReleaseUnavailable")
            .textContent,
        /unavailable/
    );
});

test("Version request failure retains neutral placeholders", async () => {
    const f = fixture({reject: true});
    await settle();

    assert.equal(
        byClass(f.surface, "settingsSectionText").textContent,
        "About SROVA"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutVersion").textContent,
        "Ver …"
    );

    assert.match(
        byClass(f.surface, "settingsAboutReleaseUnavailable")
            .textContent,
        /until the installed version is confirmed/
    );
});

test("Existing update notification remains functional", () => {
    const f = fixture({
        update: {
            update_available: true,
            latest_version: "2.1",
            download_url: "https://example.invalid/release",
            download_kind: "package",
            architecture: "amd64"
        }
    });

    const update = byClass(f.surface, "settingsAboutUpdate");

    assert.ok(update);
    assert.match(
        byClass(update, "settingsAboutUpdateMessage").textContent,
        /Update available — Version 2\.1/
    );

    const action = byClass(update, "settingsAboutUpdateAction");

    assert.equal(
        action.href,
        "https://example.invalid/release"
    );
    assert.equal(action.target, "_blank");
});

test("About layout is scoped and responsive", () => {
    assert.match(
        css,
        /W24 ABOUT PAGE PRESENTATION/
    );

    assert.match(
        css,
        /#settings-tab-panel-about \.settingsAboutGrid/
    );

    assert.match(
        css,
        /@media \(max-width: 700px\)/
    );

    assert.match(
        css,
        /grid-template-columns: minmax\(0, 1fr\)/
    );

    assert.match(
        css,
        /overflow-wrap: break-word/
    );
});

test("Existing Settings tab and Spotify source contracts remain present", () => {
    assert.match(source, /function renderSettings\(\)/);
    assert.match(source, /function buildSpotifySettingsSection\(\)/);
    assert.match(source, /function buildAboutSection\(\)/);
    assert.match(source, /function loadAboutVersion\(/);
    assert.match(source, /function renderAboutUpdateStatus\(/);
});

test("Package identity mismatch rejects release highlights", async () => {
    const f = fixture({packageVersion: "2.0-2"});
    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutVersion").textContent,
        "Ver 2.0"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );

    assert.match(
        byClass(f.surface, "settingsAboutReleaseUnavailable")
            .textContent,
        /unavailable/
    );
});

test("Display version mismatch rejects release highlights", async () => {
    const f = fixture({version: "2.0 RC1"});
    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );
});

test("Missing local release asset preserves neutral output", async () => {
    const f = fixture({releaseReject: true});
    await settle();

    assert.equal(
        byClass(f.surface, "settingsSectionText").textContent,
        "About SROVA 2.0"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutVersion").textContent,
        "Ver 2.0"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );
});

test("Invalid release schema is rejected", async () => {
    const f = fixture({
        releasePayload: {
            schema: 99,
            package_version: "2.0-1",
            display_version: "2.0",
            release_date: "2026-09-25",
            highlights: ["Untrusted release."]
        }
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );
});

test("Empty release highlights are rejected", async () => {
    const f = fixture({
        releasePayload: {
            schema: 1,
            package_version: "2.0-1",
            display_version: "2.0",
            release_date: "2026-09-25",
            highlights: []
        }
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );
});

test("Release highlight content is inserted as text, not HTML", async () => {
    const literal = "<img src=x onerror=alert(1)>";

    const f = fixture({
        releasePayload: {
            schema: 1,
            package_version: "2.0-1",
            display_version: "2.0",
            release_date: "2026-09-25",
            highlights: [literal]
        }
    });

    await settle();

    const list = byClass(
        f.surface,
        "settingsAboutHighlights"
    );

    assert.ok(list);
    assert.equal(list.children.length, 1);
    assert.equal(list.children[0].textContent, literal);
    assert.equal(list.children[0].children.length, 0);
});

test("Release JSON never introduces an external navigation link", async () => {
    const f = fixture();
    await settle();

    const links = collect(
        f.surface,
        node => node.tagName === "a"
    );

    assert.equal(links.length, 1);
    assert.equal(links[0].href, "https://srova.music");
});

test("Unknown installed version leaves the About title neutral", async () => {
    const f = fixture({
        version: "unknown",
        packageVersion: "unknown"
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsSectionText").textContent,
        "About SROVA"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );
});

test("About Suite terminology and refreshed cache key", () => {
    const f = fixture();

    const text = collect(f.surface, () => true)
        .map(node => node.textContent)
        .join("\n");

    assert.ok(text.includes("The SROVA Suite"));
    assert.ok(!text.includes("The SROVA Family"));

    const html = fs.readFileSync(
        path.join(root, "src/ui_web/index.html"),
        "utf8"
    );

    assert.match(
        html,
        /w24_about_changelog_js1_r7_heading_suite_js1/
    );
});


const approvedV22 = [
    "Introducing TLR — The Listening Room: An intelligent, evolving collection of recently played music from TIDAL, Qobuz and My Music, with Keep, Remove, Auto-Play and selectable collection sizes of 20, 50 or 100 recordings.",
    "Golden Glow: Distinctive visual identification of TLR playback across the SROVA interface.",
    "Smarter Infinite Play: Automatically follows the last successfully played streaming service, eliminating the need for manual switching between TIDAL and Qobuz when available.",
    "Improved Audio Engine: Substantial improvements to playback stability, reliability and audio continuity across all music sources.",
    "Opening-Audio Protection: Improved DAC initialization to protect against clipping at the beginning of recordings.",
    "Improved Bit-Perfect Playback: Strengthened audio integrity and exclusive DAC handling.",
    "Improved CUE Support: Integration of CUE recordings with The Listening Room.",
    "Improved Queue Management: Refinements to Play Queue and cross-source playback transitions.",
    "User Interface Refinements: Improved navigation, responsive layouts, drag-and-drop feedback and visual consistency.",
    "General Stability Improvements and Bug Fixes."
];


function v22ReleasePayload(highlights = approvedV22) {
    return {
        schema: 1,
        package_version: "2.2-1",
        display_version: "2.2",
        release_date: null,
        highlights
    };
}

test("V2.2 renders all ten approved highlights without a release date", async () => {
    const f = fixture({
        version: "2.2",
        packageVersion: "2.2-1",
        releasePayload: v22ReleasePayload()
    });

    await settle();

    const release = byClass(
        f.surface, "settingsAboutRelease"
    );
    const list = byClass(
        release, "settingsAboutHighlights"
    );

    assert.ok(list);
    assert.equal(list.children.length, 10);
    assert.deepEqual(
        list.children.map(item => item.textContent),
        approvedV22
    );

    assert.equal(
        byClass(release, "settingsAboutReleaseVersion")
            .textContent,
        "Version 2.2 — Selected highlights"
    );

    assert.equal(
        byClass(f.surface, "settingsAboutVersion").textContent,
        "Ver 2.2"
    );

    assert.equal(
        byClass(f.surface, "settingsSectionText").textContent,
        "About SROVA 2.2"
    );

    assert.equal(
        byClass(release, "settingsAboutReleaseUnavailable"),
        undefined
    );

    const text = collect(release, () => true)
        .map(node => node.textContent)
        .join("\n");

    assert.doesNotMatch(text, /\d{4}-\d{2}-\d{2}/);
    assert.doesNotMatch(text, /\bnull\b/);
    assert.match(changelog, /^## 2\.2 \(`2\.2-1`\)$/m);
});

test("V2.2 accepts 10 highlights and a 220-character item", async () => {
    const values = ["x".repeat(220)];

    for (let n = 2; n <= 10; n++) {
        values.push("Highlight " + n);
    }

    const f = fixture({
        version: "2.2",
        packageVersion: "2.2-1",
        releasePayload: v22ReleasePayload(values)
    });

    await settle();

    const list = byClass(
        f.surface, "settingsAboutHighlights"
    );

    assert.ok(list);
    assert.deepEqual(
        list.children.map(item => item.textContent),
        values
    );
});

test("V2.2 rejects an eleventh highlight", async () => {
    const f = fixture({
        version: "2.2",
        packageVersion: "2.2-1",
        releasePayload: v22ReleasePayload([
            ...approvedV22, "Eleventh highlight."
        ])
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );

    assert.ok(
        byClass(f.surface, "settingsAboutReleaseUnavailable")
    );
});

test("V2.2 rejects a 221-character highlight", async () => {
    const f = fixture({
        version: "2.2",
        packageVersion: "2.2-1",
        releasePayload: v22ReleasePayload(["x".repeat(221)])
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );

    assert.ok(
        byClass(f.surface, "settingsAboutReleaseUnavailable")
    );
});

test("Historical package still requires dated metadata", async () => {
    const f = fixture({
        releasePayload: {
            schema: 1,
            package_version: "2.0-1",
            display_version: "2.0",
            release_date: null,
            highlights: ["Historical improvement."]
        }
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );

    assert.ok(
        byClass(f.surface, "settingsAboutReleaseUnavailable")
    );
});

test("Undated V2.2 metadata requires exact installed identity", async () => {
    const f = fixture({
        version: "2.2",
        packageVersion: "2.2-2",
        releasePayload: v22ReleasePayload()
    });

    await settle();

    assert.equal(
        byClass(f.surface, "settingsAboutHighlights"),
        undefined
    );
});

test("V2.2 About cache key identifies the current renderer", () => {
    const html = fs.readFileSync(
        path.join(root, "src/ui_web/index.html"),
        "utf8"
    );

    assert.match(
        html,
        /-ui-f5-20261203-ui-f3-20261203/
    );
});
