"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const uiPath = path.resolve(__dirname, "../../src/ui_web/ui.js");
const cssPath = path.resolve(__dirname, "../../src/ui_web/srova.css");

const source = fs.readFileSync(uiPath, "utf8");
const css = fs.readFileSync(cssPath, "utf8");

function extract(start, finish) {
    const first = source.indexOf(start);
    const last = source.indexOf(finish, first);
    assert.ok(first >= 0, "Start marker exists: " + start);
    assert.ok(last > first, "End marker exists: " + finish);
    return source.slice(first, last);
}

const actualAvailabilityFunctions = extract(
    "function _dacDisplayName(name, driver, device) {",
    "function updateBitPerfectReadout("
);

const actualStandbyTechFunction = extract(
    "function clearPlaybackTechDisplay() {",
    "function applyStandbyPlayerBar() {"
);

function makeElement() {
    const element = {
        className: "",
        textContent: "",
        classList: null
    };

    element.classList = {
        contains(name) {
            return element.className.split(/\s+/).includes(name);
        },
        add(name) {
            if (!this.contains(name)) {
                element.className =
                    (element.className + " " + name).trim();
            }
        },
        remove(name) {
            element.className = element.className
                .split(/\s+/)
                .filter(part => part && part !== name)
                .join(" ");
        }
    };

    return element;
}

function deferred() {
    let resolve;
    let reject;

    const promise = new Promise((yes, no) => {
        resolve = yes;
        reject = no;
    });

    return {promise, resolve, reject};
}

async function drain() {
    for (let i = 0; i < 7; i++) {
        await new Promise(resolve => setImmediate(resolve));
    }
}

function status(name = "FiiO K11 R2R", device = "hw:1,0") {
    return {
        dac_name: name,
        alsa_driver: "alsa_mmap",
        alsa_device: device,
        dac_locked: false
    };
}

function output(name = "FiiO K11 R2R", available = true) {
    return {
        ...status(name),
        output_selected: true,
        device_available: available
    };
}

function harness() {
    const calls = [];
    const dac = makeElement();
    const nowPlaying = makeElement();
    const meta = makeElement();

    meta.textContent = "READY";

    const document = {
        hidden: false,
        body: {
            classList: {
                remove() {}
            }
        },
        getElementById(id) {
            return id === "playerMeta" ? meta : null;
        }
    };

    const context = {
        document,
        playerDacName: dac,
        nowPlayingDacName: nowPlaying,
        exclusiveLock: {
            classList: {
                contains() {
                    return false;
                }
            }
        },
        settingsView: {
            style: {
                display: "none"
            }
        },
        currentSettingsTab: "audio",
        currentDacName: "",
        currentDacLocked: false,
        _dacStatusRevision: 0,
        _dacStatusIdentity: "",
        _dacAvailabilityIdentity: "",
        _dacAvailabilityState: "unknown",
        _dacAvailabilityGeneration: 0,
        _dacAvailabilityInFlight: false,
        _dacAvailabilityRefreshQueued: false,
        _dacAvailabilityForceQueued: false,
        _dacAvailabilityIntervalMs: 7000,
        lastTechText: "",
        lastTechClass: "hidden",
        albumTechInfo: null,
        nowPlayingQuality: null,
        fetchWithTimeout(url, options, timeout) {
            assert.equal(url, "/api/audio/output");
            assert.equal(options.cache, "no-store");
            assert.equal(timeout, 4000);
            const pending = deferred();
            calls.push({url, options, timeout, pending});
            return pending.promise;
        }
    };

    vm.createContext(context);

    vm.runInContext(
        actualAvailabilityFunctions +
        "\n" +
        actualStandbyTechFunction,
        context,
        {timeout: 1500}
    );

    return {
        context,
        calls,
        dac,
        nowPlaying,
        meta,
        status(value = status()) {
            context.updateDacStateFromStatus(value);
        },
        answer(index, value) {
            assert.ok(calls[index], "Request exists");
            calls[index].pending.resolve({
                ok: true,
                json: () => Promise.resolve(value)
            });
        },
        fail(index) {
            assert.ok(calls[index], "Request exists");
            calls[index].pending.reject(
                new Error("Simulated read-only GET failure")
            );
        },
        standby() {
            context.clearPlaybackTechDisplay();
        },
        assertNoWrites() {
            assert.ok(
                calls.every(call =>
                    call.url === "/api/audio/output" &&
                    call.options.cache === "no-store"
                )
            );
        }
    };
}

test("UNKNOWN startup blanks name and READY before availability GET resolves", () => {
    const h = harness();
    h.status();

    assert.equal(h.calls.length, 1);
    assert.equal(h.context._dacAvailabilityState, "unknown");
    assert.equal(h.context.currentDacName, "FiiO K11 R2R");
    assert.equal(h.dac.textContent, "");
    assert.equal(h.meta.textContent, "");
    assert.match(h.dac.className, /dacAvailabilityBlank/);
    assert.equal(h.nowPlaying.textContent, "FIIO K11 R2R");
    h.assertNoWrites();
});

test("AVAILABLE restores name and normal standby READY", async () => {
    const h = harness();
    h.status();
    h.answer(0, output());
    await drain();

    assert.equal(h.context._dacAvailabilityState, "available");
    assert.equal(h.dac.textContent, "FIIO K11 R2R");

    h.standby();
    assert.equal(h.meta.textContent, "READY");
    h.assertNoWrites();
});

test("UNAVAILABLE blanks saved K11 even at reused ALSA address", async () => {
    const h = harness();
    h.status(status("FiiO K11 R2R", "hw:1,0"));
    h.answer(0, output("FiiO K11 R2R", false));
    await drain();

    assert.equal(h.context._dacAvailabilityState, "unavailable");
    assert.equal(h.context.currentDacName, "FiiO K11 R2R");
    assert.equal(h.dac.textContent, "");
    assert.equal(h.meta.textContent, "");
    assert.match(h.dac.className, /dacAvailabilityBlank/);

    h.standby();
    assert.equal(h.meta.textContent, "");
    h.status();
    assert.equal(h.meta.textContent, "");
    h.assertNoWrites();
});

test("AVAILABLE to UNAVAILABLE to AVAILABLE restores on reconnect", async () => {
    const h = harness();
    h.status();
    h.answer(0, output());
    await drain();

    h.context._refreshDacAvailability(false);
    assert.equal(h.calls.length, 2);
    h.answer(1, output("FiiO K11 R2R", false));
    await drain();

    assert.equal(h.dac.textContent, "");
    h.standby();
    assert.equal(h.meta.textContent, "");

    h.context._refreshDacAvailability(false);
    assert.equal(h.calls.length, 3);
    h.answer(2, output());
    await drain();

    h.standby();
    assert.equal(h.dac.textContent, "FIIO K11 R2R");
    assert.equal(h.meta.textContent, "READY");
    h.assertNoWrites();
});

test("Missing availability field fails closed as UNKNOWN", async () => {
    const h = harness();
    h.status();
    const result = output();
    delete result.device_available;

    h.answer(0, result);
    await drain();

    assert.equal(h.context._dacAvailabilityState, "unknown");
    assert.equal(h.dac.textContent, "");
    assert.equal(h.meta.textContent, "");
});

test("Mismatched saved identity cannot verify the wrong DAC", async () => {
    const h = harness();
    h.status(status("FiiO K11 R2R", "hw:1,0"));
    h.answer(0, output("FiiO QX13", true));
    await drain();

    assert.equal(h.context._dacAvailabilityState, "unknown");
    assert.equal(h.dac.textContent, "");
    assert.equal(h.context.currentDacName, "FiiO K11 R2R");
});

test("Read-only GET failure changes previously AVAILABLE state to UNKNOWN", async () => {
    const h = harness();
    h.status();
    h.answer(0, output());
    await drain();

    assert.equal(h.context._dacAvailabilityState, "available");

    h.context._refreshDacAvailability(false);
    h.fail(1);
    await drain();

    assert.equal(h.context._dacAvailabilityState, "unknown");
    assert.equal(h.dac.textContent, "");
    assert.equal(h.meta.textContent, "");
});

test("Late K11 response cannot overwrite new QX13 status at hw:1,0", async () => {
    const h = harness();

    h.status(status("FiiO K11 R2R", "hw:1,0"));
    h.status(status("FiiO QX13", "hw:1,0"));

    assert.equal(h.calls.length, 1);
    assert.equal(h.dac.textContent, "");

    h.answer(0, output("FiiO K11 R2R", true));
    await drain();

    assert.equal(h.calls.length, 2);
    assert.equal(h.dac.textContent, "");

    h.answer(1, output("FiiO QX13", true));
    await drain();

    assert.equal(h.context._dacAvailabilityState, "available");
    assert.equal(h.dac.textContent, "FIIO QX13");
    h.assertNoWrites();
});

test("Overlapping refresh requests are queued rather than duplicated", async () => {
    const h = harness();
    h.status();

    h.context._refreshDacAvailability(true);
    h.context._refreshDacAvailability(true);

    assert.equal(h.calls.length, 1);

    h.answer(0, output());
    await drain();

    assert.equal(h.calls.length, 2);

    h.answer(1, output("FiiO K11 R2R", false));
    await drain();

    assert.equal(h.calls.length, 2);
    assert.equal(h.context._dacAvailabilityInFlight, false);
    assert.equal(h.context._dacAvailabilityState, "unavailable");
    assert.equal(h.dac.textContent, "");
    h.assertNoWrites();
});

test("Visible Audio Settings avoids duplicate background discovery", () => {
    const h = harness();
    h.context.settingsView.style.display = "block";

    h.status();

    assert.equal(h.calls.length, 0);
    assert.equal(h.dac.textContent, "");

    const accepted = h.context._dacAcceptAvailabilityOutput(
        output(),
        h.context._dacAvailabilityGeneration,
        h.context._dacStatusIdentity
    );

    assert.equal(accepted, true);
    assert.equal(h.dac.textContent, "FIIO K11 R2R");

    h.context._refreshDacAvailability(false);
    assert.equal(h.calls.length, 0);
    h.assertNoWrites();
});

test("Hidden browser does not start new availability discovery", () => {
    const h = harness();
    h.context.document.hidden = true;
    h.status();

    assert.equal(h.calls.length, 0);
    assert.equal(h.context._dacAvailabilityState, "unknown");
    assert.equal(h.dac.textContent, "");
});

test("Scoped CSS retains blank DAC box without global empty-state changes", () => {
    assert.match(
        css,
        /#playerBar \.audioInfoStack #playerDacName\.dacAvailabilityBlank:empty\s*\{[^}]*display:\s*inline-flex\s*!important;[^}]*width:\s*104px\s*!important;/s
    );

    assert.match(
        css,
        /\.audioInfoBox:empty\s*\{\s*display:\s*none\s*!important;/
    );

    assert.match(
        source,
        /setInterval\(pollStatus,\s*1000\);/
    );

    assert.match(
        source,
        /visibilitychange[\s\S]*?_refreshDacAvailability\(true\)/
    );
});
