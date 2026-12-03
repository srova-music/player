import ast
import ctypes
import math
import threading
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

import pytest


SOURCE = (
    Path(__file__).resolve().parents[1]
    / "src" / "_rust" / "audio.py"
)


@pytest.fixture
def bridge():
    tree = ast.parse(SOURCE.read_text())
    names = ("CheckedPositionStatus", "CheckedPosition")
    classes = [
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in names
    ]
    assert len(classes) == 2

    core = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "_RustAudioCore"
    )
    method = next(
        node for node in core.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "get_position_checked"
    )
    stub = ast.ClassDef(
        name="_RustAudioCore",
        bases=[],
        keywords=[],
        body=[method],
        decorator_list=[],
        type_params=[],
    )
    module = ast.fix_missing_locations(
        ast.Module(body=classes + [stub], type_ignores=[])
    )
    namespace = {
        "IntEnum": IntEnum,
        "dataclass": dataclass,
        "ctypes": ctypes,
        "math": math,
    }
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace


def make_core(bridge, fn):
    instance = bridge["_RustAudioCore"]()
    instance._call_lock = threading.RLock()
    instance._closed = False
    instance.lib = object()
    instance.handle = 17
    instance.available = True
    instance._rac_get_position_checked = fn
    return instance


def native(status=0, position=None, epoch=None):
    calls = []

    def call(handle, expected, position_out, epoch_out):
        calls.append((handle, expected.value))
        if position is not None:
            ctypes.cast(
                position_out, ctypes.POINTER(ctypes.c_double)
            )[0] = position
        if epoch is not None:
            ctypes.cast(
                epoch_out, ctypes.POINTER(ctypes.c_uint64)
            )[0] = epoch
        return status

    return call, calls


@pytest.mark.parametrize("position", [0.0, 1.25, 180.5])
def test_genuine_position_is_preserved(bridge, position):
    fn, calls = native(position=position, epoch=7)
    result = make_core(bridge, fn).get_position_checked(7)
    assert result.status is bridge["CheckedPositionStatus"].OK
    assert result.position_seconds == position
    assert result.media_epoch == 7
    assert calls == [(17, 7)]


@pytest.mark.parametrize("status", [-1, 1, 2, 3, 4])
def test_failure_never_exposes_numeric_evidence(bridge, status):
    fn, _ = native(status=status, position=9.0, epoch=7)
    result = make_core(bridge, fn).get_position_checked(7)
    assert result.status.value == status
    assert result.position_seconds is None
    assert result.media_epoch is None


@pytest.mark.parametrize(
    "position,epoch",
    [
        (None, None),
        (None, 7),
        (0.0, None),
        (0.0, 0),
        (0.0, 8),
        (float("nan"), 7),
        (float("inf"), 7),
        (-0.25, 7),
    ],
)
def test_malformed_native_success_fails_closed(
    bridge, position, epoch
):
    fn, _ = native(position=position, epoch=epoch)
    result = make_core(bridge, fn).get_position_checked(7)
    assert result.status is bridge["CheckedPositionStatus"].MALFORMED_RESULT
    assert result.position_seconds is None
    assert result.media_epoch is None


@pytest.mark.parametrize(
    "invalid", [False, True, None, 0, -1, 1 << 64, 1.0, "7"]
)
def test_invalid_expected_epoch_never_invokes_native(
    bridge, invalid
):
    fn, calls = native(position=0.0, epoch=7)
    result = make_core(bridge, fn).get_position_checked(invalid)
    assert result.status is bridge["CheckedPositionStatus"].INVALID_ARGUMENT
    assert calls == []


def test_missing_symbol_fails_closed(bridge):
    instance = make_core(bridge, None)
    result = instance.get_position_checked(7)
    assert result.status is bridge["CheckedPositionStatus"].MISSING_SYMBOL


def test_closed_handle_fails_closed(bridge):
    instance = make_core(bridge, None)
    instance._closed = True
    assert instance.get_position_checked(7).status is \
        bridge["CheckedPositionStatus"].CLOSED


def test_missing_handle_fails_closed(bridge):
    instance = make_core(bridge, None)
    instance.handle = None
    assert instance.get_position_checked(7).status is \
        bridge["CheckedPositionStatus"].MISSING_HANDLE


def test_unavailable_engine_fails_closed(bridge):
    instance = make_core(bridge, None)
    instance.lib = None
    assert instance.get_position_checked(7).status is \
        bridge["CheckedPositionStatus"].ENGINE_UNAVAILABLE


@pytest.mark.parametrize("code", [-2, 99])
def test_unknown_native_status_fails_closed(bridge, code):
    fn, _ = native(status=code, position=0.0, epoch=7)
    result = make_core(bridge, fn).get_position_checked(7)
    assert result.status is bridge["CheckedPositionStatus"].UNKNOWN_STATUS
    assert result.position_seconds is None


def test_native_exception_fails_closed(bridge):
    def failed(*args):
        raise RuntimeError("synthetic native error")

    result = make_core(bridge, failed).get_position_checked(7)
    assert result.status is bridge["CheckedPositionStatus"].CALL_FAILED
    assert result.position_seconds is None


def test_checked_call_holds_native_lock(bridge):
    class TrackingLock:
        def __init__(self):
            self.held = False

        def __enter__(self):
            assert not self.held
            self.held = True

        def __exit__(self, *args):
            self.held = False

    lock = TrackingLock()

    def checked(handle, expected, pos, epoch):
        assert lock.held
        ctypes.cast(pos, ctypes.POINTER(ctypes.c_double))[0] = 0.0
        ctypes.cast(epoch, ctypes.POINTER(ctypes.c_uint64))[0] = 7
        return 0

    instance = make_core(bridge, checked)
    instance._call_lock = lock
    assert instance.get_position_checked(7).position_seconds == 0.0
    assert not lock.held


def test_optional_binding_and_legacy_method_preserved():
    tree = ast.parse(SOURCE.read_text())
    core = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "_RustAudioCore"
    )
    methods = {
        node.name: node
        for node in core.body
        if isinstance(node, ast.FunctionDef)
    }
    assert "get_position" in methods
    assert "get_position_checked" in methods
    init_text = ast.get_source_segment(
        SOURCE.read_text(), methods["__init__"]
    )
    assert 'getattr(lib, "rac_get_position_checked", None)' in init_text
    assert "ctypes.POINTER(ctypes.c_uint64)" in init_text
