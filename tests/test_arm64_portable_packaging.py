import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "package.sh"
PRUNER = ROOT / "packaging/amd64/prune_system_python_bundle.py"


class Arm64PortablePackagingTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.source = PACKAGE.read_text(encoding="utf-8")

    def test_portable_pruner_exists(self):
        self.assertTrue(PRUNER.is_file())

    def test_amd64_policy_preserved(self):
        self.assertIn(
            'if [[ "$DEB_ARCH" == "amd64"',
            self.source,
        )

    def test_arm64_debian_uses_accepted_pruner(self):
        self.assertIn(
            'if [[ "$DEB_ARCH" == "arm64" && "$TYPE" == "deb" ]]; then',
            self.source,
        )
        self.assertEqual(
            self.source.count(
                "python3 packaging/amd64/prune_system_python_bundle.py"
            ),
            2,
        )

    def test_arm64_pruning_occurs_after_locked_install(self):
        lock = self.source.index(
            '--requirement "$PYTHON_BUNDLE_LOCK"'
        )
        arm = self.source.index(
            "Pruning Debian-supplied Python packages from ARM64 bundle"
        )
        self.assertLess(lock, arm)

    def test_arm64_cargo_uses_lockfiles(self):
        self.assertIn(
            'cargo build --locked --manifest-path "$manifest" --release',
            self.source,
        )
        self.assertIn(
            "build_srova_native_release "
            "src_rust/rust_audio_core/Cargo.toml",
            self.source,
        )
        self.assertIn(
            "build_srova_native_release "
            "src_rust/rust_viz_core/Cargo.toml",
            self.source,
        )

    def test_arm64_audio_source_is_local(self):
        self.assertIn(
            'rust_audio_so="$PWD/src_rust/rust_audio_core/'
            'target/release/librust_audio_core.so"',
            self.source,
        )

    def test_both_native_cores_are_architecture_checked(self):
        self.assertIn(
            "ERROR: visualizer Rust core is not ARM64",
            self.source,
        )
        self.assertIn(
            "ERROR: audio Rust core is not ARM64",
            self.source,
        )
        self.assertIn(
            "ERROR: isolated ARM64 audio-core artifact missing",
            self.source,
        )

    def test_debian_system_dependencies_retained(self):
        self.assertIn("python3-cryptography", self.source)
        self.assertIn("python3-pil", self.source)
        self.assertIn("python3-charset-normalizer", self.source)


if __name__ == "__main__":
    unittest.main()
