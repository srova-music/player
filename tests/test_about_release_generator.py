"""Standalone regression tests for generated About release data."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from generate_about_release import (
    build_payload,
    ReleaseHighlightsError,
)


SAMPLE = """# SROVA Changelog

## 9.9 (`9.9-1`) — 2026-10-19

### About Highlights

- First release improvement.
- Second release improvement.

### Added

- Internal technical change.

## 9.8 (`9.8-1`) — 2026-09-19

### About Highlights

- Previous release improvement.
"""


class AboutReleaseGeneratorTests(unittest.TestCase):

    def test_exact_release_selection(self):
        result = build_payload(SAMPLE, "9.9-1")

        self.assertEqual(result["schema"], 1)
        self.assertEqual(
            result["package_version"], "9.9-1"
        )
        self.assertEqual(
            result["display_version"], "9.9"
        )
        self.assertEqual(
            result["release_date"], "2026-10-19"
        )
        self.assertEqual(
            result["highlights"],
            [
                "First release improvement.",
                "Second release improvement.",
            ],
        )

    def test_unknown_version_rejected(self):
        with self.assertRaises(ReleaseHighlightsError):
            build_payload(SAMPLE, "9.7-1")

    def test_duplicate_release_rejected(self):
        duplicated = SAMPLE + """
## 9.9 (`9.9-1`) — 2026-10-20

### About Highlights

- Duplicate release.
"""
        with self.assertRaises(ReleaseHighlightsError):
            build_payload(duplicated, "9.9-1")

    def test_missing_highlights_rejected(self):
        altered = SAMPLE.replace(
            "### About Highlights",
            "### Added",
            1,
        )

        with self.assertRaises(ReleaseHighlightsError):
            build_payload(altered, "9.9-1")

    def test_display_version_mismatch_rejected(self):
        altered = SAMPLE.replace(
            "## 9.9 (`9.9-1`)",
            "## 9.8 (`9.9-1`)",
            1,
        )

        with self.assertRaises(ReleaseHighlightsError):
            build_payload(altered, "9.9-1")

    def test_duplicate_highlights_rejected(self):
        altered = SAMPLE.replace(
            "- Second release improvement.",
            "- First release improvement.",
            1,
        )

        with self.assertRaises(ReleaseHighlightsError):
            build_payload(altered, "9.9-1")

    def test_multiline_highlight_rejected(self):
        altered = SAMPLE.replace(
            "- Second release improvement.",
            "- Second release improvement.\n"
            "  Continued text.",
            1,
        )

        with self.assertRaises(ReleaseHighlightsError):
            build_payload(altered, "9.9-1")

    def test_real_v20_changelog(self):
        text = (ROOT / "CHANGELOG.md").read_text(
            encoding="utf-8"
        )

        payload = build_payload(text, "2.0-1")

        self.assertEqual(
            payload["display_version"], "2.0"
        )

        self.assertEqual(
            len(payload["highlights"]), 5
        )

        self.assertTrue(
            any(
                "Qobuz" in highlight
                for highlight in payload["highlights"]
            )
        )

        self.assertTrue(
            any(
                "Soloist" in highlight
                for highlight in payload["highlights"]
            )
        )

    def test_generate_and_verify_then_reject_stale_data(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)

            changelog = base / "CHANGELOG.md"
            output = base / "about_release.json"

            changelog.write_text(
                SAMPLE,
                encoding="utf-8",
            )

            generator = ROOT / "tools/generate_about_release.py"

            common = [
                sys.executable,
                str(generator),
                "--version",
                "9.9-1",
                "--changelog",
                str(changelog),
            ]

            create = subprocess.run(
                common + ["--output", str(output)],
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                create.returncode, 0, create.stderr
            )

            payload = json.loads(
                output.read_text(encoding="utf-8")
            )

            self.assertEqual(
                payload["package_version"], "9.9-1"
            )

            verify = subprocess.run(
                common + ["--verify", str(output)],
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                verify.returncode, 0, verify.stderr
            )

            output.write_text(
                '{"schema":1,"highlights":[]}\n',
                encoding="utf-8",
            )

            stale = subprocess.run(
                common + ["--verify", str(output)],
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(stale.returncode, 0)


APPROVED_V22 = [
    'Introducing TLR — The Listening Room: An intelligent, evolving collection of recently played music from TIDAL, Qobuz and My Music, with Keep, Remove, Auto-Play and selectable collection sizes of 20, 50 or 100 recordings.',
    'Golden Glow: Distinctive visual identification of TLR playback across the SROVA interface.',
    'Smarter Infinite Play: Automatically follows the last successfully played streaming service, eliminating the need for manual switching between TIDAL and Qobuz when available.',
    'Improved Audio Engine: Substantial improvements to playback stability, reliability and audio continuity across all music sources.',
    'Opening-Audio Protection: Improved DAC initialization to protect against clipping at the beginning of recordings.',
    'Improved Bit-Perfect Playback: Strengthened audio integrity and exclusive DAC handling.',
    'Improved CUE Support: Integration of CUE recordings with The Listening Room.',
    'Improved Queue Management: Refinements to Play Queue and cross-source playback transitions.',
    'User Interface Refinements: Improved navigation, responsive layouts, drag-and-drop feedback and visual consistency.',
    'General Stability Improvements and Bug Fixes.',
]


class AboutReleaseV22Tests(unittest.TestCase):

    def test_real_v22_approved_highlights(self):
        text = (ROOT / "CHANGELOG.md").read_text(
            encoding="utf-8"
        )
        payload = build_payload(text, "2.2-1")
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["package_version"], "2.2-1")
        self.assertEqual(payload["display_version"], "2.2")
        self.assertIsNone(payload["release_date"])
        self.assertEqual(payload["highlights"], APPROVED_V22)
        self.assertEqual(len(payload["highlights"]), 10)
        self.assertEqual(
            max(map(len, payload["highlights"])), 220
        )

    def test_exact_count_and_length_boundaries(self):
        prefix = (
            "## 2.2 (`2.2-1`)\n\n"
            "### About Highlights\n\n"
        )
        values = ["x" * 220] + [
            f"Highlight {n}" for n in range(2, 11)
        ]
        text = prefix + "".join(
            "- " + value + "\n" for value in values
        )
        payload = build_payload(text, "2.2-1")
        self.assertEqual(payload["highlights"], values)
        self.assertIsNone(payload["release_date"])

    def test_eleven_highlights_rejected(self):
        text = (
            "## 2.2 (`2.2-1`)\n\n"
            "### About Highlights\n\n"
            + "".join(
                f"- Highlight {n}\n" for n in range(11)
            )
        )
        with self.assertRaises(ReleaseHighlightsError):
            build_payload(text, "2.2-1")

    def test_221_character_highlight_rejected(self):
        text = (
            "## 2.2 (`2.2-1`)\n\n"
            "### About Highlights\n\n- "
            + "x" * 221 + "\n"
        )
        with self.assertRaises(ReleaseHighlightsError):
            build_payload(text, "2.2-1")

    def test_undated_other_version_rejected(self):
        text = (
            "## 9.9 (`9.9-1`)\n\n"
            "### About Highlights\n\n- Improvement.\n"
        )
        with self.assertRaises(ReleaseHighlightsError):
            build_payload(text, "9.9-1")

    def test_invalid_historical_date_rejected(self):
        text = SAMPLE.replace(
            "2026-10-19", "2026-02-30", 1
        )
        with self.assertRaises(ReleaseHighlightsError):
            build_payload(text, "9.9-1")


if __name__ == "__main__":
    unittest.main()
