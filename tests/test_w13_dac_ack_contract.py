"""W13 isolated, dependency-free DAC control contract tests.

These tests inspect source structure only. They do not import the player,
open a DAC, contact Spotify, or start a SROVA service.
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_SOURCE = (
    ROOT / "src/main_headless.py"
).read_text(encoding="utf-8")
UI_SOURCE = (
    ROOT / "src/ui_web/ui.js"
).read_text(encoding="utf-8")

def route_node(endpoint):
    tree = ast.parse(BACKEND_SOURCE)

    matches = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue

        test = node.test

        if not isinstance(test, ast.Compare):
            continue

        if len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
            continue

        if len(test.comparators) != 1:
            continue

        left = test.left
        right = test.comparators[0]

        if not (
            isinstance(left, ast.Attribute)
            and left.attr == "path"
            and isinstance(left.value, ast.Name)
            and left.value.id == "self"
            and isinstance(right, ast.Constant)
            and right.value == endpoint
        ):
            continue

        matches.append(node)

    if len(matches) != 1:
        raise AssertionError(
            f"Expected one handler for {endpoint}, found {len(matches)}"
        )

    return matches[0]

def acknowledgement(endpoint):
    node = route_node(endpoint)
    matches = []

    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue

        if not (
            isinstance(child.func, ast.Attribute)
            and child.func.attr == "_send_json"
            and child.args
            and isinstance(child.args[0], ast.Dict)
        ):
            continue

        try:
            payload = ast.literal_eval(child.args[0])
        except (ValueError, TypeError, SyntaxError):
            continue

        if isinstance(payload, dict) and "completion" in payload:
            matches.append((child.lineno, payload))

    if len(matches) != 1:
        raise AssertionError(
            f"Expected one pending acknowledgement: {endpoint}"
        )

    return node, matches[0]

class DacActionAcknowledgementTests(unittest.TestCase):

    def test_release_is_only_scheduled(self):
        node, (_, payload) = acknowledgement("/tidal/dac/release")
        self.assertEqual(
            payload,
            {"result": "released", "completion": "scheduled"},
        )
        self.assertTrue(
            any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "GLib"
                and n.func.attr == "idle_add"
                for n in ast.walk(node)
            )
        )

    def test_exclusive_is_only_scheduled(self):
        node, (_, payload) = acknowledgement("/tidal/dac/exclusive")
        self.assertEqual(
            payload,
            {"result": "ok", "completion": "scheduled"},
        )
        self.assertTrue(
            any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "_native_audio_allowed"
                for n in ast.walk(node)
            )
        )
        self.assertTrue(
            any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "GLib"
                and n.func.attr == "idle_add"
                for n in ast.walk(node)
            )
        )

    def test_frontend_never_claims_completed_acquisition(self):
        self.assertIn(
            "Exclusive mode requested. Output acquisition "
            "has not yet been confirmed.",
            UI_SOURCE,
        )
        self.assertNotIn(
            "Exclusive mode set. Press Play to start "
            "bit-perfect playback.",
            UI_SOURCE,
        )

    def test_frontend_never_claims_completed_release(self):
        self.assertIn(
            "DAC release requested. Wait for the output status "
            "to confirm the DAC is unlocked.",
            UI_SOURCE,
        )
        self.assertNotIn(
            "DAC released. You can now change audio output.",
            UI_SOURCE,
        )

    def test_blocking_message_does_not_assert_spotify_owns_pcm(self):
        self.assertIn(
            "Spotify Connect ownership or DAC recovery safety "
            "is being verified.",
            UI_SOURCE,
        )
        self.assertNotIn(
            "SROVA playback is unavailable while Spotify "
            "Connect is using the selected DAC.",
            UI_SOURCE,
        )
        self.assertIn(
            "if (spotifyNativeBlocked === true)",
            UI_SOURCE,
        )
        self.assertIn(
            "showQueueActionToast(SPOTIFY_NATIVE_BLOCKED_MESSAGE, true);",
            UI_SOURCE,
        )

    def test_ownership_guard_is_still_present(self):
        self.assertIn(
            '_native_audio_allowed("output_claim", source="configure-audio")',
            BACKEND_SOURCE,
        )
        self.assertIn(
            "_prepare_spotify_for_native_output_claim()",
            BACKEND_SOURCE,
        )
        self.assertIn(
            "if not bool(coordinator.can_native_play()):",
            BACKEND_SOURCE,
        )

if __name__ == "__main__":
    unittest.main()
