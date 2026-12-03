"""REM-2L A2: identical TLR evidence policy for both eligible origins.

Provider streaming mode (manual/Infinite Play) is deliberately NOT a qualifier
input. These tests do not independently establish normal queue membership for
all Origin.DIRECT ingress paths; that must be reviewed at the integration layer.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest
from time_machine_coordinator import Origin, PlaybackTicket
from time_machine_qualification import FullListenQualifier

EPOCH = 23
DT = 0.100493631


def setup_case(source, origin, *, cue=False, profile="standard"):
    ticket = PlaybackTicket(
        generation=53, origin=origin, recording_id=f"{source}:{profile}"
    )
    qual = FullListenQualifier()
    start, end = (15.0, 17.0) if cue else (0.0, 2.0)
    assert qual.arm(
        ticket, native_epoch=EPOCH, source=source,
        metadata={"source": source, "profile": profile}, start=start,
        end=end, seek_serial=0, error_serial=0, cue_pending=cue,
        cue_track=cue, cue_boundary_known=cue, precise_end=True,
    )
    seek = 0
    if cue:
        assert qual.cue_ready(
            ticket, native_epoch=EPOCH, seek_serial=1, error_serial=0
        )
        seek = 1
    return qual, ticket, start, end, seek


def observe(q, ticket, pos, now, *, end, seek=0, epoch=EPOCH, playing=True,
            error=0):
    return q.observe(
        ticket, native_epoch=epoch, position=pos, duration=end,
        playing=playing, seek_serial=seek, error_serial=error, now=now,
    )


def complete(q, ticket, now, *, seek=0, epoch=EPOCH, cue=False):
    return q.complete(
        ticket, native_epoch=epoch,
        boundary="local_cue_boundary" if cue else "native_eos",
        now=now, seek_serial=seek, error_serial=0,
    )


def started(q, ticket, start, end, seek):
    assert observe(q, ticket, start, 100.0, end=end, seek=seek)
    assert observe(q, ticket, start + 0.320, 100 + DT, end=end, seek=seek)
    assert q.inspect()["startup_pending"] is True


def full_listen(q, ticket, start, end, seek, *, cue=False):
    started(q, ticket, start, end, seek)
    clock, position = 100.0 + DT, start + 0.320
    while position < end - 0.05:
        clock += 0.1
        position = min(end - 0.05, position + 0.1)
        assert observe(q, ticket, position, clock, end=end, seek=seek), q.inspect()
    assert q.inspect()["startup_calibrated"] is True
    assert q.inspect()["startup_pending"] is False
    certificate = complete(q, ticket, clock + 0.05, seek=seek, cue=cue)
    assert certificate is not None
    assert certificate.source in ("tidal", "qobuz", "local")
    assert complete(q, ticket, clock + 0.05, seek=seek, cue=cue) is None
    return certificate


@pytest.mark.parametrize("source,profile,cue", [
    ("tidal", "standard", False),
    ("tidal", "hi_res", False),
    ("qobuz", "standard", False),
    ("qobuz", "hi_res_24_192", False),
    ("local", "flac_16_44", False),
    ("local", "flac_24_192", False),
    ("local", "cue_virtual_track", True),
])
@pytest.mark.parametrize("origin", [Origin.NORMAL, Origin.DIRECT])
def test_queue_origin_and_source_have_same_full_listen_eligibility(
    source, profile, cue, origin
):
    """Both currently eligible playback origins use the identical evidence rule."""
    q, t, start, end, seek = setup_case(source, origin, cue=cue, profile=profile)
    cert = full_listen(q, t, start, end, seek, cue=cue)
    assert cert.ticket.origin == origin
    assert cert.source == source


@pytest.mark.parametrize("source", ["tidal", "qobuz", "local"])
@pytest.mark.parametrize("origin", [Origin.NORMAL, Origin.DIRECT])
def test_queue_origin_and_source_accept_isolated_forward_discrepancy(source, origin):
    qualifier, ticket, start, end, seek = setup_case(source, origin)
    assert observe(qualifier, ticket, start, 100.0, end=end, seek=seek)
    for clock, position in ((100 + DT, 0.38), (100.5, 0.55), (101.85, 1.90)):
        assert observe(qualifier, ticket, position, clock, end=end, seek=seek)
    assert qualifier.inspect()["startup_calibrated"] is False

    certificate = complete(qualifier, ticket, 102.0, seek=seek)
    assert certificate is not None
    assert certificate.source == source
    assert certificate.ticket.origin == origin


@pytest.mark.parametrize("source", ["tidal", "qobuz", "local"])
@pytest.mark.parametrize("origin", [Origin.NORMAL, Origin.DIRECT])
def test_queue_origin_cannot_override_seek_serial(source, origin):
    q, t, start, end, seek = setup_case(source, origin)
    assert observe(q, t, start, 100.0, end=end)
    assert not observe(q, t, 0.320, 100 + DT, end=end, seek=1)
    assert q.inspect()["rejected"] == "native_epoch_seek_or_error_changed"
    assert complete(q, t, 102.0) is None


@pytest.mark.parametrize("source", ["tidal", "qobuz", "local"])
@pytest.mark.parametrize("origin", [Origin.NORMAL, Origin.DIRECT])
def test_queue_origin_cannot_certify_stop_skip_or_partial(source, origin):
    for mode in ("stop", "skip", "partial"):
        q, t, start, end, seek = setup_case(source, origin)
        started(q, t, start, end, seek)
        assert observe(q, t, 0.42, 100 + DT + 0.1, end=end)
        assert observe(q, t, 0.52, 100 + DT + 0.2, end=end)
        if mode in ("stop", "skip"):
            q.invalidate(t)
        assert complete(q, t, 100 + DT + 0.25) is None


@pytest.mark.parametrize("source", ["tidal", "qobuz", "local"])
@pytest.mark.parametrize("origin", [Origin.NORMAL, Origin.DIRECT])
def test_queue_origin_cannot_excuse_large_discontinuity_or_epoch(source, origin):
    for violation in ("large_jump", "epoch_change"):
        q, t, start, end, seek = setup_case(source, origin)
        assert observe(q, t, start, 100, end=end)
        if violation == "large_jump":
            assert not observe(q, t, 0.41, 100 + DT, end=end)
            assert q.inspect()["rejected"] == "media_position_jump"
        else:
            assert not observe(q, t, 0.32, 100 + DT, end=end, epoch=EPOCH + 1)
            assert q.inspect()["rejected"] == "native_epoch_seek_or_error_changed"
        assert complete(q, t, 102) is None


def test_tlr_playback_does_not_reenter_history():
    for source in ("tidal", "qobuz", "local"):
        for origin in (Origin.TIME_MACHINE, Origin.RADIO, Origin.IDLE):
            ticket = PlaybackTicket(53, origin, f"{source}:not_queue_qualifying")
            q = FullListenQualifier()
            assert not q.arm(
                ticket, native_epoch=EPOCH, source=source, metadata={},
                start=0, end=2, seek_serial=0, error_serial=0,
            )
            assert q.inspect()["armed"] is False
