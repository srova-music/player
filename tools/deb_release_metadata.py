"""Exact release metadata and native Debian dependency preparation."""

import argparse
import io
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

from generate_about_release import (
    build_payload,
    serialized_payload,
)

from deb_native_build import (
    CORES,
    validate_library,
)


RELATION = re.compile(
    r"(?P<name>[a-z0-9][a-z0-9+.-]+"
    r"(?::[a-z0-9][a-z0-9-]*)?)"
    r"(?:\s*\(\s*(?P<operator>>=|=|>>|<=|<<)\s+"
    r"(?P<version>[A-Za-z0-9.+:~\-]+)\s*\))?"
)

NATIVE_FAMILIES = (
    {"libasound2", "libasound2t64"},
    {"libc6"},
    {"libgcc-s1"},
    {"libglib2.0-0", "libglib2.0-0t64"},
    {"libgstreamer1.0-0"},
    {"liblilv-0-0"},
    {"libpipewire-0.3-0", "libpipewire-0.3-0t64"},
    {"libpulse0"},
)

REPLACED_STATIC = {
    "libpipewire-0.3-0",
    "libpulse0",
}

DESCRIPTION_LINE = (
    " SROVA is a headless audiophile player for "
    "Local Music, TIDAL, Qobuz, and Internet Radio."
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def release_payload(version, changelog):
    return build_payload(
        Path(changelog).read_text(encoding="utf-8"),
        version,
    )


def xml_tree(data):
    parser = ET.XMLParser(
        target=ET.TreeBuilder(
            insert_comments=True,
            insert_pis=True,
        )
    )

    return ET.ElementTree(
        ET.fromstring(data, parser=parser)
    )


def release_container(tree):
    root = tree.getroot()

    require(
        root.tag == "component",
        "unexpected AppStream document root",
    )

    containers = root.findall("releases")

    require(
        len(containers) == 1,
        "expected exactly one AppStream releases section",
    )

    return containers[0]


def render_appstream(data, payload):
    tree = xml_tree(data)
    releases = release_container(tree)

    version = payload["package_version"]
    release_date = payload["release_date"]

    matching = [
        node
        for node in releases.findall("release")
        if node.get("version") == version
    ]

    require(
        len(matching) <= 1,
        "duplicate AppStream release identity",
    )

    if matching:
        node = matching[0]

        require(
            release_date is None
            or node.get("date") == release_date,
            "existing AppStream release date conflicts",
        )

        releases.remove(node)

    else:
        attributes = {"version": version}

        if release_date is not None:
            attributes["date"] = release_date

        node = ET.Element("release", attributes)

        node.tail = "\n    "

    releases.insert(0, node)

    output = io.BytesIO()

    tree.write(
        output,
        encoding="utf-8",
        xml_declaration=True,
    )

    result = output.getvalue()

    verify_appstream(result, payload)

    return result


def verify_appstream(data, payload):
    releases = release_container(
        xml_tree(data)
    ).findall("release")

    require(
        bool(releases),
        "AppStream release history is empty",
    )

    version = payload["package_version"]

    require(
        releases[0].get("version") == version
        and (
            payload["release_date"] is None
            or releases[0].get("date")
            == payload["release_date"]
        ),
        "AppStream current release mismatch",
    )

    require(
        sum(
            node.get("version") == version
            for node in releases
        ) == 1,
        "AppStream release identity is not unique",
    )


def field(control, name):
    lines = control.splitlines()

    positions = [
        i
        for i, line in enumerate(lines)
        if line.startswith(name + ":")
    ]

    require(
        len(positions) == 1,
        "missing or duplicate control field: " + name,
    )

    index = positions[0]

    require(
        index + 1 == len(lines)
        or not lines[index + 1].startswith(
            (" ", "\t")
        ),
        "unsupported multiline control field: " + name,
    )

    value = lines[index].split(":", 1)[1].strip()

    require(
        bool(value),
        "empty control field: " + name,
    )

    return value


def relations(value):
    """Keep comma groups and their ordered alternatives intact."""
    result = []

    for part in value.split(","):
        alternatives = []

        for term in part.split("|"):
            match = RELATION.fullmatch(term.strip())

            require(
                match is not None,
                "unsupported Debian dependency relation",
            )

            name, operator, version = match.groups()

            if version is not None:
                valid = subprocess.run(
                    ["dpkg", "--validate-version", version],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                require(
                    valid.returncode == 0,
                    "unsupported Debian dependency version",
                )

            normalized = (
                name if operator is None
                else f"{name} ({operator} {version})"
            )

            if normalized not in alternatives:
                alternatives.append(normalized)

        group = " | ".join(alternatives)

        if group not in result:
            result.append(group)

    return result


def parse_derived(output):
    lines = [
        line.strip()
        for line in output.splitlines()
        if line.strip()
    ]

    require(
        len(lines) == 1
        and lines[0].startswith("shlibs:Depends="),
        "unexpected dpkg-shlibdeps output",
    )

    return relations(
        lines[0].split("=", 1)[1]
    )


def dependency_names(group):
    return {
        RELATION.fullmatch(term).group("name")
        for term in group.split(" | ")
    }


def version_compare(left, right):
    for operator, result in (("eq", 0), ("lt", -1)):
        comparison = subprocess.run(
            ["dpkg", "--compare-versions", left, operator, right],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        require(
            comparison.returncode in (0, 1),
            "Debian version comparison failed",
        )

        if comparison.returncode == 0:
            return result

    return 1


def combine_mandatory(name, terms):
    """Intersect mandatory constraints without changing OR groups."""
    lower = None
    upper = None
    equal = None

    for term in terms:
        _, operator, version = RELATION.fullmatch(term).groups()

        if operator is None:
            continue

        if operator == "=":
            require(
                equal is None or version_compare(equal, version) == 0,
                "contradictory dependency constraints: " + name,
            )
            equal = version

        elif operator in (">=", ">>"):
            candidate = (version, operator == ">>")

            if lower is None:
                lower = candidate
            else:
                comparison = version_compare(version, lower[0])

                if comparison > 0 or (
                    comparison == 0 and candidate[1]
                ):
                    lower = candidate

        else:
            candidate = (version, operator == "<<")

            if upper is None:
                upper = candidate
            else:
                comparison = version_compare(version, upper[0])

                if comparison < 0 or (
                    comparison == 0 and candidate[1]
                ):
                    upper = candidate

    if lower and upper:
        comparison = version_compare(lower[0], upper[0])

        require(
            comparison < 0 or (
                comparison == 0
                and not lower[1]
                and not upper[1]
            ),
            "contradictory dependency constraints: " + name,
        )

    if equal is not None:
        if lower:
            comparison = version_compare(equal, lower[0])
            require(
                comparison > 0 or (
                    comparison == 0 and not lower[1]
                ),
                "contradictory dependency constraints: " + name,
            )

        if upper:
            comparison = version_compare(equal, upper[0])
            require(
                comparison < 0 or (
                    comparison == 0 and not upper[1]
                ),
                "contradictory dependency constraints: " + name,
            )

        return [f"{name} (= {equal})"]

    result = []

    if lower:
        operator = ">>" if lower[1] else ">="
        result.append(f"{name} ({operator} {lower[0]})")

    if upper:
        operator = "<<" if upper[1] else "<="
        result.append(f"{name} ({operator} {upper[0]})")

    return result or [name]


def merge_dependencies(original, derived):
    base = relations(original)
    derived = relations(", ".join(derived))

    base_names = set().union(
        *(dependency_names(group) for group in base)
    )

    require(
        REPLACED_STATIC <= base_names,
        "original native declarations missing",
    )

    for family in NATIVE_FAMILIES:
        matching = [
            dependency_names(group) & family
            for group in derived
            if dependency_names(group) & family
        ]

        require(
            bool(matching),
            "missing or ambiguous native dependency family",
        )

        mandatory = {
            next(iter(dependency_names(group)))
            for group in derived
            if " | " not in group
            and dependency_names(group) <= family
        }

        require(
            len(mandatory) <= 1,
            "missing or ambiguous native dependency family",
        )

    derived_names = set().union(
        *(dependency_names(group) for group in derived)
    )

    retained = []

    for group in base:
        if group in REPLACED_STATIC:
            # Replace only the known unversioned native placeholders.
            continue

        if " | " not in group:
            match = RELATION.fullmatch(group)
            name, operator, _ = match.groups()

            if name in REPLACED_STATIC and operator is not None:
                require(
                    name in derived_names,
                    "versioned native package rename requires review",
                )

        retained.append(group)

    combined = retained + derived
    mandatory_terms = {}

    for group in combined:
        if " | " in group:
            continue

        name = RELATION.fullmatch(group).group("name")
        mandatory_terms.setdefault(name, []).append(group)

    require(
        {"python3-pil", "python3-charset-normalizer"}
        <= set(mandatory_terms),
        "required system Python dependencies missing",
    )

    merged = []
    emitted = set()

    for group in combined:
        if " | " in group:
            if group not in merged:
                merged.append(group)
            continue

        name = RELATION.fullmatch(group).group("name")

        if name not in emitted:
            merged.extend(
                combine_mandatory(name, mandatory_terms[name])
            )
            emitted.add(name)

    return ", ".join(merged)


def update_control(control, derived):
    original = field(control, "Depends")

    updated = merge_dependencies(
        original, derived
    )

    lines = control.splitlines(keepends=True)

    positions = [
        index
        for index, line in enumerate(lines)
        if line.startswith("Depends:")
    ]

    require(
        len(positions) == 1,
        "unexpected Depends field count",
    )

    lines[positions[0]] = (
        "Depends: " + updated + "\n"
    )

    result = "".join(lines)

    require(
        field(result, "Depends") == updated,
        "dependency merge verification failed",
    )

    return result


def native_libraries(stage, architecture):
    stage = Path(stage).resolve(strict=True)
    runtime = stage / "opt/srova"

    expected = {
        runtime
        / "src_rust"
        / crate
        / "target"
        / "release"
        / library

        for crate, library in CORES
    }

    found = set()

    for path in stage.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue

        with path.open("rb") as stream:
            header = stream.read(4)

        if header != b"\x7fELF":
            continue

        require(
            path in expected,
            "unexpected ELF in Debian staging",
        )

        validate_library(
            path, architecture, []
        )

        found.add(path)

    require(
        found == expected,
        "staged native ELF inventory incomplete",
    )

    return sorted(found)


def derive_dependencies(
    libraries,
    runner=subprocess.run,
):
    require(
        len(libraries) == 2,
        "expected exactly two native libraries",
    )

    with tempfile.TemporaryDirectory(
        prefix="srova-shlibdeps."
    ) as directory:

        root = Path(directory)
        debian = root / "debian"
        debian.mkdir()

        (debian / "control").write_text(
            "Source: srova\n"
            "Section: sound\n"
            "Priority: optional\n"
            "Maintainer: SROVA Team "
            "<support@srova.music>\n"
            "\n"
            "Package: srova\n"
            "Architecture: any\n"
            "Description: SROVA native dependencies\n",
            encoding="utf-8",
        )

        command = [
            "dpkg-shlibdeps",
            "-O",
            *[
                "-e" + str(path.resolve(strict=True))
                for path in libraries
            ],
        ]

        result = runner(
            command,
            cwd=root,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        )

        return parse_derived(result.stdout)


def verify_metadata(
    stage,
    version,
    architecture,
    changelog,
):
    stage = Path(stage)
    runtime = stage / "opt/srova"

    control = (
        stage / "DEBIAN/control"
    ).read_text(encoding="utf-8")

    payload = release_payload(
        version, changelog
    )

    for name, value in {
        "Package": "srova",
        "Version": version,
        "Architecture": architecture,
    }.items():

        require(
            field(control, name) == value,
            "Debian metadata mismatch: " + name,
        )

    require(
        DESCRIPTION_LINE in control.splitlines(),
        "Debian description lacks expected source list",
    )

    require(
        (runtime / "version.txt").read_text(
            encoding="utf-8"
        ).strip() == version,
        "runtime version mismatch",
    )

    require(
        (runtime / "ui_web/about_release.json")
        .read_text(encoding="utf-8")
        == serialized_payload(changelog, version),
        "staged About release mismatch",
    )

    metadata = (
        stage
        / "usr/share/metainfo"
        / "com.srova.player.metainfo.xml"
    )

    verify_appstream(
        metadata.read_bytes(), payload
    )

    return control


def prepare(
    stage,
    version,
    architecture,
    changelog,
):
    stage = Path(stage).resolve(strict=True)

    require(
        architecture in {"amd64", "arm64"},
        "unsupported Debian architecture",
    )

    for command in (
        ["dpkg", "--print-architecture"],
        ["dpkg-architecture", "-qDEB_HOST_ARCH"],
    ):
        actual = subprocess.check_output(
            command, text=True
        ).strip()

        require(
            actual == architecture,
            "dependency resolver architecture mismatch",
        )

    original = verify_metadata(
        stage, version, architecture, changelog
    )

    libraries = native_libraries(
        stage, architecture
    )

    derived = derive_dependencies(libraries)

    updated = update_control(
        original, derived
    )

    control = stage / "DEBIAN/control"

    require(
        control.is_file()
        and not control.is_symlink(),
        "unsafe staged Debian control",
    )

    control.write_text(
        updated, encoding="utf-8"
    )

    require(
        verify_metadata(
            stage,
            version,
            architecture,
            changelog,
        ) == updated,
        "final staged metadata verification failed",
    )

    print(
        "DERIVED_NATIVE_DEPENDS="
        + ", ".join(derived),
        flush=True,
    )

    print(
        "FINAL_DEBIAN_DEPENDS="
        + field(updated, "Depends"),
        flush=True,
    )

    print("DEBIAN_RELEASE_METADATA=PASS")


def verify_archive(stage, package):
    control = (
        Path(stage) / "DEBIAN/control"
    ).read_text(encoding="utf-8")

    for name in (
        "Package",
        "Version",
        "Architecture",
        "Depends",
    ):

        actual = subprocess.check_output(
            [
                "dpkg-deb",
                "-f",
                str(package),
                name,
            ],
            text=True,
        ).strip()

        require(
            actual == field(control, name),
            "archived control mismatch: " + name,
        )

    description = subprocess.check_output(
        [
            "dpkg-deb",
            "-f",
            str(package),
            "Description",
        ],
        text=True,
    )

    require(
        DESCRIPTION_LINE.strip()
        in description,
        "archived description mismatch",
    )

    print("DEBIAN_ARCHIVE_METADATA=PASS")


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(
        dest="mode", required=True
    )

    date_parser = modes.add_parser("date")
    date_parser.add_argument("version")
    date_parser.add_argument("changelog", type=Path)

    xml_parser = modes.add_parser("appstream")
    xml_parser.add_argument("version")
    xml_parser.add_argument("changelog", type=Path)
    xml_parser.add_argument("source", type=Path)
    xml_parser.add_argument("destination", type=Path)

    prepare_parser = modes.add_parser("prepare")
    prepare_parser.add_argument("stage", type=Path)
    prepare_parser.add_argument("version")
    prepare_parser.add_argument("architecture")
    prepare_parser.add_argument("changelog", type=Path)

    archive_parser = modes.add_parser("verify-archive")
    archive_parser.add_argument("stage", type=Path)
    archive_parser.add_argument("package", type=Path)

    args = parser.parse_args()

    if args.mode == "date":
        print(
            release_payload(
                args.version,
                args.changelog,
            )["release_date"]
        )

    elif args.mode == "appstream":
        payload = release_payload(
            args.version, args.changelog
        )

        result = render_appstream(
            args.source.read_bytes(),
            payload,
        )

        args.destination.write_bytes(result)

        verify_appstream(
            args.destination.read_bytes(),
            payload,
        )

    elif args.mode == "prepare":
        prepare(
            args.stage,
            args.version,
            args.architecture,
            args.changelog,
        )

    else:
        verify_archive(
            args.stage,
            args.package,
        )


if __name__ == "__main__":
    main()
