#!/usr/bin/env python3
"""Keep AMD64 Debian's bundled Python libraries portable.

All locked wheels are installed into the build staging directory first.
Debian-supplied Pillow and charset-normalizer are then removed using
their installed RECORD manifests. Unknown native extensions fail closed.
"""

from importlib.metadata import distributions
from pathlib import Path
import re
import sys


SYSTEM_PACKAGES = {
    "pillow": "python3-pil",
    "charset-normalizer": "python3-charset-normalizer",
}


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path):
    expected = {}

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()

        if not line or line.startswith("#"):
            continue

        match = re.fullmatch(
            r"([A-Za-z0-9_.-]+)==([A-Za-z0-9.+_-]+)",
            line,
        )

        if not match:
            raise RuntimeError(f"Invalid lock entry: {line}")

        name = normalize(match.group(1))

        if name in expected:
            raise RuntimeError(f"Duplicate pin: {name}")

        expected[name] = match.group(2)

    return expected


def prune(root, lock, check_only=False):
    root = Path(root)

    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("Invalid Python bundle directory")

    root = root.resolve()

    if root.name != "libs":
        raise RuntimeError("Unexpected Python bundle directory name")

    expected = parse_lock(Path(lock))

    if not SYSTEM_PACKAGES.keys() <= expected.keys():
        raise RuntimeError("System dependency missing from lock")

    installed = {}

    for dist in distributions(path=[str(root)]):
        name = normalize(dist.metadata["Name"])

        if name in installed:
            raise RuntimeError(f"Duplicate distribution: {name}")

        installed[name] = dist

    actual_versions = {
        name: dist.version
        for name, dist in installed.items()
    }

    if actual_versions != expected:
        raise RuntimeError(
            "Installed wheels do not match exact dependency lock: "
            f"expected={expected}, actual={actual_versions}"
        )

    ownership = {}

    for name, dist in installed.items():
        if dist.files is None:
            raise RuntimeError(f"Missing RECORD manifest: {name}")

        owned = set()

        for entry in dist.files:
            path = Path(dist.locate_file(entry))

            if path.is_symlink():
                raise RuntimeError(f"Unexpected symlink: {path}")

            path = path.resolve()

            if not path.is_relative_to(root):
                raise RuntimeError(
                    f"Package manifest escapes bundle: {name}: {path}"
                )

            if not path.is_file():
                raise RuntimeError(
                    f"Package manifest references missing file: {path}"
                )

            owned.add(path)

        if not owned:
            raise RuntimeError(f"Empty package manifest: {name}")

        ownership[name] = owned

    removable = set().union(
        *(ownership[name] for name in SYSTEM_PACKAGES)
    )

    retained = set().union(
        *(
            files
            for name, files in ownership.items()
            if name not in SYSTEM_PACKAGES
        )
    )

    if removable & retained:
        raise RuntimeError(
            "System and bundled distributions claim the same file"
        )

    native_extensions = set(root.rglob("*.cpython-*.so"))
    unexpected_native = native_extensions - removable

    if unexpected_native:
        raise RuntimeError(
            "Unowned or nonportable CPython extensions: "
            + ", ".join(
                str(path.relative_to(root))
                for path in sorted(unexpected_native)
            )
        )

    print(f"LOCKED_DISTRIBUTIONS={len(expected)}")

    for name in sorted(SYSTEM_PACKAGES):
        print(
            f"SYSTEM_PROVISION={name} "
            f"VIA={SYSTEM_PACKAGES[name]}"
        )

    print(f"MANIFEST_OWNED_REMOVAL_FILES={len(removable)}")
    print(
        "MANIFEST_OWNED_REMOVAL_BYTES="
        + str(sum(path.stat().st_size for path in removable))
    )
    print(f"ABI_COUPLED_EXTENSIONS={len(native_extensions)}")
    print("UNEXPECTED_ABI_EXTENSIONS=NONE")

    if check_only:
        print("PRUNING_PROOF=PASS")
        print("FILES_MODIFIED=NONE")
        return

    for path in sorted(removable):
        path.unlink()

    directories = set()

    for path in removable:
        parent = path.parent

        while parent != root:
            directories.add(parent)
            parent = parent.parent

    for directory in sorted(
        directories,
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()

    remaining = {
        normalize(dist.metadata["Name"]): dist.version
        for dist in distributions(path=[str(root)])
    }

    expected_remaining = {
        name: version
        for name, version in expected.items()
        if name not in SYSTEM_PACKAGES
    }

    if remaining != expected_remaining:
        raise RuntimeError(
            "Remaining portable distribution set differs from lock"
        )

    for forbidden in (
        "PIL",
        "pillow.libs",
        "charset_normalizer",
    ):
        if (root / forbidden).exists():
            raise RuntimeError(
                f"System-supplied module retained: {forbidden}"
            )

    if list(root.rglob("*.cpython-*.so")):
        raise RuntimeError(
            "ABI-coupled CPython extension remains"
        )

    print(f"PORTABLE_DISTRIBUTIONS={len(remaining)}")
    print("SYSTEM_DISTRIBUTIONS_REMOVED=2")
    print("PORTABLE_PYTHON_BUNDLE=PASS")


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        raise SystemExit(
            "Usage: prune_system_python_bundle.py "
            "LIBS LOCK [--check-only]"
        )

    if len(sys.argv) == 4 and sys.argv[3] != "--check-only":
        raise SystemExit("Unsupported argument")

    try:
        prune(
            sys.argv[1],
            sys.argv[2],
            check_only=len(sys.argv) == 4,
        )
    except (RuntimeError, OSError, ValueError) as error:
        raise SystemExit(f"PORTABLE_BUNDLE_ERROR: {error}")
