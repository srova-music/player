"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
    path.resolve(__dirname, "../../src/ui_web/ui.js"),
    "utf8"
);

function extract(begin, finish) {
    const a = source.indexOf(begin);
    assert.ok(a >= 0, "Missing " + begin);
    const b = source.indexOf(finish, a + begin.length);
    assert.ok(b > a, "Missing " + finish);
    return source.slice(a, b);
}

const code =
    extract(
        "function qobuzCatalogUrl(",
        "function qobuzLibrarySpecByKey("
    ) + "\n" +
    extract(
        "function fetchAllQobuzLibraryItems(",
        "function qobuzWallQualityLabel("
    );

const spec = {
    op: "library_albums",
    sectionKind: "library",
    params: {}
};

function harness(total, options = {}) {
    const calls = [];
    let active = 0;
    let maximum = 0;

    const context = {
        Promise,
        Number,
        Error,
        encodeURIComponent,
        QOBUZ_WALL_PAGE_LIMIT: 24,
        QOBUZ_LIBRARY_FULL_PAGE_LIMIT: 100,
        QOBUZ_LIBRARY_FULL_MAX_PAGES: 500,
        QOBUZ_LIBRARY_FULL_FETCH_CONCURRENCY: 3,
        QOBUZ_LIBRARY_PARALLEL_MIN_PAGES: 4,

        fetchWithTimeout: async (url, opts, timeout) => {
            const parsed = new URL(
                url, "http://127.0.0.1"
            );
            const offset = Number(
                parsed.searchParams.get("offset")
            );
            const limit = Number(
                parsed.searchParams.get("limit")
            );

            assert.equal(limit, 100);
            assert.equal(timeout, 7000);
            assert.equal(opts.cache, "no-store");

            calls.push(offset);
            active++;
            maximum = Math.max(maximum, active);

            try {
                const delay = offset === 200
                    ? 1
                    : offset === 100
                        ? 12
                        : offset === 300
                            ? 7
                            : 3;

                await new Promise(resolve =>
                    setTimeout(resolve, delay)
                );

                if (options.failOffset === offset) {
                    throw new Error("Simulated failure");
                }

                const resultTotal =
                    options.changedTotalOffset === offset
                        ? total + 1
                        : total;

                const items = [];

                if (options.emptyOffset !== offset) {
                    for (
                        let position = offset;
                        position < Math.min(
                            total, offset + limit
                        );
                        position++
                    ) {
                        if (
                            position !==
                            options.missingPosition
                        ) {
                            items.push({ id: position });
                        }
                    }
                }

                return {
                    ok: true,
                    json: async () => ({
                        ok: true,
                        total: resultTotal,
                        offset,
                        limit,
                        items
                    })
                };
            } finally {
                active--;
            }
        }
    };

    vm.runInNewContext(code, context);

    return {
        calls,
        maximum: () => maximum,
        load: () =>
            context.fetchAllQobuzLibraryItems(spec)
    };
}

test("large library runs at most three concurrent pages", async () => {
    const h = harness(1700);
    const items = await h.load();

    assert.equal(items.length, 1700);
    assert.equal(h.calls.length, 17);
    assert.equal(h.maximum(), 3);
    assert.deepEqual(
        Array.from(items, item => item.id),
        Array.from({ length: 1700 }, (_, i) => i)
    );
});

test("small library retains sequential requests", async () => {
    const h = harness(148);
    const items = await h.load();

    assert.equal(items.length, 148);
    assert.deepEqual(h.calls, [0, 100]);
    assert.equal(h.maximum(), 1);
});

test("parallel sparse pages preserve offset ordering", async () => {
    const h = harness(
        1700,
        { missingPosition: 744 }
    );
    const items = await h.load();

    assert.equal(items.length, 1699);
    assert.equal(h.maximum(), 3);
    assert.equal(items[744].id, 745);
    assert.equal(items[743].id, 743);
});

test("failed parallel page rejects without new work", async () => {
    const h = harness(
        1700,
        { failOffset: 200 }
    );

    await assert.rejects(
        h.load(),
        /Simulated failure/
    );

    assert.deepEqual(
        [...h.calls].sort((a, b) => a - b),
        [0, 100, 200, 300]
    );
});

test("changing provider totals rejects collection", async () => {
    const h = harness(
        1700,
        { changedTotalOffset: 200 }
    );

    await assert.rejects(
        h.load(),
        /total changed during loading/
    );
});

test("premature empty parallel page is rejected", async () => {
    const h = harness(
        1700,
        { emptyOffset: 200 }
    );

    await assert.rejects(
        h.load(),
        /empty page before its declared total/
    );
});

test("page ceiling blocks oversized collections", async () => {
    const h = harness(50100);

    await assert.rejects(
        h.load(),
        /exceeds the safe page limit/
    );

    assert.deepEqual(h.calls, [0]);
});
