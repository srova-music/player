"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {spawnSync} = require("node:child_process");

const root = path.resolve(__dirname, "../..");
const source = fs.readFileSync(
    path.join(root, "src/ui_web/ui.js"), "utf8"
);
const style = fs.readFileSync(
    path.join(root, "src/ui_web/srova.css"), "utf8"
);
const template = fs.readFileSync(
    path.join(__dirname, "fixtures/w21_menu_geometry.html"),
    "utf8"
);

function section(text, begin, end) {
    const start = text.indexOf(begin);
    assert.ok(start >= 0, `Missing ${begin}`);

    const finish = text.indexOf(
        end, start + begin.length
    );

    assert.ok(finish > start, `Missing ${end}`);
    return text.slice(start, finish).trim();
}

const functions = [
    section(
        source,
        "function closeActivePopover() {",
        "\nfunction queueTracksContainLocal("
    ),
    section(
        source,
        "function positionQueuePopover(anchorEl, popover) {",
        "\nfunction showQueuePopover("
    )
].join("\n\n");

const css = [
    ".queuePopover",
    ".queuePopoverBtn"
].map(selector => {
    const begin = style.indexOf(selector + " {");
    assert.ok(begin >= 0, `Missing style ${selector}`);

    const end = style.indexOf("}", begin);
    assert.ok(end > begin, `Unterminated style ${selector}`);

    return style.slice(begin, end + 1);
}).join("\n");

test(
    "radio, Qobuz, TIDAL, Local and queue menus retain shared positioning",
    () => {
        for (const name of [
            "showRadioStationMenu",
            "showQobuzTrackArtworkMenu",
            "showLocalAlbumTrackMenu",
            "showLocalSearchTrackMenu",
            "showTidalTrackArtworkMenu",
            "showQueuePopover"
        ]) {
            assert.ok(
                source.includes("function " + name + "("),
                `Missing ${name}`
            );
        }

        assert.equal(
            (
                source.match(
                    /\bpositionQueuePopover\s*\(/g
                ) || []
            ).length,
            7
        );

        assert.equal(
            (
                functions.match(
                    /function positionQueuePopover\(/
                ) || []
            ).length,
            1
        );
    }
);

const chrome = process.env.W21_CHROME_BIN ||
    "google-chrome";

const version = spawnSync(
    chrome,
    ["--version"],
    {encoding: "utf8", timeout: 10000}
);

const hasChrome = !version.error &&
    version.status === 0;

test(
    "real browser positioning and dismissal: 19 controlled scenarios",
    {
        skip: hasChrome
            ? false
            : "Chrome unavailable on this test host"
    },
    () => {
        assert.equal(
            (
                template.match(
                    /__W21_FUNCTION_SOURCE__/g
                ) || []
            ).length,
            1
        );

        assert.equal(
            (
                template.match(
                    /__W21_MENU_CSS__/g
                ) || []
            ).length,
            1
        );

        const html = template
            .replace(
                "__W21_FUNCTION_SOURCE__",
                JSON.stringify(functions)
                    .replace(/</g, "\\u003c")
            )
            .replace(
                "__W21_MENU_CSS__",
                JSON.stringify(css)
                    .replace(/</g, "\\u003c")
            );

        const dir = fs.mkdtempSync(
            path.join(os.tmpdir(), "srova-w21-")
        );

        try {
            const fixture = path.join(
                dir, "fixture.html"
            );

            fs.writeFileSync(fixture, html);

            const result = spawnSync(
                chrome,
                [
                    "--headless=new",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-extensions",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--disable-background-timer-throttling",
                    "--virtual-time-budget=10000",
                    "--user-data-dir=" +
                        path.join(dir, "chrome_profile"),
                    "--dump-dom",
                    "file://" + fixture
                ],
                {
                    encoding: "utf8",
                    timeout: 45000,
                    maxBuffer: 8 * 1024 * 1024
                }
            );

            assert.ifError(result.error);

            assert.equal(
                result.status,
                0,
                result.stderr.slice(-1500)
            );

            const match = result.stdout.match(
                /<pre id="results">([\s\S]*?)<\/pre>/
            );

            assert.ok(
                match,
                "Chrome did not emit the result element"
            );

            assert.notEqual(
                match[1],
                "RUNNING",
                "Browser tests did not finish"
            );

            const data = JSON.parse(
                match[1]
                    .replace(/&amp;/g, "&")
                    .replace(/&lt;/g, "<")
                    .replace(/&gt;/g, ">")
            );

            const failures = (
                data.results || []
            ).filter(item => !item.pass);

            assert.equal(
                data.status,
                "COMPLETE",
                JSON.stringify(data).slice(-1600)
            );

            assert.equal(
                data.total,
                19,
                "Missing regression scenarios"
            );

            assert.deepEqual(
                failures,
                [],
                JSON.stringify(failures, null, 2)
            );

            assert.equal(data.passed, 19);
            assert.equal(data.failed, 0);
        } finally {
            fs.rmSync(dir, {
                recursive: true,
                force: true
            });
        }
    }
);
