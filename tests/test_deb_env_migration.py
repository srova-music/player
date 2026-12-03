"""Isolated common Debian migration tests; no service operations."""

import os
from pathlib import Path
import stat

import pytest


PACKAGE_SCRIPT = Path(
    os.environ.get(
        "SROVA_MIGRATION_PACKAGE_SCRIPT",
        str(
            Path(__file__).resolve().parents[1]
            / "package.sh"
        ),
    )
)

text = PACKAGE_SCRIPT.read_text(encoding="utf-8")

marker = "<<'PY_K3_MIGRATION'\n"

assert text.count(marker) == 1

code = text.split(marker, 1)[1].split(
    "\nPY_K3_MIGRATION\n", 1
)[0]

namespace = {"__name__": "migration_fixture"}

exec(
    compile(code, "packaged-migration", "exec"),
    namespace,
)

migrate = namespace["migrate"]
migration_bytes = namespace["migration_bytes"]
MigrationBlocked = namespace["MigrationBlocked"]

K3 = namespace["K3"].encode()
ZERO = K3 + b"=0\n"
POSITIVE = K3 + b"=250\n"
UNRELATED = b'SROVA_PORT=8081\nOTHER="fixture value"\n'


@pytest.fixture
def layout(tmp_path):
    legacy = tmp_path / "opt/srova/srova.env"
    persistent = tmp_path / "var/lib/srova/srova.env"
    fallback = tmp_path / "opt/srova.env"

    legacy.parent.mkdir(parents=True)
    persistent.parent.mkdir(parents=True)

    return legacy, persistent, fallback


def execute(legacy, persistent):
    return migrate(
        legacy,
        persistent,
        os.getuid(),
        os.getgid(),
    )


def test_fresh_install(layout):
    legacy, persistent, fallback = layout

    assert execute(
        legacy, persistent
    ) == "NO_LEGACY_INPUT"

    assert not persistent.exists()
    assert not fallback.exists()


@pytest.mark.parametrize(
    "content",
    [
        ZERO,
        POSITIVE,
        K3 + b"=1000\n",
        K3 + b"=1500\n",
        K3 + b"=\n",
        K3 + b"=invalid\n",
        UNRELATED,
    ],
)
def test_persistent_untouched(layout, content):
    legacy, persistent, fallback = layout

    legacy.write_bytes(POSITIVE)
    fallback.write_bytes(ZERO)

    persistent.write_bytes(content)
    persistent.chmod(0o600)

    before = persistent.stat()

    assert execute(
        legacy, persistent
    ) == "PERSISTENT_UNCHANGED"

    after = persistent.stat()

    assert persistent.read_bytes() == content
    assert legacy.read_bytes() == POSITIVE
    assert fallback.read_bytes() == ZERO

    assert after.st_ino == before.st_ino
    assert after.st_uid == before.st_uid
    assert after.st_gid == before.st_gid
    assert after.st_mode == before.st_mode
    assert after.st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize(
    "architecture",
    ["amd64", "arm64"],
)
@pytest.mark.parametrize(
    "record",
    [ZERO, POSITIVE, K3 + b"=1500\n"],
)
def test_common_legacy_migration(
    layout, architecture, record
):
    # Both architectures use the same packaged postinst.
    legacy, persistent, fallback = layout

    original = UNRELATED + record

    legacy.write_bytes(original)
    legacy.chmod(0o640)
    fallback.write_bytes(ZERO)

    before = legacy.stat()

    assert execute(
        legacy, persistent
    ) == "LEGACY_MIGRATED_WITHOUT_K3"

    assert persistent.read_bytes() == UNRELATED
    assert legacy.read_bytes() == original
    assert fallback.read_bytes() == ZERO

    assert legacy.stat().st_ino == before.st_ino
    assert legacy.stat().st_mode == before.st_mode

    info = persistent.stat()

    assert stat.S_IMODE(info.st_mode) == 0o640
    assert info.st_uid == os.getuid()
    assert info.st_gid == os.getgid()

    assert execute(
        legacy, persistent
    ) == "PERSISTENT_UNCHANGED"

    assert persistent.read_bytes() == UNRELATED

    assert not list(
        persistent.parent.glob(
            ".srova-env-migration.*"
        )
    )


@pytest.mark.parametrize(
    "order",
    [
        ("legacy", "persistent"),
        ("persistent", "legacy"),
    ],
)
@pytest.mark.parametrize(
    "record",
    [ZERO, POSITIVE],
)
def test_active_legacy_source_retained(
    layout, order, record
):
    legacy, persistent, fallback = layout

    legacy.write_bytes(record + UNRELATED)

    assert execute(
        legacy, persistent
    ) == "LEGACY_MIGRATED_WITHOUT_K3"

    # Model only the already-qualified EnvironmentFile order.
    # No live systemd manager is invoked.
    files = {
        "legacy": legacy,
        "persistent": persistent,
    }

    effective = None

    for name in order:
        for line in files[name].read_bytes().splitlines():
            if line.startswith(K3 + b"="):
                effective = line

    assert effective == record.rstrip(b"\n")


def test_direct_administrator_override_not_shadowed(layout):
    legacy, persistent, fallback = layout

    legacy.write_bytes(POSITIVE)

    assert execute(
        legacy, persistent
    ) == "LEGACY_MIGRATED_WITHOUT_K3"

    assert K3 + b"=" not in persistent.read_bytes()


def test_application_fallback_not_migrated(layout):
    legacy, persistent, fallback = layout

    fallback.write_bytes(ZERO)

    assert execute(
        legacy, persistent
    ) == "NO_LEGACY_INPUT"

    assert not persistent.exists()
    assert fallback.read_bytes() == ZERO


def test_no_k3_unrelated_bytes_preserved(layout):
    legacy, persistent, fallback = layout

    legacy.write_bytes(UNRELATED)

    assert execute(
        legacy, persistent
    ) == "LEGACY_MIGRATED_WITHOUT_K3"

    assert persistent.read_bytes() == UNRELATED


@pytest.mark.parametrize(
    "record",
    [
        b"  " + K3 + b" = 0\n",
        K3 + b"='250'\n",
        K3 + b'=" 250 "\n',
        K3 + b"=15\\\n00\n",
        K3 + b"='15\n00'\n",
        K3 + b"=0\r\n",
        K3 + b"=invalid",
        ZERO + POSITIVE,
    ],
)
def test_complete_k3_records_excluded(record):
    assert migration_bytes(
        UNRELATED + record
    ) == UNRELATED


def test_comments_preserved():
    raw = (
        b"# " + ZERO
        + b"; " + POSITIVE
        + UNRELATED
    )

    assert migration_bytes(raw) == raw


def test_embedded_assignment_like_text_preserved():
    raw = (
        b'OTHER="first\n'
        + ZERO
        + b'last"\n'
    )

    assert migration_bytes(raw) == raw


def test_unrelated_continuation_preserved():
    raw = (
        b"OTHER=first\\\n"
        + POSITIVE
        + UNRELATED
    )

    assert migration_bytes(raw) == raw


@pytest.mark.parametrize(
    "content",
    [
        b'OTHER="unterminated\n' + ZERO,
        b"# ambiguous\\\n" + ZERO,
        b"INVALID NAME=x\n" + ZERO,
        b"OTHER=first\\\r\n" + ZERO,
        b"\xef\xbb\xbf" + ZERO,
        b"\xff" + ZERO,
        b"OTHER=value\x00\n" + ZERO,
        b"OTHER='first'\"second\"\n" + ZERO,
    ],
)
def test_ambiguous_input_preserved(layout, content):
    legacy, persistent, fallback = layout

    legacy.write_bytes(content)

    with pytest.raises(MigrationBlocked):
        execute(legacy, persistent)

    assert legacy.read_bytes() == content
    assert not persistent.exists()


def test_legacy_symlink_not_followed(layout, tmp_path):
    legacy, persistent, fallback = layout

    target = tmp_path / "original.env"
    target.write_bytes(ZERO)

    legacy.symlink_to(target)

    with pytest.raises(OSError):
        execute(legacy, persistent)

    assert legacy.is_symlink()
    assert target.read_bytes() == ZERO
    assert not persistent.exists()


def test_dangling_destination_not_replaced(layout):
    legacy, persistent, fallback = layout

    legacy.write_bytes(ZERO)

    persistent.symlink_to(
        persistent.parent / "missing"
    )

    assert execute(
        legacy, persistent
    ) == "PERSISTENT_UNCHANGED"

    assert persistent.is_symlink()
    assert legacy.read_bytes() == ZERO


def test_racing_destination_not_replaced(
    layout, monkeypatch
):
    legacy, persistent, fallback = layout

    legacy.write_bytes(ZERO + UNRELATED)

    original_link = os.link

    def competing_create(*args, **kwargs):
        persistent.write_bytes(POSITIVE)
        return original_link(*args, **kwargs)

    monkeypatch.setattr(
        os, "link", competing_create
    )

    assert execute(
        legacy, persistent
    ) == "PERSISTENT_UNCHANGED"

    assert persistent.read_bytes() == POSITIVE
    assert legacy.read_bytes() == ZERO + UNRELATED

    assert not list(
        persistent.parent.glob(
            ".srova-env-migration.*"
        )
    )


def test_interrupted_publication_preserves_original(
    layout, monkeypatch
):
    legacy, persistent, fallback = layout

    legacy.write_bytes(ZERO + UNRELATED)

    def failing_link(*args, **kwargs):
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(os, "link", failing_link)

    with pytest.raises(OSError):
        execute(legacy, persistent)

    assert legacy.read_bytes() == ZERO + UNRELATED
    assert not persistent.exists()

    assert not list(
        persistent.parent.glob(
            ".srova-env-migration.*"
        )
    )


def test_environment_content_never_executed(
    layout, tmp_path
):
    legacy, persistent, fallback = layout

    marker = tmp_path / "must-not-exist"

    original = (
        b"OTHER=$(touch "
        + os.fsencode(marker)
        + b")\n"
        + ZERO
    )

    legacy.write_bytes(original)

    assert execute(
        legacy, persistent
    ) == "LEGACY_MIGRATED_WITHOUT_K3"

    assert not marker.exists()
    assert legacy.read_bytes() == original

    assert persistent.read_bytes() == (
        original[:-len(ZERO)]
    )
