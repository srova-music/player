"""Source-neutral listening-history policy on recorded and adversarial traces."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

import pytest
from time_machine_coordinator import Origin, PlaybackTicket
from time_machine_qualification import FullListenQualifier

EPOCH = 7
DT = 0.100493631


def prepare(source='tidal', *, end=2.0, start=0.0, cue=False, origin=Origin.NORMAL):
    ticket = PlaybackTicket(generation=41, origin=origin, recording_id=source + ':test')
    qual = FullListenQualifier()
    armed = qual.arm(ticket, native_epoch=EPOCH, source=source,
                     metadata={'source': source, 'duration': end-start},
                     start=start, end=end, seek_serial=0, error_serial=0,
                     cue_pending=False, cue_track=cue,
                     cue_boundary_known=cue,
                     precise_end=True)
    return qual, ticket, armed


def sample(q, ticket, position, now, *, playing=True, epoch=EPOCH, seek=0, error=0,
           duration=2.0):
    return q.observe(ticket, native_epoch=epoch, position=position,
                     duration=duration, playing=playing, seek_serial=seek,
                     error_serial=error, now=now)


def finish(q, ticket, now, *, epoch=EPOCH, seek=0, error=0, boundary='native_eos'):
    return q.complete(ticket, native_epoch=epoch, boundary=boundary,
                      now=now, seek_serial=seek, error_serial=error)


def first_two(q,t, *, source='tidal', position=0.320, dt=DT, start=0):
    assert sample(q,t,start,100.0,duration=2.0 if start == 0 else 17.0)
    return sample(q,t,position,100.0+dt,
                  duration=2.0 if start == 0 else 17.0)


def test_recorded_tidal_zero_to_320ms_natural_eos_requires_corrob_and_qualifies():
    q,t,armed=prepare('tidal',end=170.026)
    assert armed
    assert sample(q,t,0.0,100.0,duration=170.026)
    assert sample(q,t,0.320,100.0+DT,duration=170.026)
    now=100.0+DT
    pos=0.320
    # Require two subsequent physical media-clock progress observations,
    # then an actual near-complete native position and authenticated EOS.
    for i in range(1698):
        if pos >= 169.95:
            break
        move=min(0.1,169.95-pos)
        now += 0.1
        pos += move
        assert sample(q,t,pos,now,duration=170.026), (i,q.inspect())
    assert pos >= 169.95
    state=q.inspect()
    assert state['startup_calibrated'] is True
    assert state['startup_pending'] is False
    assert state['startup_progress_samples'] >= 2
    assert state['rejected'] is None
    assert finish(q,t,now+0.05) is not None
    assert finish(q,t,now+0.05) is None  # one-shot


def test_provisional_jump_cannot_certificate_on_eos_alone():
    q,t,armed=prepare()
    assert armed and first_two(q,t)
    assert q.inspect()['startup_pending']
    assert finish(q,t,100+DT+0.02) is None
    assert q.inspect()['rejected'] == 'completion_startup_calibration_unconfirmed'


def test_one_extra_sample_not_sufficient_to_confirm():
    q,t,_=prepare()
    assert first_two(q,t)
    assert sample(q,t,0.42,100+DT+0.1)
    assert q.inspect()['startup_pending'] is True
    assert q.inspect()['startup_progress_samples'] == 1
    assert finish(q,t,100+DT+0.12) is None


def test_two_followup_samples_are_required_and_prove_progress():
    q,t,_=prepare()
    assert first_two(q,t)
    assert sample(q,t,0.42,100+DT+0.1)
    assert sample(q,t,0.52,100+DT+0.2)
    assert q.inspect()['startup_pending'] is False


@pytest.mark.parametrize('source,profile', [
    ('tidal','lossless'), ('tidal','infinite_play'),
    ('qobuz','lossless'), ('qobuz','hi_res_24_192'),
    ('local','flac_16_44'), ('local','hi_res_flac_24_192'),
])
def test_identical_source_neutral_startup_rule(source,profile):
    origin = Origin.DIRECT if profile == 'infinite_play' else Origin.NORMAL
    q,t,armed=prepare(source,origin=origin)
    assert armed
    assert first_two(q,t)
    state=q.inspect()
    assert state['startup_calibrated'] is True
    assert state['startup_pending'] is True
    assert state['rejected'] is None
    assert sample(q,t,0.42,100+DT+0.1)
    assert sample(q,t,0.52,100+DT+0.2)
    assert q.inspect()['startup_pending'] is False


def test_ready_cue_at_nonzero_offset_uses_same_rule_after_internal_seek():
    ticket=PlaybackTicket(generation=41,origin=Origin.NORMAL,recording_id='local:cue:virtual')
    q=FullListenQualifier()
    assert q.arm(ticket,native_epoch=EPOCH,source='local',
                 metadata={'source':'local','duration':2.0},
                 start=15.0,end=17.0,seek_serial=0,error_serial=0,
                 cue_pending=True,cue_track=True,cue_boundary_known=True,precise_end=True)
    # Before CUE seek is ready, even an apparent valid sample cannot anchor playback.
    assert sample(q,ticket,15.0,99.9,seek=0,duration=17.0)
    assert q.inspect()['started'] is False
    assert q.cue_ready(ticket,native_epoch=EPOCH,seek_serial=1,error_serial=0)
    assert sample(q,ticket,15.0,100.0,seek=1,duration=17.0)
    assert sample(q,ticket,15.32,100.0+DT,seek=1,duration=17.0)
    assert q.inspect()['startup_pending']
    now=100+DT;pos=15.32
    for idx in range(17):
        now+=0.1;pos=min(pos+0.1,16.95)
        assert sample(q,ticket,pos,now,seek=1,duration=17.0), (idx,q.inspect())
    assert not q.inspect()['startup_pending']
    assert q.inspect()['last_position'] >= 16.94
    assert finish(q,ticket,now+0.05,seek=1,boundary='local_cue_boundary') is not None


def test_unready_cue_cannot_calibrate_or_certify():
    ticket=PlaybackTicket(generation=41,origin=Origin.NORMAL,recording_id='local:cue:unready')
    q=FullListenQualifier()
    assert q.arm(ticket,native_epoch=EPOCH,source='local',
                 metadata={'source':'local'},start=15.0,end=17.0,
                 seek_serial=0,error_serial=0,cue_pending=True,
                 cue_track=True,cue_boundary_known=True,precise_end=True)
    assert sample(q,ticket,15.0,100.0,seek=0,duration=17.0)
    assert sample(q,ticket,15.32,100.0+DT,seek=0,duration=17.0)
    assert q.inspect()['startup_calibrated'] is False
    assert q.inspect()['samples'] == 0
    assert finish(q,ticket,102.0,boundary='local_cue_boundary') is None


def test_cue_manual_seek_after_ready_is_not_excused():
    ticket=PlaybackTicket(generation=41,origin=Origin.NORMAL,recording_id='local:cue:seek')
    q=FullListenQualifier()
    assert q.arm(ticket,native_epoch=EPOCH,source='local',
                 metadata={'source':'local'},start=15.0,end=17.0,
                 seek_serial=0,error_serial=0,cue_pending=True,
                 cue_track=True,cue_boundary_known=True,precise_end=True)
    assert q.cue_ready(ticket,native_epoch=EPOCH,seek_serial=1,error_serial=0)
    assert sample(q,ticket,15.0,100.0,seek=1,duration=17.0)
    assert not sample(q,ticket,15.32,100.0+DT,seek=2,duration=17.0)
    assert q.inspect()['rejected']=='native_epoch_seek_or_error_changed'


@pytest.mark.parametrize("position,reason", [
    (0.401, "media_position_jump"),
    (0.45, "media_position_jump"),
    (1.0, "media_position_jump"),
    (5.0, "past_expected_boundary"),
])
def test_bigger_startup_jumps_rejected(position, reason):
    qualifier, ticket, _ = prepare()
    assert not first_two(qualifier, ticket, position=position)
    assert qualifier.inspect()["rejected"] == reason
    assert finish(qualifier, ticket, 102.0) is None


def test_isolated_forward_discrepancy_after_startup_qualifies():
    qualifier, ticket, _ = prepare()
    assert sample(qualifier, ticket, 0.0, 100.0)
    assert sample(qualifier, ticket, 0.10, 100.10)
    assert sample(qualifier, ticket, 0.42, 100.20)
    assert qualifier.inspect()["startup_calibrated"] is False
    assert sample(qualifier, ticket, 0.50, 100.50)
    assert sample(qualifier, ticket, 1.90, 101.90)
    assert finish(qualifier, ticket, 102.0) is not None


def test_individually_tolerable_forward_discrepancies_accumulate():
    qualifier, ticket, _ = prepare()
    assert sample(qualifier, ticket, 0.0, 100.0)
    assert sample(qualifier, ticket, 0.35, 100.10)

    # The 250 ms lead from the first jump and 80 ms from the next exceed 300 ms.
    assert not sample(qualifier, ticket, 0.53, 100.20)
    assert qualifier.inspect()["rejected"] == "media_position_jump"
    assert qualifier.inspect()["last_position"] == 0.35
    assert finish(qualifier, ticket, 102.0) is None


def test_backward_position_jitter_does_not_credit_future_forward_jumps():
    qualifier, ticket, _ = prepare()
    assert sample(qualifier, ticket, 0.0, 100.0)
    assert sample(qualifier, ticket, 0.35, 100.10)
    assert sample(qualifier, ticket, 0.25, 100.11)
    assert qualifier.inspect()["last_position"] == 0.35

    assert not sample(qualifier, ticket, 0.54, 100.21)
    assert qualifier.inspect()["rejected"] == "media_position_jump"
    assert qualifier.inspect()["last_position"] == 0.35
    assert finish(qualifier, ticket, 102.0) is None


def test_startup_calibration_requires_near_zero_first_observation():
    qualifier, ticket, _ = prepare()
    assert sample(qualifier, ticket, 0.07, 100.0)
    assert sample(qualifier, ticket, 0.35, 100.07)
    assert qualifier.inspect()["startup_calibrated"] is False
    assert sample(qualifier, ticket, 1.90, 101.62)
    assert finish(qualifier, ticket, 101.72) is not None


def test_material_missing_beginning_fails_closed():
    qualifier, ticket, _ = prepare()
    assert not sample(qualifier, ticket, 1.01, 101.01)
    assert qualifier.inspect()["rejected"] == "did_not_observe_actual_start"
    assert finish(qualifier, ticket, 102.0) is None


@pytest.mark.parametrize("dt,position", [(0.17, 0.375), (0.30, 0.52)])
def test_startup_calibration_requires_normal_short_poll(dt, position):
    qualifier, ticket, _ = prepare()
    assert first_two(qualifier, ticket, position=position, dt=dt)
    assert qualifier.inspect()["startup_calibrated"] is False
    end_time = 100.0 + dt + (1.90 - position)
    assert sample(qualifier, ticket, 1.90, end_time)
    assert finish(qualifier, ticket, end_time + 0.1) is not None


def test_pausing_during_confirmation_does_not_count_progress():
    q,t,_=prepare()
    assert first_two(q,t)
    assert sample(q,t,0.320,100+DT+0.1,playing=False)
    assert q.inspect()['startup_progress_samples']==0
    assert q.inspect()['startup_pending']
    assert sample(q,t,0.420,100+DT+0.2)
    assert sample(q,t,0.520,100+DT+0.3)
    assert not q.inspect()['startup_pending']


def test_stalled_position_does_not_confirm():
    q,t,_=prepare()
    assert first_two(q,t)
    assert sample(q,t,0.320,100+DT+0.1)
    assert sample(q,t,0.320,100+DT+0.2)
    assert q.inspect()['startup_pending']


def test_observation_gap_does_not_corroborate_provisional_startup():
    qualifier, ticket, _ = prepare()
    assert first_two(qualifier, ticket)
    assert sample(qualifier, ticket, 0.42, 100 + DT + 0.1)
    assert qualifier.inspect()["startup_progress_samples"] == 1

    assert sample(qualifier, ticket, 1.90, 100 + DT + 1.7)
    evidence = qualifier.inspect()
    assert evidence["last_position"] == 1.90
    assert evidence["startup_pending"] is True
    assert evidence["startup_progress_samples"] == 0
    assert finish(qualifier, ticket, 100 + DT + 1.8) is None
    assert qualifier.inspect()["rejected"] == "completion_startup_calibration_unconfirmed"


def test_second_startup_jump_is_not_excused():
    q,t,_=prepare()
    assert first_two(q,t)
    assert not sample(q,t,0.760,100+DT+0.1)
    assert q.inspect()['rejected']=='media_position_jump'


def test_negative_or_reversed_position_rejected():
    q,t,_=prepare()
    assert first_two(q,t)
    assert not sample(q,t,0.10,100+DT+0.1)
    assert q.inspect()['rejected']=='media_position_reversed'


@pytest.mark.parametrize('first_seek,second_seek', [(0,1),(1,1)])
def test_manual_forward_seek_at_start_rejected(first_seek, second_seek):
    q,t,_=prepare()
    assert sample(q,t,0.0,100.0,seek=first_seek) is (first_seek==0)
    assert not sample(q,t,0.32,100+DT,seek=second_seek)
    assert q.inspect()['rejected']=='native_epoch_seek_or_error_changed'


def test_seek_after_provisional_jump_rejected_even_at_eos():
    q,t,_=prepare()
    assert first_two(q,t)
    assert not sample(q,t,0.42,100+DT+0.1,seek=1)
    assert finish(q,t,101,seek=1) is None


def test_error_serial_advance_rejected():
    q,t,_=prepare()
    assert first_two(q,t)
    assert not sample(q,t,0.42,100+DT+0.1,error=1)
    assert finish(q,t,101,error=1) is None


def test_epoch_change_rejected():
    q,t,_=prepare()
    assert first_two(q,t)
    assert not sample(q,t,0.42,100+DT+0.1,epoch=8)
    assert finish(q,t,101,epoch=8) is None


def test_superseded_generation_invalidated():
    q,t,_=prepare()
    assert first_two(q,t)
    q.invalidate(t)
    assert finish(q,t,101) is None
    nt=PlaybackTicket(generation=t.generation+1,origin=Origin.NORMAL,recording_id='tidal:replacement')
    assert q.arm(nt,native_epoch=8,source='tidal',metadata={'source':'tidal'},start=0,end=2,
                 seek_serial=0,error_serial=0)
    assert sample(q,t,0.42,101.1) is False
    assert finish(q,t,102) is None


@pytest.mark.parametrize('origin', [Origin.TIME_MACHINE,Origin.RADIO,Origin.IDLE])
def test_disallowed_origins_never_armed(origin):
    q,t,armed=prepare(origin=origin)
    assert armed is False
    assert q.inspect()['armed'] is False


def test_direct_infinite_play_origin_follows_strict_policy():
    q,t,armed=prepare(origin=Origin.DIRECT)
    assert armed
    assert first_two(q,t)
    assert sample(q,t,0.42,100+DT+0.1)
    assert sample(q,t,0.52,100+DT+0.2)
    assert not q.inspect()['startup_pending']


def test_early_stop_and_skip_do_not_certify():
    for stop in ('stop','skip'):
        q,t,_=prepare()
        assert first_two(q,t)
        assert sample(q,t,0.42,100+DT+0.1)
        assert sample(q,t,0.52,100+DT+0.2)
        q.invalidate(t)
        assert finish(q,t,101.0) is None,stop


def test_partial_audition_does_not_certify_even_after_confirmations():
    q,t,_=prepare()
    assert first_two(q,t)
    assert sample(q,t,0.42,100+DT+0.1)
    assert sample(q,t,0.52,100+DT+0.2)
    assert finish(q,t,100+DT+0.25) is None
    assert q.inspect()['rejected']=='completion_end_not_observed'


def test_stale_near_end_evidence_rejected_at_natural_eos():
    qualifier, ticket, _ = prepare()
    assert first_two(qualifier, ticket)
    assert sample(qualifier, ticket, 0.42, 100 + DT + 0.1)
    assert sample(qualifier, ticket, 0.52, 100 + DT + 0.2)
    last_sample_time = 100 + DT + 1.6
    assert sample(qualifier, ticket, 1.90, last_sample_time)
    assert finish(qualifier, ticket, last_sample_time + 2.05) is None
    assert qualifier.inspect()["rejected"] == "completion_last_sample_too_old"


def test_unauthenticated_eos_boundary_rejected():
    q,t,_=prepare()
    assert first_two(q,t)
    assert sample(q,t,0.42,100+DT+0.1)
    assert sample(q,t,0.52,100+DT+0.2)
    assert finish(q,t,100+DT+0.21,boundary='fake_eos') is None


def test_uncommanded_mid_track_forward_and_backward_jumps_rejected():
    for next_pos in (1.8,0.1):
        q,t,_=prepare()
        assert first_two(q,t)
        assert sample(q,t,0.42,100+DT+0.1)
        assert sample(q,t,0.52,100+DT+0.2)
        assert not sample(q,t,next_pos,100+DT+0.3)
        assert q.inspect()['rejected'] in ('media_position_jump','media_position_reversed')


def test_consistent_progress_after_gap_qualifies_with_corroborated_startup():
    qualifier, ticket, _ = prepare()
    assert first_two(qualifier, ticket)
    assert sample(qualifier, ticket, 0.42, 100 + DT + 0.1)
    assert sample(qualifier, ticket, 0.52, 100 + DT + 0.2)
    assert qualifier.inspect()["startup_pending"] is False
    assert sample(qualifier, ticket, 1.52, 100 + DT + 1.2)
    assert sample(qualifier, ticket, 1.90, 100 + DT + 1.6)
    assert finish(qualifier, ticket, 100 + DT + 1.7) is not None


@pytest.mark.parametrize('source,profile', [
    ('local','standard_flac'), ('local','hi_res_flac_24_192'),
    ('qobuz','hi_res_flac'), ('tidal','standard_flac'),
])
def test_uncalibrated_normal_full_listen_retains_all_source_compatibility(source,profile):
    q,t,armed=prepare(source,end=1.0)
    assert armed
    for i in range(11):
        assert sample(q,t,min(0.95,i/10),100+i/10,duration=1.0), (source,profile,i)
    assert q.inspect()['startup_calibrated'] is False
    assert finish(q,t,101.03) is not None


def test_local_cue_virtual_track_natural_boundary_unchanged():
    q,t,armed=prepare('local',start=15.0,end=17.0,cue=True)
    assert armed
    for i in range(20):
        assert sample(q,t,15.0+i/10,100.0+i/10,duration=17.0)
    assert q.inspect()['startup_calibrated'] is False
    assert finish(q,t,101.95,boundary='local_cue_boundary') is not None


def test_local_cue_never_qualifies_via_native_eos():
    q,t,armed=prepare('local',start=15.0,end=17.0,cue=True)
    assert armed
    for i in range(20):
        assert sample(q,t,15.0+i/10,100.0+i/10,duration=17.0)
    assert finish(q,t,101.95,boundary='native_eos') is None


@pytest.mark.parametrize('source,profile', [
    ('tidal','standard'),('tidal','hi_res'),('qobuz','standard'),
    ('qobuz','hi_res'),('local','flac_16_44'),('local','hi_res_24_192'),
])
def test_source_neutral_calibration_full_natural_completion(source,profile):
    q,t,armed=prepare(source,end=1.0)
    assert armed
    assert sample(q,t,0,100.0,duration=1.0)
    assert sample(q,t,0.32,100+DT,duration=1.0)
    now=100+DT;pos=0.32
    for _ in range(7):
        now+=0.1
        pos=min(0.95,pos+0.1)
        assert sample(q,t,pos,now,duration=1.0)
    assert not q.inspect()['startup_pending']
    assert q.inspect()['rejected'] is None
    assert finish(q,t,now+0.05) is not None


@pytest.mark.parametrize('source', ['tidal','qobuz','local'])
def test_source_neutral_startup_seeks_skips_and_large_jumps_still_rejected(source):
    q,t,_=prepare(source)
    assert sample(q,t,0.0,100.0)
    assert not sample(q,t,0.32,100+DT,seek=1)
    assert q.inspect()['rejected']=='native_epoch_seek_or_error_changed'
    q,t,_=prepare(source)
    assert first_two(q,t)
    q.invalidate(t)
    assert finish(q,t,102.0) is None
    q,t,_=prepare(source)
    assert not first_two(q,t,position=0.41)
    assert q.inspect()['rejected']=='media_position_jump'


@pytest.mark.parametrize('source', ['tidal','qobuz','local'])
def test_source_neutral_startup_double_jump_fails(source):
    q,t,_=prepare(source)
    assert first_two(q,t)
    assert not sample(q,t,0.76,100+DT+0.1)
    assert q.inspect()['rejected']=='media_position_jump'
