"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
    path.resolve(
        __dirname,
        "../../src/ui_web/ui.js"
    ),
    "utf8"
);

function extract(startMarker, endMarker) {
    const start = source.indexOf(startMarker);

    assert.notEqual(
        start,
        -1,
        `Missing source start: ${startMarker}`
    );

    const end = source.indexOf(
        endMarker,
        start + startMarker.length
    );

    assert.notEqual(
        end,
        -1,
        `Missing source end: ${endMarker}`
    );

    return source.slice(start, end);
}

const urlCode = extract(
    "function qobuzCatalogUrl(",
    "function qobuzLibrarySpecByKey("
);

const fetchCode = extract(
    "function fetchAllQobuzLibraryItems(",
    "function qobuzWallQualityLabel("
);

const spec = {
    op: "library_albums",
    sectionKind: "library",
    params: {}
};

function createHarness(total, options = {}) {
    const calls = [];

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

        fetchWithTimeout: async function(
            url,
            requestOptions,
            timeout
        ) {
            const parsed = new URL(
                url,
                "http://127.0.0.1"
            );

            const limit = Number(
                parsed.searchParams.get("limit")
            );

            const offset = Number(
                parsed.searchParams.get("offset")
            );

            calls.push({
                limit,
                offset,
                cache: requestOptions.cache,
                timeout
            });

            if (
                options.failOffset !== undefined &&
                offset === options.failOffset
            ) {
                throw new Error(
                    "Simulated provider failure"
                );
            }

            if (options.invalidResponse) {
                return {
                    ok: true,
                    json: async () => ({
                        ok: false
                    })
                };
            }

            const count = Math.max(
                0,
                Math.min(
                    limit,
                    total - offset
                )
            );

            return {
                ok: true,
                json: async () => ({
                    ok: true,
                    total,
                    items: Array.from(
                        { length: count },
                        (_, index) => ({
                            id: offset + index
                        })
                    )
                })
            };
        }
    };

    vm.runInNewContext(
        urlCode + "\n" + fetchCode,
        context
    );

    return {
        context,
        calls
    };
}

test(
    "wall requests retain the original 24-item contract",
    () => {
        assert.match(
            source,
            /var QOBUZ_WALL_PAGE_LIMIT = 24;/
        );

        const harness = createHarness(1700);

        const url = harness.context.qobuzCatalogUrl(
            spec,
            0
        );

        assert.match(
            url,
            /(?:\?|&)limit=24(?:&|$)/
        );

        assert.match(
            url,
            /(?:\?|&)offset=0(?:&|$)/
        );
    }
);

test(
    "full albums retain all 1700 identities in order",
    async () => {
        const harness = createHarness(1700);

        const items = await harness.context
            .fetchAllQobuzLibraryItems(spec);

        assert.equal(items.length, 1700);
        assert.equal(harness.calls.length, 17);

        assert.deepEqual(
            Array.from(items, item => item.id),
            Array.from(
                { length: 1700 },
                (_, index) => index
            )
        );

        assert.deepEqual(
            harness.calls.map(call => call.offset),
            Array.from(
                { length: 17 },
                (_, index) => index * 100
            )
        );

        assert.ok(
            harness.calls.every(
                call => call.limit === 100
            )
        );
    }
);

test(
    "full tracks retain all 148 identities in order",
    async () => {
        const harness = createHarness(148);

        const items = await harness.context
            .fetchAllQobuzLibraryItems({
                ...spec,
                op: "library_tracks"
            });

        assert.equal(items.length, 148);
        assert.equal(harness.calls.length, 2);

        assert.deepEqual(
            harness.calls.map(call => call.offset),
            [0, 100]
        );
    }
);

test(
    "empty library completes after one bounded page",
    async () => {
        const harness = createHarness(0);

        const items = await harness.context
            .fetchAllQobuzLibraryItems(spec);

        assert.equal(items.length, 0);
        assert.equal(harness.calls.length, 1);
    }
);

test(
    "request timeout and cache semantics stay unchanged",
    async () => {
        const harness = createHarness(125);

        await harness.context
            .fetchAllQobuzLibraryItems(spec);

        assert.ok(
            harness.calls.every(
                call =>
                    call.timeout === 7000 &&
                    call.cache === "no-store"
            )
        );
    }
);

test(
    "provider failure rejects instead of reporting partial completion",
    async () => {
        const harness = createHarness(
            250,
            { failOffset: 100 }
        );

        await assert.rejects(
            harness.context.fetchAllQobuzLibraryItems(
                spec
            ),
            /Simulated provider failure/
        );

        assert.deepEqual(
            harness.calls.map(call => call.offset),
            [0, 100]
        );
    }
);

test(
    "malformed response remains an error",
    async () => {
        const harness = createHarness(
            100,
            { invalidResponse: true }
        );

        await assert.rejects(
            harness.context.fetchAllQobuzLibraryItems(
                spec
            ),
            /Invalid Qobuz library response/
        );
    }
);

test(
    "non-library requests remain rejected",
    async () => {
        const harness = createHarness(100);

        await assert.rejects(
            harness.context.fetchAllQobuzLibraryItems({
                op: "discover_albums",
                sectionKind: "curated"
            }),
            /Invalid Qobuz library section/
        );

        assert.equal(harness.calls.length, 0);
    }
);

test(
    "wall scheduler and safety ceiling remain present",
    () => {
        assert.match(
            source,
            /var QOBUZ_WALL_FETCH_CONCURRENCY = 4;/
        );

        assert.match(
            source,
            /var QOBUZ_LIBRARY_FULL_MAX_PAGES = 500;/
        );

        assert.match(
            source,
            /var QOBUZ_LIBRARY_FULL_PAGE_LIMIT = 100;/
        );
    }
);


function createSparseLibraryHarness(
    total,
    missingPositions,
    emptyPageOffsets = []
) {
    const missing = new Set(missingPositions);
    const empty = new Set(emptyPageOffsets);
    const calls = [];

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

        fetchWithTimeout: async function(url) {
            const parsed = new URL(
                url,
                "http://127.0.0.1"
            );

            const offset = Number(
                parsed.searchParams.get("offset")
            );

            const limit = Number(
                parsed.searchParams.get("limit")
            );

            calls.push({ offset, limit });

            const items = [];

            if (!empty.has(offset)) {
                for (
                    let position = offset;
                    position < Math.min(
                        total,
                        offset + limit
                    );
                    position++
                ) {
                    if (!missing.has(position)) {
                        items.push({
                            id: position
                        });
                    }
                }
            }

            return {
                ok: true,
                json: async () => ({
                    ok: true,
                    total,
                    offset,
                    limit,
                    items
                })
            };
        }
    };

    vm.runInNewContext(
        urlCode + "\n" + fetchCode,
        context
    );

    return {
        context,
        calls
    };
}

test(
    "sparse Qobuz library pages preserve positional traversal",
    async () => {
        const harness = createSparseLibraryHarness(
            1700,
            [767]
        );

        const items = await harness.context
            .fetchAllQobuzLibraryItems(spec);

        const identities = Array.from(
            items,
            item => item.id
        );

        assert.equal(items.length, 1699);
        assert.equal(harness.calls.length, 17);

        assert.deepEqual(
            harness.calls.map(call => call.offset),
            Array.from(
                { length: 17 },
                (_, index) => index * 100
            )
        );

        assert.equal(identities[0], 0);
        assert.equal(identities.at(-1), 1699);
        assert.ok(!identities.includes(767));

        assert.equal(
            new Set(identities).size,
            identities.length
        );
    }
);

test(
    "24 and 100 item traversal agree across sparse positions",
    async () => {
        const omitted = [767, 1499];

        const large = createSparseLibraryHarness(
            1700,
            omitted
        );

        const small = createSparseLibraryHarness(
            1700,
            omitted
        );

        small.context.QOBUZ_LIBRARY_FULL_PAGE_LIMIT = 24;

        const largeItems = await large.context
            .fetchAllQobuzLibraryItems(spec);

        const smallItems = await small.context
            .fetchAllQobuzLibraryItems(spec);

        assert.equal(largeItems.length, 1698);
        assert.equal(smallItems.length, 1698);

        assert.deepEqual(
            Array.from(largeItems, item => item.id),
            Array.from(smallItems, item => item.id)
        );

        assert.equal(large.calls.length, 17);
        assert.equal(small.calls.length, 71);

        assert.equal(
            largeItems.at(-1).id,
            1699
        );

        assert.equal(
            smallItems.at(-1).id,
            1699
        );
    }
);

test(
    "empty nonterminal pages reject rather than hide missing results",
    async () => {
        const harness = createSparseLibraryHarness(
            250,
            [],
            [100]
        );

        await assert.rejects(
            harness.context.fetchAllQobuzLibraryItems(
                spec
            ),
            /empty page before its declared total/
        );

        assert.deepEqual(
            harness.calls.map(call => call.offset),
            [0, 100]
        );
    }
);
