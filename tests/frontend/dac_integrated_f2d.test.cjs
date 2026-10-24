"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
    path.resolve(__dirname, "../../src/ui_web/ui.js"), "utf8"
);
const start = source.indexOf("function buildDacSection() {");
const end = source.indexOf("\nfunction buildLastfmFeatureNote(text)", start);
assert.ok(start >= 0 && end > start, "Actual DAC section boundaries");
const actualSection = source.slice(start, end);

class Element {
    constructor(tag) {
        this.tag = tag;
        this.children = [];
        this.attributes = {};
        this.style = {display: "block"};
        this.className = "";
        this.textContent = "";
        this._html = "";
        this._value = "";
        this.selected = false;
        this.disabled = false;
        this.hidden = false;
        this.listeners = {};
        const classes = new Set();
        this.classList = {
            add: (...names) => names.forEach(n => classes.add(n)),
            remove: (...names) => names.forEach(n => classes.delete(n)),
            contains: name => classes.has(name),
            toggle: (name, enabled) => {
                if (enabled) classes.add(name);
                else classes.delete(name);
            }
        };
    }
    appendChild(child) {
        this.children.push(child);
        child.parentNode = this;
        return child;
    }
    insertBefore(child, ref) {
        const i = this.children.indexOf(ref);
        if (i < 0) return this.appendChild(child);
        this.children.splice(i, 0, child);
        child.parentNode = this;
        return child;
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return this.attributes[name] ?? null; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    contains(target) {
        if (target === this) return true;
        return this.children.some(child => child.contains(target));
    }
    set innerHTML(value) {
        this._html = String(value);
        this.children = [];
    }
    get innerHTML() { return this._html; }
    get firstChild() { return this.children[0] || null; }
    get options() {
        const gather = list => list.flatMap(child =>
            child.tag === "option" ? [child] : gather(child.children)
        );
        return gather(this.children);
    }
    get selectedIndex() {
        const options = this.options;
        const selected = options.findIndex(option => option.selected);
        return selected >= 0 ? selected : options.length ? 0 : -1;
    }
    get value() {
        if (this.tag !== "select") return this._value;
        const option = this.options[this.selectedIndex];
        return option ? option.value : "";
    }
    set value(value) {
        if (this.tag !== "select") {
            this._value = String(value);
            return;
        }
        let matched = false;
        for (const option of this.options) {
            const match = !matched && option.value === String(value);
            option.selected = match;
            if (match) matched = true;
        }
    }
}

function clone(object) {
    return JSON.parse(JSON.stringify(object));
}

function snapshot(name, address = "hw:1,0", discovered = null) {
    const devices = discovered || [{name, device: address, recommended: true}];
    return {
        output: {
            output_selected: true,
            alsa_driver: "alsa_mmap",
            alsa_device: address,
            dac_name: name,
            device_available: true,
            device_selectable: true,
            device_recommended: true,
            dac_locked: false,
            playing: false,
            exclusive: false
        },
        devices: {
            warning_version: 1,
            recommended_only: true,
            devices: clone(devices)
        }
    };
}

function deferred() {
    let resolve;
    const promise = new Promise(r => { resolve = r; });
    return {promise, resolve};
}

async function settle() {
    for (let i = 0; i < 16; i++) await Promise.resolve();
}

function find(root, predicate) {
    if (predicate(root)) return root;
    for (const child of root.children) {
        const found = find(child, predicate);
        if (found) return found;
    }
    return null;
}

function setup(initial) {
    let backend = clone(initial);
    const queuedOutputs = [];
    const calls = [];
    const timers = [];
    let rejection = null;
    let warningCallbacks = null;
    let nextTimer = 0;
    const settingsView = new Element("div");
    const document = {
        hidden: false,
        activeElement: null,
        createElement: tag => new Element(tag)
    };
    let playerName = "";
    const context = {
        document,
        settingsView,
        currentSettingsTab: "audio",
        currentSrovaView: "settings",
        currentDacName: "",
        currentDacLocked: false,

        // F3 compatibility: this legacy fixture evaluates only the DAC
        // Settings section, not the complete application globals.
        // Actual F3 availability logic is tested in its own suite.
        _dacStatusIdentity: "",
        _dacAvailabilityIdentity: "",
        _dacAvailabilityState: "unknown",
        _dacAvailabilityGeneration: 0,
        _dacOutputIdentity: s => JSON.stringify([
            String((s && s.dac_name) || ""),
            String((s && s.alsa_driver) || ""),
            String((s && s.alsa_device) || "")
        ]),
        _dacAcceptAvailabilityOutput: () => false,
        _dacAvailabilityUnknown: () => {},
        _refreshDacAvailability: () => {},

        SROVA_OTHER_AUDIO_OUTPUT_WARNING_VERSION: 1,
        _dacDisplayName: (name, driver, device) =>
            String(name || device || ""),
        _escapeText: value => String(value || ""),
        buildSrovaVolumeSafetyPanel: () => new Element("div"),
        showOtherAudioOutputsWarning: (accept, cancel) => {
            warningCallbacks = {accept, cancel};
        },
        syncDacNameDisplay: () => {
            playerName = context.currentDacName;
        },
        setInterval: (callback, ms) => {
            const entry = {id: ++nextTimer, callback, ms, active: true};
            timers.push(entry);
            return entry.id;
        },
        clearInterval: id => {
            for (const timer of timers) {
                if (timer.id === id) timer.active = false;
            }
        },
        setTimeout: (callback, ms) => {
            const entry = {id: ++nextTimer, callback, ms, active: true, once: true};
            timers.push(entry);
            return entry.id;
        },
        clearTimeout: id => {
            for (const timer of timers) {
                if (timer.id === id) timer.active = false;
            }
        },
        fetch: (url, options = {}) => {
            const method = options.method || "GET";
            calls.push({
                url,
                method,
                body: options.body || null
            });

            if (method === "POST") {
                const body = JSON.parse(options.body || "{}");
                let result;

                if (url === "/api/audio/output") {
                    if (rejection !== null) {
                        result = {error: rejection};
                        rejection = null;
                    } else {
                        backend.output = Object.assign(
                            {}, backend.output, {
                                output_selected: true,
                                alsa_driver: body.alsa_driver,
                                alsa_device: body.alsa_device,
                                dac_name: body.dac_name,
                                device_available: true
                            }
                        );
                        result = {ok: true};
                    }
                } else if (url === "/api/audio/device-filter") {
                    if (
                        body.recommended_only === false &&
                        (body.warning_acknowledged !== true ||
                         body.warning_version !== 1)
                    ) {
                        result = {error: "Volume Safety acknowledgement required"};
                    } else {
                        backend.devices.recommended_only =
                            body.recommended_only !== false;
                        result = {
                            ok: true,
                            recommended_only: backend.devices.recommended_only
                        };
                    }
                } else {
                    throw new Error("Unexpected POST: " + url);
                }

                return Promise.resolve({
                    ok: true,
                    json: () => Promise.resolve(result)
                });
            }

            if (method !== "GET") {
                throw new Error("Unexpected method: " + method);
            }
            let payload;
            if (url === "/api/audio/output") {
                payload = queuedOutputs.length ?
                    queuedOutputs.shift() : clone(backend.output);
            } else if (url === "/api/audio/devices") {
                payload = clone(backend.devices);
            } else {
                throw new Error("Unexpected fetch: " + url);
            }
            return Promise.resolve({
                ok: true,
                json: () => Promise.resolve(payload)
            });
        }
    };
    const build = vm.runInNewContext(
        actualSection + "\nbuildDacSection;", context,
        {timeout: 1500}
    );
    const env = {
        context,
        settingsView,
        document,
        timers,
        calls,
        setBackend: next => { backend = clone(next); },
        deferOutput: pending => { queuedOutputs.push(pending.promise); },
        rejectNextOutput: message => { rejection = message; },
        warning: () => warningCallbacks,
        postsTo: url => calls.filter(call =>
            call.method === "POST" && call.url === url
        ),
        filter: section => find(section, el =>
            el.className.startsWith("settingsToggleSwitch")
        ),
        status: section => find(section, el =>
            el.className === "settingsStatus"
        ),
        mount: () => {
            const section = build();
            settingsView.appendChild(section);
            return section;
        },
        detachAll: () => { settingsView.innerHTML = ""; },
        box: section => find(section, el => el.className === "dacCurrentOutput"),
        select: section => {
            const selects = [];
            const visit = node => {
                if (node.tag === "select") selects.push(node);
                node.children.forEach(visit);
            };
            visit(section);
            return selects[1];
        },
        button: (section, label) =>
            find(section, el => el.tag === "button" && el.textContent === label),
        name: () => playerName,
        setPlayerName: value => {
            context.currentDacName = value;
            context.syncDacNameDisplay();
        },
        reads: () => calls.filter(call => call.method === "GET").length,
        posts: () => calls.filter(call => call.method !== "GET").length,
        tick: async () => {
            for (const timer of [...timers]) {
                if (!timer.active) continue;
                if (timer.once) timer.active = false;
                timer.callback();
            }
            await settle();
        }
    };
    return env;
}

test("Control: explicit refresh follows new backend identity without POST", async () => {
    const env = setup(snapshot("FiiO K11 R2R"));
    const section = env.mount();
    await settle();
    assert.match(env.box(section).innerHTML, /FiiO K11 R2R/);
    env.setBackend(snapshot("FIIO QX13"));
    env.button(section, "Refresh Devices").onclick();
    await settle();
    assert.match(env.box(section).innerHTML, /FIIO QX13/);
    assert.equal(env.posts(), 0);
});

test("RED: visible Audio Settings passively discovers backend changes", async () => {
    const env = setup(snapshot("FiiO K11 R2R"));
    const section = env.mount();
    await settle();
    env.setBackend(snapshot("FIIO QX13"));
    await env.tick();
    assert.match(env.box(section).innerHTML, /FIIO QX13/);
    assert.equal(env.posts(), 0);
});

test("RED: delayed earlier refresh cannot overwrite newer identity", async () => {
    const k11 = snapshot("FiiO K11 R2R");
    const env = setup(k11);
    const section = env.mount();
    await settle();
    const older = deferred();
    env.deferOutput(older);
    env.button(section, "Refresh Devices").onclick();
    env.setBackend(snapshot("FIIO QX13"));
    env.button(section, "Refresh Devices").onclick();

    // Establish that the newer response has committed first.
    await settle();
    assert.match(
        env.box(section).innerHTML,
        /FIIO QX13/,
        "Newer response must commit before releasing the older response"
    );

    // A delayed older response must not roll back the displayed identity.
    older.resolve(clone(k11.output));
    await settle();
    assert.match(env.box(section).innerHTML, /FIIO QX13/);
});

test("RED: detached Settings cannot overwrite current player-bar identity", async () => {
    const k11 = snapshot("FiiO K11 R2R");
    const env = setup(k11);
    const older = deferred();
    env.deferOutput(older);
    env.mount();
    env.detachAll();
    env.setBackend(snapshot("FIIO QX13"));
    env.mount();
    await settle();
    env.setPlayerName("FIIO QX13");
    older.resolve(clone(k11.output));
    await settle();
    assert.equal(env.name(), "FIIO QX13");
});

test("RED: outdated Settings result cannot overwrite newer status identity", async () => {
    const k11 = snapshot("FiiO K11 R2R");
    const env = setup(snapshot("FIIO QX13"));
    const section = env.mount();
    await settle();
    const older = deferred();
    env.deferOutput(older);
    env.button(section, "Refresh Devices").onclick();
    env.setPlayerName("FIIO QX13");
    older.resolve(clone(k11.output));
    await settle();
    assert.equal(env.name(), "FIIO QX13");
});

test("Control: hidden Settings performs no device discovery", async () => {
    const env = setup(snapshot("FiiO K11 R2R"));
    env.mount();
    await settle();
    const before = env.reads();
    env.settingsView.style.display = "none";
    await env.tick();
    assert.equal(env.reads(), before);
});

test("Control: active device input is preserved during background tick", async () => {
    const env = setup(snapshot("FiiO K11 R2R", "hw:1,0", [
        {name: "FiiO K11 R2R", device: "hw:1,0", recommended: true},
        {name: "FIIO QX13", device: "hw:2,0", recommended: true}
    ]));
    const section = env.mount();
    await settle();
    const select = env.select(section);
    assert.ok(select, "Device dropdown must exist");
    select.value = "hw:2,0";
    env.document.activeElement = select;
    await env.tick();
    assert.equal(select.value, "hw:2,0");
    assert.equal(env.posts(), 0);
});

test("RED: active DAC section schedules a bounded refresh interval", async () => {
    const env = setup(snapshot("FiiO K11 R2R"));
    env.mount();
    await settle();
    assert.ok(
        env.timers.some(timer =>
            timer.active && timer.ms >= 2000 && timer.ms <= 10000
        ),
        "Expected bounded 2–10 second refresh timer"
    );
});


test("Integrated: replacement selection sends exactly one valid DAC POST", async () => {
    const initial = snapshot("FiiO K11 R2R");
    initial.output.device_available = false;
    initial.devices.devices = [
        {name: "FIIO QX13", device: "hw:1,0", recommended: true}
    ];
    const env = setup(initial);
    const section = env.mount();
    await settle();

    const select = env.select(section);
    assert.equal(select.value, "");
    assert.equal(env.posts(), 0);

    select.value = "hw:1,0";
    select.listeners.change();
    await settle();

    const posts = env.postsTo("/api/audio/output");
    assert.equal(posts.length, 1);
    assert.deepEqual(JSON.parse(posts[0].body), {
        alsa_driver: "alsa_mmap",
        alsa_device: "hw:1,0",
        dac_name: "FIIO QX13"
    });
    assert.match(env.box(section).innerHTML, /FIIO QX13/);
});

test("Integrated: rejected DAC selection retains backend saved identity", async () => {
    const initial = snapshot("FiiO K11 R2R");
    initial.output.device_available = false;
    initial.devices.devices = [
        {name: "FIIO QX13", device: "hw:1,0", recommended: true}
    ];
    const env = setup(initial);
    const section = env.mount();
    await settle();

    env.rejectNextOutput("Device validation rejected");
    const select = env.select(section);
    select.value = "hw:1,0";
    select.listeners.change();
    await settle();

    assert.equal(env.postsTo("/api/audio/output").length, 1);
    assert.match(env.box(section).innerHTML, /FiiO K11 R2R/);
    assert.doesNotMatch(env.box(section).innerHTML, /dacCurrentName">FIIO QX13/);
    assert.equal(select.value, "");
    assert.match(env.status(section).textContent, /DAC was not saved/);
});

test("Integrated: locked DAC controls reject synthetic selection change", async () => {
    const initial = snapshot("FiiO K11 R2R", "hw:1,0", [
        {name: "FiiO K11 R2R", device: "hw:1,0", recommended: true},
        {name: "FIIO QX13", device: "hw:2,0", recommended: true}
    ]);
    initial.output.dac_locked = true;

    const env = setup(initial);
    const section = env.mount();
    await settle();

    const select = env.select(section);
    assert.equal(select.disabled, true);
    assert.equal(env.context.currentDacLocked, true);
    select.value = "hw:2,0";
    select.listeners.change();
    await settle();

    assert.equal(env.posts(), 0);
});

test("Integrated: Other-output filter requires explicit Volume Safety acceptance", async () => {
    const initial = snapshot("FiiO K11 R2R", "hw:1,0", [
        {name: "FiiO K11 R2R", device: "hw:1,0", recommended: true},
        {name: "Built-in Audio", device: "hw:2,0", recommended: false}
    ]);

    const env = setup(initial);
    const section = env.mount();
    await settle();

    const toggle = env.filter(section);
    assert.ok(toggle);
    assert.equal(env.postsTo("/api/audio/device-filter").length, 0);

    toggle.onclick();
    assert.ok(env.warning(), "Warning callback must be invoked");
    assert.equal(env.postsTo("/api/audio/device-filter").length, 0);

    env.warning().cancel();
    await settle();
    assert.equal(env.postsTo("/api/audio/device-filter").length, 0);

    toggle.onclick();
    env.warning().accept();
    await settle();

    const posts = env.postsTo("/api/audio/device-filter");
    assert.equal(posts.length, 1);
    assert.deepEqual(JSON.parse(posts[0].body), {
        recommended_only: false,
        warning_acknowledged: true,
        warning_version: 1
    });
});

test("Integrated: incompatible Volume Safety contract blocks filter mutation", async () => {
    const initial = snapshot("FiiO K11 R2R");
    initial.devices.warning_version = 99;

    const env = setup(initial);
    const section = env.mount();
    await settle();

    const toggle = env.filter(section);
    assert.ok(toggle);
    assert.equal(toggle.disabled, true);
    toggle.onclick();
    await settle();
    assert.equal(env.posts(), 0);
});

test("Integrated: background discovery is restricted to visible Audio Settings", async () => {
    const env = setup(snapshot("FiiO K11 R2R"));
    env.mount();
    await settle();

    const initialReads = env.reads();
    env.context.currentSettingsTab = "spotify";
    await env.tick();
    assert.equal(env.reads(), initialReads);

    env.context.currentSettingsTab = "audio";
    env.document.hidden = true;
    await env.tick();
    assert.equal(env.reads(), initialReads);

    env.document.hidden = false;
    env.settingsView.style.display = "none";
    await env.tick();
    assert.equal(env.reads(), initialReads);

    env.settingsView.style.display = "block";
    await env.tick();
    assert.equal(env.reads(), initialReads + 2);
    assert.equal(env.posts(), 0);
});

test("Integrated: overlapping background discovery is suppressed", async () => {
    const initial = snapshot("FiiO K11 R2R");
    const env = setup(initial);
    env.mount();
    await settle();

    const pending = deferred();
    env.deferOutput(pending);

    const before = env.reads();
    await env.tick();
    assert.equal(env.reads(), before + 2);

    await env.tick();
    assert.equal(env.reads(), before + 2);

    pending.resolve(clone(initial.output));
    await settle();
    await env.tick();
    assert.equal(env.reads(), before + 4);
    assert.equal(env.posts(), 0);
});

test("Integrated: background response cannot overwrite active device input", async () => {
    const initial = snapshot("FiiO K11 R2R", "hw:1,0", [
        {name: "FiiO K11 R2R", device: "hw:1,0", recommended: true},
        {name: "FIIO QX13", device: "hw:2,0", recommended: true}
    ]);
    const env = setup(initial);
    const section = env.mount();
    await settle();

    const pending = deferred();
    env.deferOutput(pending);
    await env.tick();

    const select = env.select(section);
    select.value = "hw:2,0";
    env.document.activeElement = select;

    pending.resolve(clone(initial.output));
    await settle();

    assert.equal(select.value, "hw:2,0");
    assert.equal(env.posts(), 0);
});

test("Integrated: detached DAC section terminates its refresh timer", async () => {
    const env = setup(snapshot("FiiO K11 R2R"));
    env.mount();
    await settle();

    assert.ok(env.timers.some(timer => timer.active && timer.ms === 3000));

    const before = env.reads();
    env.detachAll();
    await env.tick();

    assert.equal(env.reads(), before);
    assert.ok(env.timers.every(timer => !timer.active));
});

test("Integrated: stale Settings response cannot clear newer status lock", async () => {
    const unlocked = snapshot("FiiO K11 R2R");
    unlocked.output.dac_locked = false;

    const env = setup(unlocked);
    const section = env.mount();
    await settle();

    const pending = deferred();
    env.deferOutput(pending);
    env.button(section, "Refresh Devices").onclick();
    await settle();

    // Simulate a newer /status update while an older Settings request waits.
    env.context.currentDacLocked = true;

    pending.resolve(clone(unlocked.output));
    await settle();

    assert.equal(
        env.context.currentDacLocked,
        true,
        "An older Settings response must not clear a newer status lock"
    );
});


// Execute the real frontend /status DAC writer against the same
// isolated VM context used by the DAC Settings tests.
const actualStatusWriter = source.slice(
    source.indexOf("function updateDacStateFromStatus(s) {"),
    source.indexOf(
        "\nfunction updateBitPerfectReadout(",
        source.indexOf("function updateDacStateFromStatus(s) {")
    )
);

function deliverActualDacStatus(env, status) {
    if (!Object.prototype.hasOwnProperty.call(
        env.context, "_dacStatusRevision"
    )) {
        env.context._dacStatusRevision = 0;
    }

    const writer = vm.runInNewContext(
        actualStatusWriter + "\nupdateDacStateFromStatus;",
        env.context,
        {timeout: 1500}
    );

    writer(status);
}

test("Status transition: newer lock overrides delayed unlocked Settings response", async () => {
    const initial = snapshot("FiiO K11 R2R", "hw:1,0", [
        {name: "FiiO K11 R2R", device: "hw:1,0", recommended: true},
        {name: "FIIO QX13", device: "hw:2,0", recommended: true}
    ]);

    const env = setup(initial);
    const section = env.mount();
    await settle();

    assert.equal(env.context.currentDacLocked, false);

    const pending = deferred();
    env.deferOutput(pending);
    env.button(section, "Refresh Devices").onclick();
    await settle();

    deliverActualDacStatus(env, {
        dac_name: "FIIO QX13",
        alsa_driver: "alsa_mmap",
        alsa_device: "hw:2,0",
        dac_locked: true
    });

    assert.equal(env.context._dacStatusRevision, 1);
    assert.equal(env.context.currentDacLocked, true);

    pending.resolve(clone(initial.output));
    await settle();

    assert.equal(env.context.currentDacLocked, true);
    assert.equal(env.select(section).disabled, true);
    assert.equal(env.name(), "FIIO QX13");

    env.select(section).value = "hw:2,0";
    env.select(section).listeners.change();
    await settle();

    assert.equal(env.posts(), 0);
});

test("Status transition: newer unlock overrides delayed locked Settings response", async () => {
    const initial = snapshot("FiiO K11 R2R");
    initial.output.dac_locked = true;

    const env = setup(initial);
    const section = env.mount();
    await settle();

    assert.equal(env.context.currentDacLocked, true);
    assert.equal(env.select(section).disabled, true);

    const pending = deferred();
    env.deferOutput(pending);
    env.button(section, "Refresh Devices").onclick();
    await settle();

    deliverActualDacStatus(env, {
        dac_name: "FIIO QX13",
        alsa_driver: "alsa_mmap",
        alsa_device: "hw:2,0",
        dac_locked: false
    });

    pending.resolve(clone(initial.output));
    await settle();

    assert.equal(env.context._dacStatusRevision, 1);
    assert.equal(env.context.currentDacLocked, false);
    assert.equal(env.select(section).disabled, false);
    assert.equal(env.name(), "FIIO QX13");
    assert.equal(env.posts(), 0);
});

test("Status transition: lock-unlock ABA sequence rejects stale locked response", async () => {
    const initial = snapshot("FiiO K11 R2R");
    const env = setup(initial);
    const section = env.mount();
    await settle();

    assert.equal(env.context.currentDacLocked, false);

    const pending = deferred();
    env.deferOutput(pending);
    env.button(section, "Refresh Devices").onclick();
    await settle();

    const newer = {
        dac_name: "FIIO QX13",
        alsa_driver: "alsa_mmap",
        alsa_device: "hw:2,0",
        dac_locked: true
    };

    deliverActualDacStatus(env, newer);
    deliverActualDacStatus(env, {
        ...newer,
        dac_locked: false
    });

    assert.equal(env.context._dacStatusRevision, 2);
    assert.equal(env.context.currentDacLocked, false);

    // The old request reports locked despite the newer unlock.
    pending.resolve({...clone(initial.output), dac_locked: true});
    await settle();

    assert.equal(env.context.currentDacLocked, false);
    assert.equal(env.select(section).disabled, false);
    assert.equal(env.name(), "FIIO QX13");
    assert.equal(env.posts(), 0);
});
