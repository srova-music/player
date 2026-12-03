"""Time Machine listening-history evidence for one native playback generation.

This class never controls audio or storage. The shared-player integration calls
``arm`` only after a successful generation-protected load/play and native EOS
binding; ``observe`` consumes raw (not UI/estimated) Rust/GStreamer positions.
Only the authenticated native EOS or the real local CUE boundary may call
``complete``. The caller persists the returned one-shot certificate separately.

Native position is a *media clock*, not proof of every PCM sample at the DAC.
Ordinary recordings use practical listening-history tolerances: a delayed
observation does not itself establish missing audio. Material discontinuities,
transport seek/error, incorrect ownership and unauthenticated completion remain
ineligible. CUE tracks retain their existing virtual-boundary evidence rules.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import logging
from threading import RLock
from typing import Callable, Optional

from time_machine_coordinator import Origin, PlaybackTicket

# 100 ms GLib sampling. The original bounds remain binding for CUE.
# Observation timing is not a direct measure of PCM delivered to the DAC.
POLL_INTERVAL_MS = 100
MAX_OBSERVATION_GAP_S = 0.6
START_BOUNDARY_S = 0.26
END_BOUNDARY_S = 0.36  # cue monitor advances at end - 0.25s
POSITION_JITTER_S = 0.18
MAX_CLOCK_SKEW_S = 0.2
INTEGER_DURATION_TOLERANCE_S = 0.82  # +/-0.5s rounded sec + 0.1s poll + jitter

# FINAL-STAB-1: ordinary recording observation tolerances.
# These are listening-history policy limits, not native audio integrity limits.
PRACTICAL_START_BOUNDARY_S = 1.0
PRACTICAL_CLOCK_REGRESSION_S = 0.1
PRACTICAL_FORWARD_SKEW_S = 0.3
PRACTICAL_MAX_DURATION_MISMATCH_S = 2.0
PRACTICAL_DURATION_MISMATCH_FRACTION = 0.02
PRACTICAL_TERMINAL_OBSERVATION_AGE_S = 2.0

# REM-2L: one-time source-neutral, queue-origin-neutral startup calibration.
# Eligible normal/direct queue playback includes TIDAL, Qobuz, Local and ready CUE.
# Never used mid-track or without later corroborating position evidence.
logger = logging.getLogger(__name__)
TLR_STARTUP_EXTRA_SKEW_S = 0.03
TLR_STARTUP_MAX_OFFSET_S = 0.36
TLR_STARTUP_FIRST_OFFSET_S = 0.06
TLR_STARTUP_MAX_SAMPLE_DT_S = 0.16
TLR_STARTUP_CONFIRM_SAMPLES = 2


@dataclass(frozen=True)
class CompletionCertificate:
    ticket: PlaybackTicket
    metadata: dict
    source: str
    native_epoch: int
    boundary: str


@dataclass
class _Evidence:
    ticket: PlaybackTicket
    epoch: int
    source: str
    metadata: dict
    start: float
    end: Optional[float]
    seek_serial: int
    error_serial: int
    cue_pending: bool
    cue_track: bool
    cue_boundary_known: bool
    ready: bool
    precise_end: bool
    started: bool = False
    first_position: Optional[float] = None
    last_position: Optional[float] = None
    last_time: Optional[float] = None
    last_playing: bool = False
    rejected: Optional[str] = None
    sealed: bool = False
    samples: int = 0
    startup_calibrated: bool = False
    startup_pending: bool = False
    startup_progress_samples: int = 0
    forward_lead: float = 0.0


class FullListenQualifier:
    """Per-generation media-position evidence; synchronized, no player effects."""

    def __init__(self):
        self._lock = RLock()
        self._active: Optional[_Evidence] = None

    @staticmethod
    def _finite_nonnegative(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    def arm(self, ticket: PlaybackTicket, *, native_epoch: int, source: str,
            metadata: dict, start: float = 0.0, end=None,
            seek_serial: int, error_serial: int,
            cue_pending: bool = False, cue_track: bool = False,
            cue_boundary_known: bool = False,
            precise_end: bool = False) -> bool:
        """Replace previous evidence only for a genuinely committed player.

        A CUE virtual track begins qualification only after its prescribed
        internal initial seek has completed, not while the album image plays
        from zero or while its delayed seek is pending.
        """
        with self._lock:
            self._active = None
            lo = self._finite_nonnegative(start)
            hi = self._finite_nonnegative(end)
            if (not isinstance(ticket, PlaybackTicket)
                    or ticket.origin not in (Origin.NORMAL, Origin.DIRECT)
                    or type(native_epoch) is not int or native_epoch <= 0
                    or source not in ("local", "tidal", "qobuz")
                    or type(seek_serial) is not int or type(error_serial) is not int
                    or lo is None or (hi is not None and hi <= lo)
                    or not isinstance(metadata, dict)):
                return False
            self._active = _Evidence(
                ticket, native_epoch, source, dict(metadata), lo, hi,
                seek_serial, error_serial, bool(cue_pending), bool(cue_track),
                bool(cue_boundary_known), not cue_pending, bool(precise_end),
            )
            return True

    def cue_ready(self, ticket: PlaybackTicket, *, native_epoch: int,
                  seek_serial: int, error_serial: int) -> bool:
        """Allow only initial, internal CUE seek before hearing virtual audio."""
        with self._lock:
            record = self._active
            if (record is None or record.ticket != ticket
                    or not record.cue_pending or record.ready or record.sealed
                    or record.epoch != native_epoch or record.started
                    or type(seek_serial) is not int
                    or type(error_serial) is not int
                    or record.error_serial != error_serial):
                return False
            # The initial CUE seek is the only exempt seek. Subsequent ones
            # invalidate the whole generation, regardless of direction.
            record.seek_serial = seek_serial
            record.ready = True
            record.last_position = None
            record.last_time = None
            return True

    def observe(self, ticket: PlaybackTicket, *, native_epoch: int,
                position: float, duration: float, playing: bool,
                seek_serial: int, error_serial: int, now: float) -> bool:
        """Assess native media progression without equating polling gaps with loss."""
        with self._lock:
            record = self._active
            if record is None or record.ticket != ticket or record.sealed:
                return False
            if record.rejected:
                return False
            if (native_epoch != record.epoch
                    or error_serial != record.error_serial
                    or (record.ready and seek_serial != record.seek_serial)):
                record.rejected = "native_epoch_seek_or_error_changed"
                return False
            if not record.ready:
                # The scheduled initial CUE seek is allowed *only* before
                # cue_ready; it never contributes to audible coverage.
                return True
            pos = self._finite_nonnegative(position)
            clock = self._finite_nonnegative(now)
            if pos is None or clock is None or type(playing) is not bool:
                record.rejected = "invalid_native_observation"
                return False
            native_duration = self._finite_nonnegative(duration)
            if native_duration is not None and native_duration > record.start:
                if record.end is None:
                    record.end = native_duration
                    record.precise_end = True
                elif not record.cue_boundary_known and not record.precise_end:
                    # Prefer a credible decoder duration over rounded catalogue
                    # metadata. Keep the existing one-second CUE/short-track
                    # allowance; ordinary longer tracks may differ by up to
                    # two seconds, capped at two percent above that floor.
                    duration_tolerance = 1.0
                    if not record.cue_track:
                        duration_tolerance = max(
                            1.0,
                            min(
                                PRACTICAL_MAX_DURATION_MISMATCH_S,
                                (record.end - record.start)
                                * PRACTICAL_DURATION_MISMATCH_FRACTION,
                            ),
                        )
                    if abs(native_duration - record.end) > duration_tolerance:
                        record.rejected = "decoder_duration_mismatch"
                        return False
                    record.end = native_duration
                    record.precise_end = True
            if record.end is None or record.end <= record.start:
                # Unknown duration can be resolved by later native queries,
                # but no early position observation may be mistaken for proof.
                if record.last_position is None:
                    record.last_time = clock
                    return True
                record.rejected = "duration_unavailable"
                return False
            if pos > record.end + END_BOUNDARY_S:
                record.rejected = "past_expected_boundary"
                return False
            if record.last_position is None:
                if not playing:
                    record.last_time = clock
                    return True
                start_tolerance = (
                    START_BOUNDARY_S if record.cue_track
                    else PRACTICAL_START_BOUNDARY_S
                )
                if not (record.start - POSITION_JITTER_S <= pos
                        <= record.start + start_tolerance):
                    record.rejected = "did_not_observe_actual_start"
                    return False
                record.started = True
                record.first_position = pos
                record.last_position = pos
                record.last_time = clock
                record.last_playing = True
                record.samples += 1
                return True
            dt = clock - record.last_time
            delta = pos - record.last_position
            if record.cue_track:
                invalid_clock = dt < 0 or dt > MAX_OBSERVATION_GAP_S
            else:
                # A missed poll does not establish missing music. Check the
                # actual media advance against elapsed monotonic time below.
                # Minor backward clock readings get no extra elapsed credit.
                invalid_clock = dt < -PRACTICAL_CLOCK_REGRESSION_S

            if invalid_clock:
                record.rejected = "observation_gap_or_clock_regression"
                return False

            dt = max(0.0, dt)
            observed_dt = dt
            if delta < -POSITION_JITTER_S:
                record.rejected = "media_position_reversed"
                return False
            if not record.cue_track and not (record.last_playing and playing):
                # A confirmed paused span earns no time. A transition can
                # include some playing time, but its timestamp is unknown.
                # Allow at most one nominal poll of observed advance across
                # it, with no surplus available to repay outstanding lead.
                dt = (
                    min(dt, POLL_INTERVAL_MS / 1000, max(0.0, delta))
                    if record.last_playing != playing else 0.0
                )
            startup_calibration_now = False
            if delta > dt + MAX_CLOCK_SKEW_S:
                # Only the second actual playing observation for a ready
                # recording can receive a one-time 30 ms allowance,
                # regardless of source (TIDAL, Qobuz, Local, ready CUE).
                # It must remain in the first 360 ms of native media, with a
                # first near-zero observation and a normal early poll interval.
                # The additional allowance stays provisional until two later
                # strictly continuous, progressing, playing samples corroborate
                # it. EOS by itself cannot certify provisional evidence.
                if (
                    record.ready
                    and record.started and record.samples == 1
                    and not record.startup_calibrated
                    and record.last_playing and playing
                    and record.start <= record.last_position
                    <= record.start + TLR_STARTUP_FIRST_OFFSET_S
                    and 0 < dt <= TLR_STARTUP_MAX_SAMPLE_DT_S
                    and pos <= record.start + TLR_STARTUP_MAX_OFFSET_S
                    and delta <= dt + MAX_CLOCK_SKEW_S
                    + TLR_STARTUP_EXTRA_SKEW_S
                ):
                    record.startup_calibrated = True
                    record.startup_pending = True
                    startup_calibration_now = True
                    logger.info(
                        "TLR startup calibration provisional: generation=%s "
                        "epoch=%s previous_s=%.9f observed_s=%.9f "
                        "delta_s=%.9f monotonic_dt_s=%.9f excess_s=%.9f",
                        record.ticket.generation, record.epoch,
                        record.last_position, pos, delta, dt,
                        delta - dt - MAX_CLOCK_SKEW_S,
                    )
                elif (
                    record.cue_track
                    or delta > dt + PRACTICAL_FORWARD_SKEW_S
                ):
                    record.rejected = "media_position_jump"
                    return False
                # Ordinary recordings may have minor media-clock reporting
                # differences without an actual transport seek or audio loss.
            if record.startup_pending and not startup_calibration_now:
                # Do not confirm with a pause, stall, long gap, backward
                # position or an undocumented second startup discontinuity.
                # Normal bounds above always apply to each confirming read.
                if (
                    playing and dt > 0
                    and observed_dt <= TLR_STARTUP_MAX_SAMPLE_DT_S
                    and delta > 0
                    and delta <= dt + MAX_CLOCK_SKEW_S
                ):
                    record.startup_progress_samples += 1
                    if (record.startup_progress_samples
                            >= TLR_STARTUP_CONFIRM_SAMPLES):
                        record.startup_pending = False
                        logger.info(
                            "TLR startup calibration confirmed: generation=%s "
                            "epoch=%s progress_samples=%s",
                            record.ticket.generation, record.epoch,
                            record.startup_progress_samples,
                        )
                else:
                    record.startup_progress_samples = 0
            if not playing and delta > MAX_CLOCK_SKEW_S:
                # A pause cannot account for a large unobserved advance.
                record.rejected = "unverified_paused_advance"
                return False
            if not record.cue_track:
                # Bound outstanding forward media-clock lead across samples.
                # Do not grant a fresh full tolerance on every observation.
                # Elapsed time can absorb a temporary reporting discrepancy,
                # but a backward position reading cannot create extra credit.
                forward_lead = max(
                    0.0, record.forward_lead + max(0.0, delta) - dt
                )
                if forward_lead > PRACTICAL_FORWARD_SKEW_S:
                    record.rejected = "media_position_jump"
                    return False
                record.forward_lead = forward_lead
            record.last_position = max(record.last_position, pos)
            # Do not allow repeated small clock regressions to move the
            # elapsed-time reference backwards.
            record.last_time = max(record.last_time, clock)
            record.last_playing = playing
            if playing:
                record.samples += 1
            return True

    def complete(self, ticket: PlaybackTicket, *, native_epoch: int,
                 boundary: str, now: float, seek_serial: int,
                 error_serial: int,
                 admit: Optional[Callable[[], bool]] = None) -> Optional[CompletionCertificate]:
        """Seal once after the caller authenticates the natural boundary.

        The optional admission runs under this lock after the result is prepared.
        It may only check terminal authorization, without re-entering qualifier
        mutation or transport. Only an explicit True authorizes publication.
        """
        with self._lock:
            record = self._active
            if record is None or record.ticket != ticket or record.sealed:
                return None
            stamp = self._finite_nonnegative(now)
            # Preserve terminal ownership, seek/error, boundary and admission
            # requirements. Apply only the bounded ordinary-recording freshness
            # policy below. Diagnostic state cannot produce a certificate.
            reason = record.rejected
            end_window = (
                END_BOUNDARY_S if record.precise_end or record.cue_boundary_known
                else INTEGER_DURATION_TOLERANCE_S
            )
            if not reason:
                if record.epoch != native_epoch:
                    reason = "completion_epoch_mismatch"
                elif record.seek_serial != seek_serial:
                    reason = "completion_seek_serial_changed"
                elif record.error_serial != error_serial:
                    reason = "completion_error_serial_changed"
                elif not record.ready:
                    reason = "completion_not_ready"
                elif not record.started:
                    reason = "completion_start_not_observed"
                elif record.startup_pending:
                    reason = "completion_startup_calibration_unconfirmed"
                elif not record.last_playing:
                    reason = "completion_last_sample_not_playing"
                elif record.samples < 2:
                    reason = "completion_insufficient_samples"
                elif record.end is None:
                    reason = "completion_end_unavailable"
                elif stamp is None:
                    reason = "completion_clock_invalid"
                elif record.last_time is None:
                    reason = "completion_last_sample_time_unavailable"
                elif not (
                    (
                        0.0 if record.cue_track
                        else -PRACTICAL_CLOCK_REGRESSION_S
                    )
                    <= stamp - record.last_time
                    <= (
                        MAX_OBSERVATION_GAP_S if record.cue_track
                        else PRACTICAL_TERMINAL_OBSERVATION_AGE_S
                    )
                ):
                    reason = "completion_last_sample_too_old"
                elif record.last_position is None:
                    reason = "completion_last_position_unavailable"
                elif record.last_position < record.end - end_window:
                    reason = "completion_end_not_observed"
                elif (
                    not record.cue_track
                    and record.end - end_window
                    <= record.start + PRACTICAL_START_BOUNDARY_S
                    and min(record.last_position, record.end)
                    < max(record.first_position, record.start) + min(
                        POSITION_JITTER_S, (record.end - record.start) / 2
                    )
                ):
                    # Overlapping windows need forward evidence within the
                    # recording. Scale the jitter threshold for very short audio.
                    reason = "completion_short_recording_progress_not_observed"
                elif boundary not in ("native_eos", "local_cue_boundary"):
                    reason = "completion_boundary_invalid"
                elif boundary == "local_cue_boundary" and (
                        not record.cue_track or not record.cue_boundary_known):
                    reason = "completion_cue_boundary_invalid"
                elif boundary == "native_eos" and (
                        record.cue_track and record.cue_boundary_known):
                    reason = "completion_known_cue_requires_virtual_boundary"
            certificate = None
            if not reason:
                certificate = CompletionCertificate(
                    ticket, dict(record.metadata), record.source, record.epoch, boundary
                )
            if admit is not None and admit() is not True:
                return None
            record.sealed = True
            if reason:
                record.rejected = reason
            return certificate

    def invalidate(self, ticket: Optional[PlaybackTicket] = None) -> None:
        with self._lock:
            if self._active is not None and (ticket is None or ticket == self._active.ticket):
                self._active.rejected = "explicit_invalidation"

    def inspect(self) -> dict:
        """No personal metadata; deterministic diagnostic for tests only."""
        with self._lock:
            r = self._active
            if r is None:
                return {"armed": False}
            return {
                "armed": True, "generation": r.ticket.generation,
                "origin": r.ticket.origin.value, "started": r.started,
                "ready": r.ready, "end": r.end, "last_position": r.last_position,
                "samples": r.samples, "rejected": r.rejected, "sealed": r.sealed,
                "startup_calibrated": r.startup_calibrated,
                "startup_pending": r.startup_pending,
                "startup_progress_samples": r.startup_progress_samples,
            }
