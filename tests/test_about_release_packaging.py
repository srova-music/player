"""Test actual About packaging hooks without building packages."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]

PRIMARY = (ROOT / "package.sh").read_text(encoding="utf-8")
ARM = (
    ROOT / "packaging/arm64/build_rc1_deb.sh"
).read_text(encoding="utf-8")


def extract(source, start, end):
    assert source.count(start) == 1
    assert source.count(end) == 1

    return source.split(start, 1)[1].split(end, 1)[0]


PRIMARY_GENERATE = extract(
    PRIMARY,
    "# W24_ABOUT_GENERATE_BEGIN",
    "# W24_ABOUT_GENERATE_END",
)

PRIMARY_VERIFY = extract(
    PRIMARY,
    "# W24_ABOUT_PACKAGE_VERIFY_BEGIN",
    "# W24_ABOUT_PACKAGE_VERIFY_END",
)

ARM_GENERATE = extract(
    ARM,
    "# W24_ABOUT_ARM_GENERATE_BEGIN",
    "# W24_ABOUT_ARM_GENERATE_END",
)


def execute(script, env):
    return subprocess.run(
        ["bash", "-eu", "-c", script],
        cwd=ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
    )


class AboutPackagingTests(unittest.TestCase):

    def test_primary_hook_order_and_payload_location(self):
        self.assertLess(
            PRIMARY.index("cp -r src/*"),
            PRIMARY.index("# W24_ABOUT_GENERATE_BEGIN"),
        )

        self.assertLess(
            PRIMARY.index("# W24_ABOUT_GENERATE_BEGIN"),
            PRIMARY.index("install_srova_headless_files()"),
        )

        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "app"
            (destination / "ui_web").mkdir(parents=True)

            result = execute(
                PRIMARY_GENERATE,
                {
                    "INSTALL_DIR": str(destination),
                    "VERSION": "2.0-1",
                },
            )

            self.assertEqual(
                result.returncode, 0, result.stderr
            )

            asset = destination / "ui_web/about_release.json"

            self.assertTrue(asset.is_file())

            data = json.loads(
                asset.read_text(encoding="utf-8")
            )

            self.assertEqual(data["package_version"], "2.0-1")
            self.assertEqual(data["display_version"], "2.0")
            self.assertEqual(len(data["highlights"]), 5)

            final_root = Path(temp) / "opt/srova"
            shutil.copytree(destination, final_root)

            verified = execute(
                "verify_payload() {\n" +
                PRIMARY_VERIFY +
                "\n}\nverify_payload",
                {
                    "SROVA_INSTALL_DIR": str(final_root),
                    "VERSION": "2.0-1",
                },
            )

            self.assertEqual(
                verified.returncode, 0, verified.stderr
            )

            (final_root / "ui_web/about_release.json").unlink()

            missing = execute(
                "verify_payload() {\n" +
                PRIMARY_VERIFY +
                "\n}\nverify_payload",
                {
                    "SROVA_INSTALL_DIR": str(final_root),
                    "VERSION": "2.0-1",
                },
            )

            self.assertNotEqual(missing.returncode, 0)


    def test_primary_generates_v21_release_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "app"
            (destination / "ui_web").mkdir(parents=True)

            result = execute(
                PRIMARY_GENERATE,
                {
                    "INSTALL_DIR": str(destination),
                    "VERSION": "2.1-1",
                },
            )

            self.assertEqual(result.returncode, 0, result.stderr)

            asset = destination / "ui_web/about_release.json"

            self.assertTrue(asset.is_file())

            data = json.loads(
                asset.read_text(encoding="utf-8")
            )

            self.assertEqual(data["package_version"], "2.1-1")
            self.assertEqual(data["display_version"], "2.1")
            self.assertEqual(data["release_date"], "2026-10-22")
            self.assertEqual(len(data["highlights"]), 6)

            final_root = Path(temp) / "opt/srova"
            shutil.copytree(destination, final_root)

            verified = execute(
                "verify_payload() {\n"
                + PRIMARY_VERIFY
                + "\n}\nverify_payload",
                {
                    "SROVA_INSTALL_DIR": str(final_root),
                    "VERSION": "2.1-1",
                },
            )

            self.assertEqual(
                verified.returncode, 0, verified.stderr
            )

    def test_primary_rejects_unreleased_version(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "app"
            (destination / "ui_web").mkdir(parents=True)

            result = execute(
                PRIMARY_GENERATE,
                {
                    "INSTALL_DIR": str(destination),
                    "VERSION": "2.2-1",
                },
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(
                (destination / "ui_web/about_release.json").exists()
            )

    def test_modern_arm64_export_generates_identical_data(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            export = base / "export"
            app = base / "app"

            (export / "tools").mkdir(parents=True)
            (export / "src").mkdir()
            (app / "ui_web").mkdir(parents=True)

            shutil.copy2(
                ROOT / "tools/generate_about_release.py",
                export / "tools/generate_about_release.py",
            )

            shutil.copy2(
                ROOT / "src/version_info.py",
                export / "src/version_info.py",
            )

            shutil.copy2(
                ROOT / "CHANGELOG.md",
                export / "CHANGELOG.md",
            )

            result = execute(
                'err() { echo "$*" >&2; exit 1; }\n' +
                ARM_GENERATE,
                {
                    "EXPORT_ROOT": str(export),
                    "APP": str(app),
                    "VERSION": "2.0-1",
                },
            )

            self.assertEqual(
                result.returncode, 0, result.stderr
            )

            asset = app / "ui_web/about_release.json"
            self.assertTrue(asset.is_file())

            data = json.loads(
                asset.read_text(encoding="utf-8")
            )

            self.assertEqual(data["package_version"], "2.0-1")
            self.assertEqual(len(data["highlights"]), 5)

    def test_historical_arm64_export_remains_supported(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            export = base / "historical_export"
            app = base / "app"

            export.mkdir()
            (app / "ui_web").mkdir(parents=True)

            result = execute(
                'err() { echo "$*" >&2; exit 1; }\n' +
                ARM_GENERATE,
                {
                    "EXPORT_ROOT": str(export),
                    "APP": str(app),
                    "VERSION": "2.0-1",
                },
            )

            self.assertEqual(
                result.returncode, 0, result.stderr
            )

            self.assertFalse(
                (app / "ui_web/about_release.json").exists()
            )

            self.assertIn(
                "Historical source tag",
                result.stdout,
            )

    def test_historical_arm64_builder_is_still_pinned(self):
        self.assertIn('VERSION="2.0-1"', ARM)
        self.assertIn(
            'SOURCE_REF="${SROVA_ARM64_SOURCE_REF:-HEAD}"',
            ARM,
        )
        self.assertIn(
            'git -C "$REPO_ROOT" archive',
            ARM,
        )


if __name__ == "__main__":
    unittest.main()
