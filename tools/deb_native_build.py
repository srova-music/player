"""Portable native builds for the common Debian packaging path."""

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import tempfile


ARCHITECTURES = {
    "amd64": {
        "machine": "x86_64",
        "triple": "x86_64-unknown-linux-gnu",
        "rust_cpu": "x86-64",
        "c_arch": "x86-64",
        "elf_machine": 62,
    },
    "arm64": {
        "machine": "aarch64",
        "triple": "aarch64-unknown-linux-gnu",
        "rust_cpu": "generic",
        "c_arch": "armv8-a",
        "elf_machine": 183,
    },
}

CORES = (
    ("rust_viz_core", "libviz_core.so"),
    ("rust_audio_core", "librust_audio_core.so"),
)

FORBIDDEN_ENVIRONMENT = {
    "RUSTFLAGS",
    "CARGO_ENCODED_RUSTFLAGS",
    "RUSTC",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "RUSTC_BOOTSTRAP",
    "CARGO_INCREMENTAL",
    "CFLAGS",
    "CXXFLAGS",
    "CPPFLAGS",
    "LDFLAGS",
    "CC",
    "CXX",
    "AR",
    "HOST_CC",
    "HOST_CXX",
    "HOST_CFLAGS",
    "HOST_CXXFLAGS",
    "TARGET_CC",
    "TARGET_CXX",
    "TARGET_CFLAGS",
    "TARGET_CXXFLAGS",
}

FORBIDDEN_PREFIXES = (
    "CARGO_TARGET_",
    "CARGO_BUILD_",
    "CARGO_PROFILE_",
    "CFLAGS_",
    "CXXFLAGS_",
    "CPPFLAGS_",
    "LDFLAGS_",
    "CC_",
    "CXX_",
    "AR_",
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def canonical_root(path):
    result = Path(path).resolve(strict=True)

    require(
        result.is_dir(),
        "expected directory",
    )

    value = str(result)

    require(
        value != "/"
        and not any(
            ch.isspace() or ch == "="
            or ord(ch) < 32
            for ch in value
        ),
        "unsupported compiler path-map root",
    )

    return result


def make_plan(architecture, source, cargo_home,
              target_root, inherited):

    require(
        architecture in ARCHITECTURES,
        "unsupported Debian architecture",
    )

    policy = ARCHITECTURES[architecture]

    source = canonical_root(source)
    cargo_home = canonical_root(cargo_home)
    target_root = canonical_root(target_root)

    conflicts = sorted(
        name
        for name in inherited
        if name in FORBIDDEN_ENVIRONMENT
        or name.startswith(FORBIDDEN_PREFIXES)
    )

    require(
        not conflicts,
        "conflicting compiler environment keys: "
        + ", ".join(conflicts),
    )

    mappings = [
        (str(source), "/usr/src/srova"),
        (str(cargo_home), "/usr/src/srova-cargo"),
        (str(target_root), "/usr/src/srova-build"),
    ]

    require(
        len({old for old, _ in mappings}) == 3,
        "overlapping identical build roots",
    )

    # Most-specific prefix last.
    mappings.sort(key=lambda item: len(item[0]))

    rustflags = [
        "-C",
        "target-cpu=" + policy["rust_cpu"],
    ]

    cflags = [
        "-march=" + policy["c_arch"],
        "-mtune=generic",
    ]

    for old, new in mappings:
        rustflags.append(
            "--remap-path-prefix=" + old + "=" + new
        )

        cflags.append(
            "-ffile-prefix-map=" + old + "=" + new
        )

    environment = dict(inherited)

    environment.update({
        "CARGO_HOME": str(cargo_home),
        "CARGO_ENCODED_RUSTFLAGS":
            "\x1f".join(rustflags),
        "CARGO_NET_OFFLINE": "true",
        "CARGO_INCREMENTAL": "0",
        "CFLAGS": " ".join(cflags),
        "CXXFLAGS": " ".join(cflags),
        "TMPDIR": str(target_root),
    })

    return policy, environment, mappings


def validate_library(path, architecture, mappings):
    require(
        path.is_file() and not path.is_symlink(),
        "missing or unsupported native artifact",
    )

    data = path.read_bytes()

    require(
        len(data) >= 64
        and data[:4] == b"\x7fELF"
        and data[4:7] == b"\x02\x01\x01",
        "invalid 64-bit little-endian ELF header",
    )

    elf_type, machine, version = struct.unpack_from(
        "<HHI", data, 16
    )

    require(
        elf_type == 3,
        "native artifact is not ELF ET_DYN",
    )

    require(
        machine
        == ARCHITECTURES[architecture]["elf_machine"],
        "native artifact architecture mismatch",
    )

    require(
        version == 1,
        "invalid ELF version",
    )

    for private, _ in mappings:
        require(
            os.fsencode(private) not in data,
            "unremapped private build path in native artifact",
        )

    return hashlib.sha256(data).hexdigest()


def compile_cores(
    architecture,
    source,
    cargo_home,
    target_root,
    destination,
    inherited,
    runner=subprocess.run,
):
    source = canonical_root(source)
    target_root = canonical_root(target_root)
    destination = canonical_root(destination)

    require(
        not any(target_root.iterdir()),
        "native target directory is not fresh",
    )

    policy, environment, mappings = make_plan(
        architecture,
        source,
        cargo_home,
        target_root,
        inherited,
    )

    artifacts = []

    for crate, library in CORES:
        crate_root = source / "src_rust" / crate
        manifest = crate_root / "Cargo.toml"
        lock = crate_root / "Cargo.lock"

        require(
            manifest.is_file()
            and lock.is_file()
            and not manifest.is_symlink()
            and not lock.is_symlink(),
            "missing or unsupported Cargo input",
        )

        lock_digest = hashlib.sha256(
            lock.read_bytes()
        ).hexdigest()

        command = [
            "cargo",
            "build",
            "--manifest-path", str(manifest),
            "--release",
            "--locked",
            "--offline",
            "--target", policy["triple"],
            "--target-dir", str(target_root),
            "--verbose",
        ]

        runner(
            command,
            cwd=source,
            env=environment,
            check=True,
        )

        require(
            hashlib.sha256(
                lock.read_bytes()
            ).hexdigest() == lock_digest,
            "Cargo lockfile changed during build",
        )

        artifact = (
            target_root
            / policy["triple"]
            / "release"
            / library
        )

        require(
            artifact.resolve().is_relative_to(
                target_root
            ),
            "native artifact escaped target root",
        )

        digest = validate_library(
            artifact, architecture, mappings
        )

        staged = (
            destination
            / "src_rust"
            / crate
            / "target"
            / "release"
            / library
        )

        require(
            not staged.exists()
            and not staged.is_symlink(),
            "pre-existing staged native artifact",
        )

        artifacts.append(
            (artifact, staged, digest, lock_digest)
        )

    # Stage only after both builds and checks succeed.
    for artifact, staged, digest, lock_digest in artifacts:
        staged.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        require(
            staged.parent.resolve().is_relative_to(
                destination
            ),
            "native staging path escaped destination",
        )

        shutil.copyfile(artifact, staged)
        staged.chmod(0o755)

        require(
            validate_library(
                staged, architecture, mappings
            ) == digest,
            "native staging checksum mismatch",
        )

        print(
            "NATIVE_ARTIFACT",
            staged.name,
            "SHA256=" + digest,
            "CARGO_LOCK_SHA256=" + lock_digest,
            flush=True,
        )

    print(
        "DEB_NATIVE_BUILD=PASS",
        "ARCH=" + architecture,
        "RUST_CPU=" + policy["rust_cpu"],
        "C_ARCH=" + policy["c_arch"],
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--architecture",
        required=True,
        choices=tuple(ARCHITECTURES),
    )

    parser.add_argument(
        "--source", required=True, type=Path
    )

    parser.add_argument(
        "--build-root", required=True, type=Path
    )

    parser.add_argument(
        "--destination", required=True, type=Path
    )

    args = parser.parse_args()

    source = canonical_root(args.source)
    build_root = canonical_root(args.build_root)
    destination = canonical_root(args.destination)

    require(
        build_root.is_relative_to(source)
        and build_root != source,
        "build root must be isolated beneath source",
    )

    require(
        destination.is_relative_to(build_root)
        and destination != build_root,
        "destination must be beneath build root",
    )

    policy = ARCHITECTURES[args.architecture]

    require(
        platform.machine() == policy["machine"],
        "native builder architecture mismatch",
    )

    inherited = dict(os.environ)

    cargo_home = canonical_root(
        inherited.get(
            "CARGO_HOME",
            str(Path.home() / ".cargo"),
        )
    )

    # Separate temporary build output from installed
    # runtime paths. Remove it before archive assembly.
    with tempfile.TemporaryDirectory(
        prefix=".deb-native-target.",
        dir=build_root,
    ) as directory:

        target_root = Path(directory)

        # Reject conflicting environment settings
        # before invoking compiler tooling.
        make_plan(
            args.architecture,
            source,
            cargo_home,
            target_root,
            inherited,
        )

        rustc_identity = subprocess.check_output(
            ["rustc", "-vV"],
            cwd=source,
            text=True,
        )

        require(
            "host: " + policy["triple"]
            in rustc_identity.splitlines(),
            "Rust toolchain host mismatch",
        )

        print(rustc_identity, end="", flush=True)

        print(
            subprocess.check_output(
                ["cargo", "--version"],
                cwd=source,
                text=True,
            ).strip(),
            flush=True,
        )

        compile_cores(
            args.architecture,
            source,
            cargo_home,
            target_root,
            destination,
            inherited,
        )


if __name__ == "__main__":
    main()
