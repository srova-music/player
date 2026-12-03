"""UI-F4: real Chromium pointer input against the isolated TLR fixture."""

from contextlib import contextmanager
import os
from pathlib import Path
import re

import pytest
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "src/ui_web"
FIXTURE = ROOT / "tests/frontend/fixtures/tlr_eng5_integration.html"

VIEWPORTS = (
    ("desktop", 1440, 900),
    ("tablet_portrait", 768, 1024),
    ("tablet_landscape", 1024, 768),
    ("mobile_portrait", 390, 844),
    ("mobile_landscape", 844, 390),
)

FIND_PAIR = """
direction => {
    const rows = [...document.querySelectorAll(".tlrRow")];
    const scroll = document.scrollingElement;
    const maximum = Math.max(
        0, scroll.scrollHeight - scroll.clientHeight
    );

    function rowAt(x, y) {
        const node = document.elementFromPoint(x, y);
        return node && node.closest(".tlrRow");
    }

    for (let top = 0; top <= maximum + 16; top += 16) {
        window.scrollTo({
            top: Math.min(top, maximum),
            behavior: "instant"
        });

        for (let i = 0; i < rows.length; i++) {
            const target = rows[i + direction];
            if (!target) continue;

            const row = rows[i];
            const handle = row.querySelector(".tlrDragHandle");
            const h = handle.getBoundingClientRect();
            const t = target.getBoundingClientRect();

            const x = Math.round(h.left + h.width / 2);

            if (x < 1 || x >= innerWidth - 1) continue;

            for (let y = Math.ceil(h.top + 3);
                 y < h.bottom - 3; y += 3) {

                if (y < 66 || y > innerHeight - 66) continue;

                const hit = document.elementFromPoint(x, y);

                if (!hit || !handle.contains(hit)) continue;

                for (let ty = Math.ceil(t.top + 3);
                     ty < t.bottom - 3; ty += 3) {

                    if (ty < 66 || ty > innerHeight - 66) continue;
                    if (Math.abs(ty - y) < 12) continue;
                    if (rowAt(x, ty) !== target) continue;

                    return {
                        id: row.dataset.entryId,
                        target: target.dataset.entryId,
                        index: i,
                        destination: i + direction,
                        x, y, ty,
                        scrollTop: window.scrollY
                    };
                }
            }
        }
    }

    throw new Error(
        "No accessible adjacent drag pair at this viewport"
    );
}
"""

RECT = """
e => {
    const r = e.getBoundingClientRect();
    return [r.left, r.top, r.width, r.height];
}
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


@contextmanager
def room(browser, width=1440, height=900, touch=False, source=UI):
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

    page.on("pageerror", lambda error: errors.append(str(error)))

    try:
        html = FIXTURE.read_text()
        html = re.sub(r'<script src="[^"]+"></script>', '', html)
        html = re.sub(r'<link rel="stylesheet" href="[^"]+">', '', html)

        page.set_content(html)

        for name in ("srova.css", "tlr.css"):
            page.add_style_tag(content=(source / name).read_text())

        # The fixture models document scrolling, not the full application
        # scroll-container discovery code.
        page.evaluate("""() => {
            window.getSrovaBestScrollContainer =
                () => document.scrollingElement;

            for (let i = 4; i <= 12; i++) {
                __addSeed(
                    i, ["tidal", "qobuz", "local"][i % 3]
                );
            }

            __collection.entries.forEach(
                (entry, i) => {entry.kept = i % 2 === 0;}
            );

            __update();
        }""")

        page.add_script_tag(content=(source / "tlr.js").read_text())

        page.evaluate("showListeningRoom()")

        page.wait_for_function(
            "document.querySelectorAll('.tlrRow').length === 12"
        )

        page.evaluate("""() => new Promise(resolve =>
            requestAnimationFrame(() =>
                requestAnimationFrame(resolve)
            )
        )""")

        yield page

        assert errors == []

    finally:
        context.close()


def row(page, entry_id):
    return page.locator(
        f'.tlrRow[data-entry-id="{entry_id}"]'
    )


def order(page):
    return page.evaluate("""() =>
        [...document.querySelectorAll(".tlrRow")]
            .map(r => r.dataset.entryId)
    """)


def operations(page):
    return page.evaluate("""() =>
        __commands.filter(c =>
            c && typeof c === "object" && c.operation
        )
    """)


def collection(page):
    return page.evaluate(
        "JSON.parse(JSON.stringify(__collection.entries))"
    )


def settled(page):
    page.wait_for_function("""() => {
        const s = tlrTest.getState();
        return !s.dragging && !s.busy && s.collection &&
            s.collection.collection_revision ===
                __collection.collection_revision &&
            s.transport &&
            s.transport.playback_generation ===
                __transport.playback_generation;
    }""")


def clean(page):
    assert page.locator(
        ".tlrDragPlaceholder, "
        ".tlrRow.is-queue-dragging, "
        ".tlrRowDragging, .tlrDropTarget, .tlrDragging"
    ).count() == 0

    assert page.locator(
        'body.is-queue-reordering-drag'
    ).count() == 0

    assert page.locator(
        '.tlrDragHandle[aria-grabbed="true"]'
    ).count() == 0

    assert page.evaluate("""() =>
        !tlrTest.getState().dragging &&
        tlrTest.getState().cancelDrag === null
    """)


def close_rect(actual, expected, tolerance=2):
    assert len(actual) == len(expected) == 4

    assert all(
        abs(a - b) <= tolerance
        for a, b in zip(actual, expected)
    ), (actual, expected)


class Pointer:
    def __init__(self, page, touch):
        self.page = page
        self.touch = touch
        self.session = (
            page.context.new_cdp_session(page)
            if touch else None
        )

    def send(self, kind, x=None, y=None):
        points = (
            [] if x is None else
            [{"x": x, "y": y, "id": 1}]
        )

        self.session.send(
            "Input.dispatchTouchEvent",
            {"type": kind, "touchPoints": points},
        )

    def down(self, x, y):
        if self.touch:
            self.send("touchStart", x, y)
        else:
            self.page.mouse.move(x, y)
            self.page.mouse.down()

    def move(self, x, y):
        if self.touch:
            self.send("touchMove", x, y)
        else:
            self.page.mouse.move(x, y)

    def up(self):
        if self.touch:
            self.send("touchEnd")
        else:
            self.page.mouse.up()

    def cancel_touch(self):
        assert self.touch
        self.send("touchCancel")


def begin(page, pointer, direction):
    pair = page.evaluate(FIND_PAIR, direction)
    selected = row(page, pair["id"])

    selected.evaluate("""e =>
        e.style.setProperty("--ui-f4-test-probe", "1")
    """)

    original_style = selected.get_attribute("style")
    original_rect = selected.evaluate(RECT)

    selected.locator(".tlrDragHandle").evaluate("""handle => {
        handle.addEventListener("pointerdown", e => {
            window.__testPointerId = e.pointerId;
        }, {once: true});
    }""")

    pointer.down(pair["x"], pair["y"])

    page.wait_for_function(
        "tlrTest.getState().dragging === true"
    )

    assert page.locator(".tlrDragPlaceholder").count() == 0

    return pair, original_style, original_rect


def lift(page, pointer, pair, original_rect):
    pointer.move(pair["x"], pair["ty"])

    page.wait_for_function(
        "document.querySelectorAll('.tlrRow.is-queue-dragging').length === 1"
    )

    selected = row(page, pair["id"])

    assert selected.evaluate(
        "e => getComputedStyle(e).position"
    ) == "fixed"

    assert selected.evaluate(
        "e => getComputedStyle(e).pointerEvents"
    ) == "none"

    expected = list(original_rect)
    expected[1] += pair["ty"] - pair["y"]

    close_rect(selected.evaluate(RECT), expected)

    placeholder = page.locator(".tlrDragPlaceholder")

    assert placeholder.count() == 1

    close_rect(
        placeholder.evaluate(RECT),
        original_rect,
    )

    assert row(page, pair["target"]).evaluate("""e =>
        e.classList.contains("tlrDropTarget")
    """)

    assert selected.locator(
        ".tlrDragHandle"
    ).get_attribute("aria-grabbed") == "true"


def screenshot(page, filename):
    evidence = os.environ.get("UI_F4_EVIDENCE")

    if evidence:
        page.screenshot(
            path=str(Path(evidence) / filename),
            animations="disabled",
        )


@pytest.mark.parametrize("name,width,height", VIEWPORTS)
@pytest.mark.parametrize("touch", (False, True), ids=("mouse", "touch"))
def test_pointer_drag_up_and_down(
    browser, name, width, height, touch
):
    with room(browser, width, height, touch) as page:
        pointer = Pointer(page, touch)

        for direction in (1, -1):
            settled(page)

            original_order = order(page)
            original_entries = collection(page)
            before_commands = len(operations(page))
            before_revision = page.evaluate(
                "__collection.collection_revision"
            )
            before_generation = page.evaluate(
                "__transport.playback_generation"
            )

            pair, style, rect = begin(page, pointer, direction)

            mode = "touch" if touch else "mouse"
            suffix = "down" if direction == 1 else "up"

            screenshot(
                page, f"{name}-{mode}-{suffix}-before.png"
            )

            lift(page, pointer, pair, rect)

            assert order(page) == original_order

            assert len(operations(page)) == before_commands
            assert collection(page) == original_entries

            screenshot(
                page, f"{name}-{mode}-{suffix}-lifted.png"
            )

            pointer.up()
            settled(page)

            expected_order = list(original_order)
            expected_order.remove(pair["id"])
            expected_order.insert(
                pair["destination"], pair["id"]
            )

            page.wait_for_function(
                """expected =>
                    JSON.stringify(
                        [...document.querySelectorAll(".tlrRow")]
                            .map(r => r.dataset.entryId)
                    ) === JSON.stringify(expected)
                """,
                arg=expected_order,
            )

            assert order(page) == expected_order

            assert operations(page)[before_commands:] == [{
                "operation": "reorder",
                "expected_revision": before_revision,
                "expected_generation": before_generation,
                "entry_id": pair["id"],
                "index": pair["destination"],
            }]

            assert {
                e["entry_id"]: e for e in collection(page)
            } == {
                e["entry_id"]: e for e in original_entries
            }

            assert row(page, pair["id"]).get_attribute(
                "style"
            ) == style

            clean(page)

        assert len(operations(page)) == 2


@pytest.mark.parametrize(
    "mode",
    (
        "threshold",
        "original_slot",
        "pointercancel",
        "lost_capture",
        "blur",
        "navigation",
        "stale_revision",
        "stale_generation",
        "touch_cancel",
    ),
)
def test_drag_cleanup_and_rejected_transactions(browser, mode):
    touch = mode == "touch_cancel"

    with room(browser, touch=touch) as page:
        pointer = Pointer(page, touch)
        original_order = order(page)
        original_entries = collection(page)

        pair, style, rect = begin(page, pointer, 1)

        if mode == "threshold":
            pointer.move(pair["x"], pair["y"] + 3)

            assert page.locator(
                ".tlrDragPlaceholder"
            ).count() == 0

            pointer.up()

        else:
            lift(page, pointer, pair, rect)

            if mode == "original_slot":
                pointer.move(pair["x"], pair["y"])

                assert page.locator(
                    ".tlrDropTarget"
                ).count() == 0

                pointer.up()

            elif mode == "pointercancel":
                row(page, pair["id"]).locator(
                    ".tlrDragHandle"
                ).evaluate("""handle =>
                    handle.dispatchEvent(
                        new PointerEvent("pointercancel", {
                            pointerId: window.__testPointerId,
                            bubbles: true
                        })
                    )
                """)

                pointer.up()

            elif mode == "lost_capture":
                row(page, pair["id"]).locator(
                    ".tlrDragHandle"
                ).evaluate("""handle =>
                    handle.releasePointerCapture(
                        window.__testPointerId
                    )
                """)

                pointer.move(pair["x"], pair["ty"] + 1)

                page.wait_for_function(
                    "!tlrTest.getState().dragging"
                )

                pointer.up()

            elif mode == "blur":
                page.evaluate(
                    'window.dispatchEvent(new Event("blur"))'
                )

                pointer.up()

            elif mode == "navigation":
                page.evaluate('showView("home")')

                pointer.up()

            elif mode == "stale_revision":
                page.evaluate(
                    "__collection.collection_revision++"
                )

                pointer.up()

            elif mode == "stale_generation":
                page.evaluate(
                    "__transport.playback_generation++"
                )

                pointer.up()

            elif mode == "touch_cancel":
                pointer.cancel_touch()

        settled(page)
        clean(page)

        assert order(page) == original_order
        assert collection(page) == original_entries

        assert row(page, pair["id"]).get_attribute(
            "style"
        ) == style

        if mode.startswith("stale_"):
            commands = operations(page)

            assert len(commands) == 1
            assert commands[0]["operation"] == "reorder"

            assert page.evaluate("""() =>
                __toasts.some(t =>
                    t[0].includes("changed") && t[1]
                )
            """)
        else:
            assert operations(page) == []


def test_original_controller_stationary_reference(browser):
    baseline = os.environ.get("UI_F4_BASELINE")

    if not baseline:
        pytest.skip("Optional prechange evidence not supplied")

    with room(browser, source=Path(baseline)) as page:
        pair = page.evaluate(FIND_PAIR, 1)

        selected = row(page, pair["id"])
        original = selected.evaluate(RECT)

        pointer = Pointer(page, False)

        pointer.down(pair["x"], pair["y"])
        pointer.move(pair["x"], pair["ty"])

        assert selected.evaluate("""e =>
            e.classList.contains("tlrRowDragging")
        """)

        assert page.locator(
            ".tlrRow.is-queue-dragging"
        ).count() == 0

        close_rect(selected.evaluate(RECT), original)

        screenshot(page, "IM8-reference-stationary-drag.png")

        pointer.up()
        settled(page)



@pytest.mark.parametrize("name,width,height", VIEWPORTS)
@pytest.mark.parametrize(
    "touch", (False, True), ids=("mouse", "touch")
)
def test_drag_edge_scroll(
    browser, name, width, height, touch
):
    """Preserve TLR's existing pointer-driven document edge scrolling."""

    with room(browser, width, height, touch) as page:
        pointer = Pointer(page, touch)

        settled(page)

        original_order = order(page)
        original_entries = collection(page)

        pair, style, rect = begin(page, pointer, 1)
        lift(page, pointer, pair, rect)

        selected = row(page, pair["id"])

        initial_scroll = page.evaluate("window.scrollY")

        maximum_scroll = page.evaluate("""() =>
            document.scrollingElement.scrollHeight -
            document.scrollingElement.clientHeight
        """)

        assert maximum_scroll - initial_scroll >= 26, (
            initial_scroll, maximum_scroll
        )

        mode = "touch" if touch else "mouse"

        # Existing TLR behaviour: downward pointer movement
        # at the viewport edge scrolls the document.
        for step in range(2):
            before = page.evaluate("window.scrollY")
            edge_y = height - 10 - step

            pointer.move(pair["x"], edge_y)

            page.wait_for_function(
                "before => window.scrollY > before",
                arg=before,
            )

            assert selected.evaluate(
                "e => getComputedStyle(e).position"
            ) == "fixed"

            expected = list(rect)
            expected[1] += edge_y - pair["y"]

            close_rect(
                selected.evaluate(RECT),
                expected,
            )

            assert page.locator(
                ".tlrDragPlaceholder"
            ).count() == 1

            assert order(page) == original_order
            assert operations(page) == []

        bottom_scroll = page.evaluate("window.scrollY")

        assert bottom_scroll > initial_scroll

        screenshot(
            page, f"{name}-{mode}-edge-down.png"
        )

        # Reverse direction and verify upward scrolling.
        for step in range(2):
            before = page.evaluate("window.scrollY")
            edge_y = 10 + step

            pointer.move(pair["x"], edge_y)

            page.wait_for_function(
                "before => window.scrollY < before",
                arg=before,
            )

            expected = list(rect)
            expected[1] += edge_y - pair["y"]

            close_rect(
                selected.evaluate(RECT),
                expected,
            )

            assert selected.evaluate(
                "e => getComputedStyle(e).position"
            ) == "fixed"

            assert page.locator(
                ".tlrDragPlaceholder"
            ).count() == 1

            assert order(page) == original_order
            assert operations(page) == []

        final_scroll = page.evaluate("window.scrollY")

        assert final_scroll < bottom_scroll

        screenshot(
            page, f"{name}-{mode}-edge-up.png"
        )

        # Cancellation after scrolling must restore presentation
        # without sending a reorder or transport request.
        if touch:
            pointer.cancel_touch()
        else:
            page.evaluate(
                'window.dispatchEvent(new Event("blur"))'
            )
            pointer.up()

        settled(page)
        clean(page)

        assert order(page) == original_order
        assert collection(page) == original_entries
        assert operations(page) == []

        assert selected.get_attribute("style") == style
