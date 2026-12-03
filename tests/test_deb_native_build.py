"""Packaging policy tests: no Cargo or native compilation."""

import hashlib
import importlib.util
from pathlib import Path
import struct

import pytest


HELPER_PATH = (
    Path(__file__).resolve().parents[1]
    / "tools"
    / "deb_native_build.py"
)

SPEC = importlib.util.spec_from_file_location(
    "deb_native_build", HELPER_PATH
)

helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


@pytest.fixture
def roots(tmp_path):
    source = tmp_path / "source"
    cargo_home = tmp_path / "cargo-home"
    target = tmp_path / "target"
    destination = tmp_path / "destination"

    for path in (
        source, cargo_home, target, destination
    ):
        path.mkdir()

    for crate, _ in helper.CORES:
        root = source / "src_rust" / crate
        root.mkdir(parents=True)
        (root / "Cargo.toml").write_text(
            "[package]\n",
            encoding="utf-8",
        )
        (root / "Cargo.lock").write_text(
            "fixture lock\n",
            encoding="utf-8",
        )

    return source, cargo_home, target, destination


def elf_fixture(machine, elf_type=3):
    data = bytearray(64)

    data[:7] = b"\x7fELF\x02\x01\x01"

    struct.pack_into(
        "<HHI", data, 16,
        elf_type, machine, 1,
    )

    return bytes(data)


@pytest.mark.parametrize(
    "architecture,triple,cpu,c_arch",
    [
        (
            "amd64",
            "x86_64-unknown-linux-gnu",
            "x86-64",
            "x86-64",
        ),
        (
            "arm64",
            "aarch64-unknown-linux-gnu",
            "generic",
            "armv8-a",
        ),
    ],
)
def test_portable_plan(
    roots, architecture, triple, cpu, c_arch
):
    source, cargo_home, target, _ = roots

    policy, env, mappings = helper.make_plan(
        architecture,
        source,
        cargo_home,
        target,
        {},
    )

    flags = env["CARGO_ENCODED_RUSTFLAGS"].split(
        "\x1f"
    )

    assert policy["triple"] == triple
    assert "target-cpu=" + cpu in flags

    assert not any(
        "target-cpu=native" in flag
        for flag in flags
    )

    assert env["CARGO_NET_OFFLINE"] == "true"
    assert env["CARGO_INCREMENTAL"] == "0"

    assert "-march=" + c_arch in env["CFLAGS"]
    assert "-mtune=generic" in env["CFLAGS"]
    assert env["CFLAGS"] == env["CXXFLAGS"]

    assert len(mappings) == 3

    for private, public in mappings:
        assert (
            "--remap-path-prefix="
            + private + "=" + public
        ) in flags

        assert (
            "-ffile-prefix-map="
            + private + "=" + public
        ) in env["CFLAGS"]


@pytest.mark.parametrize(
    "name",
    [
        "RUSTFLAGS",
        "CARGO_ENCODED_RUSTFLAGS",
        "CARGO_BUILD_TARGET",
        "CARGO_TARGET_DIR",
        "CARGO_PROFILE_RELEASE_LTO",
        "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS",
        "RUSTC_WRAPPER",
        "CFLAGS",
        "CFLAGS_aarch64_unknown_linux_gnu",
        "CC",
        "TARGET_CFLAGS",
    ],
)
def test_reject_inherited_override(roots, name):
    source, cargo_home, target, _ = roots

    with pytest.raises(
        ValueError,
        match="conflicting compiler environment",
    ):
        helper.make_plan(
            "amd64",
            source,
            cargo_home,
            target,
            {name: "fixture"},
        )


@pytest.mark.parametrize(
    "architecture",
    ["amd64", "arm64"],
)
def test_controlled_staging(roots, architecture):
    source, cargo_home, target, destination = roots

    policy = helper.ARCHITECTURES[architecture]

    calls = []

    def fake_cargo(command, *, cwd, env, check):
        calls.append(command)

        assert command[:2] == ["cargo", "build"]
        assert "--release" in command
        assert "--locked" in command
        assert "--offline" in command

        assert command[
            command.index("--target") + 1
        ] == policy["triple"]

        assert command[
            command.index("--target-dir") + 1
        ] == str(target)

        assert cwd == source
        assert check is True

        assert (
            "target-cpu=" + policy["rust_cpu"]
        ) in env["CARGO_ENCODED_RUSTFLAGS"]

        manifest = Path(command[
            command.index("--manifest-path") + 1
        ])

        library = dict(helper.CORES)[
            manifest.parent.name
        ]

        artifact = (
            target
            / policy["triple"]
            / "release"
            / library
        )

        artifact.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        artifact.write_bytes(
            elf_fixture(policy["elf_machine"])
        )

    helper.compile_cores(
        architecture,
        source,
        cargo_home,
        target,
        destination,
        {},
        runner=fake_cargo,
    )

    assert len(calls) == 2

    for crate, library in helper.CORES:
        path = (
            destination
            / "src_rust"
            / crate
            / "target"
            / "release"
            / library
        )

        assert path.read_bytes() == elf_fixture(
            policy["elf_machine"]
        )

        assert path.stat().st_mode & 0o777 == 0o755


def test_reject_stale_target(roots):
    source, cargo_home, target, destination = roots

    (target / "stale").write_bytes(b"old")

    def forbidden_runner(*args, **kwargs):
        pytest.fail("compiler runner must not execute")

    with pytest.raises(
        ValueError,
        match="target directory is not fresh",
    ):
        helper.compile_cores(
            "amd64",
            source,
            cargo_home,
            target,
            destination,
            {},
            runner=forbidden_runner,
        )


@pytest.mark.parametrize(
    "machine,elf_type,reason",
    [
        (183, 3, "architecture mismatch"),
        (62, 2, "not ELF ET_DYN"),
    ],
)
def test_reject_wrong_elf(
    tmp_path, machine, elf_type, reason
):
    artifact = tmp_path / "library.so"

    artifact.write_bytes(
        elf_fixture(machine, elf_type)
    )

    with pytest.raises(
        ValueError,
        match=reason,
    ):
        helper.validate_library(
            artifact, "amd64", []
        )


def test_reject_private_path(tmp_path):
    artifact = tmp_path / "library.so"

    private = "/private/build-root"

    artifact.write_bytes(
        elf_fixture(62) + private.encode()
    )

    with pytest.raises(
        ValueError,
        match="unremapped private build path",
    ):
        helper.validate_library(
            artifact,
            "amd64",
            [(private, "/usr/src/srova")],
        )


def test_valid_artifact_digest(tmp_path):
    artifact = tmp_path / "library.so"
    data = elf_fixture(62)

    artifact.write_bytes(data)

    assert helper.validate_library(
        artifact, "amd64", []
    ) == hashlib.sha256(data).hexdigest()
