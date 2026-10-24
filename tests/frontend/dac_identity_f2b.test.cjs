"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const sourcePath = path.resolve(
    __dirname, "../../src/ui_web/ui.js"
);

const source = fs.readFileSync(sourcePath, "utf8");

const startMarker =
    "    function renderDevices(devices, current, showRecommendedOnly) {";

const endMarker =
    "\n    function loadDacUi(message) {";

const start = source.indexOf(startMarker);
const end = source.indexOf(endMarker, start);

assert.ok(start >= 0, "Actual renderDevices function must exist");
assert.ok(end > start, "Actual function boundary must exist");

const actualFunction = source.slice(start, end);

class MockElement {
    constructor(tag) {
        this.tag = tag;
        this.children = [];
        this.attributes = {};
        this._value = "";
        this.selected = false;
        this.disabled = false;
        this.textContent = "";
        this.label = "";
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    insertBefore(child, reference) {
        const index = this.children.indexOf(reference);
        if (index < 0) {
            this.children.push(child);
        } else {
            this.children.splice(index, 0, child);
        }
        return child;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(
            this.attributes, name
        ) ? this.attributes[name] : null;
    }

    get firstChild() {
        return this.children[0] || null;
    }

    set innerHTML(value) {
        assert.equal(value, "");
        this.children = [];
    }

    get options() {
        const flatten = nodes => nodes.flatMap(node =>
            node.tag === "option" ?
                [node] :
                flatten(node.children)
        );
        return flatten(this.children);
    }

    get selectedIndex() {
        if (this.tag !== "select") {
            return -1;
        }
        const index = this.options.findIndex(o => o.selected);
        return index >= 0 ? index :
            (this.options.length ? 0 : -1);
    }

    get value() {
        if (this.tag !== "select") {
            return this._value;
        }
        const option = this.options[this.selectedIndex];
        return option ? option.value : "";
    }

    set value(value) {
        if (this.tag !== "select") {
            this._value = String(value);
            return;
        }

        let found = false;
        for (const option of this.options) {
            const matches = !found && option.value === value;
            option.selected = matches;
            if (matches) {
                found = true;
            }
        }
    }
}

function fixture(current, discovered, showRecommendedOnly = true) {
    const deviceSelect = new MockElement("select");
    const driverSelect = new MockElement("select");

    // Mirror the two driver options built by buildDacSection().
    for (const driver of ["ALSA", "alsa_mmap"]) {
        const option = new MockElement("option");
        option.value = driver;
        driverSelect.appendChild(option);
    }

    const requests = [];

    const document = {
        createElement: tag => new MockElement(tag)
    };

    const context = {
        document,
        deviceSelect,
        driverSelect,
        fetch: (...args) => {
            requests.push(args);
            throw new Error("Rendering must not call fetch");
        }
    };

    const renderDevices = vm.runInNewContext(
        actualFunction + "\nrenderDevices;",
        context,
        {timeout: 1000}
    );

    renderDevices(discovered, current, showRecommendedOnly);

    return {deviceSelect, driverSelect, requests};
}

function dac(name, device = "hw:1,0", recommended = true) {
    return {name, device, driver: "ALSA", recommended};
}

function saved(name, device, available, driver = "alsa_mmap") {
    return {
        output_selected: true,
        device,
        driver,
        dac_name: name,
        device_available: available
    };
}

test("K11 replaced by QX13 at same address requires explicit selection", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", false),
        [dac("FIIO QX13")]
    );
    assert.equal(f.deviceSelect.value, "");
    assert.match(f.deviceSelect.options[0].textContent, /Select/);
    assert.equal(f.deviceSelect.options[1].value, "hw:1,0");
});

test("QX13 replaced by K11 at same address requires explicit selection", () => {
    const f = fixture(
        saved("FIIO QX13", "hw:1,0", false),
        [dac("FiiO K11 R2R")]
    );
    assert.equal(f.deviceSelect.value, "");
    assert.match(f.deviceSelect.options[0].textContent, /Select/);
});

test("Correct saved K11 remains selected", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", true),
        [dac("FiiO K11 R2R")]
    );
    assert.equal(f.deviceSelect.value, "hw:1,0");
});

test("Backend relocation to a different address is respected", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:2,0", true),
        [dac("FiiO K11 R2R", "hw:2,0")]
    );
    assert.equal(f.deviceSelect.value, "hw:2,0");
});

test("Disconnected saved DAC remains unselected", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", false),
        []
    );
    assert.equal(f.deviceSelect.value, "");
});

test("Unavailable saved Other output is not matched by address", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", false),
        [dac("Different USB Output", "hw:1,0", false)],
        false
    );
    assert.equal(f.deviceSelect.value, "");
});

test("Missing backend availability must fail closed", () => {
    const oldState = saved("FiiO K11 R2R", "hw:1,0", false);
    delete oldState.device_available;
    const f = fixture(oldState, [dac("FIIO QX13")]);
    assert.equal(f.deviceSelect.value, "");
});

test("Ordinary ALSA driver selection is preserved", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", true, "ALSA"),
        [dac("FiiO K11 R2R")]
    );
    assert.equal(f.driverSelect.value, "ALSA");
    assert.equal(f.deviceSelect.value, "hw:1,0");
});

test("ALSA MMAP driver selection is preserved", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", true, "alsa_mmap"),
        [dac("FiiO K11 R2R")]
    );
    assert.equal(f.driverSelect.value, "alsa_mmap");
    assert.equal(f.deviceSelect.value, "hw:1,0");
});

test("No saved output does not silently select a DAC", () => {
    const f = fixture(
        {
            output_selected: false,
            device: "hw:1,0",
            driver: "alsa_mmap"
        },
        [dac("FiiO K11 R2R")]
    );
    assert.equal(f.deviceSelect.value, "");
});

test("Rendering never performs a backend request", () => {
    const f = fixture(
        saved("FiiO K11 R2R", "hw:1,0", false),
        [dac("FIIO QX13")]
    );
    assert.equal(f.requests.length, 0);
});

