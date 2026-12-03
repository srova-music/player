"""UI-F2: authentication-dependent source navigation identity."""

import os
from pathlib import Path
import re

import pytest
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "src/ui_web"

FUNCTIONS = (
    "inferStatusPlaybackSource",
    "streamingProviderPlaybackLabel",
    "streamingProviderPresentation",
    "streamingProviderInitialHomePresentation",
    "applyStreamingProviderPresentation",
    "loadHome",
    "buildSourceSwitcher",
    "buildStreamingProviderSelector",
    "buildSourcePageShell",
)

VIEWPORTS = (
    ("desktop", 1440, 900, False),
    ("tablet_portrait", 768, 1024, True),
    ("tablet_landscape", 1024, 768, True),
    ("mobile_portrait", 390, 844, True),
    ("mobile_landscape", 844, 390, True),
)

SETUP = """
var streamingProviderAuthState = {
    tidal: null,
    qobuz: null,
    initialRefreshComplete: false
};
var currentStreamingProvider = "tidal";
var lastKnownPlaybackStatus = {};
var lastKnownHomeHeroStatus = {};
var homeSections = document.getElementById("homeSections");
var homeHeroNowPlayingStateKey = "";
var onlineSourcesAvailable = true;
var SROVA_STANDBY_ART = "data:image/svg+xml,%3Csvg/%3E";

function showView() {}
function setCurrentSourceSection() {}
function setGlobalSearchVisible() {}
function refreshGlobalSearchAvailability() {}
function _cancelHomeSlotPolls() {}
function deriveHomeHeroNowPlayingModel() {
    return {imageUrl: SROVA_STANDBY_ART};
}
function homeHeroArtworkIdentity(value) { return value; }
function setHomeGatewayAppPanel() {}
function updateHomeHeroNowPlaying() {}
function applyOnlineSourceAvailability() {}
function refreshOnlineSourceState() {}
function refreshStreamingProviderPresentation() {}

function mountShell() {
    document.getElementById("sourceMount").replaceChildren(
        buildSourcePageShell(
            "srovaSourcePageTidal",
            "SOURCE 03",
            "ONLINE",
            "Streaming Library",
            "streaming"
        )
    );
}
"""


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


def make_page(browser, width, height, touch, source):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=1,
        has_touch=touch,
        is_mobile=touch,
        reduced_motion="reduce",
        service_workers="block",
    )

    context.route("**/*", lambda route: route.abort())

    page = context.new_page()

    page.set_content("""
        <!DOCTYPE html>
        <html>
        <head>
          <meta name="viewport"
                content="width=device-width,initial-scale=1">
        </head>
        <body>
          <div id="homeSections"
               style="display:none !important"></div>
          <div id="sourceMount"></div>
        </body>
        </html>
    """)

    for filename in ("srova.css", "tlr.css"):
        page.add_style_tag(
            content=(UI / filename).read_text()
        )

    page.add_script_tag(content=SETUP)
    page.add_script_tag(content=extract_functions(source))

    return context, page


MATRIX = """
() => {
    function equal(actual, expected, label) {
        if (JSON.stringify(actual) !== JSON.stringify(expected)) {
            throw new Error(
                label + ": expected " + JSON.stringify(expected)
                + ", got " + JSON.stringify(actual)
            );
        }
    }

    const mount = document.getElementById("sourceMount");
    const navigation = '[data-source-switch="streaming"]';
    const tile = '[data-home-source="streaming"]';
    const title = '.srovaSourcePortalTitle';

    loadHome();
    mountShell();

    equal(
        homeSections.querySelector(tile)
            .querySelector(title).textContent,
        "\\u00a0",
        "Pending Homepage presentation preserved"
    );

    equal(
        mount.querySelector(navigation).textContent,
        "ONLINE",
        "Pending navigation label"
    );

    const statuses = [
        [{}, "ONLINE"],
        [{
            current_track_valid: false,
            source: "tidal"
        }, "ONLINE"],
        [{
            current_track_valid: true,
            playback_state: "idle",
            source: "qobuz"
        }, "ONLINE"],
        [{
            current_track_valid: true,
            playback_state: "playing",
            source: "tidal"
        }, "TIDAL"],
        [{
            current_track_valid: true,
            playback_state: "paused",
            source: "tidal"
        }, "TIDAL"],
        [{
            current_track_valid: true,
            playback_state: "playing",
            source: "qobuz"
        }, "QOBUZ"],
        [{
            current_track_valid: true,
            playback_state: "paused",
            source: "qobuz"
        }, "QOBUZ"],
        [{
            current_track_valid: true,
            playback_state: "playing",
            source: "local"
        }, "ONLINE"],
        [{
            current_track_valid: true,
            playback_state: "playing",
            source: "radio",
            radio_mode: true
        }, "ONLINE"],
        [{
            current_track_valid: true,
            playback_state: "playing",
            current_track_id: "qobuz:123"
        }, "QOBUZ"],
        [{
            current_track_valid: true,
            playback_state: "playing",
            source: "tidal",
            context_type: "tidal_radio"
        }, "TIDAL"]
    ];

    const retainedButton = mount.querySelector(navigation);

    let checks = 0;

    for (const tidal of [null, false, true]) {
        for (const qobuz of [null, false, true]) {
            for (const provider of ["tidal", "qobuz"]) {
                let referenceGeometry = null;

                for (const [status, dualLabel] of statuses) {
                    streamingProviderAuthState.tidal = tidal;
                    streamingProviderAuthState.qobuz = qobuz;
                    streamingProviderAuthState.initialRefreshComplete = true;

                    currentStreamingProvider = provider;
                    lastKnownPlaybackStatus = status;

                    const dual = tidal === true && qobuz === true;

                    const expectedTile = dual ? dualLabel :
                        tidal === true ? "TIDAL" :
                        qobuz === true ? "QOBUZ" : "ONLINE";

                    const expectedNavigation = dual
                        ? "ONLINE"
                        : expectedTile;

                    const expectedProvider = dual ? provider :
                        qobuz === true ? "qobuz" : "tidal";

                    const expectedHandler =
                        expectedProvider === "qobuz"
                            ? "showQobuzSource()"
                            : "showTidalSource()";

                    const label = JSON.stringify({
                        tidal, qobuz, provider, status
                    });

                    // Preserve existing button order and active state.
                    for (const active of ["radio", "music", "streaming"]) {
                        const wrapper = document.createElement("div");
                        wrapper.innerHTML = buildSourceSwitcher(active);

                        const buttons = [...wrapper.querySelectorAll(
                            "[data-source-switch]"
                        )];

                        equal(
                            buttons.map(b => b.dataset.sourceSwitch),
                            ["radio", "music", "streaming"],
                            label + " navigation order"
                        );

                        equal(
                            buttons.map(b => b.textContent),
                            ["RADIO", "MUSIC", expectedNavigation],
                            label + " constructed navigation labels"
                        );

                        equal(
                            buttons.filter(b =>
                                b.classList.contains("active")
                            ).map(b => b.dataset.sourceSwitch),
                            [active],
                            label + " active state"
                        );

                        equal(
                            buttons.map(b => b.getAttribute("onclick")),
                            [
                                "showRadioSource()",
                                "showLocalMusic()",
                                expectedHandler
                            ],
                            label + " navigation handlers"
                        );
                    }

                    // Execute the real Homepage construction.
                    loadHome();

                    const portal = homeSections.querySelector(tile);

                    equal(
                        portal.querySelector(title).textContent,
                        expectedTile,
                        label + " Homepage tile construction"
                    );

                    equal(
                        portal.getAttribute("onclick"),
                        expectedHandler,
                        label + " Homepage handler"
                    );

                    // Exercise updates without replacing the navigation.
                    portal.querySelector(title).textContent = "STALE";

                    applyStreamingProviderPresentation();

                    equal(
                        retainedButton.textContent,
                        expectedNavigation,
                        label + " updated navigation label"
                    );

                    equal(
                        mount.querySelector(navigation) === retainedButton,
                        true,
                        label + " original button retained"
                    );

                    equal(
                        retainedButton.getAttribute("onclick"),
                        expectedHandler,
                        label + " updated navigation handler"
                    );

                    equal(
                        portal.querySelector(title).textContent,
                        expectedTile,
                        label + " updated Homepage tile"
                    );

                    equal(
                        portal.getAttribute("onclick"),
                        expectedHandler,
                        label + " updated Homepage handler"
                    );

                    const bar = mount.querySelector(
                        ".srovaStreamingProviderBar"
                    );

                    equal(
                        bar.hidden,
                        !dual,
                        label + " third-tier visibility"
                    );

                    equal(
                        [...bar.querySelectorAll(
                            "[data-streaming-provider]"
                        )].map(b => [
                            b.dataset.streamingProvider,
                            b.textContent,
                            b.getAttribute("onclick")
                        ]),
                        [
                            ["tidal", "TIDAL", "showTidalSource()"],
                            ["qobuz", "QOBUZ", "showQobuzSource()"]
                        ],
                        label + " third-tier controls"
                    );

                    const providerFixture = document.createElement("div");

                    providerFixture.innerHTML =
                        buildStreamingProviderSelector(provider);

                    equal(
                        [...providerFixture.querySelectorAll(
                            "[data-streaming-provider].active"
                        )].map(b => b.dataset.streamingProvider),
                        [provider],
                        label + " provider selection"
                    );

                    const geometry = [...mount.querySelectorAll(
                        "[data-source-switch]"
                    )].map(button => {
                        const r = button.getBoundingClientRect();

                        return [r.x, r.y, r.width, r.height];
                    });

                    if (referenceGeometry === null) {
                        referenceGeometry = geometry;
                    } else {
                        equal(
                            geometry,
                            referenceGeometry,
                            label + " playback-independent navigation geometry"
                        );
                    }

                    checks++;
                }
            }
        }
    }

    return checks;
}
"""

SAMPLE = """
args => {
    streamingProviderAuthState.tidal = args.tidal;
    streamingProviderAuthState.qobuz = args.qobuz;
    streamingProviderAuthState.initialRefreshComplete = true;

    currentStreamingProvider = "qobuz";

    lastKnownPlaybackStatus = {
        source: "qobuz",
        current_track_valid: true,
        playback_state: "playing"
    };

    loadHome();
    mountShell();
    applyStreamingProviderPresentation();

    const nav = document.querySelector(
        '[data-source-switch="streaming"]'
    );

    const bar = document.querySelector(
        ".srovaStreamingProviderBar"
    );

    return {
        label: nav.textContent,
        thirdTierHidden: bar.hidden
    };
}
"""

GEOMETRY = """
() => [...document.querySelectorAll(
    "[data-source-switch]"
)].map(button => {
    const r = button.getBoundingClientRect();

    return [r.x, r.y, r.width, r.height];
})
"""


@pytest.mark.parametrize("name,width,height,touch", VIEWPORTS)
def test_authentication_dependent_online_navigation(
    browser, name, width, height, touch
):
    candidate = (UI / "ui.js").read_text(encoding="utf-8")

    context, page = make_page(
        browser, width, height, touch, candidate
    )

    try:
        assert page.evaluate(MATRIX) == 198

        evidence = os.environ.get("UI_F2_EVIDENCE")
        baseline_path = os.environ.get("UI_F2_BASELINE_JS")

        if evidence and baseline_path:
            out = Path(evidence)

            old_context, old_page = make_page(
                browser, width, height, touch,
                Path(baseline_path).read_text(encoding="utf-8"),
            )

            try:
                # Single-provider and signed-out behaviour must
                # retain their original labels and geometry.
                for tidal, qobuz, label in (
                    (True, False, "TIDAL"),
                    (False, True, "QOBUZ"),
                    (False, False, "ONLINE"),
                ):
                    state = {"tidal": tidal, "qobuz": qobuz}

                    expected = {
                        "label": label,
                        "thirdTierHidden": True,
                    }

                    assert old_page.evaluate(
                        SAMPLE, state
                    ) == expected

                    assert page.evaluate(
                        SAMPLE, state
                    ) == expected

                    assert old_page.evaluate(
                        GEOMETRY
                    ) == page.evaluate(GEOMETRY)

                # Demonstrate the actual dual-provider defect
                # in the accepted prechange source.
                state = {"tidal": True, "qobuz": True}

                assert old_page.evaluate(SAMPLE, state) == {
                    "label": "QOBUZ",
                    "thirdTierHidden": False,
                }

                assert page.evaluate(SAMPLE, state) == {
                    "label": "ONLINE",
                    "thirdTierHidden": False,
                }

                old_page.locator(
                    ".srovaSourcePageHeader"
                ).screenshot(
                    path=str(out / f"{name}-before.png"),
                    animations="disabled",
                )

                page.locator(
                    ".srovaSourcePageHeader"
                ).screenshot(
                    path=str(out / f"{name}-after.png"),
                    animations="disabled",
                )

                # Normalize only the old displayed text to prove
                # that the correction has not changed its layout.
                old_page.locator(
                    '[data-source-switch="streaming"]'
                ).evaluate(
                    "(button) => button.textContent = 'ONLINE'"
                )

                assert old_page.evaluate(
                    GEOMETRY
                ) == page.evaluate(GEOMETRY)

            finally:
                old_context.close()

    finally:
        context.close()
