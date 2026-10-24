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
const cssSource = fs.readFileSync(
    path.join(root, "src/ui_web/srova.css"), "utf8"
);

function extract(begin, end) {
    const start = source.indexOf(begin);
    assert.ok(start >= 0, `Missing ${begin}`);

    const finish = source.indexOf(
        end, start + begin.length
    );

    assert.ok(finish > start, `Missing ${end}`);

    return source.slice(start, finish).trim();
}

const dismissal = extract(
    "function closeActivePopover() {",
    "\nfunction queueTracksContainLocal("
);

const positioning = extract(
    "function positionQueuePopover(anchorEl, popover) {",
    "\nfunction showQueuePopover("
);

const outsideClick =
    'document.addEventListener("click", function() { closeActivePopover(); });';

assert.ok(
    source.includes(outsideClick),
    "Existing outside-click handler missing"
);

const functions = [
    dismissal,
    positioning,
    outsideClick
].join("\n\n");

const css = [
    ".queuePopover",
    ".queuePopoverBtn"
].map(selector => {
    const begin = cssSource.indexOf(selector + " {");

    assert.ok(begin >= 0, `Missing ${selector}`);

    const end = cssSource.indexOf("}", begin);

    assert.ok(end > begin);

    return cssSource.slice(begin, end + 1);
}).join("\n");

function browserFixture() {
    const safeFunctions = JSON.stringify(functions)
        .replace(/</g, "\\u003c");

    const safeCss = JSON.stringify(css)
        .replace(/</g, "\\u003c");

    return `<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>SROVA W21 Lifecycle Regression</title>
</head>
<body>
<pre id="results">RUNNING</pre>
<script>
(function () {
"use strict";

const functions = ${safeFunctions};
const css = ${safeCss};
const results = [];

function check(condition, message) {
    if (!condition) {
        throw new Error(message);
    }
}

function makeFrame(width, height, x, y) {
    const frame = document.createElement("iframe");

    frame.style.width = width + "px";
    frame.style.height = height + "px";
    frame.style.border = "0";
    frame.style.display = "block";

    document.body.appendChild(frame);

    const win = frame.contentWindow;
    const doc = frame.contentDocument;

    doc.open();
    doc.write(
        "<!doctype html><html><head><style>" +
        ":root{" +
        "--srova-surface:#222;" +
        "--srova-border-s:#777;" +
        "--srova-cream-dim:#eee;" +
        "--srova-body:Arial;" +
        "}" +
        "body{margin:0;}" +
        css +
        "</style></head><body></body></html>"
    );
    doc.close();

    doc.body.style.height = "1800px";
    doc.body.style.width = width + "px";

    const pending = new Map();
    let nextId = 0;

    win.requestAnimationFrame = function(callback) {
        const id = ++nextId;
        pending.set(id, callback);
        return id;
    };

    win.cancelAnimationFrame = function(id) {
        pending.delete(id);
    };

    function flush() {
        const callbacks = Array.from(pending.values());
        pending.clear();

        for (const callback of callbacks) {
            callback(win.performance.now());
        }
    }

    const listeners = new Set();

    function track(target, label) {
        if (!target) {
            return;
        }

        const originalAdd =
            target.addEventListener.bind(target);

        const originalRemove =
            target.removeEventListener.bind(target);

        target.addEventListener = function(
            type, handler, options
        ) {
            if (
                type === "scroll" ||
                type === "resize" ||
                type === "keydown"
            ) {
                listeners.add({
                    label: label,
                    type: type,
                    handler: handler
                });
            }

            return originalAdd(type, handler, options);
        };

        target.removeEventListener = function(
            type, handler, options
        ) {
            for (const entry of listeners) {
                if (
                    entry.label === label &&
                    entry.type === type &&
                    entry.handler === handler
                ) {
                    listeners.delete(entry);
                }
            }

            return originalRemove(type, handler, options);
        };
    }

    track(win, "window");
    track(doc, "document");
    track(win.visualViewport, "visualViewport");

    win.eval(
        "var activePopover = null;\\n" +
        functions
    );

    const anchor = doc.createElement("button");
    anchor.textContent = "Menu trigger";
    anchor.style.position = "absolute";
    anchor.style.left = x + "px";
    anchor.style.top = y + "px";
    anchor.style.width = "20px";
    anchor.style.height = "20px";

    doc.body.appendChild(anchor);

    function makeMenu(count) {
        const menu = doc.createElement("div");
        menu.className = "queuePopover";

        for (let index = 0; index < count; index++) {
            const button = doc.createElement("button");
            button.className = "queuePopoverBtn";
            button.textContent = "Action " + (index + 1);
            menu.appendChild(button);
        }

        return menu;
    }

    function open(menu) {
        win.positionQueuePopover(anchor, menu);

        check(
            win.activePopover === menu,
            "New menu did not become active"
        );
    }

    return {
        frame,
        win,
        doc,
        anchor,
        makeMenu,
        open,
        flush,
        listenerCount: function() {
            return listeners.size;
        },
        pendingCount: function() {
            return pending.size;
        },
        dispose: function() {
            win.closeActivePopover();
            frame.remove();
        }
    };
}

function scenario(name, execute) {
    try {
        const detail = execute();

        results.push({
            name: name,
            pass: true,
            detail: detail || ""
        });
    } catch (error) {
        results.push({
            name: name,
            pass: false,
            error: String(error),
            stack: String(error.stack || "")
        });
    }
}

scenario("repeated_open_close_listener_cleanup", function() {
    const f = makeFrame(400, 300, 330, 235);

    try {
        let expectedListeners = 0;

        for (let n = 0; n < 15; n++) {
            const menu = f.makeMenu(6);
            f.open(menu);

            const count = f.listenerCount();

            check(count >= 4, "Expected lifecycle listeners");

            if (n === 0) {
                expectedListeners = count;
            }

            check(
                count === expectedListeners,
                "Listener count grew during repeated opening"
            );

            f.win.closeActivePopover();

            check(!menu.isConnected, "Menu remains attached");

            check(
                menu._srovaPopoverCleanup === null,
                "Cleanup callback retained"
            );

            check(
                f.listenerCount() === 0,
                "Lifecycle listeners leaked"
            );

            check(
                f.pendingCount() === 0,
                "Animation callback leaked"
            );
        }

        return "15 complete open/close cycles";
    } finally {
        f.dispose();
    }
});

scenario("internal_menu_scroll_no_reposition", function() {
    const f = makeFrame(360, 260, 315, 185);

    try {
        const menu = f.makeMenu(15);
        f.open(menu);

        menu.scrollTop = menu.scrollHeight;

        check(
            menu.scrollTop > 0,
            "Long menu not internally scrollable"
        );

        menu.dispatchEvent(
            new f.win.Event("scroll", {bubbles: false})
        );

        check(
            f.pendingCount() === 0,
            "Internal scroll incorrectly repositioned menu"
        );

        check(
            f.win.activePopover === menu,
            "Internal scroll dismissed menu"
        );

        return "Menu scroll preserved without reposition";
    } finally {
        f.dispose();
    }
});

scenario("descendant_scroll_no_reposition", function() {
    const f = makeFrame(360, 260, 315, 185);

    try {
        const menu = f.makeMenu(15);
        f.open(menu);

        menu.lastElementChild.dispatchEvent(
            new f.win.Event("scroll", {bubbles: false})
        );

        check(
            f.pendingCount() === 0,
            "Descendant scroll triggered reposition"
        );

        check(
            f.win.activePopover === menu,
            "Descendant scroll dismissed menu"
        );

        return "Descendant scroll ignored correctly";
    } finally {
        f.dispose();
    }
});

scenario("outside_click_dismissal", function() {
    const f = makeFrame(700, 500, 180, 180);

    try {
        const menu = f.makeMenu(3);
        f.open(menu);

        const outside = f.doc.createElement("button");
        outside.textContent = "Outside";
        f.doc.body.appendChild(outside);

        outside.dispatchEvent(
            new f.win.MouseEvent(
                "click", {bubbles: true}
            )
        );

        check(!menu.isConnected, "Outside click did not close");

        check(
            f.win.activePopover === null,
            "Active menu reference retained"
        );

        check(
            f.listenerCount() === 0,
            "Listeners retained after outside click"
        );

        return "Production document-click handler verified";
    } finally {
        f.dispose();
    }
});

scenario("detached_anchor_cleanup", function() {
    const f = makeFrame(700, 500, 180, 180);

    try {
        const menu = f.makeMenu(3);
        f.open(menu);

        f.anchor.remove();

        f.win.dispatchEvent(
            new f.win.Event("resize")
        );

        f.flush();

        check(!menu.isConnected, "Detached menu remains");

        check(
            f.win.activePopover === null,
            "Detached anchor retained active menu"
        );

        check(
            f.listenerCount() === 0,
            "Detached-anchor cleanup leaked listeners"
        );

        return "Detached anchor dismissed and cleaned";
    } finally {
        f.dispose();
    }
});

scenario("scroll_anchor_out_of_view", function() {
    const f = makeFrame(700, 500, 180, 140);

    try {
        const menu = f.makeMenu(3);
        f.open(menu);

        f.win.scrollTo(0, 550);

        check(
            f.win.scrollY > 200,
            "Document did not scroll"
        );

        check(
            f.anchor.getBoundingClientRect().bottom < 0,
            "Anchor did not leave viewport"
        );

        f.win.dispatchEvent(
            new f.win.Event("scroll")
        );

        f.flush();

        check(
            !menu.isConnected,
            "Menu remained after anchor left viewport"
        );

        check(
            f.listenerCount() === 0,
            "Scroll dismissal leaked listeners"
        );

        return "Scrolled-out anchor dismissed";
    } finally {
        f.dispose();
    }
});

scenario("new_menu_replaces_previous", function() {
    const f = makeFrame(700, 500, 180, 180);

    try {
        const first = f.makeMenu(3);
        const second = f.makeMenu(6);

        f.open(first);

        const expectedListeners = f.listenerCount();

        f.win.closeActivePopover();

        check(!first.isConnected, "Old menu remains");

        check(
            f.listenerCount() === 0,
            "Old menu listeners remain"
        );

        f.open(second);

        check(
            f.win.activePopover === second,
            "Replacement menu not active"
        );

        check(
            f.listenerCount() === expectedListeners,
            "Replacement accumulated listeners"
        );

        check(
            f.doc.querySelectorAll(".queuePopover").length === 1,
            "Duplicate popovers present"
        );

        return "Single active menu and stable listeners";
    } finally {
        f.dispose();
    }
});

scenario("mobile_synthetic_pointer_targeting", function() {
    const f = makeFrame(360, 260, 315, 185);

    try {
        const menu = f.makeMenu(12);
        const last = menu.lastElementChild;

        let actions = 0;

        last.addEventListener("click", function() {
            actions += 1;
        });

        f.open(menu);

        menu.scrollTop = menu.scrollHeight;

        const rect = last.getBoundingClientRect();

        check(
            rect.bottom <=
                menu.getBoundingClientRect().bottom + 1,
            "Last action inaccessible"
        );

        const x = (rect.left + rect.right) / 2;
        const y = (rect.top + rect.bottom) / 2;

        const hit = f.doc.elementFromPoint(x, y);

        check(
            hit &&
            (hit === last || last.contains(hit)),
            "Browser hit-test missed final action"
        );

        check(
            typeof f.win.PointerEvent === "function",
            "PointerEvent unavailable"
        );

        for (const type of ["pointerdown", "pointerup"]) {
            hit.dispatchEvent(
                new f.win.PointerEvent(type, {
                    bubbles: true,
                    pointerType: "touch",
                    isPrimary: true
                })
            );
        }

        check(
            actions === 0,
            "Pointer events invoked click prematurely"
        );

        hit.dispatchEvent(
            new f.win.MouseEvent("click", {
                bubbles: true
            })
        );

        check(actions === 1, "Final action not invoked once");

        check(
            !menu.isConnected,
            "Menu not dismissed after action"
        );

        return "Real hit-test, synthetic pointer and click";
    } finally {
        f.dispose();
    }
});

const failures = results.filter(item => !item.pass);

document.getElementById("results").textContent =
    JSON.stringify({
        status: "COMPLETE",
        total: results.length,
        passed: results.length - failures.length,
        failed: failures.length,
        results: results
    });

})();
</script>
</body>
</html>`;
}

const chrome = process.env.W21_CHROME_BIN ||
    "google-chrome";

const version = spawnSync(
    chrome,
    ["--version"],
    {encoding: "utf8", timeout: 10000}
);

const hasChrome = !version.error && version.status === 0;

test(
    "W21 menu lifecycle: eight real-browser scenarios",
    {
        skip: hasChrome
            ? false
            : "Chrome unavailable"
    },
    () => {
        const dir = fs.mkdtempSync(
            path.join(os.tmpdir(), "srova-w21-life-")
        );

        try {
            const html = path.join(dir, "fixture.html");

            fs.writeFileSync(html, browserFixture());

            const run = spawnSync(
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
                    "file://" + html
                ],
                {
                    encoding: "utf8",
                    timeout: 45000,
                    maxBuffer: 8 * 1024 * 1024
                }
            );

            assert.ifError(run.error);

            assert.equal(
                run.status,
                0,
                run.stderr.slice(-1500)
            );

            const match = run.stdout.match(
                /<pre id="results">([\s\S]*?)<\/pre>/
            );

            assert.ok(match, "No browser results");

            assert.notEqual(
                match[1],
                "RUNNING",
                "Browser did not complete"
            );

            const data = JSON.parse(
                match[1]
                    .replace(/&amp;/g, "&")
                    .replace(/&lt;/g, "<")
                    .replace(/&gt;/g, ">")
            );

            for (const item of data.results || []) {
                console.log(
                    item.name + ": " +
                    (item.pass ? "PASS" : "FAIL")
                );
            }

            assert.equal(data.status, "COMPLETE");
            assert.equal(data.total, 8);
            assert.equal(data.passed, 8);

            assert.deepEqual(
                data.results.filter(item => !item.pass),
                []
            );

            assert.equal(data.failed, 0);
        } finally {
            fs.rmSync(dir, {
                recursive: true,
                force: true
            });
        }
    }
);
