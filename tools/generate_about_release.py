#!/usr/bin/env python3
"""Generate or validate SROVA About highlights from CHANGELOG.md.

The package version must match an exact published changelog heading.
Only the explicitly curated 'About Highlights' subsection is included.
The output is a deterministic, locally served JSON asset.
"""

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from version_info import display_version_for


RELEASE_HEADING = re.compile(
    r"^## (?P<display>.+?) "
    r"\(`(?P<package>[^`]+)`\)"
    r"(?: — (?P<date>20[0-9]{2}-[0-9]{2}-[0-9]{2}))?\s*$"
)

HIGHLIGHTS_HEADING = "### About Highlights"


class ReleaseHighlightsError(ValueError):
    pass


def build_payload(changelog_text, package_version):
    version = str(package_version).strip()

    if not version:
        raise ReleaseHighlightsError("Empty package version")

    lines = changelog_text.splitlines()
    matching = []

    for index, line in enumerate(lines):
        match = RELEASE_HEADING.fullmatch(line)

        if match and match.group("package") == version:
            matching.append((index, match))

    if len(matching) != 1:
        raise ReleaseHighlightsError(
            "Expected exactly one published changelog entry "
            f"for {version}; found {len(matching)}"
        )

    start, match = matching[0]

    expected_display = display_version_for(version)
    actual_display = match.group("display").strip()

    if actual_display != expected_display:
        raise ReleaseHighlightsError(
            "Changelog display version does not match "
            f"package version: {actual_display} != "
            f"{expected_display}"
        )

    release_date = match.group("date")

    if release_date is None:
        if version != "2.2-1":
            raise ReleaseHighlightsError(
                "Release date required for this package version"
            )
    else:
        try:
            date.fromisoformat(release_date)
        except ValueError as error:
            raise ReleaseHighlightsError(
                "Invalid release date"
            ) from error

    end = len(lines)

    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break

    section = lines[start + 1:end]

    positions = [
        index
        for index, line in enumerate(section)
        if line.strip() == HIGHLIGHTS_HEADING
    ]

    if len(positions) != 1:
        raise ReleaseHighlightsError(
            "Expected exactly one About Highlights subsection "
            f"for {version}; found {len(positions)}"
        )

    highlights = []
    position = positions[0] + 1

    for line in section[position:]:
        stripped = line.strip()

        if stripped.startswith("### ") or stripped.startswith("## "):
            break

        if not stripped:
            continue

        if not stripped.startswith("- "):
            raise ReleaseHighlightsError(
                "About Highlights must contain simple "
                "single-line Markdown bullets"
            )

        highlight = stripped[2:].strip()

        if not highlight:
            raise ReleaseHighlightsError(
                "Empty About highlight"
            )

        if len(highlight) > 220:
            raise ReleaseHighlightsError(
                "About highlight exceeds 220 characters"
            )

        highlights.append(highlight)

    if not 1 <= len(highlights) <= 10:
        raise ReleaseHighlightsError(
            "About Highlights must contain 1 to 10 bullets"
        )

    normalized = [value.casefold() for value in highlights]

    if len(set(normalized)) != len(normalized):
        raise ReleaseHighlightsError(
            "Duplicate About highlights"
        )

    return {
        "schema": 1,
        "package_version": version,
        "display_version": expected_display,
        "release_date": release_date,
        "highlights": highlights,
    }


def serialized_payload(changelog_path, package_version):
    text = Path(changelog_path).read_text(
        encoding="utf-8"
    )

    payload = build_payload(text, package_version)

    return (
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate or verify SROVA About release data"
    )

    parser.add_argument("--version", required=True)
    parser.add_argument("--changelog", required=True)

    destination = parser.add_mutually_exclusive_group(
        required=True
    )

    destination.add_argument("--output")
    destination.add_argument("--verify")

    args = parser.parse_args(argv)

    try:
        expected = serialized_payload(
            args.changelog,
            args.version,
        )

        if args.output:
            output = Path(args.output)

            if not output.parent.is_dir():
                raise ReleaseHighlightsError(
                    "Output directory does not exist"
                )

            output.write_text(
                expected,
                encoding="utf-8",
            )

            print(
                "ABOUT_RELEASE_GENERATED=PASS "
                f"VERSION={args.version}"
            )

        else:
            existing = Path(args.verify).read_text(
                encoding="utf-8"
            )

            if existing != expected:
                raise ReleaseHighlightsError(
                    "Packaged About release asset does not "
                    "match authoritative CHANGELOG.md"
                )

            print(
                "ABOUT_RELEASE_VERIFIED=PASS "
                f"VERSION={args.version}"
            )

    except (
        OSError,
        UnicodeError,
        ReleaseHighlightsError,
    ) as error:
        print(
            f"ABOUT_RELEASE_ERROR: {error}",
            file=sys.stderr,
        )
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
