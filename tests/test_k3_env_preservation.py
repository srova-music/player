"""K3 operator-setting preservation through existing Settings writers."""

import ast
import logging
import os
import re
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest


KEY = "SROVA_REM2N10_STARTUP_SILENCE_MS"
MAIN = Path(__file__).resolve().parents[1] / "src/main_headless.py"

FUNCTION_NAMES = {
    "_parse_env_file",
    "_srova_env_candidates",
    "_load_srova_env_values",
    "_validate_web_port",
    "_validate_lan_address",
    "_write_srova_remote_target",
    "_write_srova_env_transaction",
    "_k3_env_records",
    "_replace_srova_env_preserving_k3",
    "_write_srova_env_port",
    "_write_srova_env_values",
}

CONSTANT_NAMES = {
    "_K3_STARTUP_SILENCE_ENV",
    "_SROVA_LAN_ADDRESS_ENV",
    "_LOCAL_TEST_ROOTS_ENV",
    "_NETWORK_MUSIC_ROOTS_ENV",
    "_NETWORK_ROOT_MIGRATION_ENV",
}


def make_namespace(persistent, legacy):
    """Exercise production functions without importing the application."""
    tree = ast.parse(MAIN.read_text(), filename=str(MAIN))
    functions = []
    constants = {}
    lock_nodes = []

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTION_NAMES:
            functions.append(node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in CONSTANT_NAMES:
                    constants[target.id] = ast.literal_eval(node.value)
                elif (
                    isinstance(target, ast.Name)
                    and target.id == "_SROVA_ENV_WRITE_LOCK"
                ):
                    lock_nodes.append(node)

    assert len(lock_nodes) == 1
    assert len(functions) == len(FUNCTION_NAMES)
    assert set(constants) == CONSTANT_NAMES
    assert constants["_K3_STARTUP_SILENCE_ENV"] == KEY

    namespace = {
        "os": os,
        "re": re,
        "threading": threading,
        "urlparse": urlparse,
        "logger": logging.getLogger(__name__),
        "_SROVA_ENV_FILE": str(persistent),
        "_SROVA_LEGACY_ENV_FILE": str(legacy),
        **constants,
    }

    exec(
        compile(
            ast.Module(body=lock_nodes + functions, type_ignores=[]),
            str(MAIN),
            "exec",
        ),
        namespace,
    )

    return namespace


def save(namespace, writer, port):
    if writer == "port":
        assert namespace["_write_srova_env_port"](port) == port
    else:
        namespace["_write_srova_env_values"](
            {"SROVA_PORT": str(port)},
            "Remote Access",
        )


CASES = [
    ("absent", "", "", ""),
    ("unquoted_zero", f"{KEY}=0\n", "", f"{KEY}=0\n"),
    ("unquoted_positive", f"{KEY}=250\n", "", f"{KEY}=250\n"),
    ("unquoted_maximum", f"{KEY}=1500\n", "", f"{KEY}=1500\n"),
    ("double_quoted_zero", f'{KEY}="0"\n', "", f'{KEY}="0"\n'),
    ("double_quoted_positive", f'{KEY}="250"\n', "", f'{KEY}="250"\n'),
    ("single_quoted_zero", f"{KEY}='0'\n", "", f"{KEY}='0'\n"),
    ("single_quoted_positive", f"{KEY}='250'\n", "", f"{KEY}='250'\n"),
    (
        "unquoted_continuation",
        f"{KEY}=15\\\n00\n",
        "",
        f"{KEY}=15\\\n00\n",
    ),
    (
        "double_quoted_continuation",
        f'{KEY}="15\\\n00"\n',
        "",
        f'{KEY}="15\\\n00"\n',
    ),
    ("escaped_decimal", f"{KEY}=2\\50\n", "", f"{KEY}=2\\50\n"),
    ("quoted_whitespace", f'{KEY}=" 250 "\n', "", f'{KEY}=" 250 "\n'),
    ("explicit_empty", f"{KEY}=\n", "", f"{KEY}=\n"),
    ("out_of_range", f"{KEY}=1501\n", "", f"{KEY}=1501\n"),
    ("missing_assignment_separator", f"{KEY}\n", "", ""),
    ("legacy_only_positive", "", f"{KEY}=250\n", ""),
    (
        "persistent_zero_over_legacy",
        f"{KEY}=0\n",
        f"{KEY}=250\n",
        f"{KEY}=0\n",
    ),
    ("legacy_only_zero", "", f"{KEY}=0\n", ""),
    (
        "duplicate_assignments",
        f"{KEY}=0\n{KEY}=1500\n",
        "",
        f"{KEY}=0\n{KEY}=1500\n",
    ),
    (
        "duplicate_final_zero",
        f"{KEY}=1500\n{KEY}=0\n",
        "",
        f"{KEY}=1500\n{KEY}=0\n",
    ),
    (
        "duplicate_continuation",
        f"{KEY}=0\n{KEY}=15\\\n00\n",
        "",
        f"{KEY}=0\n{KEY}=15\\\n00\n",
    ),
    ("leading_whitespace", f"  {KEY} = 250 \n", "", f"  {KEY} = 250 \n"),
    ("crlf", f"{KEY}=0\r\n", "", f"{KEY}=0\r\n"),
    ("no_final_newline", f"{KEY}=250", "", f"{KEY}=250"),
    ("comment_not_assignment", f"# {KEY}=250\n", "", ""),
    ("missing_persistent_file", None, f"{KEY}=250\n", ""),
]


@pytest.mark.parametrize("writer", ["port", "general"])
@pytest.mark.parametrize(
    "case,assignment,legacy_assignment,expected_records",
    CASES,
    ids=[case[0] for case in CASES],
)
def test_preserves_persistent_k3_records(
    tmp_path, writer, case, assignment, legacy_assignment, expected_records
):
    persistent = tmp_path / "srova.env"
    legacy = tmp_path / "legacy.env"

    common = "SROVA_HOST=0.0.0.0\nSROVA_PORT=8081\n"

    if assignment is not None:
        persistent.write_bytes((common + assignment).encode())

    legacy_text = (
        (common if assignment is None else "")
        + "LEGACY_OTHER=retained\n"
        + legacy_assignment
    )

    legacy.write_bytes(legacy_text.encode())

    namespace = make_namespace(persistent, legacy)

    # Repeated ordinary saves must retain the exact K3 record bytes,
    # including duplicates, quotes, continuations and EOF boundaries.
    for port in (8181, 8282):
        save(namespace, writer, port)

        expected = (
            "# SROVA runtime environment\n"
            "# Edited by the SROVA Settings Remote Access section.\n"
            f"SROVA_PORT={port}\n"
            "LEGACY_OTHER=retained\n"
            "SROVA_HOST=0.0.0.0\n"
            + expected_records
        )

        assert persistent.read_bytes() == expected.encode()
        assert legacy.read_bytes() == legacy_text.encode()
        assert not Path(str(persistent) + ".tmp").exists()


UNSAFE_CASES = [
    (
        "unterminated_k3_quote",
        f'{KEY}="250',
    ),
    (
        "incomplete_k3_continuation",
        f"{KEY}=15\\\n",
    ),
    (
        "k3_like_text_inside_double_quote",
        f'OTHER="prefix\n{KEY}=250\nsuffix"\n',
    ),
    (
        "k3_like_text_inside_single_quote",
        f"OTHER='prefix\n{KEY}=250\nsuffix'\n",
    ),
    (
        "k3_like_text_inside_continuation",
        f"OTHER=prefix\\\n{KEY}=250\n",
    ),
    (
        "other_assignment_inside_k3_value",
        f'{KEY}="prefix\nOTHER=250\nsuffix"\n',
    ),
    (
        "serialization_would_swallow_k3",
        f"ZZ_OTHER='tail\\'\n{KEY}=250\n",
    ),
]


@pytest.mark.parametrize("writer", ["port", "general"])
@pytest.mark.parametrize(
    "case,assignment",
    UNSAFE_CASES,
    ids=[case[0] for case in UNSAFE_CASES],
)
def test_unsafe_record_boundaries_leave_original_file_intact(
    tmp_path, writer, case, assignment
):
    persistent = tmp_path / "srova.env"
    legacy = tmp_path / "legacy.env"

    original = (
        "SROVA_HOST=0.0.0.0\n"
        "SROVA_PORT=8081\n"
        + assignment
    ).encode()

    persistent.write_bytes(original)
    legacy.write_text("LEGACY_OTHER=retained\n")

    namespace = make_namespace(persistent, legacy)

    with pytest.raises(ValueError, match="Cannot safely preserve K3"):
        save(namespace, writer, 8181)

    assert persistent.read_bytes() == original
    assert legacy.read_text() == "LEGACY_OTHER=retained\n"
    assert not Path(str(persistent) + ".tmp").exists()


def test_general_writer_cannot_replace_operator_k3_setting(tmp_path):
    persistent = tmp_path / "srova.env"
    legacy = tmp_path / "legacy.env"

    original = f"SROVA_PORT=8081\n{KEY}=0\n".encode()

    persistent.write_bytes(original)
    namespace = make_namespace(persistent, legacy)

    with pytest.raises(ValueError, match="operator environment setting"):
        namespace["_write_srova_env_values"](
            {KEY: "1000"},
            "Remote Access",
        )

    assert persistent.read_bytes() == original
    assert not Path(str(persistent) + ".tmp").exists()


# F4 additions. Retain all 67 original F3 regression cases.

F4_REJECT_CASES = [
    (
        "p1_absent",
        f"=='prefix\n{KEY}=0\n'\n",
    ),
    (
        "p1_positive",
        f"{KEY}=250\n=='prefix\n{KEY}=0\n'\n",
    ),
    (
        "p1_explicit_zero",
        f"{KEY}=0\n=='prefix\n{KEY}=250\n'\n",
    ),
    (
        "malformed_named_assignment",
        f"BAD NAME='prefix\n{KEY}=0\n'\n",
    ),
    (
        "hash_comment_continuation",
        f"# ambiguous\\\n{KEY}=0\n",
    ),
    (
        "semicolon_comment_continuation",
        f"; ambiguous\\\n{KEY}=250\n",
    ),
    (
        "crlf_comment_continuation",
        f"# ambiguous\\\r\n{KEY}=0\r\n",
    ),
    (
        "p3_unrelated_trailing_backslash",
        "ZZ_OTHER='tail\\'\n",
    ),
    (
        "mixed_record_embedded_assignment",
        f'OTHER="prefix"' + f"'middle\n{KEY}=0\nsuffix'\n",
    ),
]

F4_MIXED_CASES = [
    (
        "adjacent_quoted_segments",
        f'{KEY}="15"\'00\'\n',
    ),
    (
        "quoted_then_unquoted",
        f'{KEY}="15"00\n',
    ),
    (
        "escaped_crlf_unquoted",
        f"{KEY}=15\\\r\n00\n",
    ),
    (
        "escaped_crlf_double_quoted",
        f'{KEY}="15\\\r\n00"\n',
    ),
    (
        "bare_cr_record",
        f"{KEY}=250\r",
    ),
]


def fixture_files(tmp_path, content):
    persistent = tmp_path / "srova.env"
    legacy = tmp_path / "legacy.env"
    initial = ("SROVA_PORT=8081\n" + content).encode("utf-8")
    persistent.write_bytes(initial)
    legacy.write_bytes(b"")
    return persistent, legacy, initial


@pytest.mark.parametrize("writer", ["port", "general"])
@pytest.mark.parametrize(
    "case,content",
    F4_REJECT_CASES,
    ids=[case[0] for case in F4_REJECT_CASES],
)
def test_f4_unsafe_records_refused(tmp_path, writer, case, content):
    persistent, legacy, initial = fixture_files(tmp_path, content)
    namespace = make_namespace(persistent, legacy)

    with pytest.raises(ValueError, match="Cannot safely preserve K3"):
        save(namespace, writer, 8181)

    assert persistent.read_bytes() == initial
    assert legacy.read_bytes() == b""
    assert set(tmp_path.iterdir()) == {persistent, legacy}


@pytest.mark.parametrize("writer", ["port", "general"])
@pytest.mark.parametrize(
    "case,content",
    F4_MIXED_CASES,
    ids=[case[0] for case in F4_MIXED_CASES],
)
def test_f4_mixed_records_preserved(tmp_path, writer, case, content):
    persistent, legacy, initial = fixture_files(tmp_path, content)
    namespace = make_namespace(persistent, legacy)

    expected = namespace["_k3_env_records"](str(persistent))
    assert expected

    for port in (8181, 8282):
        save(namespace, writer, port)
        assert namespace["_k3_env_records"](str(persistent)) == expected
        assert persistent.read_bytes().endswith(
            "".join(expected).encode("utf-8")
        )

    assert set(tmp_path.iterdir()) == {persistent, legacy}


class OSProxy:
    """Delegate normal operations while injecting a selected test hook."""

    def __init__(self, **overrides):
        self.overrides = overrides

    def __getattr__(self, name):
        if name in self.overrides:
            return self.overrides[name]
        return getattr(os, name)


@pytest.mark.parametrize(
    "first_writer,second_writer",
    [
        ("port", "general"),
        ("general", "port"),
        ("general", "general"),
    ],
)
def test_f4_deterministic_overlapping_writes(
    tmp_path, first_writer, second_writer
):
    persistent, legacy, _ = fixture_files(
        tmp_path, f"{KEY}=0\n"
    )

    namespace = make_namespace(persistent, legacy)

    real_lock = namespace["_SROVA_ENV_WRITE_LOCK"]
    real_load = namespace["_load_srova_env_values"]

    first_at_replace = threading.Event()
    second_at_lock = threading.Event()
    release_first = threading.Event()

    attempts = []
    reads = []
    replacements = []

    class ObservedLock:
        def __enter__(self):
            attempts.append(threading.get_ident())
            if len(attempts) == 2:
                second_at_lock.set()
            real_lock.acquire()
            return self

        def __exit__(self, exc_type, exc, tb):
            real_lock.release()

    def observed_load():
        reads.append(threading.get_ident())
        return real_load()

    def observed_replace(src, dst):
        src = Path(src)

        assert src.parent == persistent.parent
        assert src != persistent
        assert src != Path(str(persistent) + ".tmp")

        assert f"{KEY}=0\n".encode() in src.read_bytes()

        replacements.append(src)

        if len(replacements) == 1:
            first_at_replace.set()
            assert release_first.wait(10), "First writer was not released"

        os.replace(src, dst)

    namespace["_SROVA_ENV_WRITE_LOCK"] = ObservedLock()
    namespace["_load_srova_env_values"] = observed_load
    namespace["os"] = OSProxy(replace=observed_replace)

    lan_key = namespace["_SROVA_LAN_ADDRESS_ENV"]
    roots_key = namespace["_LOCAL_TEST_ROOTS_ENV"]

    first_key = (
        "SROVA_PORT" if first_writer == "port" else lan_key
    )
    first_value = (
        "8181" if first_writer == "port" else "192.168.1.42"
    )

    second_key = (
        "SROVA_PORT" if second_writer == "port" else roots_key
    )
    second_value = (
        "8282" if second_writer == "port"
        else "/mnt/Music Library:/DATA/Music"
    )

    def write(writer, key, value):
        if writer == "port":
            namespace["_write_srova_env_port"](value)
        else:
            namespace["_write_srova_env_values"](
                {key: value},
                "Concurrent Settings Test",
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write, first_writer, first_key, first_value)

        try:
            assert first_at_replace.wait(10)
            second = pool.submit(
                write, second_writer, second_key, second_value
            )

            # The second thread has reached the real shared lock.
            # It must not have entered the read/merge transaction.
            assert second_at_lock.wait(10)
            assert len(reads) == 1
            assert len(replacements) == 1
            assert not second.done()

            # The first replacement is still deliberately blocked.
            assert b"SROVA_PORT=8081\n" in persistent.read_bytes()

        finally:
            release_first.set()

        first.result(timeout=10)
        second.result(timeout=10)

    result = namespace["_parse_env_file"](str(persistent))

    assert result[first_key] == first_value
    assert result[second_key] == second_value
    assert result[KEY] == "0"

    assert len(reads) == 2
    assert len(replacements) == 2
    assert replacements[0] != replacements[1]
    assert set(tmp_path.iterdir()) == {persistent, legacy}


@pytest.mark.parametrize("writer", ["port", "general"])
@pytest.mark.parametrize("existing", [False, True])
def test_f4_permissions_and_ownership(tmp_path, writer, existing):
    persistent = tmp_path / "srova.env"
    legacy = tmp_path / "legacy.env"
    legacy.write_text("SROVA_PORT=8081\n")

    old_stat = None

    if existing:
        persistent.write_text(f"SROVA_PORT=8081\n{KEY}=0\n")
        persistent.chmod(0o640)
        old_stat = persistent.stat()

    namespace = make_namespace(persistent, legacy)
    save(namespace, writer, 8181)

    current = persistent.stat()

    if existing:
        assert stat.S_IMODE(current.st_mode) == 0o640
        assert current.st_uid == old_stat.st_uid
        assert current.st_gid == old_stat.st_gid
    else:
        assert stat.S_IMODE(current.st_mode) == 0o600

    assert set(tmp_path.iterdir()) == {persistent, legacy}


@pytest.mark.parametrize("writer", ["port", "general"])
@pytest.mark.parametrize("operation", ["replace", "fchmod"])
def test_f4_transaction_failure_removes_owned_temp(
    tmp_path, writer, operation
):
    persistent, legacy, initial = fixture_files(
        tmp_path, f"{KEY}=0\n"
    )

    namespace = make_namespace(persistent, legacy)

    def fail(*args, **kwargs):
        raise OSError("injected transaction failure")

    namespace["os"] = OSProxy(**{operation: fail})

    with pytest.raises(OSError, match="injected transaction failure"):
        save(namespace, writer, 8181)

    assert persistent.read_bytes() == initial
    assert set(tmp_path.iterdir()) == {persistent, legacy}


def test_f4_ordinary_non_port_settings_update(tmp_path):
    persistent, legacy, _ = fixture_files(
        tmp_path, f'{KEY}="250"\n'
    )

    namespace = make_namespace(persistent, legacy)

    updates = {
        namespace["_LOCAL_TEST_ROOTS_ENV"]:
            "/mnt/Music Library:/DATA/Music",
        namespace["_NETWORK_MUSIC_ROOTS_ENV"]:
            "/mnt/Music Library",
        namespace["_NETWORK_ROOT_MIGRATION_ENV"]: "complete",
    }

    namespace["_write_srova_env_values"](
        updates, "Local Music Library"
    )

    result = namespace["_parse_env_file"](str(persistent))

    for key, value in updates.items():
        assert result[key] == value

    assert result["SROVA_PORT"] == "8081"
    assert result[KEY] == "250"
    assert f'{KEY}="250"\n'.encode() in persistent.read_bytes()


def execute_existing_settings_branch(namespace, path, payload):
    """Execute the unchanged production HTTP response branch in isolation."""
    tree = ast.parse(MAIN.read_text(), filename=str(MAIN))

    handler = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "ControlHandler"
    )

    matches = [
        node for node in ast.walk(handler)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Attribute)
        and isinstance(node.test.left.value, ast.Name)
        and node.test.left.value.id == "self"
        and node.test.left.attr == "path"
        and len(node.test.ops) == 1
        and isinstance(node.test.ops[0], ast.Eq)
        and len(node.test.comparators) == 1
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value == path
    ]

    assert len(matches) == 1

    wrapper = ast.parse(
        "def isolated_request(self, payload):\n    pass\n"
    )

    wrapper.body[0].body = matches[0].body
    ast.fix_missing_locations(wrapper)

    exec(
        compile(wrapper, str(MAIN), "exec"),
        namespace,
    )

    responses = []

    request = SimpleNamespace(
        _send_json=lambda data, **kwargs: responses.append(data)
    )

    namespace["isolated_request"](request, payload)

    assert len(responses) == 1
    return responses[0]


@pytest.mark.parametrize(
    "route",
    ["/api/settings/web-port", "/api/local/library/roots"],
)
def test_f4_existing_settings_failure_response(tmp_path, route):
    persistent, legacy, initial = fixture_files(
        tmp_path, "ZZ_OTHER='tail\\'\n"
    )

    namespace = make_namespace(persistent, legacy)

    namespace.update({
        "_SROVA_RESTART_REQUIRED": False,
        "_SROVA_PENDING_PORT": None,
        "HTTP_PORT": 8081,
        "_local_test_roots": lambda: ["/DATA/Music"],
    })

    def unexpected_success(*args, **kwargs):
        pytest.fail("Success response generated after rejected save")

    namespace["_network_payload"] = unexpected_success

    # Exercise the actual Local Music HTTP error-response branch
    # with a controlled payload adapter invoking the real writer.
    # No music-folder validation, mount or scan is performed.
    def local_payload(payload):
        namespace["_write_srova_env_values"](
            {
                namespace["_LOCAL_TEST_ROOTS_ENV"]: "/mnt/Music",
            },
            "Local Music Library",
        )
        return {"ok": True}

    namespace["_local_library_roots_payload"] = local_payload

    result = execute_existing_settings_branch(
        namespace,
        route,
        {
            "lan_address": "192.168.1.42",
            "port": 8181,
            "roots": ["/mnt/Music"],
        },
    )

    assert result["ok"] is False
    assert "Cannot safely preserve K3" in result["error"]
    assert namespace["_SROVA_RESTART_REQUIRED"] is False
    assert namespace["_SROVA_PENDING_PORT"] is None
    assert persistent.read_bytes() == initial
    assert set(tmp_path.iterdir()) == {persistent, legacy}
