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
        showOtherAudioOutputsWarning: () => {
            throw new Error("Safety warning unexpectedly requested");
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
            calls.push({url, method: options.method || "GET"});
            if ((options.method || "GET") !== "GET") {
                throw new Error("Unexpected backend mutation: " + url);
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
