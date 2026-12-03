"""Compare the admission route with the sealed pre-change qualifier."""
import hashlib
import importlib.util
from pathlib import Path
import sys
import threading
import unittest

import pytest

import test_time_machine_full_listen as baseline
from time_machine_qualification import FullListenQualifier


@pytest.fixture(scope="module")
def reference():
    path = Path("/evidence/qualifier-reference.py")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "857a1cc1f3869c7c6c061edcfff10c414c3bfc1ba5446d75b70d58966b686abb"
    )
    spec = importlib.util.spec_from_file_location("qn2_qualifier_reference", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module.FullListenQualifier
    finally:
        del sys.modules[spec.name]


def certificate_fields(value):
    if value is None:
        return None
    return value.ticket, value.metadata, value.source, value.native_epoch, value.boundary


@pytest.mark.parametrize("case", unittest.defaultTestLoader.getTestCaseNames(baseline.ListenEvidenceTests))
def test_sealed_reference_equivalence(case, reference, monkeypatch):
    class ComparedQualifier:
        def __init__(self):
            self.current = FullListenQualifier()
            self.reference = reference()

        def __getattr__(self, name):
            current = getattr(self.current, name)
            original = getattr(self.reference, name)

            def compare(*args, **kwargs):
                expected = original(*args, **kwargs)
                actual = current(*args, **kwargs, **({"admit": lambda: True} if name == "complete" else {}))
                assert self.current.inspect() == self.reference.inspect()
                if name == "complete":
                    assert certificate_fields(actual) == certificate_fields(expected)
                else:
                    assert actual == expected
                return actual

            return compare

    monkeypatch.setattr(baseline, "FullListenQualifier", ComparedQualifier)
    baseline.ListenEvidenceTests(case).debug()


def test_admission_and_competing_invalidation_serialize():
    case = baseline.ListenEvidenceTests()
    case.setUp()
    try:
        assert case.arm(end=1)
        for i in range(10):
            assert case.obs(i / 10)
        before = case.proof.inspect()
        attempted, finished = threading.Event(), threading.Event()

        def invalidate():
            attempted.set()
            case.proof.invalidate(case.ticket)
            finished.set()

        def admit():
            assert case.proof.inspect() == before
            worker.start()
            assert attempted.wait(2) and not finished.is_set()
            return True

        worker = threading.Thread(target=invalidate, daemon=True)
        cert = case.proof.complete(
            case.ticket, native_epoch=case.epoch, boundary="native_eos", now=case.now + .02,
            error_serial=case.error, seek_serial=case.seek, admit=admit,
        )
        worker.join(2)
        assert finished.is_set() and cert.ticket == case.ticket
        assert case.proof.inspect()["sealed"]
        assert case.proof.inspect()["rejected"] == "explicit_invalidation"
        assert case.finish() is None
    finally:
        case.doCleanups()
