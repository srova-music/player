import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from src.version_info import build_version_payload


ROOT = Path(__file__).resolve().parents[1]


class V21ReleaseContractTests(unittest.TestCase):

    def test_version_identity(self):
        version = (ROOT / "version.txt").read_text(
            encoding="utf-8"
        ).strip()

        self.assertEqual(version, "2.1-1")
        self.assertEqual(
            build_version_payload(version),
            {
                "package_version": "2.1-1",
                "display_version": "2.1",
            },
        )

    def test_changelog_and_history(self):
        text = (ROOT / "CHANGELOG.md").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            "## 2.1 (`2.1-1`) — 2026-10-22",
            text,
        )

        self.assertIn(
            "## 2.0 (`2.0-1`) — 2026-09-25",
            text,
        )

        self.assertEqual(
            text.count("## 2.1 (`2.1-1`)"),
            1,
        )

    def test_appstream_release_identity(self):
        path = ROOT / "flatpak/com.srova.player.metainfo.xml"

        xml_root = ET.parse(path).getroot()

        releases = xml_root.find("releases")
        self.assertIsNotNone(releases)

        rows = [
            (
                item.attrib.get("version"),
                item.attrib.get("date"),
            )
            for item in releases.findall("release")
        ]

        self.assertEqual(
            rows[0],
            ("2.1-1", "2026-10-22"),
        )

        self.assertIn(
            ("2.0-1", "2026-09-25"),
            rows,
        )

    def test_about_release_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "about_release.json"

            args = [
                "python3",
                str(ROOT / "tools/generate_about_release.py"),
                "--version",
                "2.1-1",
                "--changelog",
                str(ROOT / "CHANGELOG.md"),
            ]

            generated = subprocess.run(
                args + ["--output", str(output)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                generated.returncode,
                0,
                generated.stderr,
            )

            verified = subprocess.run(
                args + ["--verify", str(output)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                verified.returncode,
                0,
                verified.stderr,
            )

            data = json.loads(
                output.read_text(encoding="utf-8")
            )

            self.assertEqual(data["schema"], 1)
            self.assertEqual(data["package_version"], "2.1-1")
            self.assertEqual(data["display_version"], "2.1")
            self.assertEqual(data["release_date"], "2026-10-22")
            self.assertEqual(len(data["highlights"]), 6)

    def test_debian_strict_python_dependencies(self):
        text = (ROOT / "package.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            'if [[ "$TYPE" == "deb" || "$TYPE" == "all" ]]',
            text,
        )

        self.assertIn(
            'PYTHON_BUNDLE_LOCK="packaging/python-bundle-requirements.lock"',
            text,
        )

        self.assertIn(
            "STRICT_PYTHON_BUNDLE=1",
            text,
        )

        self.assertIn(
            'if [ "$STRICT_PYTHON_BUNDLE" = "1" ]; then',
            text,
        )

    def test_debian_description(self):
        text = (ROOT / "package.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            "Local Music, TIDAL, Qobuz, and Internet Radio.",
            text,
        )

    def test_runtime_and_port_contract(self):
        text = (ROOT / "package.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("echo 8081", text)
        self.assertIn("WorkingDirectory=/opt/srova", text)

        self.assertIn(
            "EnvironmentFile=-/var/lib/srova/srova.env",
            text,
        )

        self.assertIn(
            "ExecStart=/usr/bin/python3 "
            "/opt/srova/main_headless.py",
            text,
        )


if __name__ == "__main__":
    unittest.main()
