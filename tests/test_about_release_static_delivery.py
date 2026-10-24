"""Source contracts for locally packaged About release delivery."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class AboutReleaseStaticDeliveryTests(unittest.TestCase):

    def test_static_json_mime_and_headers(self):
        source = (
            ROOT / "src/main_headless.py"
        ).read_text(encoding="utf-8")

        start = source.index(
            '        if static_path.startswith("/ui_web"):'
        )

        end = source.index(
            '        # -- Q10D manual Qobuz browser callback',
            start,
        )

        block = source[start:end]

        self.assertIn(
            'file_path.endswith(".json")',
            block,
        )

        self.assertIn(
            'mime = "application/json"',
            block,
        )

        self.assertIn(
            'static_path == "/ui_web/about_release.json"',
            block,
        )

        self.assertIn(
            'self.send_header("Cache-Control", "no-store")',
            block,
        )

        self.assertIn(
            'self.send_header("X-Content-Type-Options", "nosniff")',
            block,
        )

    def test_new_frontend_cache_keys(self):
        source = (
            ROOT / "src/ui_web/index.html"
        ).read_text(encoding="utf-8")

        self.assertIn(
            "w24_about_changelog_css1",
            source,
        )

        self.assertIn(
            "w24_about_changelog_js1",
            source,
        )

        self.assertIn(
            '/ui_web/srova.css?v=',
            source,
        )

        self.assertIn(
            '/ui_web/ui.js?v=',
            source,
        )

    def test_service_worker_does_not_cache_release_asset(self):
        source = (
            ROOT / "src/ui_web/sw.js"
        ).read_text(encoding="utf-8")

        self.assertNotIn(
            "about_release.json",
            source,
        )

        self.assertIn(
            "APP_SHELL.indexOf(url.pathname) === -1",
            source,
        )

    def test_frontend_fetch_is_local_and_uncached(self):
        source = (
            ROOT / "src/ui_web/ui.js"
        ).read_text(encoding="utf-8")

        self.assertIn(
            'SROVA_ABOUT_RELEASE_ASSET = '
            '"/ui_web/about_release.json"',
            source,
        )

        self.assertIn(
            'SROVA_ABOUT_RELEASE_ASSET + "?_="',
            source,
        )

        self.assertIn(
            '{cache: "no-store"}',
            source,
        )

    def test_generated_json_not_committed_to_source(self):
        self.assertFalse(
            (
                ROOT / "src/ui_web/about_release.json"
            ).exists()
        )


if __name__ == "__main__":
    unittest.main()
