"""Focused release metadata tests; no package or native build."""

from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT / "tools"))

import deb_release_metadata as helper


BASE = (
    "python3, python3-pil, python3-charset-normalizer, "
    "libpipewire-0.3-0, libpulse0, sudo, nfs-common"
)

DERIVED = (
    "shlibs:Depends="
    "libasound2t64 (>= 1.0.16), "
    "libc6 (>= 2.35), "
    "libgcc-s1 (>= 4.2), "
    "libglib2.0-0t64 (>= 2.54.0), "
    "libgstreamer1.0-0 (>= 1.2.0), "
    "liblilv-0-0 (>= 0.4.2), "
    "libpipewire-0.3-0t64 (>= 0.3.1), "
    "libpulse0 (>= 0.99.4)"
)

CHANGELOG = (
    "## 2.2 (`2.2-1~fixture`) — 2026-11-11\n"
    "### About Highlights\n"
    "- Synthetic diagnostic fixture.\n\n"
    "## 2.2 (`2.2-1`) — 2026-12-03\n"
    "### About Highlights\n"
    "- Synthetic release fixture.\n"
)

XML = (
    b"<?xml version='1.0' encoding='UTF-8'?>\n"
    b"<component><releases>"
    b"<release version='2.0-1' date='2026-09-25'/>"
    b"</releases></component>"
)


@pytest.fixture
def changelog(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(
        CHANGELOG,
        encoding="utf-8",
    )
    return path


def test_exact_release_match(changelog):
    payload = helper.release_payload(
        "2.2-1", changelog
    )

    assert payload["release_date"] == "2026-12-03"

    assert payload["package_version"] == "2.2-1"

    assert payload["highlights"] == [
        "Synthetic release fixture."
    ]


def test_reject_substring_only(changelog):
    changelog.write_text(
        CHANGELOG.split(
            "## 2.2 (`2.2-1`) "
        )[0],
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match="exactly one published",
    ):
        helper.release_payload(
            "2.2-1", changelog
        )


def test_reject_duplicate_release(changelog):
    changelog.write_text(
        CHANGELOG + "\n" + CHANGELOG,
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        helper.release_payload(
            "2.2-1", changelog
        )


def test_appstream_history(changelog):
    payload = helper.release_payload(
        "2.2-1", changelog
    )

    result = helper.render_appstream(
        XML, payload
    )

    helper.verify_appstream(result, payload)

    releases = helper.release_container(
        helper.xml_tree(result)
    ).findall("release")

    assert [
        node.get("version")
        for node in releases
    ] == ["2.2-1", "2.0-1"]

    again = helper.render_appstream(
        result, payload
    )

    assert again == result


def test_appstream_date_conflict(changelog):
    payload = helper.release_payload(
        "2.2-1", changelog
    )

    result = helper.render_appstream(
        XML, payload
    )

    damaged = result.replace(
        b"2026-12-03",
        b"2026-12-02",
    )

    with pytest.raises(
        ValueError,
        match="date conflicts",
    ):
        helper.render_appstream(
            damaged, payload
        )


@pytest.mark.parametrize(
    "glibc",
    ["2.34", "2.35"],
)
def test_native_dependency_merge(glibc):
    output = DERIVED.replace(
        "libc6 (>= 2.35)",
        "libc6 (>= " + glibc + ")",
    )

    derived = helper.parse_derived(output)

    result = helper.relations(
        helper.merge_dependencies(
            BASE, derived
        )
    )

    assert "libpipewire-0.3-0" not in result
    assert "libpulse0 (>= 0.99.4)" in result
    assert "libc6 (>= " + glibc + ")" in result
    assert "sudo" in result
    assert "python3-pil" in result


def test_missing_native_replacement():
    derived = helper.parse_derived(DERIVED)
    derived = [
        group for group in derived
        if "libpipewire-0.3-0t64"
        not in helper.dependency_names(group)
    ]

    with pytest.raises(
        ValueError,
        match="native dependency family",
    ):
        helper.merge_dependencies(
            BASE, derived
        )


def test_duplicate_dependency():
    derived = helper.parse_derived(
        DERIVED + ", libpulse0"
    )
    merged = helper.relations(
        helper.merge_dependencies(BASE, derived)
    )
    assert "libpulse0 (>= 0.99.4)" in merged
    assert "libpulse0" not in merged


def test_unsupported_dependency_relation():
    with pytest.raises(
        ValueError,
        match="unsupported Debian dependency",
    ):
        helper.parse_derived(
            DERIVED + " | "
        )


def test_duplicate_control_field():
    control = (
        "Depends: python3\n"
        "Depends: python3-pil\n"
    )

    with pytest.raises(
        ValueError,
        match="duplicate control field",
    ):
        helper.field(control, "Depends")


def test_controlled_derivation(tmp_path):
    libraries = [
        tmp_path / "libviz_core.so",
        tmp_path / "librust_audio_core.so",
    ]

    for library in libraries:
        library.write_bytes(
            b"synthetic fixture only"
        )

    calls = []

    def fake_runner(
        command, *, cwd, check, text, stdout
    ):
        calls.append(command)

        assert command[:2] == [
            "dpkg-shlibdeps", "-O"
        ]

        assert command[2:] == [
            "-e" + str(path)
            for path in libraries
        ]

        assert (
            cwd / "debian/control"
        ).is_file()

        assert check is True
        assert text is True

        return subprocess.CompletedProcess(
            command,
            0,
            stdout=DERIVED,
        )

    result = helper.derive_dependencies(
        libraries,
        runner=fake_runner,
    )

    assert len(calls) == 1
    assert "libc6 (>= 2.35)" in result


def test_undated_v22_about_appstream(changelog):
    payload = dict(
        helper.release_payload("2.2-1", changelog),
        release_date=None,
    )

    original_payload = dict(payload)

    history = helper.release_container(
        helper.xml_tree(XML)
    ).findall("release")

    result = helper.render_appstream(
        XML, payload
    )

    helper.verify_appstream(result, payload)

    releases = helper.release_container(
        helper.xml_tree(result)
    ).findall("release")

    assert releases[0].attrib == {
        "version": "2.2-1",
    }

    assert [
        helper.ET.tostring(node)
        for node in releases[1:]
    ] == [
        helper.ET.tostring(node)
        for node in history
    ]

    assert payload == original_payload
    assert payload["release_date"] is None

    assert helper.render_appstream(
        result, payload
    ) == result


def test_undated_about_preserves_existing_appstream_date(
    changelog,
):
    dated = helper.release_payload(
        "2.2-1", changelog
    )

    existing = helper.render_appstream(
        XML, dated
    )

    undated = dict(
        dated,
        release_date=None,
    )

    result = helper.render_appstream(
        existing, undated
    )

    helper.verify_appstream(result, undated)

    releases = helper.release_container(
        helper.xml_tree(result)
    ).findall("release")

    assert releases[0].get("date") == (
        dated["release_date"]
    )

    assert result == existing
    assert undated["release_date"] is None



def test_static_alternatives_remain_alternatives():
    original = BASE.replace(
        "sudo, nfs-common",
        "sudo | doas, nfs-common (>= 1:2.0) | other-nfs",
    )
    merged = helper.relations(
        helper.merge_dependencies(
            original, helper.parse_derived(DERIVED)
        )
    )
    assert "sudo | doas" in merged
    assert "nfs-common (>= 1:2.0) | other-nfs" in merged
    assert "sudo" not in merged
    assert "doas" not in merged


def test_derived_alternatives_remain_alternatives():
    derived = helper.parse_derived(
        DERIVED + " | another-library (>= 2)"
    )
    merged = helper.relations(
        helper.merge_dependencies(BASE, derived)
    )
    assert (
        "libpulse0 (>= 0.99.4) | another-library (>= 2)"
        in merged
    )
    assert "another-library (>= 2)" not in merged


def test_native_family_alternative():
    derived = helper.parse_derived(
        DERIVED.replace(
            "libasound2t64 (>= 1.0.16)",
            "libasound2t64 (>= 1.0.16) | libasound2 (>= 1.0.16)",
        )
    )
    merged = helper.relations(
        helper.merge_dependencies(BASE, derived)
    )
    assert (
        "libasound2t64 (>= 1.0.16) | libasound2 (>= 1.0.16)"
        in merged
    )


@pytest.mark.parametrize(
    "static, expected",
    [
        ("libc6", "libc6 (>= 2.35)"),
        ("libc6 (>= 2.30)", "libc6 (>= 2.35)"),
        ("libc6 (>= 2.40)", "libc6 (>= 2.40)"),
        ("libc6 (>> 2.35)", "libc6 (>> 2.35)"),
        ("libc6 (= 2.40)", "libc6 (= 2.40)"),
        ("libc6 (>= 1:1.0)", "libc6 (>= 1:1.0)"),
    ],
)
def test_mandatory_overlap(static, expected):
    merged = helper.relations(
        helper.merge_dependencies(
            BASE + ", " + static,
            helper.parse_derived(DERIVED),
        )
    )
    actual = [
        group for group in merged
        if helper.dependency_names(group) == {"libc6"}
    ]
    assert actual == [expected]


def test_compatible_upper_and_lower_bounds():
    merged = helper.relations(
        helper.merge_dependencies(
            BASE + ", libc6 (<< 3.0), libc6 (<= 4.0)",
            helper.parse_derived(DERIVED),
        )
    )
    assert "libc6 (>= 2.35)" in merged
    assert "libc6 (<< 3.0)" in merged
    assert "libc6 (<= 4.0)" not in merged


@pytest.mark.parametrize(
    "constraint",
    [
        "libc6 (<< 2.35)",
        "libc6 (<= 2.34)",
        "libc6 (= 2.34)",
    ],
)
def test_contradictory_constraints_fail_closed(constraint):
    with pytest.raises(
        ValueError, match="contradictory dependency constraints"
    ):
        helper.merge_dependencies(
            BASE + ", " + constraint,
            helper.parse_derived(DERIVED),
        )


def test_overlap_preserves_alternative_group():
    merged = helper.relations(
        helper.merge_dependencies(
            BASE + ", libc6 (>= 2.40) | alternative-libc",
            helper.parse_derived(DERIVED),
        )
    )
    assert "libc6 (>= 2.35)" in merged
    assert "libc6 (>= 2.40) | alternative-libc" in merged


def test_versioned_native_placeholder_same_name():
    merged = helper.relations(
        helper.merge_dependencies(
            BASE.replace("libpulse0", "libpulse0 (>= 1.0)"),
            helper.parse_derived(DERIVED),
        )
    )
    assert "libpulse0 (>= 1.0)" in merged


def test_versioned_native_rename_does_not_drop_constraint():
    with pytest.raises(ValueError, match="versioned native package rename"):
        helper.merge_dependencies(
            BASE.replace(
                "libpipewire-0.3-0",
                "libpipewire-0.3-0 (>= 0.3.5)",
            ),
            helper.parse_derived(DERIVED),
        )


def test_ambiguous_mandatory_native_family():
    with pytest.raises(ValueError, match="native dependency family"):
        helper.merge_dependencies(
            BASE,
            helper.parse_derived(
                DERIVED + ", libasound2 (>= 1.0.16)"
            ),
        )
