"""Strict Debian Python payload reconciliation and verification."""

import argparse
import base64
import csv
import hashlib
import io
from pathlib import Path
import subprocess
import tarfile


LAUNCHERS = {
    "idna-3.18.dist-info/RECORD": (
        "../../bin/idna", "bin/idna"
    ),
    "qrcode-8.2.dist-info/RECORD": (
        "../../bin/qr", "bin/qr"
    ),
}

TRANSFORMS = {
    "qrcode-8.2.dist-info/RECORD":
        "qrcode/console_scripts.py",
    "requests-2.34.2.dist-info/RECORD":
        "requests/certs.py",
}

EXPECTED_RECORDS = 15

OLD = b"#!/usr/bin/env python\n"
NEW = b"#!/usr/bin/env python3\n"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def canonical(name):
    require(
        name
        and "\\" not in name
        and "\x00" not in name
        and all(
            part not in ("", ".", "..")
            for part in name.split("/")
        ),
        "noncanonical RECORD or payload path",
    )
    return name


def digest(data, algorithm="sha256"):
    encoded = base64.urlsafe_b64encode(
        hashlib.new(algorithm, data).digest()
    ).decode("ascii").rstrip("=")

    return algorithm + "=" + encoded


def matches(data, hash_value, size):
    algorithm = hash_value.partition("=")[0]

    require(
        algorithm in ("sha256", "sha384", "sha512"),
        "invalid RECORD hash algorithm",
    )

    return (
        hash_value == digest(data, algorithm)
        and size == str(len(data))
    )


def read_tree(root):
    require(
        root.is_dir() and not root.is_symlink(),
        "invalid libs root",
    )

    files = {}

    for path in root.rglob("*"):
        require(
            not path.is_symlink(),
            "unexpected payload symlink",
        )

        if path.is_dir():
            continue

        require(
            path.is_file(),
            "unexpected payload file type",
        )

        name = canonical(
            path.relative_to(root).as_posix()
        )

        files[name] = path.read_bytes()

    return files


def read_archive(package):
    raw = subprocess.run(
        ["dpkg-deb", "--fsys-tarfile", str(package)],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout

    prefix = "opt/srova/libs"
    files = {}
    seen = set()

    with tarfile.open(
        fileobj=io.BytesIO(raw),
        mode="r:",
    ) as archive:

        for member in archive:
            name = member.name.removeprefix("./")

            if name == prefix:
                require(
                    member.isdir(),
                    "invalid archive libs root",
                )
                require(
                    name not in seen,
                    "duplicate archive libs root",
                )
                seen.add(name)
                continue

            if not name.startswith(prefix + "/"):
                continue

            path = canonical(name[len(prefix) + 1:])

            require(
                name not in seen,
                "duplicate archive member",
            )
            seen.add(name)

            if member.isdir():
                continue

            require(
                member.isfile(),
                "unexpected archive member type",
            )

            files[path] = archive.extractfile(
                member
            ).read()

    return files


def reconcile(files, repair=False):
    result = dict(files)

    records = sorted(
        path for path in files
        if path.count("/") == 1
        and path.endswith(".dist-info/RECORD")
    )

    require(records, "no wheel RECORD files")

    owned = set()

    stats = {
        "records": len(records),
        "launchers": 0,
        "transformed": 0,
        "bytecode": 0,
    }

    for record in records:
        rows = list(csv.reader(
            io.StringIO(
                files[record].decode("utf-8"),
                newline="",
            ),
            strict=True,
        ))

        final = []

        for row in rows:
            require(
                len(row) == 3,
                "invalid RECORD row",
            )

            path, hashed, size = row

            launcher = LAUNCHERS.get(record)

            if launcher and path == launcher[0]:
                require(
                    repair,
                    "unrelocated console entry point",
                )

                path = launcher[1]

                require(
                    path in files
                    and matches(
                        files[path], hashed, size
                    ),
                    "missing or damaged console entry point",
                )

                require(
                    path not in owned,
                    "duplicate RECORD ownership",
                )

                owned.add(path)
                del result[path]
                stats["launchers"] += 1
                continue

            canonical(path)

            require(
                path not in owned,
                "duplicate RECORD ownership",
            )

            owned.add(path)

            if path == record:
                require(
                    not hashed and not size,
                    "invalid RECORD self-entry",
                )

            elif path not in files:
                require(
                    repair
                    and not hashed
                    and not size
                    and path.endswith(
                        (".pyc", ".pyo")
                    ),
                    "unexpected missing RECORD file",
                )

                stats["bytecode"] += 1
                continue

            else:
                data = files[path]

                require(
                    hashed and size,
                    "unhashed installed file",
                )

                if not matches(data, hashed, size):

                    require(
                        repair
                        and TRANSFORMS.get(record) == path
                        and data.startswith(NEW)
                        and matches(
                            OLD + data[len(NEW):],
                            hashed,
                            size,
                        ),
                        "unexpected RECORD hash or size mismatch",
                    )

                    row = [
                        path,
                        digest(data),
                        str(len(data)),
                    ]

                    stats["transformed"] += 1

            final.append(row)

        require(
            any(row[0] == record for row in final),
            "missing RECORD self-entry",
        )

        if final != rows:
            buffer = io.StringIO(newline="")

            csv.writer(
                buffer,
                lineterminator="\n",
            ).writerows(final)

            result[record] = buffer.getvalue().encode(
                "utf-8"
            )

    require(
        set(files) <= owned,
        "unrecorded installed file",
    )

    require(
        not any(
            path.startswith("bin/")
            for path in result
        ),
        "unreviewed console entry point",
    )

    for data in result.values():
        if data.startswith(b"#!"):
            first = data.split(b"\n", 1)[0]

            require(
                not any(
                    marker in first
                    for marker in (
                        b"/tmp/",
                        b"/var/tmp/",
                        b"/home/",
                    )
                ),
                "private interpreter path in payload",
            )

    return result, stats


def verify(files):
    result, stats = reconcile(files)

    require(
        result == files,
        "verification changed payload",
    )

    return stats


def normalize(root, expected_records=EXPECTED_RECORDS):
    before = read_tree(root)

    after, stats = reconcile(
        before,
        repair=True,
    )

    require(
        stats["records"] == expected_records,
        "unexpected bundled distribution count",
    )

    verify(after)

    for path in before.keys() - after.keys():
        (root / path).unlink()

    for path, data in after.items():
        if before[path] != data:
            (root / path).write_bytes(data)

    require(
        read_tree(root) == after,
        "staging write verification failed",
    )

    return stats


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "mode",
        choices=("normalize", "verify-archive"),
    )

    parser.add_argument("path", type=Path)
    parser.add_argument("--stage", type=Path)

    args = parser.parse_args()

    if args.mode == "normalize":
        stats = normalize(args.path)

    else:
        require(
            args.stage is not None,
            "archive verification requires staging tree",
        )

        archived = read_archive(args.path)
        staged = read_tree(args.stage)

        stats = verify(archived)

        require(
            stats["records"] == EXPECTED_RECORDS,
            "unexpected archived distribution count",
        )

        require(
            archived == staged,
            "archive Python payload differs from staging",
        )

    print("DEB_PYTHON_PAYLOAD=PASS", stats)


if __name__ == "__main__":
    main()
