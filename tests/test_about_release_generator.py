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


if __name__ == "__main__":
    unittest.main()
