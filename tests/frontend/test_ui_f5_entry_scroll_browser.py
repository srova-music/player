"""UI-F5: TLR entry and delayed Queue scroll ownership."""

import os
from pathlib import Path
import re

import pytest
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[2]
OUT = os.environ.get("UI_F5_EVIDENCE")
UI = ROOT / "src/ui_web"

FIXTURE = ROOT / "tests/frontend/fixtures/tlr_eng5_integration.html"

VIEWPORTS = (
    ("desktop", 1440, 900, False),
    ("tablet_portrait", 768, 1024, True),
    ("tablet_landscape", 1024, 768, True),
    ("mobile_portrait", 390, 844, True),
    ("mobile_landscape", 844, 390, True),
)

FUNCTIONS = (
    "getSrovaDocumentScrollElement",
    "getSrovaPageScrollTop",
    "setSrovaPageScrollTop",
    "getSrovaElementScrollTop",
    "setSrovaElementScrollTop",
    "getSrovaBestScrollContainer",
    "getSrovaElementTopInScroller",
    "loadQueue",
    "autoPositionPlayQueueOnCurrent",
)


def extract_functions(source):
    result = []

    for name in FUNCTIONS:
        matches = re.findall(
            r"(?ms)^function " + re.escape(name)
            + r"\(.*?^\}",
            source,
        )

        assert len(matches) == 1, name
        result.append(matches[0])

    return "\n\n".join(result)


SETUP = """
window.queueView = document.getElementById("queueView");
window.currentSrovaView = "home";

const settings = document.createElement("div");

settings.id = "settingsView";
settings.style.display = "none";
settings.style.minHeight = "2600px";

document.body.insertBefore(
    settings, document.getElementById("playerBar")
);

const originalFixtureShowView = window.showView;

window.showView = function(name) {
    originalFixtureShowView(name);

    settings.style.display =
        name === "settings" ? "block" : "none";

    window.currentSrovaView = name;
};

const queueRow = document.createElement("div");

queueRow.id = "probeQueueRow";
queueRow.style.height = "77px";
queueRow.textContent = "Queue reference recording";

queueView.appendChild(queueRow);

const queueRunway = document.createElement("div");

queueRunway.style.height = "2800px";

queueView.appendChild(queueRunway);

for (let i = 4; i <= 35; i++) {
    __addSeed(i, ["tidal", "qobuz", "local"][i % 3]);
}

window.__queueRequests = [];
window.__queueRendered = 0;
window.__queueAutoPositionRequested = 0;

const fixtureFetch = window.fetch;

window.fetch = function(path, options) {
    if (path === "/tidal/queue") {
        return new Promise(resolve => {
            __queueRequests.push(() => resolve({
                ok: true,
                json: async () => ({
                    tracks: [{id: "test-recording"}],
                    queue_index: 0
                })
            }));
        });
    }

    return fixtureFetch(path, options);
};

window.renderQueue = function(data, options) {
    __queueRendered++;

    if (!options.skipAutoPosition) {
        __queueAutoPositionRequested++;

        autoPositionPlayQueueOnCurrent(
            document.getElementById("probeQueueRow")
        );
    }
};

window.renderPlaylistsState = function() {
    throw new Error("Unexpected Queue request failure");
};

window.__releaseQueueResponse = function() {
    if (__queueRequests.length !== 1) {
        throw new Error(
            "Unexpected pending Queue requests: "
            + __queueRequests.length
        );
    }

    __queueRequests.shift()();
};
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as runtime:
        instance = runtime.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )

        yield instance
        instance.close()


def frames(page):
    page.evaluate("""() => new Promise(resolve =>
        requestAnimationFrame(() =>
            requestAnimationFrame(() =>
                requestAnimationFrame(resolve)
            )
        )
    )""")


def set_position(page, value):
    page.evaluate("""top => window.scrollTo({
        top: top,
        behavior: "instant"
    })""", value)

    frames(page)

    actual = page.evaluate("window.scrollY")

    assert abs(actual - value) <= 2, (
        value, actual
    )

    return actual


def measure(page):
    return page.evaluate("""() => {
        const state = tlrTest.getState();

        const head = document.querySelector(
            "#tlrView .tlrRow"
        );

        const sticky = document.querySelector(
            "#tlrView .tlrStickyHeader"
        );

        const owner = getSrovaBestScrollContainer(
            state.view
        );

        const headRect = head.getBoundingClientRect();
        const stickyRect = sticky.getBoundingClientRect();

        return {
            pageScroll: window.scrollY,
            owner: owner.id || owner.tagName,
            ownerScroll: getSrovaElementScrollTop(owner),
            headTop: headRect.top,
            headBottom: headRect.bottom,
            stickyBottom: stickyRect.bottom,
            headClearOfSticky:
                headRect.top >= stickyRect.bottom - 2,
            visibleView: window.currentSrovaView,
            firstEntry: head.dataset.entryId
        };
    }""")


def refresh(page):
    page.evaluate("tlrRefreshCollection(true)")

    page.wait_for_function("""() =>
        document.querySelectorAll("#tlrView .tlrRow")
            .length === 35 &&
        tlrTest.getState().hasRenderedVisibleList
    """)

    frames(page)


def save(page, name):
    if OUT:
        page.screenshot(
            path=str(Path(OUT) / (name + ".png")),
            animations="disabled",
        )


def delay_next_collection(page):
    page.evaluate("""() => {
        const original = window.fetch;

        window.fetch = function(path, options) {
            if (path === "/api/time-machine/state") {
                window.fetch = original;

                return new Promise(resolve => {
                    window.__releaseTLRState = () => {
                        resolve(original(path, options));
                    };
                });
            }

            return original(path, options);
        };
    }""")


def release_collection(page):
    page.evaluate("""() => {
        const release = window.__releaseTLRState;
        if (typeof release !== "function") {
            throw new Error("No delayed TLR collection");
        }
        window.__releaseTLRState = null;
        release();
    }""")


def wait_for_collection(page, count):
    page.wait_for_function("""count =>
        document.querySelectorAll("#tlrView .tlrRow")
            .length === count &&
        tlrTest.getState().hasRenderedVisibleList
    """, arg=count)

    frames(page)


def assert_top(page):
    result = measure(page)
    assert abs(result["pageScroll"]) <= 2, result
    assert result["headClearOfSticky"], result
    assert result["visibleView"] == "tlr", result


@pytest.mark.parametrize(
    "name,width,height,touch", VIEWPORTS
)
def test_entry_and_queue_scroll_ownership(
    browser, name, width, height, touch
):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=1,
        has_touch=touch,
        is_mobile=touch,
        service_workers="block",
        reduced_motion="reduce",
    )

    context.route("**/*", lambda route: route.abort())

    page = context.new_page()
    errors = []

    page.on(
        "pageerror",
        lambda error: errors.append(str(error)),
    )

    try:
        html = FIXTURE.read_text()

        html = re.sub(
            r'<script src="[^"]+"></script>',
            "",
            html,
        )

        html = re.sub(
            r'<link rel="stylesheet" href="[^"]+">',
            "",
            html,
        )

        page.set_content(html)

        for filename in ("srova.css", "tlr.css"):
            page.add_style_tag(
                content=(UI / filename).read_text()
            )

        page.add_script_tag(content=SETUP)

        page.add_script_tag(content=extract_functions(
            (UI / "ui.js").read_text()
        ))

        page.add_script_tag(
            content=(UI / "tlr.js").read_text()
        )

        # First entry must reset before the initial HTTP
        # collection response is delivered.
        page.evaluate('showView("queue")')
        set_position(page, 600)

        delay_next_collection(page)
        page.evaluate("showListeningRoom()")

        page.wait_for_function(
            'typeof window.__releaseTLRState === "function"'
        )

        assert page.evaluate("window.scrollY") <= 2

        release_collection(page)
        wait_for_collection(page, 35)

        assert_top(page)

        reference = measure(page)

        print(
            "TOP_REFERENCE", name,
            reference, flush=True
        )

        # A cached TLR collection is available.
        # Enter from a deliberately scrolled Queue.
        page.evaluate('showView("queue")')

        set_position(page, 600)

        page.evaluate("showListeningRoom()")

        refresh(page)

        queue_entry = measure(page)

        assert_top(page)

        print(
            "QUEUE_TO_TLR", name,
            queue_entry, flush=True
        )

        save(page, name + "-queue-entry")

        # Settings Back uses the shared showView transition.
        page.evaluate('showView("settings")')

        set_position(page, 600)

        page.evaluate('showView("tlr")')

        refresh(page)

        settings_entry = measure(page)

        assert_top(page)

        print(
            "SETTINGS_TO_TLR", name,
            settings_entry, flush=True
        )

        save(page, name + "-settings-entry")

        # Repeated refreshes inside TLR must not reset
        # an intentionally scrolled position.
        set_position(page, 600)

        refresh(page)
        refresh(page)

        steady = measure(page)

        print(
            "IN_VIEW_REFRESH", name,
            steady, flush=True
        )

        assert abs(steady["pageScroll"] - 600) <= 2

        # Repeated open while already viewing TLR must
        # not be mistaken for a genuine view entry.
        page.evaluate('showView("tlr")')
        frames(page)

        assert abs(page.evaluate("window.scrollY") - 600) <= 2

        page.evaluate("showListeningRoom()")
        refresh(page)

        assert abs(page.evaluate("window.scrollY") - 600) <= 2

        # Reproduce a Queue preserve-scroll callback
        # arriving after a TLR entry reset.
        page.evaluate('showView("queue")')

        set_position(page, 600)

        page.evaluate(
            "loadQueue({preserveScroll: true})"
        )

        page.evaluate("showListeningRoom()")

        refresh(page)

        assert_top(page)

        before_restore = measure(page)

        page.evaluate("__releaseQueueResponse()")

        page.wait_for_function("__queueRendered === 1")

        frames(page)

        after_restore = measure(page)

        assert_top(page)

        print(
            "LATE_QUEUE_RESTORE", name,
            {"before": before_restore,
             "after": after_restore},
            flush=True
        )

        save(page, name + "-late-queue-restore")

        # Reproduce delayed Queue auto-positioning while
        # the operator is already scrolling inside TLR.
        page.evaluate('showView("queue")')

        set_position(page, 400)

        page.evaluate("loadQueue()")

        page.evaluate("showListeningRoom()")

        refresh(page)

        set_position(page, 600)

        before_auto = measure(page)

        page.evaluate("__releaseQueueResponse()")

        page.wait_for_function(
            "__queueAutoPositionRequested === 1"
        )

        frames(page)

        after_auto = measure(page)

        assert abs(
            after_auto["pageScroll"] -
            before_auto["pageScroll"]
        ) <= 2

        print(
            "LATE_QUEUE_AUTO_POSITION", name,
            {"before": before_auto,
             "after": after_auto},
            flush=True
        )

        save(page, name + "-late-auto-position")

        outcomes = {
            "queue_entry_defect":
                abs(queue_entry["pageScroll"]) > 2,
            "settings_entry_defect":
                abs(settings_entry["pageScroll"]) > 2,
            "late_restore_conflict":
                abs(
                    after_restore["pageScroll"] -
                    before_restore["pageScroll"]
                ) > 2,
            "late_auto_position_conflict":
                abs(
                    after_auto["pageScroll"] -
                    before_auto["pageScroll"]
                ) > 2,
        }

        print(
            "CANDIDATE_OUTCOME", name,
            outcomes, flush=True
        )

        assert not any(outcomes.values()), outcomes

        # Cached entry followed by a deliberate scroll before
        # the collection response must respect the operator.
        page.evaluate('showView("queue")')
        set_position(page, 600)

        delay_next_collection(page)
        page.evaluate("showListeningRoom()")

        page.wait_for_function(
            'typeof window.__releaseTLRState === "function"'
        )

        assert_top(page)

        set_position(page, 600)

        release_collection(page)
        wait_for_collection(page, 35)

        assert abs(page.evaluate("window.scrollY") - 600) <= 2

        # A genuinely refreshed head on re-entry must not
        # restore the previous cached first-row anchor.
        page.evaluate('showView("queue")')
        set_position(page, 600)

        delay_next_collection(page)
        page.evaluate("showListeningRoom()")

        page.wait_for_function(
            'typeof window.__releaseTLRState === "function"'
        )

        assert_top(page)

        page.evaluate("__addSeed(36, 'qobuz')")
        release_collection(page)

        wait_for_collection(page, 36)
        assert_top(page)

        assert measure(page)["firstEntry"] == (
            "tm:" + str(36).zfill(32)
        )

        save(page, name + "-refreshed-entry")

        # Preserve the previously accepted newest-recording
        # reveal while already inside the Listening Room.
        set_position(page, 600)

        page.evaluate(
            "__addSeed(37, 'tidal'); tlrRefreshCollection(true)"
        )

        wait_for_collection(page, 37)

        # In-view admission retains the accepted sticky-header
        # alignment contract rather than the entry-scroll contract.
        revealed = measure(page)

        assert revealed["visibleView"] == "tlr", revealed
        assert revealed["headClearOfSticky"], revealed
        assert abs(
            revealed["headTop"] - revealed["stickyBottom"]
        ) <= 2, revealed

        assert revealed["headBottom"] > revealed["headTop"]

        assert revealed["firstEntry"] == (
            "tm:" + str(37).zfill(32)
        )

        # Prove normal Queue preserve-scroll is still active
        # when the Queue itself owns the visible page.
        page.evaluate('showView("queue")')
        set_position(page, 400)

        rendered = page.evaluate("__queueRendered")

        page.evaluate("loadQueue({preserveScroll: true})")

        set_position(page, 600)

        page.evaluate("__releaseQueueResponse()")

        page.wait_for_function(
            "n => __queueRendered === n + 1",
            arg=rendered,
        )

        frames(page)

        assert abs(page.evaluate("window.scrollY") - 400) <= 2

        # Normal Queue auto-position remains operational.
        set_position(page, 600)

        expected = page.evaluate("""() => {
            const row = document.getElementById("probeQueueRow");
            const s = getSrovaBestScrollContainer(queueView);
            const top = getSrovaElementTopInScroller(row, s);
            const height = row.offsetHeight || 68;
            const maximum = Math.max(0, s.scrollHeight - s.clientHeight);
            return Math.min(
                maximum,
                Math.max(0, top - height * 3 - 36)
            );
        }""")

        assert abs(expected - 600) > 2

        requested = page.evaluate("__queueAutoPositionRequested")

        page.evaluate("loadQueue()")
        page.evaluate("__releaseQueueResponse()")

        page.wait_for_function(
            "n => __queueAutoPositionRequested === n + 1",
            arg=requested,
        )

        frames(page)

        assert abs(page.evaluate("window.scrollY") - expected) <= 2

        page.evaluate("showListeningRoom()")
        wait_for_collection(page, 37)

        assert_top(page)

        assert errors == []
        assert page.evaluate(
            "window.currentSrovaView"
        ) == "tlr"

        assert page.evaluate(
            "__commands.filter(c => "
            "c && typeof c === 'object' && c.operation"
            ").length"
        ) == 0

    finally:
        context.close()
