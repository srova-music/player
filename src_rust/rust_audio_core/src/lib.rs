use gst::prelude::*;
use gstreamer as gst;
use gst::glib;
use libpulse_binding as pulse;
use pipewire as pw;
use pulse::callbacks::ListResult;
use pulse::context::{Context as PaContext, FlagSet as PaContextFlagSet, State as PaContextState};
use pulse::mainloop::standard::Mainloop as PaMainloop;
use pulse::operation::State as PaOperationState;
use pulse::proplist::properties as pa_props;
use pw::{
    context::Context as PwContext, keys, main_loop::MainLoop as PwMainLoop,
    metadata::Metadata as PwMetadata, registry::GlobalObject, types::ObjectType,
};
use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet, VecDeque};
use std::env;
use std::ffi::{CStr, CString};
use std::io;
use std::mem::MaybeUninit;
use std::os::raw::{c_char, c_double, c_int, c_uint, c_void};
use std::os::unix::net::UnixDatagram;
use std::path::Path;
use std::ptr;
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, Once, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

mod dsp;

use dsp::{DspGraphConfig, DspGraphRuntime, PEQ_BAND_COUNT};

static GST_INIT: Once = Once::new();
static PW_INIT: Once = Once::new();
const SPECTRUM_BANDS_MAX: usize = 128;
const SPECTRUM_RING_CAP: usize = 512;
const PIPEWIRE_CARD_PROFILE_TARGET_PREFIX: &str = "pwcardprofile:";
const PIPEWIRE_METADATA_TIMEOUT: Duration = Duration::from_millis(250);

fn wait_pipewire_sync(
    deadline: Instant,
    done: &Cell<bool>,
    error: &Cell<Option<i32>>,
    mut iterate: impl FnMut(Duration) -> i32,
) -> Result<(), String> {
    loop {
        if let Some(rc) = error.get() {
            return Err(format!("pw core error: {rc}"));
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining < Duration::from_millis(1) {
            return Err("pw metadata deadline expired".into());
        }
        if done.get() {
            return Ok(());
        }
        let rc = iterate(remaining);
        if rc < 0 && rc != -libc::EINTR {
            return Err(format!("pw loop iterate: {rc}"));
        }
    }
}

fn pipewire_metadata_sync(
    core: &pw::core::Core, mainloop: &PwMainLoop, deadline: Instant,
) -> Result<(), String> {
    let done = Rc::new(Cell::new(false));
    let error = Rc::new(Cell::new(None));
    let done_event = done.clone();
    let error_event = error.clone();
    let pending = core.sync(0).map_err(|e| format!("pw sync: {e}"))?;
    let _listener = core.add_listener_local()
        .done(move |id, seq| {
            if id == pw::core::PW_ID_CORE && seq == pending {
                done_event.set(true);
            }
        })
        .error(move |_, _, rc, _| error_event.set(Some(rc)))
        .register();
    wait_pipewire_sync(deadline, &done, &error, |remaining| mainloop.loop_().iterate(remaining))
}

fn observed_pipewire_force_rate(value: Option<&str>) -> Option<i32> {
    value?.trim().parse::<i32>().ok().filter(|rate| *rate >= 0)
}

// ---------------------------------------------------------------------------
// ALSA mmap support
// ---------------------------------------------------------------------------

/// Raw ALSA FFI declarations.  We link libasound via build.rs.
#[allow(non_camel_case_types, dead_code)]
mod alsa_ffi {
    use std::os::raw::{c_char, c_int, c_uint, c_void};

    pub type SndPcmUframes = std::os::raw::c_ulong;
    pub type SndPcmSframes = std::os::raw::c_long;

    // snd_pcm_stream_t
    pub const SND_PCM_STREAM_PLAYBACK: c_int = 0;
    // snd_pcm_access_t
    pub const SND_PCM_ACCESS_MMAP_INTERLEAVED: c_int = 0;
    // snd_pcm_format_t
    pub const SND_PCM_FORMAT_S16_LE: c_int = 2;
    pub const SND_PCM_FORMAT_S24_LE: c_int = 6;
    pub const SND_PCM_FORMAT_S32_LE: c_int = 10;

    #[repr(C)]
    pub struct SndPcmChannelArea {
        pub addr: *mut c_void,
        pub first: c_uint, // bit offset of first sample
        pub step: c_uint,  // distance between samples in bits
    }

    extern "C" {
        pub fn snd_pcm_open(
            pcm: *mut *mut c_void,
            name: *const c_char,
            stream: c_int,
            mode: c_int,
        ) -> c_int;
        pub fn snd_pcm_close(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_drop(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_drain(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_poll_descriptors_count(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_poll_descriptors(
            pcm: *mut c_void,
            pfds: *mut libc::pollfd,
            space: c_uint,
        ) -> c_int;
        pub fn snd_pcm_nonblock(pcm: *mut c_void, nonblock: c_int) -> c_int;
        pub fn snd_pcm_state(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_type(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_start(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_recover(pcm: *mut c_void, err: c_int, silent: c_int) -> c_int;
        pub fn snd_pcm_wait(pcm: *mut c_void, timeout: c_int) -> c_int;
        pub fn snd_pcm_avail_update(pcm: *mut c_void) -> SndPcmSframes;
        pub fn snd_pcm_resume(pcm: *mut c_void) -> c_int;
        pub fn snd_pcm_prepare(pcm: *mut c_void) -> c_int;

        pub fn snd_pcm_hw_params_malloc(params: *mut *mut c_void) -> c_int;
        pub fn snd_pcm_hw_params_free(params: *mut c_void);
        pub fn snd_pcm_hw_params_any(pcm: *mut c_void, params: *mut c_void) -> c_int;
        pub fn snd_pcm_hw_params_set_access(
            pcm: *mut c_void,
            params: *mut c_void,
            access: c_int,
        ) -> c_int;
        pub fn snd_pcm_hw_params_set_format(
            pcm: *mut c_void,
            params: *mut c_void,
            format: c_int,
        ) -> c_int;
        pub fn snd_pcm_hw_params_set_channels(
            pcm: *mut c_void,
            params: *mut c_void,
            val: c_uint,
        ) -> c_int;
        pub fn snd_pcm_hw_params_set_rate_near(
            pcm: *mut c_void,
            params: *mut c_void,
            val: *mut c_uint,
            dir: *mut c_int,
        ) -> c_int;
        pub fn snd_pcm_hw_params_set_period_size_near(
            pcm: *mut c_void,
            params: *mut c_void,
            val: *mut SndPcmUframes,
            dir: *mut c_int,
        ) -> c_int;
        pub fn snd_pcm_hw_params_set_buffer_size_near(
            pcm: *mut c_void,
            params: *mut c_void,
            val: *mut SndPcmUframes,
        ) -> c_int;
        pub fn snd_pcm_hw_params(pcm: *mut c_void, params: *mut c_void) -> c_int;

        pub fn snd_pcm_sw_params_malloc(params: *mut *mut c_void) -> c_int;
        pub fn snd_pcm_sw_params_free(params: *mut c_void);
        pub fn snd_pcm_sw_params_current(pcm: *mut c_void, params: *mut c_void) -> c_int;
        pub fn snd_pcm_sw_params_set_start_threshold(
            pcm: *mut c_void,
            params: *mut c_void,
            val: SndPcmUframes,
        ) -> c_int;
        pub fn snd_pcm_sw_params_set_avail_min(
            pcm: *mut c_void,
            params: *mut c_void,
            val: SndPcmUframes,
        ) -> c_int;
        pub fn snd_pcm_sw_params(pcm: *mut c_void, params: *mut c_void) -> c_int;

        pub fn snd_pcm_mmap_begin(
            pcm: *mut c_void,
            areas: *mut *const SndPcmChannelArea,
            offset: *mut SndPcmUframes,
            frames: *mut SndPcmUframes,
        ) -> c_int;
        pub fn snd_pcm_mmap_commit(
            pcm: *mut c_void,
            offset: SndPcmUframes,
            frames: SndPcmUframes,
        ) -> SndPcmSframes;
    }
}

/// Newtype so that a raw ALSA PCM pointer can cross thread boundaries.
struct AlsaHandle(*mut std::os::raw::c_void);
unsafe impl Send for AlsaHandle {}

#[derive(Debug, Clone, Copy)]
struct MmapFailureOrigin {
    media: u64,
    word: u64,
    attempt_id: u64,
    veto: bool,
}

type MmapThreadEvent = (
    c_int, String, Option<MmapFailureOrigin>,
);

#[derive(Default)]
struct MmapThreadEvents {
    pending: VecDeque<MmapThreadEvent>,
    failed: bool,
    reported_attempt: u64,
}

type ThreadEventQueue = Arc<Mutex<MmapThreadEvents>>;
type MmapThreadDiagnosticsHandle = Arc<Mutex<MmapThreadDiagnostics>>;

const ALSA_MMAP_RT_PRIORITY_DEFAULT: i32 = 60;
const ALSA_MMAP_MEMLOCK_MODE: &str = "current";
const ALSA_MMAP_ACCUM_RATE_BUDGET_HZ: u32 = 192_000;

#[derive(Debug, Clone, Default)]
struct MmapThreadDiagnostics {
    running: bool,
    realtime_attempted: bool,
    realtime_enabled: bool,
    realtime_policy: String,
    realtime_priority: i32,
    realtime_error: String,
    memlock_attempted: bool,
    memlock_enabled: bool,
    memlock_mode: String,
    memlock_error: String,
    negotiated_rate: u32,
    period_frames: usize,
    buffer_frames: usize,
    open_failures: u32,
    device_resets: u32,
}

fn push_thread_event(queue: &ThreadEventQueue, evt: c_int, msg: impl Into<String>) {
    if let Ok(mut state) = queue.lock() {
        if state.pending.len() >= 32 {
            state.pending.pop_front();
        }
        state.pending.push_back((evt, msg.into(), None));
    }
}

fn publish_mmap_worker_failure(
    queue: &ThreadEventQueue,
    owner: Option<&Arc<FatalAttempt>>,
    media: u64,
    word: u64,
    text: String,
) {
    // Veto the originating attempt before diagnostic observation.
    // Do not acquire the Engine's fatal-bus lock at failure time.
    let attempt_id = owner.map_or(
        0, |attempt| attempt.notification_id,
    );
    let veto = owner.is_some_and(
        |attempt| attempt.veto_without_diagnostic(),
    );

    let origin = MmapFailureOrigin {
        media, word, attempt_id, veto,
    };

    eprintln!(
        "[fd02] mmap-worker-failure media={media} word={word} attempt={attempt_id} veto={veto}: {text}"
    );

    if let Ok(mut state) = queue.lock() {
        state.failed = true;

        if state.pending.len() >= 32 {
            state.pending.pop_front();
        }

        state.pending.push_back((
            EVT_ERROR, text, Some(origin),
        ));
    }
}

fn take_mmap_worker_notifications(
    state: &mut MmapThreadEvents,
    current_id: u64,
    require_live: bool,
) -> (Vec<(c_int, String, c_int, u64)>, bool) {
    let mut notifications = Vec::new();

    while let Some((evt, text, origin)) =
        state.pending.pop_front()
    {
        let (provenance, attempt_id) = match origin {
            Some(origin) => {
                let applicable = origin.veto
                    && current_id != 0
                    && origin.attempt_id == current_id;

                eprintln!(
                    "[fd02] mmap-worker-observation media={} word={} origin={} current={} applicable={applicable}",
                    origin.media, origin.word,
                    origin.attempt_id, current_id,
                );

                if applicable {
                    state.reported_attempt = current_id;
                    (FD02_NOTIFY_FATAL, origin.attempt_id)
                } else {
                    (FD02_NOTIFY_HISTORICAL, origin.attempt_id)
                }
            }
            None if evt == EVT_ERROR => {
                // Untyped asynchronous errors cannot authenticate
                // an attempt merely because they are dequeued now.
                (FD02_NOTIFY_HISTORICAL, 0)
            }
            None => (FD02_NOTIFY_ORDINARY, current_id),
        };

        notifications.push((
            evt, text, provenance, attempt_id,
        ));
    }

    // A dead writer is an independent current output condition,
    // not a reassignment of its old work-context diagnostic.
    let unavailable = state.failed
        && require_live
        && current_id != 0
        && state.reported_attempt != current_id;

    if unavailable {
        state.reported_attempt = current_id;
    }

    (notifications, unavailable)
}

fn update_mmap_thread_diagnostics(
    diagnostics: &MmapThreadDiagnosticsHandle,
    update: impl FnOnce(&mut MmapThreadDiagnostics),
) {
    if let Ok(mut state) = diagnostics.lock() {
        update(&mut state);
    }
}

fn format_errno(code: i32) -> String {
    format!("{code}: {}", io::Error::from_raw_os_error(code))
}

#[cfg(target_os = "linux")]
fn configure_mmap_thread_memlock(diagnostics: &MmapThreadDiagnosticsHandle) {
    update_mmap_thread_diagnostics(diagnostics, |state| {
        state.memlock_attempted = true;
        state.memlock_mode = ALSA_MMAP_MEMLOCK_MODE.to_string();
        state.memlock_enabled = false;
        state.memlock_error.clear();
    });

    let rc = unsafe { libc::mlockall(libc::MCL_CURRENT) };
    if rc == 0 {
        update_mmap_thread_diagnostics(diagnostics, |state| {
            state.memlock_enabled = true;
        });
        return;
    }

    let err = io::Error::last_os_error();
    let err_msg = err
        .raw_os_error()
        .map(format_errno)
        .unwrap_or_else(|| err.to_string());
    update_mmap_thread_diagnostics(diagnostics, |state| {
        state.memlock_error = err_msg;
    });
}

#[cfg(not(target_os = "linux"))]
fn configure_mmap_thread_memlock(diagnostics: &MmapThreadDiagnosticsHandle) {
    update_mmap_thread_diagnostics(diagnostics, |state| {
        state.memlock_attempted = false;
        state.memlock_enabled = false;
        state.memlock_mode = "unsupported".to_string();
        state.memlock_error = "unsupported-platform".to_string();
    });
}

#[cfg(target_os = "linux")]
fn clamp_mmap_thread_realtime_priority(requested_priority: i32) -> i32 {
    if requested_priority <= 0 {
        return 0;
    }
    unsafe {
        let min = libc::sched_get_priority_min(libc::SCHED_FIFO);
        let max = libc::sched_get_priority_max(libc::SCHED_FIFO);
        if min >= 0 && max >= 0 && min <= max {
            requested_priority.clamp(min, max)
        } else {
            requested_priority
        }
    }
}

#[cfg(target_os = "linux")]
fn configure_mmap_thread_realtime(
    diagnostics: &MmapThreadDiagnosticsHandle,
    requested_priority: i32,
) {
    let priority = clamp_mmap_thread_realtime_priority(requested_priority);
    if priority <= 0 {
        update_mmap_thread_diagnostics(diagnostics, |state| {
            state.realtime_attempted = false;
            state.realtime_enabled = false;
            state.realtime_policy = "SCHED_FIFO".to_string();
            state.realtime_priority = 0;
            state.realtime_error = "config".to_string();
        });
        return;
    }

    update_mmap_thread_diagnostics(diagnostics, |state| {
        state.realtime_attempted = true;
        state.realtime_enabled = false;
        state.realtime_policy = "SCHED_FIFO".to_string();
        state.realtime_priority = priority;
        state.realtime_error.clear();
    });

    let param = libc::sched_param {
        sched_priority: priority,
    };
    let rc = unsafe { libc::pthread_setschedparam(libc::pthread_self(), libc::SCHED_FIFO, &param) };
    if rc == 0 {
        update_mmap_thread_diagnostics(diagnostics, |state| {
            state.realtime_enabled = true;
        });
        return;
    }

    update_mmap_thread_diagnostics(diagnostics, |state| {
        state.realtime_error = format_errno(rc);
    });
}

#[cfg(not(target_os = "linux"))]
fn configure_mmap_thread_realtime(
    diagnostics: &MmapThreadDiagnosticsHandle,
    requested_priority: i32,
) {
    if requested_priority <= 0 {
        update_mmap_thread_diagnostics(diagnostics, |state| {
            state.realtime_attempted = false;
            state.realtime_enabled = false;
            state.realtime_policy = "SCHED_FIFO".to_string();
            state.realtime_priority = 0;
            state.realtime_error = "config".to_string();
        });
        return;
    }
    update_mmap_thread_diagnostics(diagnostics, |state| {
        state.realtime_attempted = false;
        state.realtime_enabled = false;
        state.realtime_policy = "unsupported".to_string();
        state.realtime_priority = 0;
        state.realtime_error = "unsupported-platform".to_string();
    });
}

fn format_mmap_thread_config_state(diagnostics: &MmapThreadDiagnosticsHandle) -> String {
    let state = diagnostics
        .lock()
        .map(|state| state.clone())
        .unwrap_or_default();

    let realtime = if state.realtime_enabled {
        format!("fifo:{}", state.realtime_priority)
    } else if state.realtime_attempted {
        format!(
            "off({})",
            if state.realtime_error.is_empty() {
                "unavailable"
            } else {
                state.realtime_error.as_str()
            }
        )
    } else if !state.realtime_error.is_empty() {
        format!("off({})", state.realtime_error)
    } else {
        "off".to_string()
    };

    let memlock = if state.memlock_enabled {
        state.memlock_mode.clone()
    } else if state.memlock_attempted {
        format!(
            "off({})",
            if state.memlock_error.is_empty() {
                "unavailable"
            } else {
                state.memlock_error.as_str()
            }
        )
    } else {
        "off".to_string()
    };

    format!("alsa-mmap thread-config realtime={realtime} memlock={memlock}")
}

fn configure_mmap_thread_runtime(
    diagnostics: &MmapThreadDiagnosticsHandle,
    events: &ThreadEventQueue,
    realtime_priority: i32,
) {
    configure_mmap_thread_memlock(diagnostics);
    configure_mmap_thread_realtime(diagnostics, realtime_priority);
    push_thread_event(
        events,
        EVT_STATE,
        format_mmap_thread_config_state(diagnostics),
    );
}

fn frames_for_duration_us(
    duration_us: i32,
    sample_rate: u32,
    min_frames: usize,
    max_frames: usize,
) -> usize {
    let duration_us = duration_us.max(0) as u64;
    let sample_rate = sample_rate.max(1) as u64;
    let frames = duration_us.saturating_mul(sample_rate) / 1_000_000;
    (frames as usize).clamp(min_frames, max_frames)
}

fn normalized_driver_label(driver: &str) -> String {
    driver
        .trim()
        .replace('（', "(")
        .replace('）', ")")
        .to_ascii_lowercase()
        .replace(' ', "")
}

fn driver_is_alsa_auto(driver: &str) -> bool {
    matches!(
        normalized_driver_label(driver).as_str(),
        "alsa" | "alsa(auto)"
    )
}

fn driver_is_alsa_mmap(driver: &str) -> bool {
    matches!(
        normalized_driver_label(driver).as_str(),
        "alsa_mmap" | "alsa(mmap)"
    )
}

fn driver_is_alsa_family(driver: &str) -> bool {
    driver_is_alsa_auto(driver) || driver_is_alsa_mmap(driver)
}

#[derive(Clone, Copy)]
struct MmapAudioFormat {
    gst_format: &'static str,
    alsa_format: c_int,
    frame_bytes: usize,
    log_label: &'static str,
}

fn mmap_audio_format_from_preference(preferred: &str) -> MmapAudioFormat {
    let norm = preferred.trim().to_ascii_uppercase();
    match norm.as_str() {
        "S16LE" | "S16_LE" => MmapAudioFormat {
            gst_format: "S16LE",
            alsa_format: alsa_ffi::SND_PCM_FORMAT_S16_LE,
            frame_bytes: 4,
            log_label: "S16_LE",
        },
        "S24LE" | "S24_LE" | "S24_32LE" | "S24_32_LE" => MmapAudioFormat {
            // ALSA mmap uses the 24-in-32 container layout here.
            gst_format: "S24_32LE",
            alsa_format: alsa_ffi::SND_PCM_FORMAT_S24_LE,
            frame_bytes: 8,
            log_label: "S24_LE",
        },
        _ => MmapAudioFormat {
            gst_format: "S32LE",
            alsa_format: alsa_ffi::SND_PCM_FORMAT_S32_LE,
            frame_bytes: 8,
            log_label: "S32_LE",
        },
    }
}

// REM-2N10: output-ready preamble, enabled at 1,000 ms by default for SROVA V2.2.
// These are DAC output frames, NOT source-media frames. Never alter the music
// accumulator or GStreamer media timestamps to account for this preamble.
const REM2N10_PRIME_ENV: &str = "SROVA_REM2N10_STARTUP_SILENCE_MS";
const REM2N10_MAX_PRIME_MS: u32 = 1_500;

// REM-2N10-G experiment: serialised control transitions invalidate priming even
// if Pause/Resume happen before the writer next wakes up. Low two bits encode
// STOP, PLAYING, PAUSED; upper bits count every transition.
const REM2N10G_STOP: u64 = 0;
const REM2N10G_PLAYING: u64 = 1;
const REM2N10G_PAUSED: u64 = 2;

fn rem2n10g_transition(gate: &AtomicU64, new_mode: u64) {
    let _ = gate.fetch_update(Ordering::AcqRel, Ordering::Acquire, |previous| {
        Some((previous.wrapping_add(4) & !3) | new_mode)
    });
}

fn rem2n10g_is_current_play(gate: &AtomicU64, captured: u64) -> bool {
    captured & 3 == REM2N10G_PLAYING && gate.load(Ordering::Acquire) == captured
}

fn rem2n10g_preserve_pending_sample(
    fetched_stop_epoch: u64,
    current_stop_epoch: u64,
    current_gate: u64,
) -> bool {
    fetched_stop_epoch == current_stop_epoch
        && matches!(current_gate & 3, REM2N10G_PLAYING | REM2N10G_PAUSED)
}

fn rem2n10_prime_ms_from_env() -> u32 {
    match std::env::var(REM2N10_PRIME_ENV) {
        Err(std::env::VarError::NotPresent) => 1_000,
        Ok(text) => match text.parse::<u32>() {
            Ok(ms) if ms <= REM2N10_MAX_PRIME_MS => ms,
            _ => {
                eprintln!("[rem2n10] invalid {REM2N10_PRIME_ENV}; primer disabled");
                0
            }
        },
        Err(_) => {
            eprintln!("[rem2n10] non-Unicode {REM2N10_PRIME_ENV}; primer disabled");
            0
        }
    }
}

fn rem2n10_silence_frames(rate: u32, duration_ms: u32) -> usize {
    ((rate as u64).saturating_mul(duration_ms as u64) / 1_000) as usize
}

// Bounded single-period zero buffer: never allocate a second-long PCM block.
// The callback is the exact sink interface used by AlsaMmapCtx::mmap_write.
fn rem2n10_submit_silence<E>(
    rate: u32,
    duration_ms: u32,
    period_frames: usize,
    frame_bytes: usize,
    mut submit: impl FnMut(&[u8], usize) -> Result<(), E>,
) -> Result<usize, E> {
    let mut remaining = rem2n10_silence_frames(rate, duration_ms);
    let total = remaining;
    if total == 0 {
        return Ok(0);
    }
    let chunk_frames = period_frames.max(1);
    let silence = vec![0u8; chunk_frames.saturating_mul(frame_bytes)];
    while remaining > 0 {
        let n = remaining.min(chunk_frames);
        submit(&silence[..n * frame_bytes], n)?;
        remaining -= n;
    }
    Ok(total)
}

#[cfg(test)]
mod k3_f1_public_default_tests {
    use super::{rem2n10_prime_ms_from_env, REM2N10_PRIME_ENV};
    use std::ffi::OsString;
    use std::os::unix::ffi::OsStringExt;
    use std::process::Command;

    const CHILD_EXPECTED: &str = "SROVA_K3_F1_TEST_EXPECTED_MS";
    const CHILD_OK: &str = "K3_F1_RESOLVER_RESULT_OK";

    #[test]
    #[ignore = "invoked explicitly by the K3 environment contract test"]
    fn startup_silence_resolver_child() {
        let expected: u32 = std::env::var(CHILD_EXPECTED)
            .expect("K3 child expectation missing")
            .parse()
            .expect("K3 child expectation invalid");
        assert_eq!(rem2n10_prime_ms_from_env(), expected);
        println!("{CHILD_OK}");
    }

    #[test]
    fn startup_silence_environment_contract() {
        // The parent always runs every case, regardless of inherited
        // test-control variables. Only the dedicated child reads them.

        const INVALID: &str =
            "[rem2n10] invalid SROVA_REM2N10_STARTUP_SILENCE_MS; primer disabled";
        const NON_UNICODE: &str =
            "[rem2n10] non-Unicode SROVA_REM2N10_STARTUP_SILENCE_MS; primer disabled";

        let cases: &[(&str, Option<&[u8]>, u32, Option<&str>)] = &[
            ("absent", None, 1_000, None),
            ("explicit_zero", Some(b"0"), 0, None),
            ("minimum_positive", Some(b"1"), 1, None),
            ("override_250", Some(b"250"), 250, None),
            ("override_500", Some(b"500"), 500, None),
            ("explicit_1000", Some(b"1000"), 1_000, None),
            ("maximum_minus_one", Some(b"1499"), 1_499, None),
            ("maximum", Some(b"1500"), 1_500, None),
            ("above_maximum", Some(b"1501"), 0, Some(INVALID)),
            ("empty", Some(b""), 0, Some(INVALID)),
            ("negative", Some(b"-1"), 0, Some(INVALID)),
            ("invalid_text", Some(b"invalid"), 0, Some(INVALID)),
            ("decimal", Some(b"1.5"), 0, Some(INVALID)),
            ("whitespace", Some(b" 1000 "), 0, Some(INVALID)),
            ("u32_maximum", Some(b"4294967295"), 0, Some(INVALID)),
            ("u32_overflow", Some(b"4294967296"), 0, Some(INVALID)),
            ("non_unicode", Some(b"\xff"), 0, Some(NON_UNICODE)),
        ];

        let executable = std::env::current_exe().unwrap();

        for &(label, raw, expected, warning) in cases {
            let mut command = Command::new(&executable);

            command
                .arg("--exact")
                .arg("k3_f1_public_default_tests::startup_silence_resolver_child")
                .arg("--ignored")
                .arg("--nocapture")
                .env(CHILD_EXPECTED, expected.to_string())
                .env_remove(REM2N10_PRIME_ENV);

            if let Some(raw) = raw {
                command.env(
                    REM2N10_PRIME_ENV,
                    OsString::from_vec(raw.to_vec()),
                );
            }

            let output = command.output().unwrap();
            let stdout = String::from_utf8_lossy(&output.stdout);
            let stderr = String::from_utf8_lossy(&output.stderr);

            assert!(
                output.status.success() && stdout.contains(CHILD_OK),
                "case {label} failed: status={:?}\nstdout={stdout}\nstderr={stderr}",
                output.status,
            );

            match warning {
                Some(message) => assert!(
                    stderr.contains(message),
                    "case {label}: expected warning missing: {stderr}",
                ),
                None => assert!(
                    !stderr.contains("primer disabled"),
                    "case {label}: unexpected warning: {stderr}",
                ),
            }

            println!("K3_F1_ENV_CASE={label} EFFECTIVE_MS={expected} PASS");
        }
    }
}

#[cfg(test)]
mod rem2n10_priming_tests {
    use super::{rem2n10_silence_frames, rem2n10_submit_silence};

    #[test]
    fn native_rate_changes_recompute_silence_frames() {
        assert_eq!(rem2n10_silence_frames(44_100, 1_000), 44_100);
        assert_eq!(rem2n10_silence_frames(96_000, 1_000), 96_000);
        assert_eq!(rem2n10_silence_frames(44_100, 1_000), 44_100);
        assert_eq!(rem2n10_silence_frames(96_000, 250), 24_000);
        assert_eq!(rem2n10_silence_frames(44_100, 250), 11_025);
        assert_eq!(rem2n10_silence_frames(96_000, 0), 0);
    }

    #[test]
    fn three_rate_transitions_preserve_music_bytes_and_order() {
        let music: &[u8] = &[0x13, 0x59, 0x00, 0xFE, 0x82, 0x55, 0xAB, 0x07];
        for rate in [44_100, 96_000, 44_100] {
            let mut submitted = Vec::new();
            let frames = rem2n10_submit_silence(
                rate, 1_000, 441, 8,
                |silence, n| -> Result<(), ()> {
                    assert_eq!(silence.len(), n * 8);
                    submitted.extend_from_slice(silence);
                    Ok(())
                },
            ).unwrap();
            assert_eq!(frames, rate as usize);
            assert_eq!(submitted.len(), rate as usize * 8);
            assert!(submitted.iter().all(|v| *v == 0));
            submitted.extend_from_slice(music);
            assert_eq!(&submitted[rate as usize * 8..], music);
        }
    }

    #[test]
    fn partial_final_period_remains_frame_aligned() {
        let mut chunks = Vec::new();
        let count = rem2n10_submit_silence(
            44_100, 250, 480, 4,
            |bytes, frames| -> Result<(), ()> {
                assert_eq!(bytes.len(), frames * 4);
                assert!(bytes.iter().all(|v| *v == 0));
                chunks.push(frames);
                Ok(())
            },
        ).unwrap();
        assert_eq!(count, 11_025);
        assert_eq!(chunks.iter().sum::<usize>(), count);
        assert_eq!(*chunks.last().unwrap(), 465);
    }

    #[test]
    fn submit_error_does_not_claim_a_completed_preamble() {
        let mut calls = 0usize;
        let result: Result<usize, i32> = rem2n10_submit_silence(
            96_000, 1_000, 960, 8,
            |_bytes, _frames| {
                calls += 1;
                if calls == 3 { Err(-32) } else { Ok(()) }
            },
        );
        assert_eq!(result, Err(-32));
        assert_eq!(calls, 3);
    }
}

#[cfg(test)]
mod rem2n10g_interruption_tests {
    use super::{
        rem2n10_submit_silence, rem2n10g_is_current_play,
        rem2n10g_preserve_pending_sample, rem2n10g_transition,
        REM2N10G_PAUSED, REM2N10G_PLAYING, REM2N10G_STOP,
    };
    use std::sync::atomic::{AtomicU64, Ordering};

    #[test]
    fn pause_cancels_period_submission_without_writing_music() {
        let gate = AtomicU64::new(REM2N10G_STOP);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        let token = gate.load(Ordering::Acquire);
        let mut accepted = 0usize;
        let result: Result<usize, i32> = rem2n10_submit_silence(
            44_100, 1_000, 441, 8,
            |_zeros, _frames| {
                if !rem2n10g_is_current_play(&gate, token) {
                    return Err(-125);
                }
                accepted += 1;
                if accepted == 3 {
                    rem2n10g_transition(&gate, REM2N10G_PAUSED);
                }
                Ok(())
            },
        );
        assert_eq!(result, Err(-125));
        assert_eq!(accepted, 3);
        assert!(rem2n10g_preserve_pending_sample(7, 7, gate.load(Ordering::Acquire)));
    }

    #[test]
    fn rapid_pause_resume_cannot_revive_old_preamble() {
        let gate = AtomicU64::new(REM2N10G_STOP);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        let old_token = gate.load(Ordering::Acquire);
        rem2n10g_transition(&gate, REM2N10G_PAUSED);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        assert!(!rem2n10g_is_current_play(&gate, old_token));
        let new_token = gate.load(Ordering::Acquire);
        assert!(rem2n10g_is_current_play(&gate, new_token));
    }

    #[test]
    fn stop_or_uri_replacement_discards_pending_first_sample() {
        let gate = AtomicU64::new(REM2N10G_STOP);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        let originally_fetched_stop_epoch = 3;
        rem2n10g_transition(&gate, REM2N10G_PAUSED);
        assert!(rem2n10g_preserve_pending_sample(
            originally_fetched_stop_epoch, 3, gate.load(Ordering::Acquire)
        ));
        rem2n10g_transition(&gate, REM2N10G_STOP);
        assert!(!rem2n10g_preserve_pending_sample(
            originally_fetched_stop_epoch, 4, gate.load(Ordering::Acquire)
        ));
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        assert!(!rem2n10g_preserve_pending_sample(
            originally_fetched_stop_epoch, 4, gate.load(Ordering::Acquire)
        ));
    }

    #[test]
    fn same_media_resume_can_preserve_first_sample() {
        let gate = AtomicU64::new(REM2N10G_STOP);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        rem2n10g_transition(&gate, REM2N10G_PAUSED);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        assert!(rem2n10g_preserve_pending_sample(3, 3, gate.load(Ordering::Acquire)));
    }
}

/// Open ALSA device state for mmap playback.
struct AlsaMmapCtx {
    pcm: AlsaHandle,
    period_frames: usize,
    buffer_frames: usize,
    frame_bytes: usize,
    /// Negotiated sample rate (may differ from requested)
    rate: u32,
    primed_frames: usize,
    started: bool,
    /// Consecutive snd_pcm_start failures since last successful start.
    /// Prevents the RT thread from retrying start indefinitely if the
    /// device is in a persistent error state.
    start_fail_count: u32,
    // One-shot per ALSA handle: Pause/Resume must not reprime.
    startup_silence_sent: bool,
    format_label: &'static str,
}

impl AlsaMmapCtx {
    fn reset_start_sequence(&mut self) {
        self.primed_frames = 0;
        self.started = false;
        self.start_fail_count = 0;
    }

    fn recover_requires_restart(rc: i32) -> bool {
        rc == -libc::EPIPE || rc == -libc::ESTRPIPE
    }

    /// Open `device` (e.g. `"hw:0,0"`) in MMAP_INTERLEAVED mode.
    /// `want_rate`, `want_period_frames`, and `want_buffer_frames` are hints;
    /// ALSA picks the nearest supported values.
    fn open(
        device: &str,
        want_rate: u32,
        want_period_frames: u32,
        want_buffer_frames: u32,
        sample_format: c_int,
        frame_bytes: usize,
        format_label: &'static str,
    ) -> Result<Self, String> {
        use alsa_ffi::*;
        use std::ffi::CString;
        use std::os::raw::{c_int, c_uint, c_void};

        let dev_c = CString::new(device).map_err(|e| format!("bad device name: {e}"))?;
        let mut pcm: *mut c_void = std::ptr::null_mut();

        // --- open ---
        let rc = unsafe { snd_pcm_open(&mut pcm, dev_c.as_ptr(), SND_PCM_STREAM_PLAYBACK, 0) };
        if rc < 0 {
            return Err(format!("snd_pcm_open({device}) rc={rc}"));
        }

        // --- hw params ---
        let mut hw: *mut c_void = std::ptr::null_mut();
        let result: Result<(usize, usize, u32), String> = unsafe {
            if snd_pcm_hw_params_malloc(&mut hw) < 0 {
                snd_pcm_close(pcm);
                return Err("hw_params_malloc failed".into());
            }
            snd_pcm_hw_params_any(pcm, hw);

            macro_rules! hw_check {
                ($call:expr, $msg:literal) => {{
                    let rc: c_int = $call;
                    if rc < 0 {
                        snd_pcm_hw_params_free(hw);
                        snd_pcm_close(pcm);
                        return Err(format!("{}: rc={}", $msg, rc));
                    }
                }};
            }

            hw_check!(
                snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_MMAP_INTERLEAVED),
                "set_access MMAP_INTERLEAVED"
            );
            hw_check!(
                snd_pcm_hw_params_set_format(pcm, hw, sample_format),
                "set_format"
            );
            hw_check!(snd_pcm_hw_params_set_channels(pcm, hw, 2), "set_channels 2");

            let mut rate: c_uint = want_rate;
            let mut dir: c_int = 0;
            hw_check!(
                snd_pcm_hw_params_set_rate_near(pcm, hw, &mut rate, &mut dir),
                "set_rate_near"
            );

            let mut period: SndPcmUframes = want_period_frames as SndPcmUframes;
            hw_check!(
                snd_pcm_hw_params_set_period_size_near(pcm, hw, &mut period, &mut dir),
                "set_period_size_near"
            );

            let min_buffer = period.saturating_mul(2);
            let want_buffer = (want_buffer_frames as SndPcmUframes).max(min_buffer);
            let mut bufsize: SndPcmUframes = want_buffer;
            hw_check!(
                snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &mut bufsize),
                "set_buffer_size_near"
            );

            let rc = snd_pcm_hw_params(pcm, hw);
            snd_pcm_hw_params_free(hw);
            if rc < 0 {
                snd_pcm_close(pcm);
                return Err(format!("hw_params apply: rc={rc}"));
            }

            Ok((period as usize, bufsize as usize, rate))
        };

        let (period_frames, buffer_frames, rate) = result?;

        // --- sw params ---
        unsafe {
            let mut sw: *mut c_void = std::ptr::null_mut();
            if snd_pcm_sw_params_malloc(&mut sw) < 0 {
                snd_pcm_close(pcm);
                return Err("sw_params_malloc failed".into());
            }
            snd_pcm_sw_params_current(pcm, sw);
            // Disable auto-start and start explicitly after we have primed a
            // small amount of audio. This avoids deadlock on devices that do
            // not begin consuming frames until `snd_pcm_start()` is called.
            let start_threshold = (buffer_frames + 1) as SndPcmUframes;
            snd_pcm_sw_params_set_start_threshold(pcm, sw, start_threshold);
            // Wake the write thread when half a period of DMA space opens up,
            // rather than waiting for a full period.  This gives the thread a
            // head-start on the next write, reducing the chance of missing the
            // hardware deadline at the cost of one extra poll wakeup per period.
            let avail_min = (period_frames / 2).max(1);
            snd_pcm_sw_params_set_avail_min(pcm, sw, avail_min as SndPcmUframes);
            let rc = snd_pcm_sw_params(pcm, sw);
            snd_pcm_sw_params_free(sw);
            if rc < 0 {
                snd_pcm_close(pcm);
                return Err(format!("sw_params apply: rc={rc}"));
            }
        }

        Ok(AlsaMmapCtx {
            pcm: AlsaHandle(pcm),
            period_frames,
            buffer_frames,
            frame_bytes,
            rate,
            primed_frames: 0,
            started: false,
            start_fail_count: 0,
            startup_silence_sent: false,
            format_label,
        })
    }

    // Prepare a freshly opened ALSA device with native-rate digital zeroes.
    // This is deliberately before appending the first decoded music sample.
    // Once finished, Pause/Resume on this handle does not add more silence.
    fn rem2n10_prime_once(
        &mut self,
        duration_ms: u32,
        cancelled: &impl Fn() -> bool,
    ) -> MmapWriteReport {
        let mut report = MmapWriteReport::new();
        if self.startup_silence_sent || duration_ms == 0 {
            return report;
        }
        report.status = rem2n10_submit_silence(
            self.rate, duration_ms, self.period_frames, self.frame_bytes,
            |zeros, frames| {
                let chunk = self.mmap_write(zeros, frames, cancelled);
                let invalidated = chunk.progress.invalidated_through.is_some();
                report.progress.append_primer(chunk.progress)?;
                chunk.status.and_then(|()| if invalidated { Err(-libc::EPIPE) } else { Ok(()) })
            },
        ).map(|_| ());
        if report.status.is_ok() {
            if cancelled() {
                report.status = Err(-libc::ECANCELED);
            } else {
                self.startup_silence_sent = true;
            }
        }
        report
    }

    // One K3 drain request per context, with cancellation checked on each poll.
    fn rem2n10k_drain_natural(&mut self, budget: Duration, cancelled: &impl Fn() -> bool,
        fd04: &mut Fd04Drain)
        -> Result<(), i32> {
        use alsa_ffi::*;
        check_mmap_cancelled(cancelled)?;
        let pcm = self.pcm.0;
        let before = unsafe { snd_pcm_state(pcm) };
        fd04.before = Some(before);

        // A live context and one natural-drain request are required.
        // SETUP without qualified completion remains ambiguous.
        let pcm_type = unsafe { snd_pcm_type(pcm) };
        fd04.pcm_type = Some(pcm_type);
        let mut proof = MmapDrainProof::new(before, pcm_type)?;

        let mode_rc = unsafe { snd_pcm_nonblock(pcm, 1) };
        fd04.mode_rc = Some(mode_rc);
        if mode_rc < 0 {
            return Err(mode_rc);
        }

        check_mmap_cancelled(cancelled)?;

        let began = std::time::Instant::now();
        let rc = unsafe { snd_pcm_drain(pcm) };
        fd04.drain_rc = Some(rc);
        let mut first = true;

        loop {
            check_mmap_cancelled(cancelled)?;

            if began.elapsed() >= budget {
                return Err(-libc::ETIMEDOUT);
            }

            let state = unsafe { snd_pcm_state(pcm) };
            fd04.state = Some(state);

            if first {
                eprintln!("[pi6-2] drain-first before={before} type={} mode={mode_rc} rc={rc} state={state}", proof.pcm_type);
                first = false;
            }

            if proof.observe(rc, state)? {
                check_mmap_cancelled(cancelled)?;

                if began.elapsed() >= budget {
                    return Err(-libc::ETIMEDOUT);
                }

                eprintln!("[pi6-2] drain-qualified before={before} type={} rc={rc} state={state} saw_draining={}", proof.pcm_type, proof.saw_draining);
                return Ok(());
            }

            if began.elapsed() >= budget {
                return Err(-libc::ETIMEDOUT);
            }

            thread::sleep(Duration::from_millis(5));
        }
    }

    fn mmap_write(&mut self, src: &[u8], frames: usize, cancelled: &impl Fn() -> bool) -> MmapWriteReport {
        use alsa_ffi::*;
        let width = self.frame_bytes;
        if mmap_byte_len(frames, width) != Some(src.len()) {
            return MmapWriteReport { status: Err(-libc::EINVAL), ..MmapWriteReport::new() };
        }
        let pcm = self.pcm.0;
        let ring = self.buffer_frames;
        let mut resume_tried = false;
        self.mmap_write_loop_observed(
            frames, cancelled,
            |done, remaining| mmap_copy_commit(pcm, src, width, ring, done, remaining, cancelled),
            |op| unsafe {
                match op {
                    MmapOp::Wait => {
                        let began = std::time::Instant::now();
                        let rc = snd_pcm_wait(pcm, 100);
                        if rc >= 0 && !cancelled() {
                            let pause = Duration::from_millis(1).saturating_sub(began.elapsed());
                            if !pause.is_zero() {
                                thread::sleep(pause);
                            }
                        }
                        Fd04IoResult::from(rc)
                    }
                    MmapOp::Recover(rc) if rc == -libc::ESTRPIPE => {
                        if resume_tried {
                            return Fd04IoResult::resume(None);
                        }
                        resume_tried = true;
                        let result = snd_pcm_resume(pcm);
                        Fd04IoResult::resume(Some(result))
                    }
                    MmapOp::Recover(rc) => Fd04IoResult::from(snd_pcm_recover(pcm, rc, 1)),
                    MmapOp::Prepare => Fd04IoResult::from(snd_pcm_prepare(pcm)),
                    MmapOp::Start => Fd04IoResult::from(snd_pcm_start(pcm)),
                }
            },
        )
    }

    #[cfg(test)]
    fn mmap_write_loop(
        &mut self,
        frames: usize,
        cancelled: &impl Fn() -> bool,
        transfer: impl FnMut(usize, usize) -> MmapChunk,
        mut io: impl FnMut(MmapOp) -> i32,
    ) -> MmapWriteReport {
        self.mmap_write_loop_observed(
            frames, cancelled, transfer, |op| Fd04IoResult::from(io(op)),
        )
    }

    fn mmap_write_loop_observed(
        &mut self,
        frames: usize,
        cancelled: &impl Fn() -> bool,
        transfer: impl FnMut(usize, usize) -> MmapChunk,
        io: impl FnMut(MmapOp) -> Fd04IoResult,
    ) -> MmapWriteReport {
        let began = std::time::Instant::now();
        self.mmap_write_loop_observed_with_clock(
            frames, cancelled, transfer, io, || began.elapsed(),
        )
    }

    #[cfg(test)]
    fn mmap_write_loop_with_clock(
        &mut self,
        frames: usize,
        cancelled: &impl Fn() -> bool,
        transfer: impl FnMut(usize, usize) -> MmapChunk,
        mut io: impl FnMut(MmapOp) -> i32,
        clock: impl Fn() -> Duration,
    ) -> MmapWriteReport {
        self.mmap_write_loop_observed_with_clock(
            frames, cancelled, transfer, |op| Fd04IoResult::from(io(op)), clock,
        )
    }

    fn mmap_write_loop_observed_with_clock(
        &mut self,
        frames: usize,
        cancelled: &impl Fn() -> bool,
        mut transfer: impl FnMut(usize, usize) -> MmapChunk,
        mut io: impl FnMut(MmapOp) -> Fd04IoResult,
        clock: impl Fn() -> Duration,
    ) -> MmapWriteReport {
        let mut report = MmapWriteReport::new();
        let budget = mmap_progress_budget(self.buffer_frames, self.rate);
        let mut last_progress = clock();
        report.status = (|| {
            while report.progress.accepted < frames {
                check_mmap_cancelled(cancelled)?;
                if clock().saturating_sub(last_progress) >= budget {
                    return Err(-libc::ETIMEDOUT);
                }
                let remaining = frames - report.progress.accepted;
                let (offered, count) = match transfer(report.progress.accepted, remaining) {
                    MmapChunk::AccessError(op, raw) => {
                        let rc = report.progress.transfer_error_rc(op, raw)?;
                        self.mmap_recover(op, rc, &mut report.progress, true, cancelled, &mut io)?;
                        self.mmap_wait(&mut report.progress, cancelled, &mut io)?;
                        continue;
                    }
                    MmapChunk::Invalid(rc, begin_rc) => {
                        if let Some(raw) = begin_rc {
                            report.progress.note_failure("mmap_begin", i64::from(raw));
                        }
                        return Err(rc);
                    }
                    MmapChunk::Commit(_, signed) if signed < 0 => {
                        let rc = report.progress.transfer_error_rc("mmap_commit", signed)?;
                        self.mmap_recover("mmap_commit", rc, &mut report.progress, true, cancelled, &mut io)?;
                        if rc == -libc::EAGAIN {
                            self.mmap_wait(&mut report.progress, cancelled, &mut io)?;
                        }
                        continue;
                    }
                    MmapChunk::Commit(offered, signed) => {
                        let count = report.progress.record_commit(remaining, offered, signed)
                            .map_err(|rc| {
                                report.progress.note_failure("mmap_commit", signed as i64);
                                rc
                            })?;
                        (offered, count)
                    }
                };
                if count != 0 {
                    last_progress = clock();
                }
                if !self.started {
                    self.primed_frames = self.primed_frames.saturating_add(count);
                }
                check_mmap_cancelled(cancelled)?;
                if offered == 0 {
                    self.mmap_wait(&mut report.progress, cancelled, &mut io)?;
                    continue;
                }
                let prime_target = self.period_frames.saturating_mul(3).min(self.buffer_frames);
                if !self.started && self.primed_frames >= prime_target.max(1) {
                    let start_rc = io(MmapOp::Start).rc;
                    if start_rc < 0 {
                        // Preserve the separate baseline start-failure path.
                        let stamp = self.mmap_recover(
                            "start", start_rc, &mut report.progress, false, cancelled, &mut io,
                        )?;
                        self.start_fail_count = self.start_fail_count.saturating_add(1);
                        if self.start_fail_count >= 5 {
                            report.progress.fd04_failure = Some(stamp);
                            return Err(start_rc);
                        }
                    } else {
                        self.started = true;
                        self.start_fail_count = 0;
                    }
                    check_mmap_cancelled(cancelled)?;
                }
                if count == 0 {
                    self.mmap_wait(&mut report.progress, cancelled, &mut io)?;
                }
            }
            Ok(())
        })();
        report
    }

    fn mmap_recover(
        &mut self, op: &'static str, rc: i32, progress: &mut MmapProgress,
        reset_on_success: bool, cancelled: &impl Fn() -> bool,
        io: &mut impl FnMut(MmapOp) -> Fd04IoResult,
    ) -> Result<Fd04RecoveryStamp, i32> {
        let mut stamp = Fd04RecoveryStamp::operation(op, i64::from(rc), progress.accepted);
        if let Err(cancel_rc) = check_mmap_cancelled(cancelled) {
            progress.fd04_failure = Some(stamp);
            return Err(cancel_rc);
        }
        if rc == -libc::EAGAIN {
            return Ok(stamp);
        }
        let may_invalidate = Self::recover_requires_restart(rc) && rc != -libc::ESTRPIPE;
        if may_invalidate {
            progress.invalidated_through = Some(progress.accepted);
        }
        let recovery = io(MmapOp::Recover(rc));
        let mut result = recovery.rc;
        stamp.recovery = Some(recovery);
        let destructive = may_invalidate || rc == -libc::ESTRPIPE && result < 0 && result != -libc::ESTRPIPE;
        if rc == -libc::ESTRPIPE && result < 0 {
            progress.invalidated_through = Some(progress.accepted);
            if destructive {
                if let Err(cancel_rc) = check_mmap_cancelled(cancelled) {
                    progress.fd04_stamp(stamp);
                    progress.fd04_failure = Some(stamp);
                    return Err(cancel_rc);
                }
                result = io(MmapOp::Prepare).rc;
                stamp.prepare_rc = Some(result);
            }
            progress.fd04_stamp(stamp);
        } else if may_invalidate {
            progress.fd04_stamp(stamp);
        }
        if result < 0 {
            progress.fd04_failure = Some(stamp);
            return Err(result);
        }
        if destructive {
            let failures = self.start_fail_count;
            self.reset_start_sequence();
            if !reset_on_success {
                self.start_fail_count = failures;
            }
        }
        Ok(stamp)
    }

    fn mmap_wait(
        &mut self, progress: &mut MmapProgress,
        cancelled: &impl Fn() -> bool, io: &mut impl FnMut(MmapOp) -> Fd04IoResult,
    ) -> Result<(), i32> {
        check_mmap_cancelled(cancelled)?;
        let rc = io(MmapOp::Wait).rc;
        if rc < 0 {
            self.mmap_recover("wait", rc, progress, true, cancelled, io)?;
        }
        Ok(())
    }
}


fn mmap_progress_budget(ring: usize, rate: u32) -> Duration {
    let ring_ms = (ring as u128 * 1_000).div_ceil(u128::from(rate.max(1)));
    Duration::from_millis(u64::try_from(ring_ms).unwrap_or(u64::MAX).saturating_add(100))
}
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum MmapOp {
    Wait,
    Recover(i32),
    Prepare,
    Start,
}

#[derive(Clone, Copy)]
enum MmapChunk {
    AccessError(&'static str, alsa_ffi::SndPcmSframes),
    Commit(usize, alsa_ffi::SndPcmSframes),
    Invalid(i32, Option<i32>),
}

// FD04: diagnostic values never participate in PCM decisions.
#[derive(Clone, Copy, Debug)]
struct Fd04IoResult {
    rc: i32,
    resume_raw: Option<i32>,
    called: bool,
}

impl From<i32> for Fd04IoResult {
    fn from(rc: i32) -> Self {
        Self { rc, resume_raw: None, called: true }
    }
}

impl Fd04IoResult {
    fn resume(raw: Option<i32>) -> Self {
        let rc = match raw {
            Some(rc) if rc != -libc::EAGAIN => rc,
            _ => -libc::ESTRPIPE,
        };
        Self { rc, resume_raw: raw, called: raw.is_some() }
    }
}

#[derive(Clone, Copy, Debug)]
struct Fd04RecoveryStamp {
    op: &'static str,
    op_rc: i64,
    through: usize,
    recovery: Option<Fd04IoResult>,
    prepare_rc: Option<i32>,
}

impl Fd04RecoveryStamp {
    fn operation(op: &'static str, op_rc: i64, through: usize) -> Self {
        Self { op, op_rc, through, recovery: None, prepare_rc: None }
    }
}

#[derive(Default)]
struct MmapProgress {
    accepted: usize,
    // One-past-last possibly affected request frame. Some(0) marks a
    // recovery that could affect earlier requests but no part of this request.
    invalidated_through: Option<usize>,
    fd04_first: Option<Fd04RecoveryStamp>,
    fd04_first_positive: Option<Fd04RecoveryStamp>,
    // An operation that failed the request without necessarily invalidating
    // the accepted prefix until the caller retires the music.
    fd04_failure: Option<Fd04RecoveryStamp>,
}

impl MmapProgress {
    fn note_failure(&mut self, op: &'static str, raw: i64) {
        self.fd04_failure = Some(Fd04RecoveryStamp::operation(op, raw, self.accepted));
    }

    fn transfer_error_rc(&mut self, op: &'static str, raw: alsa_ffi::SndPcmSframes)
        -> Result<i32, i32>
    {
        i32::try_from(raw).map_err(|_| {
            self.note_failure(op, raw as i64);
            -libc::EPROTO
        })
    }

    fn fd04_stamp(&mut self, stamp: Fd04RecoveryStamp) {
        if self.fd04_first.is_none() {
            self.fd04_first = Some(stamp);
        }
        if stamp.through > 0 && self.fd04_first_positive.is_none() {
            self.fd04_first_positive = Some(stamp);
        }
    }

    fn fd04_origin(&self, exposed_before: bool) -> Option<Fd04RecoveryStamp> {
        if exposed_before {
            self.fd04_first
        } else {
            self.fd04_first_positive
        }
    }

    fn record_commit(
        &mut self, remaining: usize, offered: usize, signed: alsa_ffi::SndPcmSframes,
    ) -> Result<usize, i32> {
        let count = usize::try_from(signed).map_err(|_| -libc::EPROTO)?;
        if count > offered || offered > remaining {
            return Err(-libc::EPROTO);
        }
        self.accepted = self.accepted.checked_add(count).ok_or(-libc::EPROTO)?;
        Ok(count)
    }

    fn append_primer(&mut self, chunk: Self) -> Result<(), i32> {
        if let Some(offset) = chunk.invalidated_through {
            self.invalidated_through = Some(self.accepted.checked_add(offset).ok_or(-libc::EPROTO)?);
        }
        self.accepted = self.accepted.checked_add(chunk.accepted).ok_or(-libc::EPROTO)?;
        Ok(())
    }
}

struct MmapWriteReport {
    progress: MmapProgress,
    status: Result<(), i32>,
}

impl MmapWriteReport {
    fn new() -> Self {
        Self { progress: MmapProgress::default(), status: Ok(()) }
    }

}

fn check_mmap_cancelled(cancelled: &impl Fn() -> bool) -> Result<(), i32> {
    if cancelled() { Err(-libc::ECANCELED) } else { Ok(()) }
}

fn mmap_output_owner_live(stopping: bool, word: u64, current_word: u64,
    media: u64, current_media: u64, gate: u64) -> bool {
    !stopping && word == current_word && media == current_media
        && matches!(word & MMAP_FENCE_MASK, MMAP_FENCE_OPEN | MMAP_FENCE_FLUSH_STOP)
        && matches!(gate & 3, REM2N10G_PLAYING | REM2N10G_PAUSED)
}

fn mmap_byte_len(frames: usize, width: usize) -> Option<usize> {
    if width == 0 {
        return None;
    }
    frames.checked_mul(width).filter(|n| *n <= isize::MAX as usize)
}

fn mmap_copy_commit(
    pcm: *mut c_void, src: &[u8], width: usize, ring: usize,
    done: usize, remaining: usize, cancelled: &impl Fn() -> bool,
) -> MmapChunk {
    use alsa_ffi::*;
    let Ok(mut grant) = SndPcmUframes::try_from(remaining) else {
        return MmapChunk::Invalid(-libc::EINVAL, None);
    };
    let mut offset = 0;
    let mut areas: *const SndPcmChannelArea = ptr::null();
    let available = unsafe { snd_pcm_avail_update(pcm) };
    if available < 0 {
        return MmapChunk::AccessError("avail_update", available);
    }
    let rc = unsafe { snd_pcm_mmap_begin(pcm, &mut areas, &mut offset, &mut grant) };
    if rc < 0 {
        return MmapChunk::AccessError("mmap_begin", rc.into());
    }
    let commit = |frames| unsafe { snd_pcm_mmap_commit(pcm, offset, frames) };
    if grant == 0 || cancelled() {
        return MmapChunk::Commit(0, commit(0));
    }
    let checked = || {
        let count = usize::try_from(grant).ok()?;
        let offset = usize::try_from(offset).ok()?;
        if rc != 0 || count > remaining || offset.checked_add(count)? > ring || areas.is_null() {
            return None;
        }
        let from = mmap_byte_len(done, width)?;
        let size = mmap_byte_len(count, width)?;
        let bytes = src.get(from..from.checked_add(size)?)?;
        // The context was opened in MMAP_INTERLEAVED mode.
        let area = unsafe { &*areas };
        if area.addr.is_null() || area.first % 8 != 0
            || width.checked_mul(8) != Some(area.step as usize)
        {
            return None;
        }
        let right = unsafe { &*areas.add(1) };
        let first = area.first as usize / 8;
        if !matches!(width, 4 | 8) || right.addr.is_null() || right.first % 8 != 0 || right.step != area.step
            || (right.addr as usize).checked_add(right.first as usize / 8)?
                != (area.addr as usize).checked_add(first)?.checked_add(width / 2)?
        {
            return None;
        }
        let to = first.checked_add(mmap_byte_len(offset, width)?)?;
        to.checked_add(size).filter(|end| *end <= isize::MAX as usize)?;
        Some((count, bytes, area.addr.cast::<u8>(), to))
    };
    let Some((count, bytes, base, to)) = checked() else {
        let _ = commit(0);
        return MmapChunk::Invalid(-libc::EPROTO, Some(rc));
    };
    unsafe { ptr::copy_nonoverlapping(bytes.as_ptr(), base.add(to), bytes.len()) };
    if cancelled() {
        return MmapChunk::Commit(0, commit(0));
    }
    MmapChunk::Commit(count, commit(grant))
}

impl Drop for AlsaMmapCtx {
    fn drop(&mut self) {
        if !self.pcm.0.is_null() {
            unsafe {
                // Teardown happens on track switches and app shutdown. Discard
                // pending frames immediately instead of waiting for drain.
                let _ = alsa_ffi::snd_pcm_drop(self.pcm.0);
                alsa_ffi::snd_pcm_close(self.pcm.0);
            }
            self.pcm.0 = std::ptr::null_mut();
        }
    }
}

/// Handle held by Engine to manage the mmap writer thread.
struct MmapSink {
    stop: Arc<AtomicBool>,
    playback_intent: Arc<AtomicBool>,
    prime_gate: Arc<AtomicU64>,
    intake_fence: Arc<MmapIntakeFence>,
    aggregate: Option<(u64, u64)>,
    events: ThreadEventQueue,
    diagnostics: MmapThreadDiagnosticsHandle,
    thread: Option<thread::JoinHandle<()>>,
}

// Retain the device during a bounded gap in decoded PCM, never indefinitely.
// This controls DAC ownership only; it does not synthesize or transform PCM.
const ALSA_MMAP_SAMPLE_GAP_GRACE: std::time::Duration = std::time::Duration::from_secs(2);

fn mmap_should_retain_alsa_during_sample_gap(
    playback_intended: bool,
    elapsed_since_sample: std::time::Duration,
) -> bool {
    playback_intended && elapsed_since_sample < ALSA_MMAP_SAMPLE_GAP_GRACE
}

#[cfg(test)]
mod mmap_sample_gap_tests {
    use super::{mmap_should_retain_alsa_during_sample_gap, AudioByteWindow};
    use std::time::Duration;

    #[test]
    fn short_gap_during_playback_retains_alsa() {
        assert!(mmap_should_retain_alsa_during_sample_gap(
            true,
            Duration::ZERO,
        ));
        assert!(mmap_should_retain_alsa_during_sample_gap(
            true,
            Duration::from_millis(1999),
        ));
    }

    #[test]
    fn expired_gap_releases_alsa() {
        assert!(!mmap_should_retain_alsa_during_sample_gap(
            true,
            Duration::from_secs(2),
        ));
        assert!(!mmap_should_retain_alsa_during_sample_gap(
            true,
            Duration::from_secs(10),
        ));
    }

    #[test]
    fn pause_stop_or_eos_releases_without_grace() {
        assert!(!mmap_should_retain_alsa_during_sample_gap(
            false,
            Duration::ZERO,
        ));
        assert!(!mmap_should_retain_alsa_during_sample_gap(
            false,
            Duration::from_millis(50),
        ));
    }
    #[test]
    fn partial_pcm_survives_recoverable_gap_in_order() {
        let mut accum = AudioByteWindow::with_capacity(16);

        accum.append(&[11, 12, 13, 14, 15, 16]);
        accum.consume(4);

        assert_eq!(accum.len(), 2);

        let retain = mmap_should_retain_alsa_during_sample_gap(true, Duration::from_millis(100));

        if !retain {
            accum.clear();
        }

        accum.append(&[17, 18]);

        assert_eq!(accum.peek_prefix(4), Some(&[15, 16, 17, 18][..]),);
    }

    #[test]
    fn stop_cancels_but_expired_gap_preserves_residual_pcm() {
        use super::MmapMusicProgress;
        let mut window = AudioByteWindow::with_capacity(16);
        window.append(&[21, 22, 23]);
        let mut music = MmapMusicProgress { received: 3, ..Default::default() };
        let mut context = None;
        assert!(!mmap_should_retain_alsa_during_sample_gap(true, Duration::from_secs(2)));
        assert_eq!(super::retire_mmap_output(&mut context, &mut music, false, &|| false), Ok(()));
        assert_eq!(window.peek_prefix(3), Some(&[21, 22, 23][..]));
        assert_eq!(music.check(&window, None, 1), Ok(()));
        music.reject_pending(&mut window, &mut None, 1).unwrap();
        assert_eq!((window.len(), music.rejected), (0, 3));
        window.append(&[24, 25]);
        assert_eq!(window.peek_prefix(2), Some(&[24, 25][..]));
    }

}

impl std::fmt::Debug for MmapSink {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "MmapSink(running={})", self.thread.is_some())
    }
}

/// Preallocated byte window for decoded PCM.
///
/// Unlike `Vec::drain(..period_bytes)`, this keeps a read offset and only
/// compacts when the stale prefix grows large enough to matter, removing the
/// per-period memmove from the mmap writer hot path.
#[derive(Debug)]
struct AudioByteWindow {
    buf: Vec<u8>,
    start: usize,
}

impl AudioByteWindow {
    fn with_capacity(capacity: usize) -> Self {
        let cap = capacity.max(1);
        let mut buf = Vec::with_capacity(cap);
        // Pre-fault all pages so that a subsequent mlockall(MCL_CURRENT) can
        // pin them.  Vec::with_capacity only reserves virtual address space;
        // the OS does not back the pages with physical memory until they are
        // first written.
        buf.resize(cap, 0u8);
        buf.clear(); // reset len to 0, capacity is preserved
        Self { buf, start: 0 }
    }

    fn clear(&mut self) {
        self.buf.clear();
        self.start = 0;
    }

    fn len(&self) -> usize {
        self.buf.len().saturating_sub(self.start)
    }

    fn append(&mut self, src: &[u8]) {
        if src.is_empty() {
            return;
        }
        self.make_room(src.len());
        self.buf.extend_from_slice(src);
    }

    fn peek_prefix(&self, len: usize) -> Option<&[u8]> {
        if self.len() < len {
            return None;
        }
        Some(&self.buf[self.start..self.start + len])
    }

    fn consume(&mut self, len: usize) {
        if len == 0 {
            return;
        }
        self.start = self.start.saturating_add(len).min(self.buf.len());
        if self.start >= self.buf.len() {
            self.clear();
            return;
        }

        // Compact only when the stale prefix is at least as large as the live
        // tail, or it has grown to a sizeable chunk.
        let live_len = self.buf.len() - self.start;
        if self.start >= live_len || self.start >= 65_536 {
            self.compact();
        }
    }

    fn make_room(&mut self, incoming_len: usize) {
        let free_tail = self.buf.capacity().saturating_sub(self.buf.len());
        if free_tail >= incoming_len {
            return;
        }

        self.compact();
        let free_tail = self.buf.capacity().saturating_sub(self.buf.len());
        if free_tail < incoming_len {
            self.buf.reserve(incoming_len - free_tail);
        }
    }

    fn compact(&mut self) {
        if self.start == 0 {
            return;
        }
        if self.start >= self.buf.len() {
            self.clear();
            return;
        }

        self.buf.copy_within(self.start.., 0);
        let live_len = self.buf.len() - self.start;
        self.buf.truncate(live_len);
        self.start = 0;
    }
}

const MMAP_FENCE_OPEN: u64 = 1;
const MMAP_FENCE_FLUSHING: u64 = 2;
const MMAP_FENCE_FLUSH_STOP: u64 = 3;
const MMAP_FENCE_CLOSED: u64 = 0;
const MMAP_FENCE_MASK: u64 = 3;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct MmapWriterResult {
    media: u64,
    word: u64,
    play: u64,
    outcome: Result<u64, i32>,
    completed_ns: u64,
}

struct CompletionMmapOwner {
    fence: Arc<MmapIntakeFence>,
    word: u64,
    play: u64,
    eos: gst::Seqnum,
    revision: u64,
}

impl CompletionMmapOwner {
    fn is_current(&self, fence: &Arc<MmapIntakeFence>, play: u64) -> bool {
        Arc::ptr_eq(&self.fence, fence) && self.play == play
            && fence.completion_stamp(self.word) == Some((self.eos, self.revision))
    }

    fn claim(&self, fence: &Arc<MmapIntakeFence>, play: u64) -> bool {
        if self.revision == 0 || !Arc::ptr_eq(&self.fence, fence) || self.play != play {
            return false;
        }
        let Ok(marker) = fence.pad_eos.lock() else { return false; };
        if *marker != Some((self.word, self.eos))
            || fence.pad_eos_revision.load(Ordering::Relaxed) != self.revision
            || fence.pad_segment.load(Ordering::Acquire) != self.word
        {
            return false;
        }
        // The marker lock excludes Segment and EOS replacement. The CAS
        // orders this grant against FlushStart, FlushStop and retirement.
        fence.word.compare_exchange(
            self.word, self.word, Ordering::AcqRel, Ordering::Acquire,
        ).is_ok()
    }
}

struct CompletionReceipt {
    id: u64,
    media: u64,
    mmap: Option<CompletionMmapOwner>,
    claimed_effects: u8,
}

impl CompletionReceipt {
    fn current_id(&self, media: u64, sink: Option<(&Arc<MmapIntakeFence>, u64)>) -> u64 {
        if self.media != media {
            return 0;
        }
        match (&self.mmap, sink) {
            (Some(owner), Some((fence, play))) if owner.is_current(fence, play) => self.id,
            (None, None) => self.id,
            _ => 0,
        }
    }

    fn claim(&mut self, id: u64, media: u64, sink: Option<(&Arc<MmapIntakeFence>, u64)>,
             effect: u32) -> bool {
        let Some(bit) = 1u8.checked_shl(effect) else { return false; };
        if id != self.id || media != self.media || self.claimed_effects & bit != 0 {
            return false;
        }
        let current = match (&self.mmap, sink) {
            (Some(owner), Some((fence, play))) => owner.claim(fence, play),
            (None, None) => true,
            _ => false,
        };
        if current {
            self.claimed_effects |= bit;
        }
        current
    }
}

#[derive(Default)]
struct CompletionDelivery {
    last_id: u64,
    receipt: Option<CompletionReceipt>,
}

impl std::fmt::Debug for CompletionDelivery {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CompletionDelivery")
            .field("last_id", &self.last_id)
            .field("receipt_id", &self.receipt.as_ref().map(|receipt| receipt.id))
            .finish()
    }
}

impl CompletionDelivery {
    fn invalidate(&mut self) {
        self.receipt = None;
    }

    fn publish(&mut self, media: u64, mmap: Option<CompletionMmapOwner>) {
        self.invalidate();
        if let Some(id) = self.last_id.checked_add(1) {
            self.last_id = id;
            self.receipt = Some(CompletionReceipt { id, media, mmap, claimed_effects: 0 });
        }
    }
}


// FD02: An attempt's fatal publication and successful terminal commitment
// must share one ordering point. Error observation must not remove the veto.
//
// Attempt ownership is supplied by the producer/lifecycle binding, not
// inferred by this arbiter from the currently observed media epoch.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum FatalAttemptPhase {
    Open,
    Fatal,
    Committed,
    Retired,
}

#[derive(Debug)]
struct FatalAttemptState {
    phase: FatalAttemptPhase,
    pending: std::collections::VecDeque<(c_int, String)>,
}

#[derive(Debug)]
struct FatalAttempt {
    notification_id: u64,
    state: Mutex<FatalAttemptState>,
}

static FD02_NEXT_NOTIFICATION_ATTEMPT: AtomicU64 =
    AtomicU64::new(1);

const FD02_FATAL_DIAGNOSTIC_LIMIT: usize = 64;

fn retain_fatal_diagnostic<T>(
    pending: &mut VecDeque<T>,
    diagnostic: T,
) {
    // Preserve the first applicable errors. Every bus publication
    // continues to retain its full text in the publication log.
    // Diagnostic capacity must never clear the fatal phase.
    if pending.len() < FD02_FATAL_DIAGNOSTIC_LIMIT {
        pending.push_back(diagnostic);
    } else {
        eprintln!(
            "[fd02] fatal-diagnostic retention limit reached; publication logged"
        );
    }
}

impl FatalAttempt {
    fn is_retired(&self) -> bool {
        self.state.lock().map(|state| {
            state.phase == FatalAttemptPhase::Retired
        }).unwrap_or(false)
    }

    fn is_committed(&self) -> bool {
        self.state.lock().map(|state| {
            state.phase == FatalAttemptPhase::Committed
        }).unwrap_or(false)
    }

    fn new() -> Self {
        Self {
            notification_id: FD02_NEXT_NOTIFICATION_ATTEMPT
                .fetch_update(
                    Ordering::Relaxed,
                    Ordering::Relaxed,
                    |value| value.checked_add(1),
                )
                .expect("native notification attempt identity exhausted"),
            state: Mutex::new(FatalAttemptState {
                phase: FatalAttemptPhase::Open,
                pending: std::collections::VecDeque::new(),
            }),
        }
    }

    // Called at the native publication boundary with originating ownership.
    fn publish_fatal(&self, diagnostic: String) -> bool {
        self.publish_classified_fatal(
            FD02_NOTIFY_FATAL, diagnostic,
        )
    }

    fn publish_unresolved(&self, diagnostic: String) -> bool {
        self.publish_classified_fatal(
            FD02_NOTIFY_UNRESOLVED, diagnostic,
        )
    }

    fn publish_classified_fatal(
        &self,
        provenance: c_int,
        diagnostic: String,
    ) -> bool {
        let Ok(mut state) = self.state.lock() else {
            return false;
        };

        match state.phase {
            FatalAttemptPhase::Open | FatalAttemptPhase::Fatal => {
                state.phase = FatalAttemptPhase::Fatal;
                retain_fatal_diagnostic(
                    &mut state.pending,
                    (provenance, diagnostic),
                );
                true
            }
            FatalAttemptPhase::Committed | FatalAttemptPhase::Retired => false,
        }
    }

    // Observation consumes the diagnostic, not the fatal eligibility veto.
    fn observe_classified_fatal(&self)
        -> Option<(c_int, String)>
    {
        let mut state = self.state.lock().ok()?;

        if state.phase != FatalAttemptPhase::Fatal {
            return None;
        }

        state.pending.pop_front()
    }

    #[cfg(test)]
    fn observe_fatal(&self) -> Option<String> {
        self.observe_classified_fatal()
            .map(|(_, text)| text)
    }

    // The supplied operation performs the existing native proof checks
    // and receipt commitment. No GStreamer state calls or application
    // callbacks may run while holding this arbitration lock.
    fn veto_without_diagnostic(&self) -> bool {
        let Ok(mut state) = self.state.lock() else {
            return false;
        };

        match state.phase {
            FatalAttemptPhase::Open | FatalAttemptPhase::Fatal => {
                state.phase = FatalAttemptPhase::Fatal;
                true
            }
            FatalAttemptPhase::Committed | FatalAttemptPhase::Retired => false,
        }
    }

    fn try_commit(&self, commit: impl FnOnce() -> bool) -> bool {
        let Ok(mut state) = self.state.lock() else {
            return false;
        };

        if state.phase != FatalAttemptPhase::Open {
            return false;
        }

        if !commit() {
            return false;
        }

        state.phase = FatalAttemptPhase::Committed;
        true
    }

    // An old publisher retains its original attempt object. Retirement
    // cannot make that publisher applicable to a successor.
    fn retire(&self) {
        if let Ok(mut state) = self.state.lock() {
            state.phase = FatalAttemptPhase::Retired;
            state.pending.clear();
        }
    }
}

#[cfg(test)]
mod fd02_terminal_tests {
    use super::*;

    #[test]
    fn mmap_worker_failure_vetoes_origin_before_observation() {
        let owner = Arc::new(FatalAttempt::new());
        let queue = Arc::new(Mutex::new(
            MmapThreadEvents::default(),
        ));

        publish_mmap_worker_failure(
            &queue, Some(&owner), 9, 17, "writer failed".into(),
        );

        assert!(!owner.try_commit(|| true));

        let (events, unavailable) =
            take_mmap_worker_notifications(
                &mut queue.lock().unwrap(),
                owner.notification_id,
                true,
            );

        assert_eq!(events, vec![(
            EVT_ERROR,
            "writer failed".into(),
            FD02_NOTIFY_FATAL,
            owner.notification_id,
        )]);

        assert!(!unavailable);
    }

    #[test]
    fn retired_mmap_failure_is_not_successor_fatal_diagnostic() {
        let old = Arc::new(FatalAttempt::new());
        let successor = Arc::new(FatalAttempt::new());
        let queue = Arc::new(Mutex::new(
            MmapThreadEvents::default(),
        ));

        old.retire();

        publish_mmap_worker_failure(
            &queue, Some(&old), 9, 17, "old failure".into(),
        );

        let (events, unavailable) =
            take_mmap_worker_notifications(
                &mut queue.lock().unwrap(),
                successor.notification_id,
                true,
            );

        assert_eq!(events, vec![(
            EVT_ERROR,
            "old failure".into(),
            FD02_NOTIFY_HISTORICAL,
            old.notification_id,
        )]);

        assert!(unavailable);

        // The source diagnostic itself has not vetoed the successor.
        // Engine separately fences the unavailable live output.
        assert!(successor.veto_without_diagnostic());
        assert!(!successor.try_commit(|| true));

        let (again, repeated) =
            take_mmap_worker_notifications(
                &mut queue.lock().unwrap(),
                successor.notification_id,
                true,
            );

        assert!(again.is_empty());
        assert!(!repeated);
    }

    #[test]
    fn unattributed_worker_failure_requires_independent_output_fence() {
        let owner = Arc::new(FatalAttempt::new());
        let queue = Arc::new(Mutex::new(
            MmapThreadEvents::default(),
        ));

        publish_mmap_worker_failure(
            &queue, None, 9, 17, "unattributed failure".into(),
        );

        let (events, unavailable) =
            take_mmap_worker_notifications(
                &mut queue.lock().unwrap(),
                owner.notification_id,
                false,
            );

        assert_eq!(events[0].2, FD02_NOTIFY_HISTORICAL);
        assert_eq!(events[0].3, 0);
        assert!(!unavailable);

        let (events, unavailable) =
            take_mmap_worker_notifications(
                &mut queue.lock().unwrap(),
                owner.notification_id,
                true,
            );

        assert!(events.is_empty());
        assert!(unavailable);
    }

    #[test]
    fn late_worker_failure_preserves_committed_terminal_authority() {
        let owner = Arc::new(FatalAttempt::new());
        let queue = Arc::new(Mutex::new(
            MmapThreadEvents::default(),
        ));

        assert!(owner.try_commit(|| true));

        publish_mmap_worker_failure(
            &queue, Some(&owner), 9, 17, "late failure".into(),
        );

        let (events, unavailable) =
            take_mmap_worker_notifications(
                &mut queue.lock().unwrap(),
                owner.notification_id,
                false,
            );

        assert_eq!(events[0].2, FD02_NOTIFY_HISTORICAL);
        assert!(!unavailable);
        assert!(!owner.veto_without_diagnostic());
    }


    #[test]
    fn notification_attempt_identity_is_nonzero_and_not_reused() {
        let first = FatalAttempt::new();
        let first_id = first.notification_id;

        assert_ne!(first_id, 0);

        first.retire();
        drop(first);

        let next = FatalAttempt::new();

        assert_ne!(next.notification_id, 0);
        assert_ne!(next.notification_id, first_id);
    }

    #[test]
    fn notification_provenance_separates_history_from_current_fatal() {
        let mut state = FatalBusState::new();

        // Text cannot confer native initialization authority.
        let historical =
            "audio-filter sync failed after set_uri: historical";

        state.inactive_errors.push_back(historical.into());

        let current = state.current.as_ref().unwrap().clone();

        assert!(current.publish_fatal("applicable failure".into()));

        let diagnostics = state.take_provenance_errors();

        assert_eq!(diagnostics, vec![
            (FD02_NOTIFY_HISTORICAL, 0, historical.into()),
            (
                FD02_NOTIFY_FATAL,
                current.notification_id,
                "applicable failure".into(),
            ),
        ]);

        assert!(state.take_provenance_errors().is_empty());
        assert!(!current.try_commit(|| true));
    }


    #[test]
    fn initialization_veto_blocks_receipt_without_duplicate_diagnostic() {
        let attempt = FatalAttempt::new();

        assert!(attempt.veto_without_diagnostic());

        assert!(attempt.observe_fatal().is_none());

        assert!(!attempt.try_commit(|| {
            panic!("failed initialization cannot commit a receipt")
        }));
    }

    #[test]
    fn initialization_veto_preserves_independently_committed_effects() {
        let attempt = FatalAttempt::new();

        assert!(attempt.try_commit(|| true));
        assert!(!attempt.veto_without_diagnostic());
    }

    #[test]
    fn initialization_veto_does_not_poison_independent_successor() {
        let failed = FatalAttempt::new();

        assert!(failed.veto_without_diagnostic());
        failed.retire();

        let successor = FatalAttempt::new();

        assert!(!failed.try_commit(|| true));
        assert!(successor.try_commit(|| true));
    }

    use std::sync::{Arc, Barrier};
    use std::thread;

    #[test]
    fn published_fatal_prevents_success_before_observation() {
        let attempt = FatalAttempt::new();

        assert!(attempt.publish_fatal("producer failure".into()));
        assert!(!attempt.try_commit(|| panic!("fatal must veto commit")));
        assert_eq!(
            attempt.observe_fatal().as_deref(),
            Some("producer failure"),
        );
    }

    #[test]
    fn observation_does_not_clear_fatal_veto() {
        let attempt = FatalAttempt::new();

        assert!(attempt.publish_fatal("HTTP failure".into()));
        assert_eq!(
            attempt.observe_fatal().as_deref(),
            Some("HTTP failure"),
        );
        assert_eq!(attempt.observe_fatal(), None);
        assert!(!attempt.try_commit(|| true));
    }

    #[test]
    fn applicable_fatal_diagnostics_remain_ordered() {
        let attempt = FatalAttempt::new();

        assert!(attempt.publish_fatal("first".into()));
        assert!(attempt.publish_fatal("second".into()));

        assert_eq!(attempt.observe_fatal().as_deref(), Some("first"));
        assert_eq!(attempt.observe_fatal().as_deref(), Some("second"));
        assert_eq!(attempt.observe_fatal(), None);
        assert!(!attempt.try_commit(|| true));
    }

    #[test]
    fn valid_commit_rejects_late_fatal_and_duplicate_success() {
        let attempt = FatalAttempt::new();

        assert!(attempt.try_commit(|| true));
        assert!(!attempt.publish_fatal("late failure".into()));
        assert_eq!(attempt.observe_fatal(), None);
        assert!(!attempt.try_commit(|| true));
    }

    #[test]
    fn failed_native_proof_does_not_commit() {
        let attempt = FatalAttempt::new();

        assert!(!attempt.try_commit(|| false));
        assert!(attempt.publish_fatal("applicable failure".into()));
        assert!(!attempt.try_commit(|| true));

        let clean = FatalAttempt::new();
        assert!(!clean.try_commit(|| false));
        assert!(clean.try_commit(|| true));
    }

    #[test]
    fn retired_publisher_cannot_contaminate_successor() {
        let retired = Arc::new(FatalAttempt::new());
        let publisher = Arc::clone(&retired);

        assert!(retired.publish_fatal("queued old failure".into()));
        retired.retire();

        let successor = FatalAttempt::new();

        assert!(!publisher.publish_fatal("late old failure".into()));
        assert_eq!(retired.observe_fatal(), None);
        assert!(!retired.try_commit(|| true));
        assert!(successor.try_commit(|| true));
    }

    #[test]
    fn concurrent_fatal_and_success_have_one_winner() {
        for _ in 0..32 {
            let attempt = Arc::new(FatalAttempt::new());
            let barrier = Arc::new(Barrier::new(3));

            let error_thread = {
                let attempt = Arc::clone(&attempt);
                let barrier = Arc::clone(&barrier);

                thread::spawn(move || {
                    barrier.wait();
                    attempt.publish_fatal("concurrent failure".into())
                })
            };

            let completion_thread = {
                let attempt = Arc::clone(&attempt);
                let barrier = Arc::clone(&barrier);

                thread::spawn(move || {
                    barrier.wait();
                    attempt.try_commit(|| true)
                })
            };

            barrier.wait();

            let fatal_won = error_thread.join().unwrap();
            let success_won = completion_thread.join().unwrap();

            assert_ne!(fatal_won, success_won);
            assert!(!attempt.try_commit(|| true));

            if fatal_won {
                assert_eq!(
                    attempt.observe_fatal().as_deref(),
                    Some("concurrent failure"),
                );
            } else {
                assert_eq!(attempt.observe_fatal(), None);
            }
        }
    }
}


// FD02: Producer membership is recorded at activation/setup, rather
// than inferred from the media epoch when an error is dequeued.
//
// Reused publishers are explicitly ambiguous. A conservative veto
// for an unresolved error is not authentication of its origin.
struct FatalProducerBinding {
    object: glib::WeakRef<gst::Object>,
    owner: Arc<FatalAttempt>,
    ambiguous: bool,
    detached: bool,
    confirmed_null: bool,
    seek_retired: bool,
    seek_prior_ambiguity: Option<bool>,
    seek_diagnostics: VecDeque<String>,
}

struct FatalBusState {
    current: Option<Arc<FatalAttempt>>,
    producers: Vec<FatalProducerBinding>,
    inactive_errors: VecDeque<String>,
    play_failed: bool,
    seek_previous: Option<Arc<FatalAttempt>>,
    eos_seqnum: Option<gst::Seqnum>,
    tentative_eos_seqnum: Option<gst::Seqnum>,
}

impl std::fmt::Debug for FatalBusState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>)
        -> std::fmt::Result {
        f.debug_struct("FatalBusState")
            .field("has_attempt", &self.current.is_some())
            .field("producer_count", &self.producers.len())
            .finish()
    }
}

impl FatalBusState {
    fn new() -> Self {
        Self {
            current: Some(Arc::new(FatalAttempt::new())),
            producers: Vec::new(),
            inactive_errors: VecDeque::new(),
            play_failed: false,
            seek_previous: None,
            eos_seqnum: None,
            tentative_eos_seqnum: None,
        }
    }

    fn ensure_attempt(&mut self) {
        if self.current.is_none() {
            self.producers.retain(|row| row.object.upgrade().is_some());
            self.current = Some(Arc::new(FatalAttempt::new()));
        }

        if let Some(owner) = self.current.as_ref() {
            for row in self.producers.iter_mut() {
                if row.confirmed_null && !row.detached
                    && row.owner.is_retired()
                {
                    row.owner = owner.clone();
                    row.ambiguous = false;
                    row.confirmed_null = false;
                }
            }
        }
    }

    fn mmap_interval_owner(
        &self,
        fence: &MmapIntakeFence,
        word: u64,
    ) -> Option<Arc<FatalAttempt>> {
        if word != 0
            && matches!(
                word & MMAP_FENCE_MASK,
                MMAP_FENCE_OPEN | MMAP_FENCE_FLUSH_STOP
            )
            && fence.word() == word
            && fence.retired_seek_generation.load(Ordering::Acquire)
                != (word & !MMAP_FENCE_MASK)
            && self.seek_previous.is_none()
            && self.tentative_eos_seqnum.is_none()
        {
            self.current.clone()
        } else {
            None
        }
    }

    fn needs_fresh_play(&self) -> bool {
        self.play_failed || self.current.as_ref()
            .is_some_and(|owner| owner.is_committed())
    }

    fn retire(&mut self) {
        if let Some(owner) = self.current.take() {
            owner.retire();
        }
        // Inactive unresolved errors are not silently discarded.
        self.play_failed = false;
        self.seek_previous = None;
        self.eos_seqnum = None;
        self.tentative_eos_seqnum = None;
        for row in self.producers.iter_mut() {
            row.confirmed_null = false;
            row.seek_prior_ambiguity = None;
            row.seek_diagnostics.clear();
        }
    }

    // Called only after the enclosing pipeline has completed NULL.
    // Query GStreamer outside the fatal-bus arbitration lock.
    fn confirm_null_producers(fatal: &Mutex<Self>) {
        let candidates = match fatal.lock() {
            Ok(state) => state.producers.iter()
                .filter(|row| row.owner.is_retired())
                .filter_map(|row| {
                    let object = row.object.upgrade()?;
                    Some((object, row.owner.clone()))
                })
                .collect::<Vec<_>>(),
            Err(_) => return,
        };

        for (object, owner) in candidates {
            let Ok(element) =
                object.clone().downcast::<gst::Element>()
            else {
                continue;
            };

            let (result, current, pending) =
                element.state(gst::ClockTime::ZERO);

            if !matches!(
                result, Ok(gst::StateChangeSuccess::Success)
            )
                || current != gst::State::Null
                || pending != gst::State::VoidPending
            {
                continue;
            }

            if let Ok(mut state) = fatal.lock() {
                if let Some(row) =
                    state.producers.iter_mut().find(|row| {
                        row.object.upgrade().as_ref() == Some(&object)
                            && Arc::ptr_eq(&row.owner, &owner)
                            && row.owner.is_retired()
                    })
                {
                    row.confirmed_null = true;
                }
            }
        }
    }

    fn register(&mut self, source: &gst::Object) {
        let Some(owner) = self.current.clone() else {
            return;
        };

        self.producers.retain(|row| row.object.upgrade().is_some());

        if let Some(row) = self.producers.iter_mut().find(|row| {
            row.object.upgrade().as_ref() == Some(source)
        }) {
            if !Arc::ptr_eq(&row.owner, &owner)
                || row.seek_retired
            {
                // Only an individually confirmed NULL retirement
                // can establish a clean activation of the same object.
                row.owner = owner;
                row.ambiguous = !row.confirmed_null;

                if row.detached {
                    row.seek_prior_ambiguity = None;
                    row.seek_diagnostics.clear();
                }
            }
            row.confirmed_null = false;
            row.seek_retired = false;
            row.detached = false;
            return;
        }

        self.producers.push(FatalProducerBinding {
            object: source.downgrade(),
            owner,
            ambiguous: false,
            detached: false,
            confirmed_null: false,
            seek_retired: false,
            seek_prior_ambiguity: None,
            seek_diagnostics: VecDeque::new(),
        });
    }

    fn detach(&mut self, source: &gst::Object) {
        if let Some(row) = self.producers.iter_mut().find(|row| {
            row.object.upgrade().as_ref() == Some(source)
        }) {
            row.detached = true;

            // A migrated producer detached during the transaction
            // is identifiable outgoing work, not successor work.
            if row.seek_prior_ambiguity.is_some() {
                if let Some(previous) = self.seek_previous.as_ref() {
                    row.owner = previous.clone();
                    row.ambiguous =
                        row.seek_prior_ambiguity.unwrap_or(true);
                    row.seek_diagnostics.clear();
                }
            }
        }
    }

    fn eos_owner(&self, seqnum: gst::Seqnum)
        -> Option<Arc<FatalAttempt>>
    {
        if let Some(tentative) = self.tentative_eos_seqnum {
            if seqnum == tentative {
                return self.current.clone();
            }

            if self.eos_seqnum.is_none()
                || self.eos_seqnum == Some(seqnum)
            {
                return self.seek_previous.clone();
            }

            return None;
        }

        if self.eos_seqnum.is_some()
            && self.eos_seqnum != Some(seqnum)
        {
            return None;
        }

        self.current.clone()
    }

    fn begin_seek(&mut self) -> Option<Arc<FatalAttempt>> {
        let previous = self.current.take();
        let successor = Arc::new(FatalAttempt::new());

        self.seek_previous = previous.clone();

        if let Some(previous) = previous.as_ref() {
            for row in self.producers.iter_mut() {
                if Arc::ptr_eq(&row.owner, previous) && !row.detached {
                    row.seek_prior_ambiguity = Some(row.ambiguous);
                    row.seek_diagnostics.clear();
                    row.owner = successor.clone();
                    // Same-object work spanning an in-place seek remains
                    // unresolved, not silently reassigned as owned.
                    row.ambiguous = true;
                }
            }
        }

        self.current = Some(successor);
        previous
    }

    fn finish_seek(
        &mut self,
        previous: Option<Arc<FatalAttempt>>,
        succeeded: bool,
    ) {
        self.seek_previous = None;
        let requested_seqnum = self.tentative_eos_seqnum.take();

        if succeeded {
            self.eos_seqnum = requested_seqnum;

            for row in self.producers.iter_mut() {
                if !row.detached
                    && row.seek_prior_ambiguity.is_some()
                    && !row.seek_diagnostics.is_empty()
                {
                    // The producer remained attached. Its tentative
                    // errors are unresolved, not authenticated.
                    if let Some(current) = self.current.as_ref() {
                        while let Some(text) =
                            row.seek_diagnostics.pop_front()
                        {
                            let _ = current.publish_unresolved(text);
                        }
                    }
                }

                if !row.detached
                    && row.seek_prior_ambiguity.is_none()
                {
                    if let Some(current) = self.current.as_ref() {
                        while let Some(text) =
                            row.seek_diagnostics.pop_front()
                        {
                            let _ = current.publish_unresolved(text);
                        }
                    }
                }

                // A newly registered producer that detached before
                // the successful seek resolved must not acquire
                // successor authority from its tentative owner.
                if row.detached
                    && self.current.as_ref().is_some_and(|owner| {
                        Arc::ptr_eq(&row.owner, owner)
                    })
                {
                    row.seek_retired = true;
                }

                row.seek_diagnostics.clear();
                row.seek_prior_ambiguity = None;
            }

            self.play_failed = false;

            if let Some(previous) = previous {
                previous.retire();
            }

            return;
        }

        let Some(previous) = previous else {
            self.retire();
            return;
        };

        let Some(attempted) = self.current.clone() else {
            self.current = Some(previous);
            return;
        };

        // No successful transport cut: restore the previous
        // attempt and preserve both sets of applicable diagnostics.
        let mut carry = VecDeque::new();

        if let Ok(mut new) = attempted.state.lock() {
            if let Ok(mut old) = previous.state.lock() {
                if new.phase == FatalAttemptPhase::Fatal {
                    if matches!(
                        old.phase,
                        FatalAttemptPhase::Open | FatalAttemptPhase::Fatal
                    ) {
                        old.phase = FatalAttemptPhase::Fatal;

                        while let Some(text) = new.pending.pop_front() {
                            // Failed seek: preserve the veto and
                            // diagnostic, but do not authenticate work
                            // from the rejected tentative attempt.
                            retain_fatal_diagnostic(
                                &mut old.pending,
                                (FD02_NOTIFY_UNRESOLVED, text.1),
                            );
                        }
                    } else {
                        // Do not undo a committed terminal effect.
                        // Retain diagnostics that arose during the
                        // rejected operation for explicit observation.
                        carry.append(&mut new.pending);
                    }
                }
            }
        }

        while let Some((_, text)) = carry.pop_front() {
            retain_fatal_diagnostic(&mut self.inactive_errors, text);
        }

        for row in self.producers.iter_mut() {
            if Arc::ptr_eq(&row.owner, &attempted) {
                if row.detached && row.seek_prior_ambiguity.is_none() {
                    row.seek_diagnostics.clear();
                    continue;
                }

                row.owner = previous.clone();

                // Existing membership is restored exactly.
                // Newly registered or reattached objects remain
                // conservative where provenance is unresolved.
                if row.seek_prior_ambiguity.is_some() {
                    row.seek_diagnostics.clear();
                }

                row.ambiguous =
                    row.seek_prior_ambiguity.take().unwrap_or(true);
            } else {
                row.seek_prior_ambiguity = None;
            }
        }

        for row in self.producers.iter_mut() {
            // A new, still-attached tentative producer may affect
            // the retained output after rejection. Preserve its
            // diagnostic conservatively, without recovery authority.
            if !row.detached {
                while let Some(text) =
                    row.seek_diagnostics.pop_front()
                {
                    let _ = previous.publish_unresolved(text);
                }
            } else {
                row.seek_diagnostics.clear();
            }
        }

        attempted.retire();
        self.current = Some(previous);
    }

    fn post(
        &mut self,
        source: Option<&gst::Object>,
        text: String,
    ) -> (&'static str, bool) {
        // During a tentative seek, preserve errors from existing
        // producers on the retained attempt. Only still-attached
        // producers can carry unresolved evidence into a successful
        // successor. Detachment discards that tentative copy.
        if let (Some(previous), Some(source)) =
            (self.seek_previous.as_ref(), source)
        {
            if let Some(row) = self.producers.iter_mut().find(|row| {
                row.object.upgrade().as_ref() == Some(source)
                    && row.seek_prior_ambiguity.is_some()
            }) {
                let veto = previous.publish_unresolved(text.clone());

                if row.detached {
                    return ("previous-detached", veto);
                }

                retain_fatal_diagnostic(
                    &mut row.seek_diagnostics, text,
                );

                return ("tentative-unresolved", veto);
            }

            // Newly installed work during a seek has no committed
            // transaction authority yet.
            if let Some(row) = self.producers.iter_mut().find(|row| {
                row.object.upgrade().as_ref() == Some(source)
                    && self.current.as_ref().is_some_and(|owner| {
                        Arc::ptr_eq(&row.owner, owner)
                    })
            }) {
                if row.detached {
                    return ("tentative-detached", false);
                }

                retain_fatal_diagnostic(
                    &mut row.seek_diagnostics, text,
                );

                return ("tentative-unresolved", true);
            }
        }

        let binding = source.and_then(|source| {
            self.producers.iter().find(|row| {
                row.object.upgrade().as_ref() == Some(source)
            })
        });

        if binding.is_some_and(|row| {
            row.detached && row.seek_retired
        }) {
            return ("retired", false);
        }

        let Some(current) = self.current.as_ref() else {
            if binding.is_some_and(|row| {
                row.detached && row.owner.is_retired()
            }) {
                return ("retired", false);
            }

            retain_fatal_diagnostic(&mut self.inactive_errors, text);
            return ("inactive-unresolved", false);
        };

        match binding {
            Some(row) if Arc::ptr_eq(&row.owner, current)
                && !row.ambiguous =>
            {
                ("registered", current.publish_fatal(text))
            }

            Some(row) if !Arc::ptr_eq(&row.owner, current)
                && row.detached =>
            {
                if row.owner.is_retired() {
                    ("retired", false)
                } else {
                    // A seek transaction is not yet committed.
                    // Keep an identifiable old producer on its old
                    // owner until the seek outcome is known.
                    ("previous-detached", row.owner.publish_fatal(text))
                }
            }

            _ => {
                // Preserve the actual error text and prevent an
                // unqualified successful terminal decision. This is
                // deliberately NOT an authenticated successor error.
                ("unresolved-veto", current.publish_unresolved(text))
            }
        }
    }

    fn take_provenance_errors(&mut self)
        -> Vec<(c_int, u64, String)>
    {
        let mut pending: Vec<(c_int, u64, String)> =
            self.inactive_errors.drain(..)
                .map(|text| (FD02_NOTIFY_HISTORICAL, 0, text))
                .collect();

        if let Some(current) = self.current.as_ref() {
            while let Some((provenance, text)) =
                current.observe_classified_fatal()
            {
                pending.push((
                    provenance,
                    current.notification_id,
                    text,
                ));
            }
        }

        pending
    }

    fn take_errors(&mut self) -> Vec<String> {
        self.take_provenance_errors().into_iter()
            .map(|(_, _, text)| text)
            .collect()
    }
}

fn reconcile_fd02_seek_stamps(
    pending: &mut VecDeque<(gst::Message, u64, Arc<FatalAttempt>)>,
    current: &Arc<FatalAttempt>,
    _attempted: &Arc<FatalAttempt>,
    _succeeded: bool,
) {
    // Publication already identifies the retained or tentative
    // segment. Never relabel a rejected seek's EOS as retained.
    pending.retain(|(_, _, owner)| Arc::ptr_eq(owner, current));
}

// The application-bus synchronous callback is the publication ordering
// point. No GStreamer state operation or application callback occurs
// while the fatal arbitration mutex is held.
fn publish_fatal_bus_message(
    fatal: &Mutex<FatalBusState>,
    msg: &gst::MessageRef,
) -> bool {
    let gst::MessageView::Error(err) = msg.view() else {
        return false;
    };

    let text = format!(
        "{} ({:?})",
        err.error(),
        err.debug().unwrap_or_else(|| "no-debug".into())
    );

    let (ownership, veto) = match fatal.lock() {
        Ok(mut state) => state.post(msg.src(), text.clone()),
        Err(_) => return false,
    };

    eprintln!(
        "[fd02] fatal-publication seq={:?} source={:?} ownership={} veto={} error={}",
        msg.seqnum(),
        msg.src().map(|source| source.name()),
        ownership,
        veto,
        text,
    );

    true
}


#[cfg(test)]
mod fd02_bus_integration_tests {
    use super::*;

    #[test]
    fn unresolved_fatal_retains_classification_and_veto() {
        let source = producer();
        let mut state = FatalBusState::new();

        state.register(&source);
        let previous = state.begin_seek();
        state.finish_seek(previous, true);

        assert_eq!(
            state.post(Some(&source), "ambiguous".into()),
            ("unresolved-veto", true),
        );

        let owner = state.current.clone().unwrap();

        assert_eq!(
            state.take_provenance_errors(),
            vec![(
                FD02_NOTIFY_UNRESOLVED,
                owner.notification_id,
                "ambiguous".into(),
            )],
        );

        assert!(!owner.try_commit(|| true));
    }

    #[test]
    fn registered_fatal_retains_authenticated_classification() {
        let source = producer();
        let mut state = FatalBusState::new();
        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "applicable".into()),
            ("registered", true),
        );

        let owner = state.current.clone().unwrap();

        assert_eq!(
            state.take_provenance_errors(),
            vec![(
                FD02_NOTIFY_FATAL,
                owner.notification_id,
                "applicable".into(),
            )],
        );
    }

    #[test]
    fn confirmed_null_same_object_registration_is_current() {
        let source = producer();
        let state = Mutex::new(FatalBusState::new());

        {
            let mut state = state.lock().unwrap();
            state.register(&source);
            state.detach(&source);
            state.retire();
        }

        FatalBusState::confirm_null_producers(&state);

        let mut state = state.lock().unwrap();
        assert!(state.producers[0].confirmed_null);

        state.ensure_attempt();
        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "new failure".into()),
            ("registered", true),
        );

        assert_eq!(
            state.take_provenance_errors()[0].0,
            FD02_NOTIFY_FATAL,
        );
    }

    #[test]
    fn non_null_retired_producer_has_no_reuse_authority() {
        let source = producer();
        let element =
            source.clone().downcast::<gst::Element>().unwrap();

        element.set_state(gst::State::Ready).unwrap();

        let state = Mutex::new(FatalBusState::new());

        {
            let mut state = state.lock().unwrap();
            state.register(&source);
            state.detach(&source);
            state.retire();
        }

        FatalBusState::confirm_null_producers(&state);

        {
            let mut state = state.lock().unwrap();
            assert!(!state.producers[0].confirmed_null);

            state.ensure_attempt();
            state.register(&source);

            assert_eq!(
                state.post(Some(&source), "unproved reuse".into()),
                ("unresolved-veto", true),
            );

            assert_eq!(
                state.take_provenance_errors()[0].0,
                FD02_NOTIFY_UNRESOLVED,
            );
        }

        element.set_state(gst::State::Null).unwrap();
    }

    #[test]
    fn tentative_attached_error_has_no_recovery_authority() {
        let source = producer();
        let mut state = FatalBusState::new();
        state.register(&source);

        let previous = state.begin_seek();

        state.post(Some(&source), "tentative".into());
        state.finish_seek(previous, true);

        let owner = state.current.clone().unwrap();

        assert_eq!(
            state.take_provenance_errors(),
            vec![(
                FD02_NOTIFY_UNRESOLVED,
                owner.notification_id,
                "tentative".into(),
            )],
        );

        assert!(!owner.try_commit(|| true));
    }

    #[test]
    fn newly_registered_detached_seek_producer_cannot_veto_successor() {
        let source = producer();
        let mut state = FatalBusState::new();

        let previous = state.begin_seek();
        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "tentative failure".into()),
            ("tentative-unresolved", true),
        );

        state.detach(&source);
        state.finish_seek(previous, true);

        assert_eq!(
            state.post(Some(&source), "late detached failure".into()),
            ("retired", false),
        );

        assert!(state.take_errors().is_empty());
        assert!(state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn retired_tentative_producer_reattachment_is_not_authenticated() {
        let source = producer();
        let mut state = FatalBusState::new();

        let previous = state.begin_seek();
        state.register(&source);
        state.detach(&source);
        state.finish_seek(previous, true);

        assert_eq!(
            state.post(Some(&source), "retired".into()),
            ("retired", false),
        );

        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "unproved reattachment".into()),
            ("unresolved-veto", true),
        );

        let owner = state.current.clone().unwrap();

        assert_eq!(
            state.take_provenance_errors(),
            vec![(
                FD02_NOTIFY_UNRESOLVED,
                owner.notification_id,
                "unproved reattachment".into(),
            )],
        );

        assert!(!owner.try_commit(|| true));
    }

    #[test]
    fn newly_registered_attached_seek_error_retains_veto() {
        let source = producer();
        let mut state = FatalBusState::new();

        let previous = state.begin_seek();
        state.register(&source);

        state.post(Some(&source), "tentative failure".into());
        state.finish_seek(previous, true);

        assert_eq!(
            state.take_provenance_errors()[0].0,
            FD02_NOTIFY_UNRESOLVED,
        );

        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }


    #[test]
    fn im7_native_post_seek_worker_requires_origin() {
        let mut state = FatalBusState::new();
        let fence = MmapIntakeFence::new();

        let previous = state.begin_seek();
        let original = previous.as_ref().unwrap().clone();

        fence.cut(MMAP_FENCE_FLUSHING, true);
        let word = fence.pad_flush_stop().unwrap();

        assert_eq!(word & MMAP_FENCE_MASK, MMAP_FENCE_FLUSH_STOP);
        assert!(state.mmap_interval_owner(&fence, word).is_none());

        state.finish_seek(previous, true);

        let owner = state.mmap_interval_owner(&fence, word)
            .expect("post-seek interval has no originating attempt");

        assert!(Arc::ptr_eq(
            &owner, state.current.as_ref().unwrap(),
        ));
        assert!(!Arc::ptr_eq(&owner, &original));

        assert!(owner.veto_without_diagnostic());
        assert!(!owner.try_commit(|| true));
    }

    #[test]
    fn im7_native_rejected_seek_detached_producer_is_retired() {
        let source = producer();
        let mut state = FatalBusState::new();

        let previous = state.begin_seek();
        let retained = previous.as_ref().unwrap().clone();

        state.register(&source);
        state.post(Some(&source), "tentative failure".into());
        state.detach(&source);

        state.finish_seek(previous, false);

        assert!(Arc::ptr_eq(
            &retained, state.current.as_ref().unwrap(),
        ));

        assert_eq!(
            state.post(Some(&source), "late detached failure".into()),
            ("retired", false),
            "rejected seek reassigned a detached tentative producer",
        );

        assert!(state.take_errors().is_empty());
        assert!(retained.try_commit(|| true));
    }

    #[test]
    fn im7_native_accepted_seek_cannot_reassign_outgoing_interval() {
        let mut state = FatalBusState::new();
        let fence = MmapIntakeFence::new();
        let outgoing_word = fence.word();

        let original = state.mmap_interval_owner(
            &fence, outgoing_word,
        ).unwrap();

        let previous = state.begin_seek();

        assert!(state.mmap_interval_owner(
            &fence, outgoing_word,
        ).is_none());

        fence.retire_seek_generation(outgoing_word);
        state.finish_seek(previous, true);

        assert!(original.is_retired());

        assert!(state.mmap_interval_owner(
            &fence, outgoing_word,
        ).is_none());

        fence.cut(MMAP_FENCE_FLUSHING, true);
        let incoming_word = fence.pad_flush_stop().unwrap();

        let incoming = state.mmap_interval_owner(
            &fence, incoming_word,
        ).unwrap();

        assert!(Arc::ptr_eq(
            &incoming, state.current.as_ref().unwrap(),
        ));

        assert!(!Arc::ptr_eq(&incoming, &original));
    }

    #[test]
    fn im7_native_rejected_seek_preserves_worker_owner() {
        let mut state = FatalBusState::new();
        let fence = MmapIntakeFence::new();
        let original = state.current.as_ref().unwrap().clone();

        let previous = state.begin_seek();

        fence.cut(MMAP_FENCE_FLUSHING, true);
        let word = fence.pad_flush_stop().unwrap();

        assert!(state.mmap_interval_owner(&fence, word).is_none());

        state.finish_seek(previous, false);

        let retained = state.mmap_interval_owner(
            &fence, word,
        ).unwrap();

        assert!(Arc::ptr_eq(&retained, &original));

        assert!(retained.veto_without_diagnostic());
        assert!(!original.try_commit(|| true));
    }

    #[test]
    fn im7_native_rejected_seek_reattachment_is_unresolved() {
        let source = producer();
        let mut state = FatalBusState::new();

        let previous = state.begin_seek();

        state.register(&source);
        state.detach(&source);

        state.finish_seek(previous, false);

        assert_eq!(
            state.post(Some(&source), "retired failure".into()),
            ("retired", false),
        );

        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "unproved reattachment".into()),
            ("unresolved-veto", true),
        );

        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    fn producer() -> gst::Object {
        gst::init().unwrap();

        gst::ElementFactory::make("fakesrc")
            .build().unwrap().upcast()
    }

    #[test]
    fn detached_producer_does_not_migrate_across_successful_seek() {
        let outgoing = producer();
        let live = producer();
        let mut state = FatalBusState::new();

        state.register(&outgoing);
        state.register(&live);
        state.detach(&outgoing);

        let previous = state.begin_seek();
        state.finish_seek(previous, true);

        assert_eq!(
            state.post(Some(&outgoing), "late detached failure".into()),
            ("retired", false),
        );

        assert!(state.take_errors().is_empty());
        assert!(state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn rejected_seek_restores_previous_attempt_and_membership() {
        let source = producer();
        let mut state = FatalBusState::new();
        state.register(&source);

        let owner = state.current.clone().unwrap();

        let previous = state.begin_seek();
        state.finish_seek(previous, false);

        assert!(Arc::ptr_eq(
            state.current.as_ref().unwrap(), &owner,
        ));

        assert_eq!(
            state.post(Some(&source), "current error".into()),
            ("registered", true),
        );

        assert_eq!(state.take_errors(), vec!["current error"]);
        assert!(!owner.try_commit(|| true));
    }

    #[test]
    fn rejected_seek_preserves_old_and_during_seek_fatals() {
        let detached = producer();
        let live = producer();
        let mut state = FatalBusState::new();

        state.register(&detached);
        state.register(&live);
        state.detach(&detached);

        assert_eq!(
            state.post(Some(&live), "first".into()),
            ("registered", true),
        );

        let previous = state.begin_seek();

        assert_eq!(
            state.post(Some(&detached), "second".into()),
            ("previous-detached", true),
        );

        assert_eq!(
            state.post(Some(&live), "third".into()),
            ("tentative-unresolved", true),
        );

        state.finish_seek(previous, false);

        assert_eq!(
            state.take_errors(),
            vec!["first", "second", "third"],
        );

        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn rejected_seek_preserves_queued_eos_identity() {
        gst::init().unwrap();

        let mut state = FatalBusState::new();
        let owner = state.current.clone().unwrap();

        let old_eos = gst::message::Eos::builder().build();
        let during_eos = gst::message::Eos::builder().build();

        let mut pending = VecDeque::new();

        pending.push_back((old_eos.clone(), 9, owner.clone()));

        let previous = state.begin_seek();
        let attempted = state.current.clone().unwrap();

        let requested = gst::Seqnum::next();
        state.tentative_eos_seqnum = Some(requested);

        let during_owner =
            state.eos_owner(during_eos.seqnum()).unwrap();

        assert!(Arc::ptr_eq(&during_owner, &owner));

        pending.push_back((
            during_eos.clone(), 9, during_owner,
        ));

        let rejected_eos =
            gst::message::Eos::builder()
                .seqnum(requested).build();

        let rejected_owner =
            state.eos_owner(requested).unwrap();

        assert!(Arc::ptr_eq(&rejected_owner, &attempted));

        pending.push_back((
            rejected_eos, 9, rejected_owner,
        ));

        state.finish_seek(previous, false);

        reconcile_fd02_seek_stamps(
            &mut pending,
            state.current.as_ref().unwrap(),
            &attempted,
            false,
        );

        assert_eq!(pending.len(), 2);

        assert_eq!(pending[0].0.as_ptr(), old_eos.as_ptr());
        assert_eq!(pending[1].0.as_ptr(), during_eos.as_ptr());

        assert!(pending.iter().all(|(_, epoch, stamp)| {
            *epoch == 9 && Arc::ptr_eq(stamp, &owner)
        }));
    }

    #[test]
    fn successful_seek_discards_previous_terminal_stamps() {
        gst::init().unwrap();

        let mut state = FatalBusState::new();
        let owner = state.current.clone().unwrap();

        let mut pending = VecDeque::new();

        pending.push_back((
            gst::message::Eos::builder().build(),
            9,
            owner,
        ));

        let previous = state.begin_seek();
        let attempted = state.current.clone().unwrap();

        let requested = gst::Seqnum::next();
        state.tentative_eos_seqnum = Some(requested);

        let stale_eos = gst::message::Eos::builder().build();
        let stale_owner =
            state.eos_owner(stale_eos.seqnum()).unwrap();

        assert!(Arc::ptr_eq(
            &stale_owner, previous.as_ref().unwrap(),
        ));

        pending.push_back((stale_eos, 9, stale_owner));

        let new_eos =
            gst::message::Eos::builder()
                .seqnum(requested).build();

        let new_owner =
            state.eos_owner(new_eos.seqnum()).unwrap();

        assert!(Arc::ptr_eq(&new_owner, &attempted));

        pending.push_back((new_eos.clone(), 9, new_owner));

        state.finish_seek(previous, true);

        reconcile_fd02_seek_stamps(
            &mut pending,
            state.current.as_ref().unwrap(),
            &attempted,
            true,
        );

        assert_eq!(pending.len(), 1);
        assert_eq!(pending[0].0.as_ptr(), new_eos.as_ptr());
        assert!(Arc::ptr_eq(&pending[0].2, &attempted));

        // Late EOS from a different sequence cannot authenticate
        // the successfully installed seek segment.
        assert!(state.eos_owner(gst::Seqnum::next()).is_none());

        assert!(Arc::ptr_eq(
            &state.eos_owner(requested).unwrap(), &attempted,
        ));
    }

    #[test]
    fn detached_during_seek_retires_tentative_error_copy() {
        let outgoing = producer();
        let live = producer();

        let mut state = FatalBusState::new();

        state.register(&outgoing);
        state.register(&live);

        let previous = state.begin_seek();

        assert_eq!(
            state.post(Some(&outgoing), "before detach".into()),
            ("tentative-unresolved", true),
        );

        state.detach(&outgoing);

        assert_eq!(
            state.post(Some(&outgoing), "after detach".into()),
            ("previous-detached", true),
        );

        state.finish_seek(previous, true);

        assert_eq!(
            state.post(Some(&outgoing), "late error".into()),
            ("retired", false),
        );

        assert!(state.take_errors().is_empty());
        assert!(state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn rejected_seek_retains_detached_during_seek_fatal() {
        let outgoing = producer();
        let mut state = FatalBusState::new();

        state.register(&outgoing);

        let previous = state.begin_seek();

        assert_eq!(
            state.post(Some(&outgoing), "before detach".into()),
            ("tentative-unresolved", true),
        );

        state.detach(&outgoing);
        state.finish_seek(previous, false);

        assert_eq!(state.take_errors(), vec!["before detach"]);
        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn attached_tentative_failure_retains_conservative_veto() {
        let live = producer();
        let mut state = FatalBusState::new();

        state.register(&live);

        let previous = state.begin_seek();

        assert_eq!(
            state.post(Some(&live), "unresolved failure".into()),
            ("tentative-unresolved", true),
        );

        state.finish_seek(previous, true);

        assert_eq!(state.take_errors(), vec!["unresolved failure"]);
        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn inactive_errors_survive_repeated_retirement_and_rearm() {
        let mut state = FatalBusState::new();

        state.retire();

        assert_eq!(
            state.post(None, "inactive one".into()),
            ("inactive-unresolved", false),
        );

        state.retire();

        assert_eq!(
            state.post(None, "inactive two".into()),
            ("inactive-unresolved", false),
        );

        state.ensure_attempt();

        assert_eq!(
            state.take_errors(),
            vec!["inactive one", "inactive two"],
        );

        assert!(state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn diagnostic_capacity_does_not_clear_terminal_veto() {
        let mut state = FatalBusState::new();
        let owner = state.current.clone().unwrap();

        for number in 0..(FD02_FATAL_DIAGNOSTIC_LIMIT + 8) {
            assert!(owner.publish_fatal(format!("error {number}")));
        }

        let observed = state.take_errors();

        assert_eq!(observed.len(), FD02_FATAL_DIAGNOSTIC_LIMIT);
        assert_eq!(observed[0], "error 0");
        assert!(!owner.try_commit(|| true));

        state.retire();

        for number in 0..(FD02_FATAL_DIAGNOSTIC_LIMIT + 8) {
            state.post(None, format!("inactive {number}"));
        }

        state.ensure_attempt();

        assert_eq!(
            state.take_errors().len(),
            FD02_FATAL_DIAGNOSTIC_LIMIT,
        );
    }

    #[test]
    fn fresh_play_distinguishes_initialization_from_terminal_retry() {
        let mut state = FatalBusState::new();

        assert!(!state.needs_fresh_play());

        let initialization = state.current.clone().unwrap();

        assert!(initialization.publish_fatal("initialization error".into()));

        // First Play must not erase an initialization failure.
        assert!(!state.needs_fresh_play());
        assert!(!initialization.try_commit(|| true));

        state.play_failed = true;

        assert!(state.needs_fresh_play());

        assert_eq!(
            state.take_errors(), vec!["initialization error"],
        );

        state.retire();
        state.ensure_attempt();

        let clean = state.current.clone().unwrap();

        assert!(!Arc::ptr_eq(&clean, &initialization));
        assert!(!state.needs_fresh_play());
        assert!(clean.try_commit(|| true));
        assert!(state.needs_fresh_play());
    }

    #[test]
    fn registered_publication_veto_survives_observation() {
        let source = producer();
        let mut state = FatalBusState::new();
        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "HTTP failure".into()),
            ("registered", true),
        );

        assert_eq!(state.take_errors(), vec!["HTTP failure"]);

        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn detached_retired_publisher_cannot_veto_successor() {
        let outgoing = producer();
        let successor = producer();

        let mut state = FatalBusState::new();
        state.register(&outgoing);
        state.detach(&outgoing);
        state.retire();
        state.ensure_attempt();
        state.register(&successor);

        assert_eq!(
            state.post(Some(&outgoing), "late outgoing error".into()),
            ("retired", false),
        );

        assert!(state.take_errors().is_empty());

        assert!(state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn reused_producer_after_seek_is_explicitly_unresolved() {
        let source = producer();
        let mut state = FatalBusState::new();

        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "old error".into()),
            ("registered", true),
        );

        let previous = state.begin_seek();
        state.finish_seek(previous, true);

        assert!(state.take_errors().is_empty());

        assert_eq!(
            state.post(Some(&source), "ambiguous error".into()),
            ("unresolved-veto", true),
        );

        assert_eq!(state.take_errors(), vec!["ambiguous error"]);

        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn failed_seek_preserves_preexisting_fatal_veto() {
        let source = producer();
        let mut state = FatalBusState::new();
        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "previous failure".into()),
            ("registered", true),
        );

        let previous = state.begin_seek();
        state.finish_seek(previous, false);

        assert_eq!(state.take_errors(), vec!["previous failure"]);
        assert!(!state.current.as_ref().unwrap().try_commit(|| true));
    }

    #[test]
    fn reused_object_after_rebind_is_not_falsely_authenticated() {
        let source = producer();
        let mut state = FatalBusState::new();

        state.register(&source);
        state.detach(&source);
        state.retire();
        state.ensure_attempt();
        state.register(&source);

        assert_eq!(
            state.post(Some(&source), "shared publisher error".into()),
            ("unresolved-veto", true),
        );

        assert_eq!(
            state.take_errors(),
            vec!["shared publisher error"],
        );
    }

    #[test]
    fn actual_bus_publication_precedes_dequeue_and_vetoes_receipt() {
        let source = producer();
        let state = Arc::new(Mutex::new(FatalBusState::new()));

        state.lock().unwrap().register(&source);

        let bus = gst::Bus::new();
        let publication = state.clone();

        bus.set_sync_handler(move |_bus, msg| {
            if publish_fatal_bus_message(&publication, msg) {
                gst::BusSyncReply::Drop
            } else {
                gst::BusSyncReply::Pass
            }
        });

        let message = gst::message::Error::builder(
            gst::ResourceError::Read,
            "FD02 injected bus failure",
        ).src(&source).build();

        let _ = bus.post(message);

        let attempt = state.lock().unwrap().current.clone().unwrap();
        let mut delivery = CompletionDelivery::default();

        // Deliberately do not observe the pending error first.
        assert!(!attempt.try_commit(|| {
            delivery.publish(9, None);
            true
        }));

        assert!(delivery.receipt.is_none());

        assert!(bus.timed_pop(
            gst::ClockTime::from_mseconds(0)
        ).is_none());

        let observed = state.lock().unwrap().take_errors();

        assert_eq!(observed.len(), 1);
        assert!(observed[0].contains("FD02 injected bus failure"));
    }

    #[test]
    fn committed_receipt_survives_late_publication() {
        let source = producer();
        let mut state = FatalBusState::new();

        state.register(&source);

        let attempt = state.current.clone().unwrap();
        let mut delivery = CompletionDelivery::default();

        assert!(attempt.try_commit(|| {
            delivery.publish(9, None);
            true
        }));

        let id = delivery.receipt.as_ref().unwrap().id;

        assert_eq!(
            state.post(Some(&source), "late error".into()),
            ("registered", false),
        );

        assert!(state.take_errors().is_empty());
        assert!(delivery.receipt.as_mut().unwrap().claim(
            id, 9, None, 0,
        ));
    }
}

struct MmapIntakeFence {
    word: AtomicU64,
    retired_seek_generation: AtomicU64,
    pad_segment: AtomicU64,
    pad_eos: Mutex<Option<(u64, gst::Seqnum)>>,
    // Accessed under pad_eos. Zero permanently disables application claims.
    pad_eos_revision: AtomicU64,
    published_word: AtomicU64,
    writer_result: Mutex<Option<MmapWriterResult>>,
}

impl MmapIntakeFence {
    fn new() -> Self {
        Self {
            word: AtomicU64::new(4 | MMAP_FENCE_OPEN),
            retired_seek_generation: AtomicU64::new(0),
            pad_segment: AtomicU64::new(0),
            pad_eos: Mutex::new(None),
            pad_eos_revision: AtomicU64::new(1),
            published_word: AtomicU64::new(0),
            writer_result: Mutex::new(None),
        }
    }

    fn word(&self) -> u64 {
        self.word.load(Ordering::Acquire)
    }

    fn retire_seek_generation(&self, word: u64) {
        self.retired_seek_generation.store(
            word & !MMAP_FENCE_MASK,
            Ordering::Release,
        );
    }

    fn receipt(&self, word: u64) -> Option<gst::Seqnum> {
        if word == 0 || self.word() != word || self.pad_segment.load(Ordering::Acquire) != word {
            return None;
        }
        (*self.pad_eos.lock().ok()?).filter(|(owner, _)| *owner == word).map(|(_, seq)| seq)
    }

    fn completion_stamp(&self, word: u64) -> Option<(gst::Seqnum, u64)> {
        let marker = self.pad_eos.lock().ok()?;
        let revision = self.pad_eos_revision.load(Ordering::Relaxed);
        if word == 0 || revision == 0 || self.pad_segment.load(Ordering::Acquire) != word
            || self.word() != word
        {
            return None;
        }
        (*marker).filter(|(owner, _)| *owner == word).map(|(_, seq)| (seq, revision))
    }

    fn advance_pad_eos_revision(&self) {
        let revision = self.pad_eos_revision.load(Ordering::Relaxed);
        if revision != 0 {
            self.pad_eos_revision.store(revision.checked_add(1).unwrap_or(0), Ordering::Relaxed);
        }
    }

    fn record_pad_segment(&self, word: u64) {
        // Preserve the PCM segment stamp even if application ownership fails closed.
        let marker = self.pad_eos.lock();
        self.pad_segment.store(word, Ordering::Release);
        if let Ok(mut marker) = marker {
            *marker = None;
            self.advance_pad_eos_revision();
        }
    }

    fn record_pad_eos(&self, word: u64, seq: gst::Seqnum) {
        if let Ok(mut marker) = self.pad_eos.lock() {
            let next = Some((word, seq));
            if *marker != next {
                *marker = next;
                self.advance_pad_eos_revision();
            }
        }
    }

    fn take_result(&self, media: u64, word: u64, play: u64) -> Option<MmapWriterResult> {
        let mut result = self.writer_result.lock().ok()?;
        result.take().filter(|item| item.media == media && item.play == play && item.word == word
            && self.receipt(item.word).is_some())
    }

    fn claim_success(&self, word: u64, eos: gst::Seqnum, revision: u64) -> bool {
        // Preserve the existing fence CAS and additionally recheck the
        // exact endpoint marker while the fatal decision is serialized.
        let Ok(marker) = self.pad_eos.lock() else { return false; };

        if revision == 0
            || *marker != Some((word, eos))
            || self.pad_eos_revision.load(Ordering::Relaxed) != revision
            || self.pad_segment.load(Ordering::Acquire) != word
            || self.published_word.load(Ordering::Acquire) == word
            || self.word.compare_exchange(word, word, Ordering::AcqRel, Ordering::Acquire).is_err()
        {
            return false;
        }

        self.published_word.store(word, Ordering::Release);
        true
    }

    fn cut(&self, phase: u64, from_live: bool) {
        let _ = self.word.fetch_update(Ordering::AcqRel, Ordering::Acquire, |word| {
            if word == 0 || from_live && word & MMAP_FENCE_MASK == MMAP_FENCE_CLOSED {
                return None;
            }
            Some((word & !MMAP_FENCE_MASK).checked_add(4).map_or(0, |base| base | phase))
        });
    }

    fn pad_flush_stop(&self) -> Option<u64> {
        let old = self.word();
        match old & MMAP_FENCE_MASK {
            MMAP_FENCE_FLUSHING => {
                let next = (old & !MMAP_FENCE_MASK) | MMAP_FENCE_FLUSH_STOP;
                self.word.compare_exchange(old, next, Ordering::AcqRel, Ordering::Acquire)
                    .ok().map(|_| next)
            }
            MMAP_FENCE_CLOSED => None,
            _ => {
                // Even an unmatched stop can clear the native queue.
                self.cut(MMAP_FENCE_FLUSHING, true);
                None
            }
        }
    }

}

#[derive(Default)]
struct MmapIntakeOrder {
    stop: Option<u64>,
    armed: Option<u64>,
}

impl MmapIntakeOrder {
    fn event(&mut self, current: u64, stamp: u64, is_stop: bool) {
        if stamp != current {
            return;
        }
        match (current & MMAP_FENCE_MASK, is_stop) {
            (MMAP_FENCE_FLUSH_STOP, true) => self.stop = Some(current),
            (MMAP_FENCE_OPEN, false) => self.armed = Some(current),
            (MMAP_FENCE_FLUSH_STOP, false) if self.stop == Some(current) => {
                self.armed = Some(current);
            }
            _ => {}
        }
    }

    fn allows(&self, entered: u64, current: u64) -> bool {
        entered == current && self.armed == Some(current)
    }
}

enum MmapPulled {
    Empty,
    Event,
    Stale(gst::Sample),
    Sample(gst::Sample),
}

struct MmapOrderedIntake {
    signal: glib::subclass::SignalId,
    boxed: glib::Type,
    fence: Arc<MmapIntakeFence>,
    order: MmapIntakeOrder,
}

impl MmapOrderedIntake {
    fn new(sink: &gst::Element) -> Result<Self, String> {
        let signal = glib::subclass::SignalId::lookup("try-pull-object", sink.type_())
            .ok_or("mmap appsink has no try-pull-object action")?;
        let boxed = glib::Type::from_name("GstMiniObject")
            .ok_or("mmap appsink has no GstMiniObject type")?;
        let query = signal.query();
        if query.return_type().type_() != boxed || query.n_params() != 1
            || query.param_types()[0].type_() != glib::Type::U64
        {
            return Err("mmap appsink unexpected try-pull-object signature".into());
        }

        let fence = Arc::new(MmapIntakeFence::new());
        let observe = fence.clone();
        sink.static_pad("sink").ok_or("mmap appsink missing sink pad")?
            .add_probe(gst::PadProbeType::EVENT_DOWNSTREAM | gst::PadProbeType::EVENT_FLUSH,
                move |_, info| {
                    if let Some(event) = info.event_mut() {
                        let stamp = match event.type_() {
                            gst::EventType::FlushStart => {
                                observe.cut(MMAP_FENCE_FLUSHING, true);
                                None
                            }
                            gst::EventType::FlushStop => observe.pad_flush_stop(),
                            gst::EventType::Segment => {
                                let word = observe.word();
                                if matches!(word & MMAP_FENCE_MASK,
                                    MMAP_FENCE_OPEN | MMAP_FENCE_FLUSH_STOP)
                                {
                                    if matches!(event.view(), gst::EventView::Segment(segment)
                                        if segment.segment().format() == gst::Format::Time)
                                    {
                                        observe.record_pad_segment(word);
                                    }
                                    Some(word)
                                } else {
                                    None
                                }
                            }
                            gst::EventType::Eos => {
                                let word = observe.word();
                                if word != 0 && observe.pad_segment.load(Ordering::Acquire) == word {
                                    observe.record_pad_eos(word, event.seqnum());
                                }
                                None
                            }
                            _ => None,
                        };
                        if let Some(word) = stamp {
                            *event = mmap_stamp_event(event, word);
                        }
                    }
                    gst::PadProbeReturn::Ok
                })
            .ok_or("mmap appsink intake probe registration failed")?;
        Ok(Self { signal, boxed, fence, order: MmapIntakeOrder::default() })
    }

    fn pull(&mut self, sink: &gst::Element, entered: u64) -> Result<MmapPulled, &'static str> {
        use glib::translate::ToGlibPtr;
        let value = sink.emit_with_values(self.signal, &[100_000_000u64.to_value()])
            .filter(|value| value.type_() == self.boxed)
            .ok_or("invalid try-pull-object return value")?;
        let raw = unsafe { glib::gobject_ffi::g_value_dup_boxed(value.to_glib_none().0) };
        if raw.is_null() {
            return Ok(MmapPulled::Empty);
        }
        // GstMiniObject boxed copy returns one owned ref to the same object.
        let object = unsafe { gst::MiniObject::from_glib_full(raw.cast()) };
        self.order.classify(object, entered, self.fence.word())
    }
}

impl MmapIntakeOrder {
    fn classify(&mut self, object: gst::MiniObject, entered: u64, current: u64)
        -> Result<MmapPulled, &'static str>
    {
        match object.downcast::<gst::Event>() {
            Ok(event) => {
                let kind = event.type_();
                if matches!(kind, gst::EventType::FlushStop | gst::EventType::Segment) {
                    let Some(stamp) = mmap_read_event_stamp(&event) else {
                        if entered != current || !matches!(current & MMAP_FENCE_MASK,
                            MMAP_FENCE_OPEN | MMAP_FENCE_FLUSH_STOP)
                        {
                            return Ok(MmapPulled::Event);
                        }
                        return Err("unstamped mmap boundary");
                    };
                    if stamp == current {
                        if let gst::EventView::Segment(segment) = event.view() {
                            if segment.segment().format() != gst::Format::Time {
                                return Err("non-TIME mmap segment");
                            }
                        }
                    }
                    self.event(current, stamp, kind == gst::EventType::FlushStop);
                }
                Ok(MmapPulled::Event)
            }
            Err(object) => {
                let sample = object.downcast::<gst::Sample>()
                    .map_err(|_| "unexpected mmap intake object type")?;
                if self.allows(entered, current) {
                    Ok(MmapPulled::Sample(sample))
                } else {
                    Ok(MmapPulled::Stale(sample))
                }
            }
        }
    }
}

fn mmap_stamp_quark() -> glib::Quark {
    glib::Quark::from_str("srova-mmap-appsink-intake-fence")
}

fn mmap_stamp_event(event: &gst::Event, word: u64) -> gst::Event {
    use glib::translate::IntoGlib;
    unsafe extern "C" fn free_stamp(raw: *mut c_void) {
        unsafe { drop(Box::from_raw(raw.cast::<u64>())) };
    }
    // One private stamp per native queued event, released by that event.
    // Copy before stamping so another delivery cannot overwrite this stamp.
    let copy = event.copy();
    let data = Box::into_raw(Box::new(word)).cast();
    unsafe {
        gst::ffi::gst_mini_object_set_qdata(
            copy.as_mut_ptr().cast(), mmap_stamp_quark().into_glib(), data, Some(free_stamp),
        );
    }
    copy
}

fn mmap_read_event_stamp(event: &gst::Event) -> Option<u64> {
    use glib::translate::IntoGlib;
    let raw = unsafe {
        gst::ffi::gst_mini_object_get_qdata(event.as_mut_ptr().cast(), mmap_stamp_quark().into_glib())
    };
    // The event is still referenced. This private key is never overwritten.
    unsafe { raw.cast::<u64>().as_ref().copied() }
}

struct MmapHeldSample {
    sample: gst::Sample,
    rate: u32,
    bytes: usize,
    cursor: usize,
}

impl MmapHeldSample {
    fn new(sample: gst::Sample, format: MmapAudioFormat) -> Result<Self, i32> {
        let caps = sample.caps().filter(|caps| caps.is_fixed()).ok_or(-libc::EINVAL)?;
        let caps = caps.structure(0).ok_or(-libc::EINVAL)?;
        let rate = caps.get::<i32>("rate").ok().filter(|rate| *rate > 0).ok_or(-libc::EINVAL)?;
        if caps.name() != "audio/x-raw" || caps.get::<i32>("channels").ok() != Some(2)
            || caps.get::<&str>("layout").ok() != Some("interleaved")
            || caps.get::<&str>("format").ok() != Some(format.gst_format)
        {
            return Err(-libc::EINVAL);
        }
        let bytes = sample.buffer().ok_or(-libc::EINVAL)?.size();
        if format.frame_bytes == 0 || bytes % format.frame_bytes != 0 {
            return Err(-libc::EINVAL);
        }
        Ok(Self { sample, rate: rate as u32, bytes, cursor: 0 })
    }

    fn stage(&mut self, window: &mut AudioByteWindow, width: usize) -> Result<bool, i32> {
        let buffer = self.sample.buffer().ok_or(-libc::EINVAL)?;
        let mapped = buffer.map_readable().map_err(|_| -libc::EIO)?;
        if mapped.size() != self.bytes {
            return Err(-libc::EPROTO);
        }
        self.cursor = stage_mmap_cursor(window, width, mapped.as_slice(), self.cursor)?;
        Ok(self.cursor == self.bytes)
    }
}

fn mmap_count_frames(bytes: usize, width: usize) -> Result<u64, i32> {
    let frames = rem2n10k_tail_frame_count(bytes, width).ok_or(-libc::EPROTO)?;
    u64::try_from(frames).map_err(|_| -libc::EPROTO)
}

fn mmap_attributable_bytes(sample: &gst::Sample, format: MmapAudioFormat) -> Option<usize> {
    let caps = sample.caps()?.structure(0)?;
    if format.frame_bytes == 0 || caps.name() != "audio/x-raw"
        || caps.get::<i32>("channels").ok() != Some(2)
        || caps.get::<&str>("layout").ok() != Some("interleaved")
        || caps.get::<&str>("format").ok() != Some(format.gst_format)
    {
        return None;
    }
    Some(sample.buffer()?.size())
}

#[derive(Debug, Default)]
struct MmapMusicProgress {
    received: u64,
    submitted: u64,
    rejected: u64,
    exposed: bool,
    uncertain: bool,
}

impl MmapMusicProgress {
    fn pending(window: &AudioByteWindow, held: Option<&MmapHeldSample>, width: usize)
        -> Result<u64, i32>
    {
        let window = mmap_count_frames(window.len(), width)?;
        let held = match held {
            Some(sample) => {
                if mmap_count_frames(sample.cursor, width).is_err() {
                    return Err(-libc::EPROTO);
                }
                mmap_count_frames(sample.bytes.checked_sub(sample.cursor).ok_or(-libc::EPROTO)?, width)?
            }
            None => 0,
        };
        window.checked_add(held).ok_or(-libc::EPROTO)
    }

    fn check(&self, window: &AudioByteWindow, held: Option<&MmapHeldSample>, width: usize)
        -> Result<(), i32>
    {
        let pending = Self::pending(window, held, width)?;
        if self.submitted.checked_add(self.rejected).and_then(|n| n.checked_add(pending))
            != Some(self.received)
        {
            return Err(-libc::EPROTO);
        }
        Ok(())
    }

    fn admit(&mut self, incoming: MmapHeldSample, window: &AudioByteWindow,
        held: &mut Option<MmapHeldSample>, width: usize,
    ) -> Result<(), i32> {
        self.check(window, held.as_ref(), width)?;
        if held.is_some() || incoming.cursor != 0 {
            return Err(-libc::EPROTO);
        }
        self.received = self.received.checked_add(mmap_count_frames(incoming.bytes, width)?)
            .ok_or(-libc::EPROTO)?;
        *held = Some(incoming);
        self.check(window, held.as_ref(), width)
    }

    fn reject_arrival(&mut self, frames: u64, window: &AudioByteWindow,
        held: Option<&MmapHeldSample>, width: usize,
    ) -> Result<(), i32> {
        self.check(window, held, width)?;
        let received = self.received.checked_add(frames).ok_or(-libc::EPROTO)?;
        let rejected = self.rejected.checked_add(frames).ok_or(-libc::EPROTO)?;
        self.received = received;
        self.rejected = rejected;
        self.check(window, held, width)
    }

    fn reject_pending(&mut self, window: &mut AudioByteWindow, held: &mut Option<MmapHeldSample>,
        width: usize,
    ) -> Result<(), i32> {
        self.check(window, held.as_ref(), width)?;
        let pending = Self::pending(window, held.as_ref(), width)?;
        self.rejected = self.rejected.checked_add(pending).ok_or(-libc::EPROTO)?;
        window.clear();
        *held = None;
        self.check(window, None, width)
    }

    fn account(&mut self, report: MmapWriteReport, window: &mut AudioByteWindow,
        held: Option<&MmapHeldSample>, width: usize,
    ) -> Result<(), i32> {
        self.check(window, held, width)?;
        let accepted = report.progress.accepted;
        let bytes = mmap_byte_len(accepted, width).ok_or(-libc::EPROTO)?;
        let count = mmap_count_frames(bytes, width)?;
        let submitted = self.submitted.checked_add(count).ok_or(-libc::EPROTO)?;
        if window.peek_prefix(bytes).is_none() || submitted > self.received
            || report.progress.invalidated_through.is_some_and(|through| through > accepted)
        {
            return Err(-libc::EPROTO);
        }
        window.consume(bytes);
        self.submitted = submitted;
        if let Some(through) = report.progress.invalidated_through {
            self.uncertain |= self.exposed || through > 0;
            self.exposed = accepted > through;
        } else {
            self.exposed |= accepted > 0;
        }
        self.uncertain |= report.status == Err(-libc::EPROTO);
        self.check(window, held, width)?;
        report.status
    }

    fn retire(&mut self) {
        self.uncertain |= self.exposed;
        self.exposed = false;
    }

    fn finish_retirement(&mut self, result: Result<(), i32>) {
        if result.is_ok() {
            self.exposed = false;
        } else {
            self.retire();
        }
    }
}


// FD04: one deferred diagnostic record for the first existing
// uncertainty transition. The trace does not authorize completion.
#[derive(Clone, Copy, Debug, Default)]
struct Fd04Drain {
    pcm_type: Option<i32>,
    before: Option<i32>,
    state: Option<i32>,
    mode_rc: Option<i32>,
    drain_rc: Option<i32>,
}

#[derive(Clone, Copy, Debug, Default)]
struct Fd04Site {
    media: u64,
    attempt: Option<u64>,
    word: u64,
    play: Option<u64>,
    handle: Option<u64>,
    rate: Option<u32>,
}

impl Fd04Site {
    fn with_handle(mut self, ctx: Option<&AlsaMmapCtx>, ordinal: u64) -> Self {
        self.handle = ctx.map(|_| ordinal);
        self.rate = ctx.map(|output| output.rate);
        self
    }
}

#[derive(Clone, Copy, Debug, Default)]
struct Fd04Detail {
    reason: &'static str,
    stamp: Option<Fd04RecoveryStamp>,
    report_through: Option<usize>,
    accepted: Option<usize>,
    report_rc: Option<i32>,
    outcome_rc: Option<i32>,
    drain: Fd04Drain,
}

impl Fd04Detail {
    fn write(report: &MmapWriteReport, exposed_before: bool) -> Self {
        let stamp = report.progress.fd04_origin(exposed_before).or(report.progress.fd04_failure);
        let invalidated = report.progress.invalidated_through
            .is_some_and(|through| exposed_before || through > 0);
        Self {
            reason: if invalidated {
                "recovery_invalidation"
            } else {
                "report_protocol"
            },
            stamp,
            report_through: report.progress.invalidated_through,
            accepted: Some(report.progress.accepted),
            report_rc: Some(report.status.err().unwrap_or(0)),
            ..Self::default()
        }
    }

    fn write_failure(detail: Option<Self>, reason: &'static str, rc: i32) -> Self {
        Self { reason, outcome_rc: Some(rc), ..detail.unwrap_or_default() }
    }

    fn reason(reason: &'static str, outcome_rc: Option<i32>) -> Self {
        Self { reason, outcome_rc, ..Self::default() }
    }
}

#[derive(Clone, Copy, Debug)]
struct Fd04Record {
    site: Fd04Site,
    phase: &'static str,
    detail: Fd04Detail,
    received: u64,
    submitted: u64,
    rejected: u64,
    pending: Option<u64>,
    exposed_before: bool,
}

const FD04_QUEUE_CAPACITY: usize = 8;

struct Fd04Delivery {
    pending: Mutex<VecDeque<Fd04Record>>,
    ready: Condvar,
}

impl Fd04Delivery {
    fn global() -> Option<&'static Self> {
        static DELIVERY: OnceLock<Option<Arc<Fd04Delivery>>> = OnceLock::new();
        DELIVERY.get_or_init(|| Self::start(Fd04Record::write_journal).ok()).as_deref()
    }

    fn start(mut sink: impl FnMut(Fd04Record) -> io::Result<()> + Send + 'static)
        -> io::Result<Arc<Self>>
    {
        let delivery = Arc::new(Self {
            pending: Mutex::new(VecDeque::with_capacity(FD04_QUEUE_CAPACITY)),
            ready: Condvar::new(),
        });
        let consumer = Arc::clone(&delivery);
        // Process-wide and detached. Neither writer nor sink shutdown joins it.
        thread::Builder::new().name("srova-fd04".into()).spawn(move || loop {
            let record = {
                let Ok(pending) = consumer.pending.lock() else { return; };
                let Ok(mut pending) = consumer.ready.wait_while(pending, |queue| queue.is_empty())
                    else { return; };
                pending.pop_front()
            };
            if let Some(record) = record {
                let _ = sink(record);
            }
        })?;
        Ok(delivery)
    }

    fn submit(&self, record: Fd04Record) {
        // Best effort: drop on contention, poison or saturation. Formatting
        // and output run with this lock released, on the consumer alone.
        if let Ok(mut pending) = self.pending.try_lock() {
            if pending.len() < FD04_QUEUE_CAPACITY {
                pending.push_back(record);
                self.ready.notify_one();
            }
        }
    }
}

#[derive(Default)]
struct Fd04Trace<'a> {
    first: Option<Fd04Record>,
    delivery: Option<&'a Fd04Delivery>,
}

// Display an absent scalar without allocation.
struct Fd04Value<T>(Option<T>);

impl<T: std::fmt::Display> std::fmt::Display for Fd04Value<T> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match &self.0 {
            Some(value) => std::fmt::Display::fmt(value, f),
            None => f.write_str("na"),
        }
    }
}

impl<'a> Fd04Trace<'a> {
    fn new(delivery: Option<&'a Fd04Delivery>) -> Self {
        Self { first: None, delivery }
    }

    fn before(music: &MmapMusicProgress) -> (bool, bool) {
        (music.uncertain, music.exposed)
    }

    fn capture(&mut self, before: (bool, bool), music: &MmapMusicProgress,
        window: &AudioByteWindow, held: Option<&MmapHeldSample>, width: usize,
        site: Fd04Site, phase: &'static str, detail: Fd04Detail,
    ) {
        if before.0 || !music.uncertain || self.first.is_some() {
            return;
        }
        let pending = music.check(window, held, width).ok()
            .and_then(|()| MmapMusicProgress::pending(window, held, width).ok());
        self.first = Some(Fd04Record {
            site, phase, detail,
            received: music.received,
            submitted: music.submitted,
            rejected: music.rejected,
            pending,
            exposed_before: before.1,
        });
    }

    fn account_write(&mut self, report: MmapWriteReport, music: &mut MmapMusicProgress,
        window: &mut AudioByteWindow, held: Option<&MmapHeldSample>, width: usize,
        site: Fd04Site, phase: &'static str,
    ) -> Result<(), (i32, Option<Fd04Detail>)> {
        let before = Self::before(music);
        let detail = (!before.0 &&
            (report.progress.invalidated_through.is_some() || report.status.is_err()))
            .then(|| Fd04Detail::write(&report, before.1));
        let status = music.account(report, window, held, width);
        if let Some(mut detail) = detail {
            detail.outcome_rc = Some(status.err().unwrap_or(0));
            self.capture(before, music, window, held, width, site, phase, detail);
        }
        status.map_err(|rc| (rc, detail))
    }

    fn retire(&mut self, ctx: &mut Option<AlsaMmapCtx>, music: &mut MmapMusicProgress,
        paused: bool, cancelled: &impl Fn() -> bool,
        window: &AudioByteWindow, held: Option<&MmapHeldSample>, width: usize,
        site: Fd04Site, phase: &'static str,
    ) -> Result<(), i32> {
        let before = Self::before(music);
        let mut drain = Fd04Drain::default();
        let outcome = retire_mmap_output_observed(ctx, music, paused, cancelled, &mut drain);
        self.capture(before, music, window, held, width, site, phase, Fd04Detail {
            reason: "retirement_incomplete",
            outcome_rc: Some(outcome.err().unwrap_or(0)),
            drain,
            ..Fd04Detail::default()
        });
        outcome
    }

    // Only called at existing completion, source-cut or final-writer
    // diagnostic boundaries, never in the PCM write/recovery loop.
    fn emit(&mut self) {
        if let (Some(record), Some(delivery)) = (self.first.take(), self.delivery) {
            delivery.submit(record);
        }
    }

    fn release_context<T>(&mut self, ctx: &mut Option<T>) {
        drop(ctx.take());
        self.emit();
    }
}

impl Fd04Record {
    fn write_journal(self) -> io::Result<()> {
        // The deployed stderr is journal-backed. A private native journal
        // datagram keeps FD04 off both the shared stderr lock and its stream.
        let socket = UnixDatagram::unbound()?;
        socket.set_nonblocking(true)?;
        socket.send_to(self.journal_entry().as_bytes(), "/run/systemd/journal/socket")?;
        Ok(())
    }

    fn journal_entry(self) -> String {
        let record = self;
        let site = record.site;
        let detail = record.detail;
        let stamp = detail.stamp;
        let recovery = stamp.and_then(|s| s.recovery);
        let drain = detail.drain;
        format!(
            concat!(
                "SYSLOG_IDENTIFIER=srova-fd04\nPRIORITY=6\n",
                "MESSAGE=[fd04] uncertainty-first media={} attempt={} word={} play={} ",
                "handle={} rate={} phase={} reason={} op={} op_rc={} ",
                "recovery_called={} recovery_rc={} resume_raw={} ",
                "prepare_called={} prepare_rc={} report_rc={} outcome_rc={} ",
                "pcm_type={} before={} state={} mode_rc={} drain_rc={} ",
                "received={} submitted={} rejected={} pending={} ",
                "exposed_before={} accepted={} origin_through={} report_through={}\n"
            ),
            site.media, Fd04Value(site.attempt), site.word, Fd04Value(site.play),
            Fd04Value(site.handle), Fd04Value(site.rate), record.phase, detail.reason,
            stamp.map_or("na", |s| s.op), Fd04Value(stamp.map(|s| s.op_rc)),
            Fd04Value(stamp.map(|_| recovery.is_some_and(|r| r.called))),
            Fd04Value(recovery.map(|r| r.rc)),
            Fd04Value(recovery.and_then(|r| r.resume_raw)),
            Fd04Value(stamp.map(|s| s.prepare_rc.is_some())),
            Fd04Value(stamp.and_then(|s| s.prepare_rc)),
            Fd04Value(detail.report_rc), Fd04Value(detail.outcome_rc),
            Fd04Value(drain.pcm_type), Fd04Value(drain.before),
            Fd04Value(drain.state), Fd04Value(drain.mode_rc), Fd04Value(drain.drain_rc),
            record.received, record.submitted, record.rejected, Fd04Value(record.pending),
            record.exposed_before, Fd04Value(detail.accepted),
            Fd04Value(stamp.map(|s| s.through)), Fd04Value(detail.report_through),
        )
    }
}

fn stage_mmap_cursor(
    window: &mut AudioByteWindow, width: usize, bytes: &[u8], cursor: usize,
) -> Result<usize, i32> {
    if width == 0 || cursor > bytes.len() || cursor % width != 0 || bytes.len() % width != 0 {
        return Err(-libc::EINVAL);
    }
    let room = window.buf.capacity().checked_sub(window.len()).ok_or(-libc::EPROTO)?;
    let next = cursor + (room / width * width).min(bytes.len() - cursor);
    // append can compact here, but this bound prevents reserve or growth.
    window.append(bytes.get(cursor..next).ok_or(-libc::EPROTO)?);
    Ok(next)
}

/// Background thread: pulls decoded PCM from appsink, writes to ALSA via mmap.
///
/// Design notes:
/// - `appsink` has caps `audio/x-raw,format=S32LE,layout=interleaved` so GStreamer
///   converts the format upstream.  Rate is left unconstrained; we derive ALSA
///   period/buffer frame counts from the actual sample rate and reopen only if
///   it changes.
/// - `snd_pcm_wait()` inside mmap_write() provides natural back-pressure: the thread
///   blocks until the hardware consumes one period, pacing the GStreamer pull rate.
/// - `try-pull-sample` keeps the thread responsive to stop/flush transitions.
///   Pipeline set_state(NULL) is treated as a transient reset unless `stop` is
///   set, so URI changes can reuse the same sink.
/// - Decoded PCM accumulates in a preallocated sliding window so appends stay
///   cheap without `Vec::drain(..)` memmoves on every period commit.
fn alsa_mmap_writer_thread(
    appsink: gst::Element,
    device: String,
    period_us: i32,
    target_buffer_us: i32,
    mut accum: AudioByteWindow,
    audio_format: MmapAudioFormat,
    stop: Arc<AtomicBool>,
    playback_intent: Arc<AtomicBool>,
    prime_gate: Arc<AtomicU64>,
    mut intake: MmapOrderedIntake,
    media_epoch: Arc<AtomicU64>,
    fatal_bus: Arc<Mutex<FatalBusState>>,
    events: ThreadEventQueue,
    diagnostics: MmapThreadDiagnosticsHandle,
    fd04_delivery: Option<&Fd04Delivery>,
) {
    // Prevent the CPU from entering deep C-states (C2+) during playback.
    // Deep C-states have wakeup latencies of 100–300 µs; keeping the CPU in
    // C0/C1 ensures snd_pcm_wait() wake-ups are serviced promptly.
    // Writing 0 (latency budget = 0 µs) to /dev/cpu_dma_latency is the
    // standard mechanism used by PipeWire, JACK, and rtkit.
    // The file descriptor is held until this thread exits (drop closes it).
    let _cpu_dma_latency_guard: Option<std::fs::File> = {
        use std::io::Write;
        std::fs::OpenOptions::new()
            .write(true)
            .open("/dev/cpu_dma_latency")
            .ok()
            .and_then(|mut f| f.write_all(&0i32.to_ne_bytes()).ok().map(|_| f))
    };

    let mut ctx: Option<AlsaMmapCtx> = None;
    let mut last_rate: u32 = 0;
    let mut open_fail_count: u32 = 0;
    // Tracks idle pre-warm attempts (separate from open_fail_count which is
    // used only when samples are flowing).
    let mut idle_open_attempts: u32 = 0;
    // True once the first PCM sample has been received.  Used to decide
    // whether to release the ALSA handle on pipeline-NULL transitions: we
    // hold the pre-warmed handle until actual playback begins so the device
    // is already open when the user clicks play.
    let mut ever_playing = false;
    let mut last_pcm_sample_at = std::time::Instant::now();
    // Resolve the public startup-primer default and explicit environment overrides.
    let startup_silence_ms = rem2n10_prime_ms_from_env();
    let mut pending_first_sample: Option<MmapHeldSample> = None;
    let mut window_rate = None;
    let mut source_epoch = intake.fence.word();
    let mut source_media = media_epoch.load(Ordering::Acquire);
    let mut source_owner: Option<Arc<FatalAttempt>> = None;
    let mut source_owner_captured = false;
    let width = audio_format.frame_bytes;
    let mut retry_pending = false;
    let mut retried_without_progress = false;
    let mut music = MmapMusicProgress::default();
    let mut fd04 = Fd04Trace::new(fd04_delivery);
    let mut fd04_handle_ordinal = 0u64;
    let mut fd04_last_play = None;
    let mut dma_locked = false;
    let mut finished_interval = None;

    let result: Result<(), i32> = (|| {
    loop {
        if stop.load(Ordering::Acquire) {
            break;
        }
        let epoch = intake.fence.word();
        if source_epoch != epoch {
            let before = Fd04Trace::before(&music);
            let outgoing = Fd04Site {
                media: source_media,
                attempt: source_owner.as_ref().map(|owner| owner.notification_id),
                word: source_epoch,
                play: fd04_last_play,
                ..Fd04Site::default()
            }.with_handle(ctx.as_ref(), fd04_handle_ordinal);
            music.retire();
            fd04.capture(before, &music, &accum, pending_first_sample.as_ref(),
                width, outgoing, "fence", Fd04Detail::reason("source_cut", None));
            let pending = MmapMusicProgress::pending(&accum, pending_first_sample.as_ref(), width)?;
            music.reject_pending(&mut accum, &mut pending_first_sample, width)?;
            eprintln!("[alsa-mmap] cancelled source interval={source_epoch} pending_frames={pending} music={music:?}");
            fd04_last_play = None;
            window_rate = None;
            fd04.release_context(&mut ctx);
            fd04 = Fd04Trace::new(fd04_delivery);
            last_rate = 0;
            open_fail_count = 0;
            retry_pending = false;
            retried_without_progress = false;
            music = MmapMusicProgress::default();
            source_epoch = epoch;
            source_media = media_epoch.load(Ordering::Acquire);
            source_owner = None;
            source_owner_captured = false;
        }
        let token = prime_gate.load(Ordering::Acquire);
        fd04_last_play = Some(token);

        // Bind a live source interval before accepting its work.
        // Never reassign an already captured outgoing owner.
        // During a tentative seek, defer new ownership until the
        // transaction resolves; do not consume unattributed PCM.
        if !source_owner_captured
            && token & 3 == REM2N10G_PLAYING
            && matches!(
                epoch & MMAP_FENCE_MASK,
                MMAP_FENCE_OPEN | MMAP_FENCE_FLUSH_STOP
            )
        {
            source_owner = {
                let state = fatal_bus.lock().map_err(|_| -libc::EIO)?;

                if intake.fence.word() == source_epoch
                    && media_epoch.load(Ordering::Acquire) == source_media
                    && prime_gate.load(Ordering::Acquire) == token
                {
                    state.mmap_interval_owner(&intake.fence, epoch)
                } else {
                    None
                }
            };

            source_owner_captured = source_owner.is_some();

            if !source_owner_captured {
                thread::sleep(Duration::from_millis(10));
                continue;
            }
        }
        let fd04_site = Fd04Site {
            media: source_media,
            attempt: source_owner.as_ref().map(|owner| owner.notification_id),
            word: source_epoch,
            play: Some(token),
            ..Fd04Site::default()
        };
        let cancellation_fence = Arc::clone(&intake.fence);
        let media = source_media;
        let output_cancelled = || !mmap_output_owner_live(
            stop.load(Ordering::Acquire), epoch, cancellation_fence.word(),
            media, media_epoch.load(Ordering::Acquire), prime_gate.load(Ordering::Acquire),
        );
        let cancelled = || output_cancelled() || !rem2n10g_is_current_play(&prime_gate, token);
        if epoch & MMAP_FENCE_MASK == MMAP_FENCE_FLUSHING || token & 3 == REM2N10G_PAUSED {
            if token & 3 == REM2N10G_PAUSED && ever_playing && ctx.is_some() {
                let site = fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal);
                let outcome = fd04.retire(&mut ctx, &mut music, true, &output_cancelled,
                    &accum, pending_first_sample.as_ref(), width, site, "pause");
                last_rate = 0;
                eprintln!("[pi6-2-r] pause retirement word={epoch} retained_bytes={} result={outcome:?}", accum.len());
            }
            thread::sleep(Duration::from_millis(10));
            continue;
        }
        let held = &mut pending_first_sample;
        let mut service_pending = retry_pending && accum.len() != 0;
        let mut finishing = None;
        if held.is_none() && !service_pending {
            let pulled = if token & 3 == REM2N10G_PLAYING {
                intake.pull(&appsink, epoch).map_err(|error| {
                    eprintln!("[alsa-mmap] ordered intake fault: {error}");
                    -libc::EPROTO
                })?
            } else {
                MmapPulled::Empty
            };
            match pulled {
            MmapPulled::Empty => {
                if intake.fence.word() != epoch {
                    continue;
                }
                if rem2n10k_may_drain_eos(media, media, token)
                    && !cancelled() && finished_interval != Some((epoch, token))
                    && intake.fence.published_word.load(Ordering::Acquire) != epoch
                    && intake.fence.receipt(epoch).is_some() && intake.order.allows(epoch, intake.fence.word())
                    && appsink.property::<bool>("eos")
                {
                    finishing = Some(media);
                    let (frames, reopens) = mmap_eos_residual(accum.len(), width, ctx.is_some())?;
                    service_pending = frames != 0;
                    eprintln!("[pi6-2] endpoint-exhausted media={media} word={epoch} play={token} residual_bytes={} reopens={reopens}",
                        accum.len());
                }
                if let Some(media) = finishing.filter(|_| !service_pending) {
                    let site = fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal);
                    complete_mmap_writer_observed(&intake.fence, &mut ctx, &mut music, &accum,
                        width, media, epoch, token, &cancelled, &output_cancelled,
                        Some((&mut fd04, site))).or_else(|rc| {
                        if rc == -libc::ECANCELED { Ok(()) } else { Err(rc) }
                    })?;
                    if !cancelled() { finished_interval = Some((epoch, token)); }
                    last_rate = 0;
                    continue;
                }
                if finishing.is_none() {
                    let retain_alsa = ever_playing && mmap_should_retain_alsa_during_sample_gap(
                        playback_intent.load(Ordering::Acquire), last_pcm_sample_at.elapsed());
                    if !retain_alsa && ever_playing && ctx.is_some() {
                        let site = fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal);
                        let checkpoint = fd04.retire(&mut ctx, &mut music, false, &output_cancelled,
                            &accum, held.as_ref(), width, site, "gap");
                        last_rate = 0;
                        eprintln!("[alsa-mmap] gap released PCM retained_bytes={} rate={window_rate:?} music={music:?} checkpoint={checkpoint:?}", accum.len());
                    }
                    if stop.load(Ordering::Relaxed) {
                        break;
                    }
                    // Pre-warm: while the pipeline is idle (NULL/READY) and before
                    // the first play, open the ALSA device in the background.  This
                    // is especially important after switching away from the PipeWire
                    // driver: PipeWire releases its hold on the ALSA device
                    // asynchronously, so retrying here (with backoff) ensures the
                    // device is free before the user clicks play.
                    // Once ever_playing is set, do NOT pre-warm: the device will be
                    // opened on demand when the next sample arrives (line ~1000).
                    // Pre-warming after ever_playing would create an open/close
                    // tight-loop because ctx is dropped unconditionally above
                    // (line 908) on every no-sample iteration.
                    if ctx.is_none() && idle_open_attempts < 20 && !ever_playing {
                        let rate = if last_rate > 0 { last_rate } else { 44100 };
                        let pf = frames_for_duration_us(period_us, rate, 64, 4096);
                        let bf = frames_for_duration_us(
                            target_buffer_us,
                            rate,
                            pf.saturating_mul(2),
                            16_384,
                        );
                        match AlsaMmapCtx::open(
                            &device,
                            rate,
                            pf as u32,
                            bf as u32,
                            audio_format.alsa_format,
                            audio_format.frame_bytes,
                            audio_format.log_label,
                        ) {
                            Ok(c) => {
                                eprintln!(
                                    "[alsa-mmap] pre-warmed {} format={} rate={}",
                                    device, c.format_label, c.rate
                                );
                                update_mmap_thread_diagnostics(&diagnostics, |state| {
                                    state.negotiated_rate = c.rate;
                                    state.period_frames = c.period_frames;
                                    state.buffer_frames = c.buffer_frames;
                                });
                                last_rate = rate;
                                idle_open_attempts = 0;
                                if !dma_locked {
                                    unsafe { libc::mlockall(libc::MCL_CURRENT) };
                                    dma_locked = true;
                                }
                                fd04_handle_ordinal = fd04_handle_ordinal.saturating_add(1);
                                ctx = Some(c);
                            }
                            Err(e) => {
                                idle_open_attempts += 1;
                                eprintln!(
                                    "[alsa-mmap] pre-warm attempt {}: {} \
                                     — device busy (PipeWire still releasing?)",
                                    idle_open_attempts, e
                                );
                                let backoff_ms = if idle_open_attempts <= 5 { 200 } else { 300 };
                                thread::sleep(Duration::from_millis(backoff_ms));
                                continue;
                            }
                        }
                    }
                    // In NULL/READY or during short route rebuild gaps, appsink can
                    // return immediately without blocking. Back off a little here so
                    // the realtime thread does not busy-spin while no PCM is flowing.
                    thread::sleep(Duration::from_millis(10));
                    continue;
                }
            }
                MmapPulled::Event => continue,
                MmapPulled::Stale(sample) => {
                    let frames = mmap_attributable_bytes(&sample, audio_format).unwrap_or(0) / width;
                    music.reject_arrival(u64::try_from(frames).map_err(|_| -libc::EPROTO)?,
                        &accum, None, width)?;
                    let bytes = sample.buffer().map_or(0, |buffer| buffer.size());
                    eprintln!("[alsa-mmap] unowned source bytes={bytes} frames={frames}");
                    if intake.fence.word() == epoch && !stop.load(Ordering::Acquire) {
                        return Err(-libc::EPROTO);
                    }
                    continue;
                }
                MmapPulled::Sample(sample) => {
                    let current_gate = prime_gate.load(Ordering::Acquire);
                    let bytes = sample.buffer().map_or(0, |buffer| buffer.size());
                    let frames = mmap_attributable_bytes(&sample, audio_format).unwrap_or(0) / width;
                    let frames = u64::try_from(frames).map_err(|_| -libc::EPROTO)?;
                    if !rem2n10g_preserve_pending_sample(epoch, intake.fence.word(), current_gate)
                        || stop.load(Ordering::Acquire)
                    {
                        music.reject_arrival(frames, &accum, None, width)?;
                        eprintln!("[alsa-mmap] source pull cancelled bytes={bytes} frames={frames}");
                        continue;
                    }
                    let incoming = match MmapHeldSample::new(sample, audio_format) {
                        Ok(incoming) => incoming,
                        Err(rc) => {
                            music.reject_arrival(frames, &accum, None, width)?;
                            eprintln!("[alsa-mmap] invalid source geometry bytes={bytes} rc={rc}");
                            return Err(rc);
                        }
                    };
                    if incoming.bytes == 0 {
                        continue;
                    }
                    music.admit(incoming, &accum, held, width)?;
                    ever_playing = true;
                    last_pcm_sample_at = std::time::Instant::now();
                    idle_open_attempts = 0;
                }
            }
        }

        if cancelled() {
            continue;
        }
        let rate = if accum.len() != 0 {
            window_rate.ok_or(-libc::EPROTO)?
        } else {
            held.as_ref().map(|sample| sample.rate).ok_or(-libc::EPROTO)?
        };

        if ctx.is_none() || rate != last_rate {
            let site = fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal);
            if let Err(rc) = fd04.retire(&mut ctx, &mut music, false, &output_cancelled,
                &accum, held.as_ref(), width, site, "rate") {
                eprintln!("[pi6-2] rate retirement incomplete rc={rc}");
            }
            if cancelled() {
                last_rate = 0;
                continue;
            }
            let period_frames = frames_for_duration_us(period_us, rate, 64, 4096);
            let buffer_frames = frames_for_duration_us(
                target_buffer_us,
                rate,
                period_frames.saturating_mul(2),
                16_384,
            );
            match AlsaMmapCtx::open(
                &device,
                rate,
                period_frames as u32,
                buffer_frames as u32,
                audio_format.alsa_format,
                audio_format.frame_bytes,
                audio_format.log_label,
            ) {
                Ok(c) => {
                    eprintln!(
                        "[alsa-mmap] opened {} format={} rate={} period={} buffer={} frames",
                        device, c.format_label, c.rate, c.period_frames, c.buffer_frames
                    );
                    update_mmap_thread_diagnostics(&diagnostics, |state| {
                        state.negotiated_rate = c.rate;
                        state.period_frames = c.period_frames;
                        state.buffer_frames = c.buffer_frames;
                    });
                    last_rate = rate;
                    open_fail_count = 0;
                    if !dma_locked {
                        // Re-lock now that ALSA DMA pages are mapped.
                        unsafe { libc::mlockall(libc::MCL_CURRENT) };
                        dma_locked = true;
                    }
                    fd04_handle_ordinal = fd04_handle_ordinal.saturating_add(1);
                    ctx = Some(c);
                }
                Err(e) => {
                    update_mmap_thread_diagnostics(&diagnostics, |state| {
                        state.open_failures = state.open_failures.saturating_add(1);
                    });
                    open_fail_count += 1;
                    eprintln!(
                        "[alsa-mmap] open failed (attempt {}): {}  \
                         — is the device busy (PipeWire/PulseAudio)?  \
                         Try: systemctl --user stop pipewire pipewire-pulse",
                        open_fail_count, e
                    );
                    if open_fail_count >= 20 {
                        eprintln!(
                            "[alsa-mmap] giving up after {} failures, stopping mmap thread",
                            open_fail_count
                        );
                        publish_mmap_worker_failure(
                            &events,
                            source_owner.as_ref(),
                            source_media,
                            source_epoch,
                            format!("alsa-mmap open retry exhausted: {e}"),
                        );
                        let before = Fd04Trace::before(&music);
                        music.uncertain = true;
                        fd04.capture(before, &music, &accum, held.as_ref(), width,
                            fd04_site, "open", Fd04Detail::reason("open_retry_exhausted", None));
                        break;
                    }
                    // Back off between open attempts so PipeWire/WirePlumber has time
                    // to release the ALSA device after the previous driver disconnects.
                    // Early attempts: 200 ms; later attempts: 300 ms.
                    let backoff_ms = if open_fail_count <= 5 { 200 } else { 300 };
                    thread::sleep(Duration::from_millis(backoff_ms));
                    continue;
                }
            }
        }


        let output = ctx.as_mut().ok_or(-libc::EPROTO)?;
        let period_bytes = mmap_byte_len(output.period_frames, width)
            .filter(|bytes| *bytes != 0 && *bytes <= accum.buf.capacity()).ok_or(-libc::EPROTO)?;
        if output.rate != rate || output.frame_bytes != width || output.format_label != audio_format.log_label {
            return Err(-libc::EPROTO);
        }

        let primer_needed = startup_silence_ms > 0 && !output.startup_silence_sent;
        let began = std::time::Instant::now();
        let primer = output.rem2n10_prime_once(startup_silence_ms, &cancelled);
        if primer.progress.invalidated_through.is_some() && music.exposed {
            let before = Fd04Trace::before(&music);
            music.retire();
            fd04.capture(before, &music, &accum, held.as_ref(), width,
                fd04_site.with_handle(Some(output), fd04_handle_ordinal),
                "primer", Fd04Detail {
                    reason: "primer_invalidation",
                    report_through: primer.progress.invalidated_through,
                    report_rc: Some(primer.status.err().unwrap_or(0)),
                    ..Fd04Detail::default()
                });
        }
        if let Err(rc) = primer.status {
            if rc != -libc::ECANCELED {
                eprintln!("[alsa-mmap] startup silence failed accepted={} rc={rc}", primer.progress.accepted);
                return Err(rc);
            }
            // A partially sent primer can be dropped if it exposed no music.
            if !music.exposed {
                ctx = None;
                last_rate = 0;
            }
            retry_pending = accum.len() != 0;
            continue;
        }
        if primer_needed {
            eprintln!(
                "[rem2n10g] prime-complete rate={} frames={} ms={} wall_ms={} source_first_pcm_preserved=yes",
                rate, primer.progress.accepted, startup_silence_ms, began.elapsed().as_millis(),
            );
        }

        let rate_change = held.as_ref().is_some_and(|sample| sample.rate != rate);
        if let Some(sample) = held.as_mut().filter(|_| !rate_change) {
            window_rate = Some(rate);
            if sample.stage(&mut accum, width)? {
                *held = None;
            }
        }

        music.check(&accum, held.as_ref(), width)?;

        // Service the window before pulling again. A different-rate held sample
        // stays held while the old-rate residual is submitted at its original rate.
        let mut write_failed = None;
        while accum.len() >= period_bytes
            || (rate_change || service_pending) && accum.len() != 0
        {
            let bytes = accum.len().min(period_bytes);
            let frames = rem2n10k_tail_frame_count(bytes, width).ok_or(-libc::EPROTO)?;
            let src = accum.peek_prefix(bytes).ok_or(-libc::EPROTO)?;
            let report = output.mmap_write(src, frames, &cancelled);
            let accepted = report.progress.accepted;
            let status = fd04.account_write(report, &mut music, &mut accum, held.as_ref(), width,
                fd04_site.with_handle(Some(output), fd04_handle_ordinal),
                if finishing.is_some() { "tail" } else { "stream" });
            if accepted != 0 {
                retried_without_progress = false;
            }
            if let Err(failure) = status {
                write_failed = Some(failure);
                break;
            }
        }
        retry_pending = false;
        if let Some(media) = finishing {
            if let Some((rc, detail)) = write_failed {
                // Account has already consumed the exact accepted prefix.
                // Pause or a fast Pause/Resume leaves the handle for its owner.
                if rc == -libc::ECANCELED {
                    continue;
                }
                let before = Fd04Trace::before(&music);
                music.uncertain = true;
                fd04.capture(before, &music, &accum, held.as_ref(), width,
                    fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal),
                    "tail", Fd04Detail::write_failure(detail, "tail_write_failure", rc));
                music.retire();
                drop(ctx.take());
                return Err(rc);
            }
            let site = fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal);
            complete_mmap_writer_observed(&intake.fence, &mut ctx, &mut music, &accum,
                width, media, epoch, token, &cancelled, &output_cancelled,
                Some((&mut fd04, site))).or_else(|rc| {
                        if rc == -libc::ECANCELED { Ok(()) } else { Err(rc) }
                    })?;
            if !cancelled() { finished_interval = Some((epoch, token)); }
            last_rate = 0;
            continue;
        }
        if let Some((rc, detail)) = write_failed {
            retry_pending = accum.len() != 0;
            if rc == -libc::ECANCELED {
                continue;
            }
            let before = Fd04Trace::before(&music);
            music.retire();
            fd04.capture(before, &music, &accum, held.as_ref(), width,
                fd04_site.with_handle(ctx.as_ref(), fd04_handle_ordinal),
                "retry", Fd04Detail::write_failure(detail, "forced_handle_drop", rc));
            ctx = None;
            last_rate = 0;
            update_mmap_thread_diagnostics(&diagnostics, |state| {
                state.device_resets = state.device_resets.saturating_add(1);
            });
            if rc == -libc::EPROTO || retried_without_progress {
                return Err(rc);
            }
            retried_without_progress = true;
            eprintln!("[alsa-mmap] retrying write rc={rc} retained_bytes={}", accum.len());
        }
    }
    Ok(())
    })();
    let exit_site = Fd04Site {
        media: source_media,
        attempt: source_owner.as_ref().map(|owner| owner.notification_id),
        word: source_epoch,
        play: fd04_last_play,
        ..Fd04Site::default()
    }.with_handle(ctx.as_ref(), fd04_handle_ordinal);
    let before = Fd04Trace::before(&music);
    music.retire();
    fd04.capture(before, &music, &accum, pending_first_sample.as_ref(),
        width, exit_site, "exit",
        Fd04Detail::reason("writer_exit_exposure", result.err()));
    let pending = MmapMusicProgress::pending(&accum, pending_first_sample.as_ref(), width);
    let settled = music.reject_pending(&mut accum, &mut pending_first_sample, width);
    if let Err(rc) = result.and(settled) {
        let before = Fd04Trace::before(&music);
        music.uncertain = true;
        fd04.capture(before, &music, &accum, pending_first_sample.as_ref(),
            width, exit_site, "exit",
            Fd04Detail::reason("writer_exit_failure", Some(rc)));
        publish_mmap_worker_failure(
            &events,
            source_owner.as_ref(),
            source_media,
            source_epoch,
            format!("alsa-mmap custody stopped: {}", format_errno(rc.saturating_neg())),
        );
    }
    eprintln!("[alsa-mmap] writer-final music={music:?} pending_frames_before_exit={pending:?}");
    fd04.release_context(&mut ctx);
}

// ---------------------------------------------------------------------------

type EventCallback = extern "C" fn(c_int, *const c_char, *mut c_void);

// Additive ABI. The original callback and its event numbers
// remain available without modification.
//
// Arguments: event, message, provenance, attempt_id, user_data.
type EventCallbackV2 = extern "C" fn(
    c_int, *const c_char, c_int, u64, *mut c_void,
);

const FD02_NOTIFY_ORDINARY: c_int = 0;
const FD02_NOTIFY_FATAL: c_int = 1;
const FD02_NOTIFY_INITIALIZATION: c_int = 2;
const FD02_NOTIFY_HISTORICAL: c_int = 3;
const FD02_NOTIFY_COMMITTED: c_int = 4;
const FD02_NOTIFY_OUTPUT_UNAVAILABLE: c_int = 5;
const FD02_NOTIFY_UNRESOLVED: c_int = 6;
const EVT_STATE: c_int = 1;
const EVT_ERROR: c_int = 2;
const EVT_EOS: c_int = 3;
const EVT_TAG: c_int = 4;

/// A delayed bus message may advance only its original media generation.
fn eos_epoch_current(stamped: u64, current: u64) -> bool {
    stamped != 0 && stamped == current
}

// REM-2N10-K: natural completion is distinct from user Stop. Do not accept
// stale/paused/cancelled media as a reason to drain or to admit a full listen.
fn rem2n10k_may_drain_eos(eos_epoch: u64, media_epoch: u64, play_gate: u64) -> bool {
    eos_epoch_current(eos_epoch, media_epoch)
        && (play_gate & 3) == REM2N10G_PLAYING
}

fn rem2n10k_tail_frame_count(bytes: usize, frame_bytes: usize) -> Option<usize> {
    if frame_bytes == 0 || bytes % frame_bytes != 0 {
        None
    } else {
        Some(bytes / frame_bytes)
    }
}

fn mmap_eos_residual(bytes: usize, width: usize, live_context: bool) -> Result<(usize, bool), i32> {
    let frames = rem2n10k_tail_frame_count(bytes, width).ok_or(-libc::EPROTO)?;
    Ok((frames, frames != 0 && !live_context))
}

// Values from snd_pcm_state_t and snd_pcm_type_t in ALSA pcm.h.
struct MmapDrainProof {
    pcm_type: c_int,
    saw_draining: bool,
}

impl MmapDrainProof {
    fn new(before: c_int, pcm_type: c_int) -> Result<Self, i32> {
        match before {
            2 | 3 => Ok(Self {
                pcm_type, saw_draining: false,
            }),
            4 => Err(-libc::EPIPE),
            7 => Err(-libc::ESTRPIPE),
            8 => Err(-libc::ENODEV),
            _ => Err(-libc::ENODATA),
        }
    }

    fn observe(&mut self, rc: c_int, state: c_int) -> Result<bool, i32> {
        if rc != 0 && rc != -libc::EAGAIN {
            return Err(rc);
        }
        match state {
            // PI3C-A1B qualified the direct NULL contract, including PREPARED.
            // Other backends can prove a natural transition through DRAINING.
            1 if self.saw_draining || rc == 0 && self.pcm_type == 4 => Ok(true),
            1 => Err(-libc::ENODATA),
            5 => {
                self.saw_draining = true;
                Ok(false)
            }
            3 => Ok(false),
            4 => Err(-libc::EPIPE),
            7 => Err(-libc::ESTRPIPE),
            8 => Err(-libc::ENODEV),
            _ => Err(-libc::EIO),
        }
    }
}


#[cfg(test)]
mod fd04_fast_drain_tests {
    use super::*;

    #[test]
    fn immediate_direct_hw_setup_is_not_natural_completion() {
        for initial in [2, 3] {
            for rc in [0, -libc::EAGAIN] {
                let mut proof =
                    MmapDrainProof::new(initial, 0).unwrap();

                assert_eq!(
                    proof.observe(rc, 1),
                    Err(-libc::ENODATA),
                );
            }
        }
    }

    #[test]
    fn reviewed_pointer_discontinuity_cannot_upgrade_completion() {
        // IM5-E2 counterexample:
        // ring=1024, period=128, appl=2048, hw=2016,
        // before_avail=992, after_hw=2048, after_avail=1024.
        //
        // The PCM observation is indistinguishable from a genuine
        // fast drain. Pointer observations no longer participate
        // in successful terminal qualification.
        let mut proof =
            MmapDrainProof::new(3, 0).unwrap();

        assert_eq!(
            proof.observe(-libc::EAGAIN, 1),
            Err(-libc::ENODATA),
        );
    }

    #[test]
    fn running_then_unobserved_setup_remains_ambiguous() {
        let mut proof =
            MmapDrainProof::new(3, 0).unwrap();

        assert_eq!(
            proof.observe(-libc::EAGAIN, 3),
            Ok(false),
        );

        assert_eq!(
            proof.observe(-libc::EAGAIN, 1),
            Err(-libc::ENODATA),
        );
    }

    #[test]
    fn invalid_initial_states_cannot_certify_completion() {
        for (state, error) in [
            (0, -libc::ENODATA),
            (1, -libc::ENODATA),
            (4, -libc::EPIPE),
            (5, -libc::ENODATA),
            (7, -libc::ESTRPIPE),
            (8, -libc::ENODEV),
        ] {
            assert!(matches!(
                MmapDrainProof::new(state, 0),
                Err(rc) if rc == error
            ));
        }
    }

    #[test]
    fn fatal_and_cancelled_drain_results_cannot_be_upgraded() {
        for rc in [
            -libc::ECANCELED,
            -libc::EPIPE,
            -libc::ESTRPIPE,
            -libc::ENODEV,
            -libc::EIO,
            -libc::ETIMEDOUT,
            -libc::ENODATA,
        ] {
            let mut proof =
                MmapDrainProof::new(3, 0).unwrap();

            assert_eq!(
                proof.observe(-libc::EAGAIN, 5),
                Ok(false),
            );

            assert_eq!(
                proof.observe(rc, 1),
                Err(rc),
            );
        }
    }

    #[test]
    fn existing_null_and_observed_draining_paths_remain_valid() {
        for initial in [2, 3] {
            let mut proof =
                MmapDrainProof::new(initial, 4).unwrap();

            assert_eq!(proof.observe(0, 1), Ok(true));
        }

        for pcm_type in [0, 4, 5] {
            let mut proof =
                MmapDrainProof::new(3, pcm_type).unwrap();

            assert_eq!(
                proof.observe(-libc::EAGAIN, 5),
                Ok(false),
            );

            assert_eq!(
                proof.observe(-libc::EAGAIN, 1),
                Ok(true),
            );
        }
    }

    #[test]
    fn non_null_unobserved_setup_remains_unqualified() {
        for pcm_type in [0, 5] {
            let mut proof =
                MmapDrainProof::new(3, pcm_type).unwrap();

            assert_eq!(
                proof.observe(0, 1),
                Err(-libc::ENODATA),
            );
        }
    }
}


const MMAP_DRAIN_MAX: Duration = Duration::from_millis(2_500);

fn mmap_pause_drain_budget(ring: usize, rate: u32) -> Duration {
    mmap_progress_budget(ring, rate).min(MMAP_DRAIN_MAX)
}

#[cfg(test)]
fn retire_mmap_output(ctx: &mut Option<AlsaMmapCtx>, music: &mut MmapMusicProgress,
    paused: bool, cancelled: &impl Fn() -> bool,
) -> Result<(), i32> {
    retire_mmap_output_observed(ctx, music, paused, cancelled, &mut Fd04Drain::default())
}

fn retire_mmap_output_observed(ctx: &mut Option<AlsaMmapCtx>, music: &mut MmapMusicProgress,
    paused: bool, cancelled: &impl Fn() -> bool, fd04: &mut Fd04Drain,
) -> Result<(), i32> {
    let mut output = ctx.take();
    let result = if music.exposed {
        match output.as_mut() {
            Some(output) => {
                let budget = if paused {
                    mmap_pause_drain_budget(output.buffer_frames, output.rate)
                } else {
                    MMAP_DRAIN_MAX
                };
                output.rem2n10k_drain_natural(budget, cancelled, fd04)
            }
            None => Err(-libc::EPROTO),
        }
    } else {
        check_mmap_cancelled(cancelled)
    };
    music.finish_retirement(result);
    drop(output);
    result
}

#[cfg(test)]
fn complete_mmap_writer(fence: &MmapIntakeFence, ctx: &mut Option<AlsaMmapCtx>,
    music: &mut MmapMusicProgress, window: &AudioByteWindow, width: usize,
    media: u64, word: u64, play: u64, cancelled: &impl Fn() -> bool,
    output_cancelled: &impl Fn() -> bool,
) -> Result<(), i32> {
    complete_mmap_writer_observed(fence, ctx, music, window, width,
        media, word, play, cancelled, output_cancelled, None)
}

fn complete_mmap_writer_observed(fence: &MmapIntakeFence, ctx: &mut Option<AlsaMmapCtx>,
    music: &mut MmapMusicProgress, window: &AudioByteWindow, width: usize,
    media: u64, word: u64, play: u64, cancelled: &impl Fn() -> bool,
    output_cancelled: &impl Fn() -> bool,
    mut fd04: Option<(&mut Fd04Trace<'_>, Fd04Site)>,
) -> Result<(), i32> {
    music.check(window, None, width)?;
    let drain = match fd04.as_mut() {
        Some((trace, site)) => trace.retire(ctx, music, false, output_cancelled,
            window, None, width, *site, "terminal"),
        None => retire_mmap_output_observed(
            ctx, music, false, output_cancelled, &mut Fd04Drain::default()),
    };
    check_mmap_cancelled(cancelled)?;
    if fence.receipt(word).is_none() {
        return Ok(());
    }
    let outcome = drain.and_then(|()| {
        if window.len() == 0 && music.rejected == 0 && !music.uncertain
            && music.received != 0 && music.received == music.submitted
        {
            Ok(music.submitted)
        } else {
            Err(-libc::ENODATA)
        }
    });
    let mut time = std::mem::MaybeUninit::<libc::timespec>::uninit();
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, time.as_mut_ptr()) } != 0 {
        return Err(-libc::EIO);
    }
    let time = unsafe { time.assume_init() };
    let completed_ns = u64::try_from(time.tv_sec).ok()
        .and_then(|sec| sec.checked_mul(1_000_000_000))
        .and_then(|ns| ns.checked_add(u64::try_from(time.tv_nsec).ok()?))
        .ok_or(-libc::EOVERFLOW)?;
    eprintln!("[pi6-2] writer-complete media={media} word={word} play={play} ns={completed_ns} outcome={outcome:?} music={music:?}");
    *fence.writer_result.lock().map_err(|_| -libc::EPROTO)? =
        Some(MmapWriterResult { media, word, play, outcome, completed_ns });
    if let Some((trace, _)) = fd04 {
        trace.emit();
    }
    Ok(())
}

#[cfg(test)]
mod rem2n10k_natural_eos_tests {
    use super::*;

    #[test]
    fn eos_requires_matching_media_epoch_and_playing_gate() {
        assert!(rem2n10k_may_drain_eos(2, 2, REM2N10G_PLAYING));
        assert!(rem2n10k_may_drain_eos(2, 2, 9)); // generation 2 + Playing
        assert!(!rem2n10k_may_drain_eos(1, 2, REM2N10G_PLAYING));
        assert!(!rem2n10k_may_drain_eos(0, 2, REM2N10G_PLAYING));
        assert!(!rem2n10k_may_drain_eos(2, 2, REM2N10G_PAUSED));
        assert!(!rem2n10k_may_drain_eos(2, 2, REM2N10G_STOP));
    }

    #[test]
    fn nonblocking_drain_waits_for_alsa_setup_not_eagain() {
        let mut proof = MmapDrainProof::new(3, 0).unwrap();
        assert_eq!(proof.observe(-libc::EAGAIN, 3), Ok(false));
        assert_eq!(proof.observe(-libc::EAGAIN, 1), Err(-libc::ENODATA));
        assert_eq!(proof.observe(-libc::EAGAIN, 5), Ok(false));
        assert_eq!(proof.observe(-libc::EAGAIN, 1), Ok(true));
        assert_eq!(proof.observe(-libc::EAGAIN, 4), Err(-libc::EPIPE));
        assert_eq!(proof.observe(-libc::EAGAIN, 7), Err(-libc::ESTRPIPE));
        assert_eq!(proof.observe(-libc::EAGAIN, 8), Err(-libc::ENODEV));
        assert_eq!(proof.observe(-libc::EAGAIN, 0), Err(-libc::EIO));
    }

    #[test]
    fn final_partial_period_keeps_exact_original_frames() {
        assert_eq!(rem2n10k_tail_frame_count(4936, 8), Some(617));
        assert_eq!(rem2n10k_tail_frame_count(7680, 8), Some(960));
        assert_eq!(rem2n10k_tail_frame_count(0, 8), Some(0));
        assert_eq!(rem2n10k_tail_frame_count(7, 8), None);
        assert_eq!(rem2n10k_tail_frame_count(8, 0), None);
    }
}

#[cfg(test)]
mod eos_epoch_provenance_tests {
    use super::eos_epoch_current;

    #[test]
    fn current_generation_matches() {
        assert!(eos_epoch_current(1, 1));
        assert!(eos_epoch_current(42, 42));
    }

    #[test]
    fn stale_future_and_missing_epochs_are_rejected() {
        assert!(!eos_epoch_current(1, 2));
        assert!(!eos_epoch_current(3, 2));
        assert!(!eos_epoch_current(0, 0));
        assert!(!eos_epoch_current(0, 2));
    }
}


fn json_escape(v: &str) -> String {
    let mut out = String::with_capacity(v.len() + 8);
    for ch in v.chars() {
        match ch {
            '\"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c.is_control() => out.push(' '),
            c => out.push(c),
        }
    }
    out
}

fn build_pipewire_card_profile_target(card: &str, profile: &str) -> String {
    format!(
        "{PIPEWIRE_CARD_PROFILE_TARGET_PREFIX}{}|{}",
        card.trim(),
        profile.trim()
    )
}

fn parse_pipewire_card_profile_target(device_id: &str) -> Option<(String, String)> {
    let raw = device_id.trim();
    let tail = raw.strip_prefix(PIPEWIRE_CARD_PROFILE_TARGET_PREFIX)?;
    let (card, profile) = tail.split_once('|')?;
    let card = card.trim();
    let profile = profile.trim();
    if card.is_empty() || profile.is_empty() {
        return None;
    }
    Some((card.to_string(), profile.to_string()))
}

#[derive(Debug)]
pub struct Engine {
    playbin: gst::Element,
    audio_filter_graph: Option<DspGraphRuntime>,
    audio_filter_rebuild_pending: bool,
    dsp_config: DspGraphConfig,
    uri: String,
    last_error: Option<String>,
    event_cb: Option<EventCallback>,
    event_cb_v2: Option<EventCallbackV2>,
    event_user_data: *mut c_void,
    // Independent native epoch: changes on each URI load or stop. EOS messages
    // are stamped when the bus receives them, not when pump_events drains it.
    media_epoch: Arc<AtomicU64>,
    media_active: Arc<AtomicBool>,
    eos_stamps: Arc<Mutex<VecDeque<(gst::Message, u64, Arc<FatalAttempt>)>>>,
    fatal_bus: Arc<Mutex<FatalBusState>>,
    completion_delivery: CompletionDelivery,
    playback_rate: f64,
    pitch_semitones: f64,
    spectrum_seq: u64,
    spectrum_pos_s: f64,
    spectrum_vals: [f32; SPECTRUM_BANDS_MAX],
    spectrum_left_vals: [f32; SPECTRUM_BANDS_MAX],
    spectrum_right_vals: [f32; SPECTRUM_BANDS_MAX],
    spectrum_len: usize,
    spectrum_ring_vals: [[f32; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP],
    spectrum_ring_left_vals: [[f32; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP],
    spectrum_ring_right_vals: [[f32; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP],
    spectrum_ring_len: [u16; SPECTRUM_RING_CAP],
    spectrum_ring_pos_s: [f64; SPECTRUM_RING_CAP],
    spectrum_ring_seq: [u64; SPECTRUM_RING_CAP],
    spectrum_ring_write: usize,
    spectrum_ring_count: usize,
    spectrum_seen_msgs: u64,
    spectrum_msg_count: u64,
    element_msg_seen: u64,
    fmt_probe_tick: u64,
    last_codec: String,
    last_bitrate: i32,
    last_rate: i32,
    last_depth: i32,
    source_rate: i32,
    source_depth: i32,
    preferred_output_format: String,
    spectrum_enabled: bool,
    mmap_sink: Option<MmapSink>,
    output_mmap_realtime_priority: i32,
    output_driver: String,
    output_device: Option<String>,
    output_buffer_us: i32,
    output_latency_us: i32,
    output_exclusive: bool,
}

impl Engine {
    fn ensure_pw_init() {
        PW_INIT.call_once(|| {
            pw::init();
        });
    }

    fn pipewire_set_settings_metadata(
        key: &str,
        value: &str,
        value_type: Option<&str>,
    ) -> Result<(), String> {
        let deadline = Instant::now() + PIPEWIRE_METADATA_TIMEOUT;
        Self::ensure_pw_init();
        let result = (|| -> Result<(), String> {
            let mainloop = PwMainLoop::new(None).map_err(|e| format!("pw mainloop: {e}"))?;
            let context = PwContext::new(&mainloop).map_err(|e| format!("pw context: {e}"))?;
            let core = context
                .connect(None)
                .map_err(|e| format!("pw connect: {e}"))?;
            let registry = core
                .get_registry()
                .map_err(|e| format!("pw registry: {e}"))?;

            let found_meta_id = Rc::new(Cell::new(u32::MAX));

            let found_clone = found_meta_id.clone();

            let _listener_reg = registry
                .add_listener_local()
                .global(move |global| {
                    if global.type_ != ObjectType::Metadata {
                        return;
                    }
                    let Some(props) = global.props else {
                        return;
                    };
                    let name = props.get("metadata.name");
                    if name == Some("settings") {
                        found_clone.set(global.id);
                    }
                })
                .register();

            pipewire_metadata_sync(&core, &mainloop, deadline)?;

            let meta_id = found_meta_id.get();
            if meta_id == u32::MAX {
                return Err("pw metadata 'settings' not found".to_string());
            }

            let obj = GlobalObject {
                id: meta_id,
                permissions: pw::permissions::PermissionFlags::all(),
                type_: ObjectType::Metadata,
                version: pw::sys::PW_VERSION_METADATA,
                props: Option::<pw::properties::Properties>::None,
            };
            let metadata: PwMetadata = registry
                .bind(&obj)
                .map_err(|e| format!("pw bind metadata: {e}"))?;
            if deadline.saturating_duration_since(Instant::now()) < Duration::from_millis(1) {
                return Err("pw metadata deadline expired before write".into());
            }
            metadata.set_property(0, key, value_type, Some(value));
            // set_property is asynchronous. Wait for a core sync round-trip so
            // subsequent readers are less likely to observe stale metadata.
            pipewire_metadata_sync(&core, &mainloop, deadline)?;
            Ok(())
        })();
        result
    }

    fn pipewire_set_clock_force_rate(rate: i32) -> Result<(), String> {
        let value = if rate <= 0 {
            "0".to_string()
        } else {
            rate.to_string()
        };
        Self::pipewire_set_settings_metadata("clock.force-rate", &value, Some("Spa:Int"))
    }

    fn pipewire_set_clock_allowed_rates_csv(csv: &str) -> Result<(), String> {
        let mut vals: Vec<i32> = Vec::new();
        for p in csv.split(',') {
            let t = p.trim();
            if t.is_empty() {
                continue;
            }
            if let Ok(v) = t.parse::<i32>() {
                if v > 0 {
                    vals.push(v);
                }
            }
        }
        if vals.is_empty() {
            return Err("empty allowed-rates".to_string());
        }
        vals.sort_unstable();
        vals.dedup();
        let arr = format!(
            "[ {} ]",
            vals.iter()
                .map(|v| v.to_string())
                .collect::<Vec<_>>()
                .join(" ")
        );
        // Keep type empty for array-like values.
        Self::pipewire_set_settings_metadata("clock.allowed-rates", &arr, None)
    }

    fn pipewire_read_settings_metadata() -> Result<(Option<i32>, String, i32, i32), String> {
        let deadline = Instant::now() + PIPEWIRE_METADATA_TIMEOUT;
        Self::ensure_pw_init();
        let result = (|| -> Result<(Option<i32>, String, i32, i32), String> {
            let mainloop = PwMainLoop::new(None).map_err(|e| format!("pw mainloop: {e}"))?;
            let context = PwContext::new(&mainloop).map_err(|e| format!("pw context: {e}"))?;
            let core = context
                .connect(None)
                .map_err(|e| format!("pw connect: {e}"))?;
            let registry = core
                .get_registry()
                .map_err(|e| format!("pw registry: {e}"))?;

            let found_meta_id = Rc::new(Cell::new(u32::MAX));
            let force_rate = Rc::new(Cell::new(None));
            let allowed_raw = Rc::new(RefCell::new(String::new()));
            let clock_quantum = Rc::new(Cell::new(0i32));
            let clock_rate = Rc::new(Cell::new(0i32));

            let found_clone = found_meta_id.clone();

            let _listener_reg = registry
                .add_listener_local()
                .global(move |global| {
                    if global.type_ != ObjectType::Metadata {
                        return;
                    }
                    let Some(props) = global.props else {
                        return;
                    };
                    let name = props.get("metadata.name");
                    if name == Some("settings") {
                        found_clone.set(global.id);
                    }
                })
                .register();

            pipewire_metadata_sync(&core, &mainloop, deadline)?;

            let meta_id = found_meta_id.get();
            if meta_id == u32::MAX {
                return Err("pw metadata 'settings' not found".to_string());
            }

            let obj = GlobalObject {
                id: meta_id,
                permissions: pw::permissions::PermissionFlags::all(),
                type_: ObjectType::Metadata,
                version: pw::sys::PW_VERSION_METADATA,
                props: Option::<pw::properties::Properties>::None,
            };
            let metadata: PwMetadata = registry
                .bind(&obj)
                .map_err(|e| format!("pw bind metadata: {e}"))?;

            let fr = force_rate.clone();
            let ar = allowed_raw.clone();
            let cq = clock_quantum.clone();
            let cr = clock_rate.clone();
            let _listener_meta = metadata
                .add_listener_local()
                .property(move |subject, key, _ty, value| {
                    if subject != 0 {
                        return 0;
                    }
                    let Some(k) = key else {
                        fr.set(None);
                        ar.borrow_mut().clear();
                        cq.set(0);
                        cr.set(0);
                        return 0;
                    };
                    let v = value.unwrap_or("").trim().to_string();
                    if k == "clock.force-rate" {
                        fr.set(observed_pipewire_force_rate(value));
                    } else if k == "clock.allowed-rates" {
                        *ar.borrow_mut() = v;
                    } else if k == "clock.quantum" {
                        if let Ok(parsed) = v.parse::<i32>() {
                            cq.set(parsed.max(0));
                        }
                    } else if k == "clock.rate" {
                        if let Ok(parsed) = v.parse::<i32>() {
                            cr.set(parsed.max(0));
                        }
                    }
                    0
                })
                .register();

            // Trigger one more sync to flush current metadata properties into listener.
            pipewire_metadata_sync(&core, &mainloop, deadline)?;

            let allowed = allowed_raw.borrow().clone();
            Ok((
                force_rate.get(),
                allowed,
                clock_quantum.get(),
                clock_rate.get(),
            ))
        })();
        result
    }

    fn parse_fraction_ms(txt: &str) -> Option<f64> {
        let s = txt.trim();
        if s.is_empty() {
            return None;
        }
        if let Some((a, b)) = s.split_once('/') {
            let num = a.trim().parse::<f64>().ok()?;
            let den = b.trim().parse::<f64>().ok()?;
            if den > 0.0 {
                return Some((num / den) * 1000.0);
            }
            return None;
        }
        let v = s.parse::<f64>().ok()?;
        if v.is_finite() && v >= 0.0 {
            // Fallback: treat plain number as milliseconds.
            return Some(v);
        }
        None
    }

    fn pipewire_query_app_node_latency_ms() -> Option<f64> {
        let deadline = Instant::now() + PIPEWIRE_METADATA_TIMEOUT;
        Self::ensure_pw_init();
        let result = (|| -> Option<f64> {
            let mainloop = PwMainLoop::new(None).ok()?;
            let context = PwContext::new(&mainloop).ok()?;
            let core = context.connect(None).ok()?;
            let registry = core.get_registry().ok()?;

            let found_ms = Rc::new(Cell::new(-1.0f64));

            let found_clone = found_ms.clone();

            let pid_str = std::process::id().to_string();
            let mut_fallback = Rc::new(Cell::new(-1.0f64));
            let fallback_clone = mut_fallback.clone();
            let _listener_reg = registry
                .add_listener_local()
                .global(move |global| {
                    if global.type_ != ObjectType::Node {
                        return;
                    }
                    let Some(props) = global.props else {
                        return;
                    };
                    let media = props.get(*keys::MEDIA_CLASS).unwrap_or("");
                    // App stream node usually appears as Stream/Output/Audio.
                    if !media.contains("Stream/Output/Audio") {
                        return;
                    }
                    let app_pid = props.get(*keys::APP_PROCESS_ID).unwrap_or("");
                    let app_bin = props.get(*keys::APP_PROCESS_BINARY).unwrap_or("");
                    let app_name = props.get(*keys::APP_NAME).unwrap_or("");
                    let lat = props
                        .get(*keys::NODE_LATENCY)
                        .or_else(|| props.get(*keys::NODE_MAX_LATENCY))
                        .unwrap_or("");
                    if let Some(ms) = Self::parse_fraction_ms(lat) {
                        // Exact match: current process id.
                        if app_pid == pid_str {
                            found_clone.set(ms);
                            return;
                        }
                        // Fallback heuristic for wrapped python runtimes.
                        if app_bin.contains("python")
                            || app_name.to_ascii_lowercase().contains("hiresti")
                        {
                            found_clone.set(ms);
                            return;
                        }
                        // Last fallback: keep first stream latency candidate.
                        if fallback_clone.get() < 0.0 {
                            fallback_clone.set(ms);
                        }
                    }
                })
                .register();

            pipewire_metadata_sync(&core, &mainloop, deadline).ok()?;

            let v = found_ms.get();
            if v >= 0.0 {
                Some(v)
            } else {
                let fb = mut_fallback.get();
                if fb >= 0.0 {
                    Some(fb)
                } else {
                    None
                }
            }
        })();
        result
    }

    fn parse_tag_text_value(text: &str, key: &str) -> Option<String> {
        let lower = text.to_ascii_lowercase();
        let pat = format!("{key}=");
        // GStreamer serialises a TagList as "taglist, k1=(type)v1, k2=(type)v2, ...".
        // A bare find("bitrate=") would also hit "maximum-bitrate=" or
        // "nominal-bitrate=" since they contain "bitrate=" as a substring.
        // Anchor the search on the ", " field separator to match the exact key.
        let boundary = format!(", {key}=");
        let pos = lower
            .find(&boundary)
            .map(|p| p + 2) // skip leading ", "
            .or_else(|| {
                // Edge case: key is the very first field (no leading ", ").
                // GStreamer always prepends "taglist, " so the byte before
                // key= is a space; guard against substring matches anyway.
                lower
                    .find(&pat)
                    .filter(|&p| p == 0 || lower.as_bytes().get(p.wrapping_sub(1)) == Some(&b' '))
            })?;
        let rest = &text[(pos + pat.len())..];
        let mut out = String::new();
        for ch in rest.chars() {
            if ch == ',' || ch == ';' || ch == '}' || ch == '\n' {
                break;
            }
            out.push(ch);
        }
        let mut v = out.trim().to_string();
        if let Some(idx) = v.find(')') {
            v = v[(idx + 1)..].trim().to_string();
        }
        if v.starts_with('"') && v.ends_with('"') && v.len() >= 2 {
            v = v[1..(v.len() - 1)].to_string();
        }
        if v.is_empty() {
            None
        } else {
            Some(v)
        }
    }

    fn parse_depth_from_format(fmt: &str) -> Option<i32> {
        let up = fmt.to_ascii_uppercase();
        if up.contains("S24_32") {
            return Some(24);
        }
        let mut digits = String::new();
        for ch in up.chars() {
            if ch.is_ascii_digit() {
                digits.push(ch);
            } else if !digits.is_empty() {
                break;
            }
        }
        if digits.is_empty() {
            return None;
        }
        digits.parse::<i32>().ok().filter(|v| *v > 0)
    }

    fn parse_source_rate_depth_from_codec_text(codec: &str) -> (Option<i32>, Option<i32>) {
        let low = codec.to_ascii_lowercase();
        let mut rate: Option<i32> = None;
        let mut depth: Option<i32> = None;

        // Example: "FLAC, 44100 Hz, 16-bit"
        if let Some(pos) = low.find("hz") {
            let pre = &low[..pos];
            let mut digits_rev: Vec<char> = Vec::new();
            for ch in pre.chars().rev() {
                if ch.is_ascii_digit() {
                    digits_rev.push(ch);
                } else if !digits_rev.is_empty() {
                    break;
                }
            }
            if !digits_rev.is_empty() {
                let s: String = digits_rev.into_iter().rev().collect();
                if let Ok(v) = s.parse::<i32>() {
                    if v > 0 {
                        rate = Some(v);
                    }
                }
            }
        }

        if let Some(pos) = low.find("-bit").or_else(|| low.find(" bit")) {
            let pre = &low[..pos];
            let mut digits_rev: Vec<char> = Vec::new();
            for ch in pre.chars().rev() {
                if ch.is_ascii_digit() {
                    digits_rev.push(ch);
                } else if !digits_rev.is_empty() {
                    break;
                }
            }
            if !digits_rev.is_empty() {
                let s: String = digits_rev.into_iter().rev().collect();
                if let Ok(v) = s.parse::<i32>() {
                    if v > 0 {
                        depth = Some(v);
                    }
                }
            }
        }

        (rate, depth)
    }

    fn clocktime_to_s(v: gst::ClockTime) -> Option<f64> {
        let ns = v.nseconds();
        if ns == 0 {
            return None;
        }
        Some((ns as f64) / 1_000_000_000.0)
    }

    fn spectrum_time_from_structure(s: &gst::StructureRef) -> Option<(f64, &'static str)> {
        // Prefer endtime/running-time style fields carried by spectrum element
        // over pull-time query_position to avoid clock-domain skew.
        for key in ["endtime", "running-time", "stream-time", "timestamp"] {
            if let Ok(v) = s.get::<gst::ClockTime>(key) {
                if let Some(sec) = Self::clocktime_to_s(v) {
                    return Some((sec, key));
                }
            }
            if let Ok(v) = s.get::<u64>(key) {
                if v > 0 {
                    return Some(((v as f64) / 1_000_000_000.0, key));
                }
            }
            if let Ok(v) = s.get::<i64>(key) {
                if v > 0 {
                    return Some(((v as f64) / 1_000_000_000.0, key));
                }
            }
        }
        None
    }

    fn spectrum_scalar_from_value(v: &glib::SendValue) -> Option<f32> {
        if let Ok(x) = v.get::<f32>() {
            if x.is_finite() {
                return Some(x);
            }
        }
        if let Ok(x) = v.get::<f64>() {
            if x.is_finite() {
                return Some(x as f32);
            }
        }
        None
    }

    fn spectrum_channels_from_value(v: &glib::SendValue) -> Option<Vec<Vec<f32>>> {
        if let Ok(arr) = v.get::<gst::Array>() {
            return Self::spectrum_channels_from_values(arr.as_slice());
        }
        if let Ok(list) = v.get::<gst::List>() {
            return Self::spectrum_channels_from_values(list.as_slice());
        }
        Self::spectrum_scalar_from_value(v).map(|x| vec![vec![x]])
    }

    fn spectrum_channels_from_values(values: &[glib::SendValue]) -> Option<Vec<Vec<f32>>> {
        if values.is_empty() {
            return Some(Vec::new());
        }

        let mut scalar_channel = Vec::with_capacity(values.len());
        let mut all_scalar = true;
        for v in values {
            if let Some(x) = Self::spectrum_scalar_from_value(v) {
                scalar_channel.push(x);
            } else {
                all_scalar = false;
                break;
            }
        }
        if all_scalar {
            return Some(vec![scalar_channel]);
        }

        let mut channels = Vec::new();
        for v in values {
            if let Some(mut nested) = Self::spectrum_channels_from_value(v) {
                channels.append(&mut nested);
            }
        }
        if channels.is_empty() {
            None
        } else {
            Some(channels)
        }
    }

    fn query_output_format(&self) -> (Option<i32>, Option<i32>) {
        let sink: Option<gst::Element> = self.playbin.property("audio-sink");
        let Some(sink) = sink else {
            return (None, None);
        };
        let Some(pad) = sink.static_pad("sink") else {
            return (None, None);
        };
        let caps = pad.current_caps().or_else(|| pad.allowed_caps());
        let Some(caps) = caps else {
            return (None, None);
        };
        let Some(st) = caps.structure(0) else {
            return (None, None);
        };

        let rate = st.get::<i32>("rate").ok().filter(|v| *v > 0);
        let depth = st
            .get::<String>("format")
            .ok()
            .as_deref()
            .and_then(Self::parse_depth_from_format);
        (rate, depth)
    }

    fn maybe_emit_tag_update(
        &mut self,
        codec: Option<String>,
        bitrate: Option<i32>,
        rate: Option<i32>,
        depth: Option<i32>,
    ) {
        let mut changed = false;
        if let Some(c) = codec {
            if !c.is_empty() && c != self.last_codec {
                self.last_codec = c;
                changed = true;
            }
        }
        if let Some(br) = bitrate {
            if br > 0 && br != self.last_bitrate {
                self.last_bitrate = br;
                changed = true;
            }
        }
        if let Some(r) = rate {
            if r > 0 && r != self.last_rate {
                self.last_rate = r;
                changed = true;
            }
        }
        if let Some(d) = depth {
            if d > 0 && d != self.last_depth {
                self.last_depth = d;
                changed = true;
            }
        }
        if !changed {
            return;
        }
        let mut parts: Vec<String> = Vec::new();
        if !self.last_codec.is_empty() {
            parts.push(format!("codec={}", self.last_codec));
        }
        if self.last_bitrate > 0 {
            parts.push(format!("bitrate={}", self.last_bitrate));
        }
        if self.last_rate > 0 {
            parts.push(format!("rate={}", self.last_rate));
        }
        if self.last_depth > 0 {
            parts.push(format!("depth={}", self.last_depth));
        }
        // Always include parsed source format alongside the output format so the
        // UI can display the original media resolution (e.g. 24-bit/96kHz) rather
        // than the internal pipeline container format (e.g. S32LE = 32-bit).
        if self.source_rate > 0 {
            parts.push(format!("source_rate={}", self.source_rate));
        }
        if self.source_depth > 0 {
            parts.push(format!("source_depth={}", self.source_depth));
        }
        if !parts.is_empty() {
            self.emit_event(EVT_TAG, &parts.join(";"));
        }
    }

    fn reset_spectrum_timeline(&mut self) {
        self.spectrum_pos_s = 0.0;
        self.spectrum_len = 0;
        self.spectrum_ring_write = 0;
        self.spectrum_ring_count = 0;
        self.spectrum_vals = [0.0; SPECTRUM_BANDS_MAX];
        self.spectrum_left_vals = [0.0; SPECTRUM_BANDS_MAX];
        self.spectrum_right_vals = [0.0; SPECTRUM_BANDS_MAX];
        self.spectrum_ring_vals = [[0.0; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP];
        self.spectrum_ring_left_vals = [[0.0; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP];
        self.spectrum_ring_right_vals = [[0.0; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP];
        self.spectrum_ring_len = [0; SPECTRUM_RING_CAP];
        self.spectrum_ring_pos_s = [0.0; SPECTRUM_RING_CAP];
        self.spectrum_ring_seq = [0; SPECTRUM_RING_CAP];
    }

    fn set_spectrum_filter_enabled(&mut self, enabled: bool) {
        self.spectrum_enabled = enabled;
        if !enabled {
            self.reset_spectrum_timeline();
        }
        let _ = self.sync_audio_filter_graph();
    }

    /// Returns whether a DSP bin is currently attached as playbin's audio-filter.
    /// Queries playbin directly, so it is always in sync with GStreamer's internal
    /// state (e.g. after set_state(Null) resets the property automatically).
    fn is_filter_attached(&self) -> bool {
        self.playbin
            .property::<Option<gst::Element>>("audio-filter")
            .is_some()
    }

    fn sync_audio_filter_graph(&mut self) -> Result<(), String> {
        if self.audio_filter_rebuild_pending && self.audio_filter_graph_rebuild_is_safe() {
            self.audio_filter_graph = None;
            self.playbin
                .set_property("audio-filter", Option::<gst::Element>::None);
            self.audio_filter_rebuild_pending = false;
        }
        if self.audio_filter_graph.is_none() {
            self.audio_filter_graph = Some(DspGraphRuntime::build(&self.dsp_config)?);
        }
        // Snapshot attachment state *after* any rebuild-triggered detach but *before*
        // taking a mutable borrow on the graph (Rust borrow checker limitation).
        // is_filter_attached() queries playbin directly so this reflects true state.
        let filter_attached = self.is_filter_attached();
        let Some(graph) = self.audio_filter_graph.as_mut() else {
            if filter_attached {
                self.playbin
                    .set_property("audio-filter", Option::<gst::Element>::None);
            }
            return Ok(());
        };

        graph.set_spectrum_messages_enabled(self.spectrum_enabled);
        graph.apply_config(&self.dsp_config)?;

        if self.spectrum_enabled || self.dsp_config.has_active_processing() {
            if !filter_attached {
                let elem = graph.bin_element();
                self.playbin.set_property("audio-filter", &elem);
            }
            // Already attached; apply_config already hot-updated plugin properties.
        } else if filter_attached {
            self.playbin
                .set_property("audio-filter", Option::<gst::Element>::None);
        }
        Ok(())
    }

    fn refresh_audio_filter_graph(&mut self) -> Result<(), String> {
        self.sync_audio_filter_graph()
    }

    fn audio_filter_graph_rebuild_is_safe(&self) -> bool {
        let state = self.playbin.state(gst::ClockTime::from_mseconds(0)).1;
        // Paused is also safe: no data is flowing, and a brief pipeline
        // reconfiguration on the next resume is acceptable.
        matches!(state, gst::State::Null | gst::State::Ready | gst::State::Paused)
    }

    fn rebuild_audio_filter_graph(&mut self) -> Result<(), String> {
        self.audio_filter_graph = None;
        // New bin element; detach so sync will re-attach with the new element.
        self.playbin
            .set_property("audio-filter", Option::<gst::Element>::None);
        self.audio_filter_rebuild_pending = false;
        self.sync_audio_filter_graph()
    }

    fn set_peq_band_gain(&mut self, band_index: usize, gain_db: f64) -> c_int {
        let clamped = match self.dsp_config.peq.set_band_gain(band_index, gain_db) {
            Ok(value) => value,
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                return -2;
            }
        };
        match self.sync_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!(
                        "dsp-peq band={} gain_db={:.2} active={}",
                        band_index,
                        clamped,
                        self.dsp_config.has_active_processing()
                    ),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -3
            }
        }
    }

    fn reset_peq(&mut self) -> c_int {
        self.dsp_config.peq.reset();
        match self.sync_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, "dsp-peq reset");
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_dsp_master_enabled(&mut self, enabled: bool) -> c_int {
        let previous_config = self.dsp_config.clone();
        self.dsp_config.enabled = enabled;
        if self.audio_filter_graph_rebuild_is_safe() {
            match self.rebuild_audio_filter_graph() {
                Ok(()) => {
                    self.emit_event(
                        EVT_STATE,
                        &format!(
                            "dsp-master enabled={} active={} rebuild=1",
                            self.dsp_config.enabled,
                            self.dsp_config.has_active_processing()
                        ),
                    );
                    0
                }
                Err(err) => {
                    self.dsp_config = previous_config;
                    self.set_error(err.clone());
                    self.emit_event(EVT_ERROR, &err);
                    -2
                }
            }
        } else {
            self.audio_filter_rebuild_pending = true;
            self.emit_event(
                EVT_STATE,
                &format!(
                    "dsp-master enabled={} active={} rebuild=0 deferred=1",
                    self.dsp_config.enabled,
                    self.dsp_config.has_active_processing()
                ),
            );
            0
        }
    }

    fn set_dsp_order(&mut self, order_csv: &str) -> c_int {
        let previous_config = self.dsp_config.clone();
        let ids: Vec<&str> = order_csv
            .split(',')
            .map(|value| value.trim())
            .filter(|value| !value.is_empty())
            .collect();
        self.dsp_config.set_order_from_ids(&ids);
        if self.audio_filter_graph_rebuild_is_safe() {
            match self.rebuild_audio_filter_graph() {
                Ok(()) => {
                    self.emit_event(
                        EVT_STATE,
                        &format!("dsp-order {} rebuild=1", self.dsp_config.order_ids().join(",")),
                    );
                    0
                }
                Err(err) => {
                    self.dsp_config = previous_config;
                    self.set_error(err.clone());
                    self.emit_event(EVT_ERROR, &err);
                    -2
                }
            }
        } else {
            self.audio_filter_rebuild_pending = true;
            self.emit_event(
                EVT_STATE,
                &format!("dsp-order {} rebuild=0 deferred=1", self.dsp_config.order_ids().join(",")),
            );
            0
        }
    }

    fn set_peq_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.peq.set_enabled(enabled);
        match self.sync_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!(
                        "dsp-peq enabled={} active={}",
                        self.dsp_config.peq.enabled,
                        self.dsp_config.has_active_processing()
                    ),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_convolver_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.convolver.set_enabled(enabled);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!(
                        "dsp-convolver enabled={} active={} taps={}",
                        self.dsp_config.convolver.enabled,
                        self.dsp_config.has_active_processing(),
                        self.dsp_config.convolver.tap_count()
                    ),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_convolver_mix(&mut self, mix: f64) -> c_int {
        let clamped = self.dsp_config.convolver.set_mix(mix);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-convolver mix={:.3}", clamped));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_convolver_pre_delay(&mut self, ms: f64) -> c_int {
        let clamped = self.dsp_config.convolver.set_pre_delay_ms(ms);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-convolver pre_delay_ms={:.1}", clamped),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_limiter_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.limiter.set_enabled(enabled);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!(
                        "dsp-limiter enabled={} active={} threshold={:.3} ratio={:.2}",
                        self.dsp_config.limiter.enabled,
                        self.dsp_config.has_active_processing(),
                        self.dsp_config.limiter.threshold,
                        self.dsp_config.limiter.ratio
                    ),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_limiter_threshold(&mut self, threshold: f64) -> c_int {
        let clamped = self.dsp_config.limiter.set_threshold(threshold);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-limiter threshold={:.3}", clamped),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_limiter_ratio(&mut self, ratio: f64) -> c_int {
        let clamped = self.dsp_config.limiter.set_ratio(ratio);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-limiter ratio={:.2}", clamped),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_resampler_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.resampler.set_enabled(enabled);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-resampler enabled={enabled}"),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_resampler_target_rate(&mut self, rate: u32) -> c_int {
        self.dsp_config.resampler.set_target_rate(rate);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-resampler target_rate={rate}"),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_resampler_quality(&mut self, quality: i32) -> c_int {
        self.dsp_config.resampler.set_quality(quality);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-resampler quality={quality}"),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tape_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.tape.set_enabled(enabled);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tape enabled={enabled}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tape_drive(&mut self, drive: i32) -> c_int {
        self.dsp_config.tape.set_drive(drive);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tape drive={drive}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tape_tone(&mut self, tone: i32) -> c_int {
        self.dsp_config.tape.set_tone(tone);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tape tone={tone}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tape_warmth(&mut self, warmth: i32) -> c_int {
        self.dsp_config.tape.set_warmth(warmth);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tape warmth={warmth}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tube_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.tube.set_enabled(enabled);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tube enabled={enabled}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tube_drive(&mut self, drive: i32) -> c_int {
        self.dsp_config.tube.set_drive(drive);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tube drive={drive}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tube_bias(&mut self, bias: i32) -> c_int {
        self.dsp_config.tube.set_bias(bias);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tube bias={bias}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tube_sag(&mut self, sag: i32) -> c_int {
        self.dsp_config.tube.set_sag(sag);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tube sag={sag}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_tube_air(&mut self, air: i32) -> c_int {
        self.dsp_config.tube.set_air(air);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-tube air={air}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_widener_enabled(&mut self, enabled: bool) -> c_int {
        self.dsp_config.widener.set_enabled(enabled);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-widener enabled={enabled}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_widener_width(&mut self, width: i32) -> c_int {
        self.dsp_config.widener.set_width(width);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-widener width={width}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_widener_bass_mono_freq(&mut self, freq: i32) -> c_int {
        self.dsp_config.widener.set_bass_mono_freq(freq);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-widener bass_mono_freq={freq}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn set_widener_bass_mono_amount(&mut self, amount: i32) -> c_int {
        self.dsp_config.widener.set_bass_mono_amount(amount);
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, &format!("dsp-widener bass_mono_amount={amount}"));
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn lv2_add_slot(&mut self, uri: &str) -> Result<String, c_int> {
        let previous_config = self.dsp_config.clone();
        let slot_id = self.dsp_config.add_lv2_slot(uri);
        if self.audio_filter_graph_rebuild_is_safe() {
            match self.rebuild_audio_filter_graph() {
                Ok(()) => {
                    self.emit_event(
                        EVT_STATE,
                        &format!("dsp-lv2 add slot_id={slot_id} uri={uri} rebuild=1"),
                    );
                    Ok(slot_id)
                }
                Err(err) => {
                    self.dsp_config = previous_config;
                    self.set_error(err.clone());
                    self.emit_event(EVT_ERROR, &err);
                    Err(-2)
                }
            }
        } else {
            self.audio_filter_rebuild_pending = true;
            self.emit_event(
                EVT_STATE,
                &format!("dsp-lv2 add slot_id={slot_id} uri={uri} rebuild=0 deferred=1"),
            );
            Ok(slot_id)
        }
    }

    fn lv2_restore_slot(&mut self, slot_id: &str, uri: &str) -> c_int {
        let previous_config = self.dsp_config.clone();
        self.dsp_config.restore_lv2_slot(slot_id, uri);
        match self.rebuild_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-lv2 restore slot_id={slot_id} uri={uri}"),
                );
                0
            }
            Err(err) => {
                self.dsp_config = previous_config;
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn lv2_clear_slots_for_restore(&mut self) -> c_int {
        self.dsp_config.lv2_slots.clear();
        0
    }

    fn lv2_restore_slot_deferred(&mut self, slot_id: &str, uri: &str) -> c_int {
        if self.dsp_config.lv2_slot(slot_id).is_some() {
            return 0;
        }
        self.dsp_config.restore_lv2_slot(slot_id, uri);
        0
    }

    fn lv2_finish_restore_slots(&mut self) -> c_int {
        match self.rebuild_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, "dsp-lv2 restore-batch");
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn lv2_remove_slot(&mut self, slot_id: &str) -> c_int {
        let previous_config = self.dsp_config.clone();
        self.dsp_config.remove_lv2_slot(slot_id);
        if self.audio_filter_graph_rebuild_is_safe() {
            match self.rebuild_audio_filter_graph() {
                Ok(()) => {
                    self.emit_event(EVT_STATE, &format!("dsp-lv2 remove slot_id={slot_id} rebuild=1"));
                    0
                }
                Err(err) => {
                    self.dsp_config = previous_config;
                    self.set_error(err.clone());
                    self.emit_event(EVT_ERROR, &err);
                    -2
                }
            }
        } else {
            self.audio_filter_rebuild_pending = true;
            self.emit_event(EVT_STATE, &format!("dsp-lv2 remove slot_id={slot_id} rebuild=0 deferred=1"));
            0
        }
    }

    fn lv2_set_slot_enabled(&mut self, slot_id: &str, enabled: bool) -> c_int {
        let previous_config = self.dsp_config.clone();
        if let Some(slot) = self.dsp_config.lv2_slot_mut(slot_id) {
            slot.set_enabled(enabled);
        } else {
            return -2;
        }
        if self.audio_filter_graph_rebuild_is_safe() {
            match self.rebuild_audio_filter_graph() {
                Ok(()) => {
                    self.emit_event(
                        EVT_STATE,
                        &format!(
                            "dsp-lv2 enabled slot_id={slot_id} enabled={enabled} active={} rebuild=1",
                            self.dsp_config.has_active_processing()
                        ),
                    );
                    0
                }
                Err(err) => {
                    self.dsp_config = previous_config;
                    self.set_error(err.clone());
                    self.emit_event(EVT_ERROR, &err);
                    -3
                }
            }
        } else {
            self.audio_filter_rebuild_pending = true;
            self.emit_event(
                EVT_STATE,
                &format!(
                    "dsp-lv2 enabled slot_id={slot_id} enabled={enabled} active={} rebuild=0 deferred=1",
                    self.dsp_config.has_active_processing()
                ),
            );
            0
        }
    }

    fn lv2_set_port_value(&mut self, slot_id: &str, symbol: &str, value: f32) -> c_int {
        let previous_config = self.dsp_config.clone();
        if let Some(slot) = self.dsp_config.lv2_slot_mut(slot_id) {
            slot.set_port_value(symbol, value);
        } else {
            return -2;
        }
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!("dsp-lv2 port slot_id={slot_id} symbol={symbol} value={value}"),
                );
                0
            }
            Err(err) => {
                self.dsp_config = previous_config;
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -3
            }
        }
    }

    fn load_convolver_ir(&mut self, path: &str) -> c_int {
        let mut updated = self.dsp_config.convolver.clone();
        if let Err(err) = updated.load_from_file(path) {
            self.set_error(err.clone());
            self.emit_event(EVT_ERROR, &err);
            return -2;
        }
        self.dsp_config.convolver = updated;
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(
                    EVT_STATE,
                    &format!(
                        "dsp-convolver load path={} taps={}",
                        self.dsp_config.convolver.impulse_path,
                        self.dsp_config.convolver.tap_count()
                    ),
                );
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -3
            }
        }
    }

    fn clear_convolver_ir(&mut self) -> c_int {
        self.dsp_config.convolver.clear();
        match self.refresh_audio_filter_graph() {
            Ok(()) => {
                self.emit_event(EVT_STATE, "dsp-convolver cleared");
                0
            }
            Err(err) => {
                self.set_error(err.clone());
                self.emit_event(EVT_ERROR, &err);
                -2
            }
        }
    }

    fn parse_spectrum_structure(&mut self, s: &gst::StructureRef, msg_ts_s: Option<f64>) {
        if !self.spectrum_enabled {
            return;
        }
        let sname = s.name().to_ascii_lowercase();
        if !sname.contains("spectrum") {
            return;
        }
        self.spectrum_seen_msgs = self.spectrum_seen_msgs.wrapping_add(1);
        let channels = s
            .value("magnitude")
            .ok()
            .and_then(Self::spectrum_channels_from_value);
        let mut mono = [0.0f32; SPECTRUM_BANDS_MAX];
        let mut left = [0.0f32; SPECTRUM_BANDS_MAX];
        let mut right = [0.0f32; SPECTRUM_BANDS_MAX];
        let mut n = 0usize;
        if let Some(channels) = channels {
            let channel_count = channels.len().max(1);
            n = channels
                .iter()
                .map(|ch| ch.len())
                .max()
                .unwrap_or(0)
                .min(SPECTRUM_BANDS_MAX);
            for i in 0..n {
                let mut sum = 0.0f32;
                let mut present = 0usize;
                for ch in &channels {
                    if i < ch.len() {
                        sum += ch[i];
                        present += 1;
                    }
                }
                if present > 0 {
                    mono[i] = sum / (present as f32);
                }
                if let Some(ch0) = channels.get(0) {
                    if i < ch0.len() {
                        left[i] = ch0[i];
                    }
                }
                if let Some(ch1) = channels.get(1) {
                    if i < ch1.len() {
                        right[i] = ch1[i];
                    } else {
                        right[i] = left[i];
                    }
                } else {
                    right[i] = left[i];
                }
            }
            let _ = channel_count;
        }

        if n == 0 {
            if self.spectrum_seen_msgs % 120 == 0 {
                self.emit_event(
                    EVT_STATE,
                    &format!(
                        "spectrum-msgs={} parsed={}",
                        self.spectrum_seen_msgs, self.spectrum_msg_count
                    ),
                );
            }
            return;
        }
        // Prefer spectrum-structure carried timeline. Fallback to message ts, then
        // to pull-time query_position.
        let mut frame_pos_s = self.spectrum_pos_s;
        let mut ts_src = "last";
        if let Some((ts, src)) = Self::spectrum_time_from_structure(s) {
            frame_pos_s = ts;
            ts_src = src;
        } else if let Some(ts) = msg_ts_s {
            if ts.is_finite() && ts >= 0.0 {
                frame_pos_s = ts;
                ts_src = "msg-ts";
            }
        } else if let Some(pos) = self.playbin.query_position::<gst::ClockTime>() {
            frame_pos_s = (pos.nseconds() as f64) / 1_000_000_000.0;
            ts_src = "query-pos";
        }
        // New track / backward seek can leave a few stale spectrum messages in the
        // bus after the caller has already reset its local cursor. Drop the old
        // ring immediately so `get_spectrum_frames_since(0)` does not replay the
        // previous timeline on every recovery tick.
        if self.spectrum_len > 0 && frame_pos_s.is_finite() && frame_pos_s >= 0.0 {
            let prev_pos_s = self.spectrum_pos_s;
            if prev_pos_s.is_finite() && frame_pos_s < (prev_pos_s - 0.25) {
                self.reset_spectrum_timeline();
            }
        }
        self.spectrum_pos_s = frame_pos_s;

        self.spectrum_vals[..n].copy_from_slice(&mono[..n]);
        self.spectrum_left_vals[..n].copy_from_slice(&left[..n]);
        self.spectrum_right_vals[..n].copy_from_slice(&right[..n]);
        self.spectrum_len = n;
        self.spectrum_seq = self.spectrum_seq.wrapping_add(1);
        let ridx = self.spectrum_ring_write;
        self.spectrum_ring_vals[ridx] = [0.0; SPECTRUM_BANDS_MAX];
        self.spectrum_ring_left_vals[ridx] = [0.0; SPECTRUM_BANDS_MAX];
        self.spectrum_ring_right_vals[ridx] = [0.0; SPECTRUM_BANDS_MAX];
        self.spectrum_ring_vals[ridx][..n].copy_from_slice(&mono[..n]);
        self.spectrum_ring_left_vals[ridx][..n].copy_from_slice(&left[..n]);
        self.spectrum_ring_right_vals[ridx][..n].copy_from_slice(&right[..n]);
        self.spectrum_ring_len[ridx] = n as u16;
        self.spectrum_ring_pos_s[ridx] = frame_pos_s;
        self.spectrum_ring_seq[ridx] = self.spectrum_seq;
        self.spectrum_ring_write = (self.spectrum_ring_write + 1) % SPECTRUM_RING_CAP;
        self.spectrum_ring_count = (self.spectrum_ring_count + 1).min(SPECTRUM_RING_CAP);
        self.spectrum_msg_count = self.spectrum_msg_count.wrapping_add(1);
        if self.spectrum_msg_count % 120 == 0 {
            let q_s = self
                .playbin
                .query_position::<gst::ClockTime>()
                .map(|p| (p.nseconds() as f64) / 1_000_000_000.0)
                .unwrap_or(-1.0);
            self.emit_event(
                EVT_STATE,
                &format!(
                    "spectrum-ts src={} frame={:.3}s query={:.3}s delta={:.3}s",
                    ts_src,
                    frame_pos_s,
                    q_s,
                    if q_s >= 0.0 { q_s - frame_pos_s } else { -1.0 }
                ),
            );
        }
        if self.spectrum_msg_count % 120 == 0 {
            self.emit_event(
                EVT_STATE,
                &format!("spectrum-frames={}", self.spectrum_msg_count),
            );
        }
    }

    fn new() -> Result<Self, String> {
        GST_INIT.call_once(|| {
            let _ = gst::init();
        });

        let Some(playbin) = gst::ElementFactory::make("playbin")
            .name("rust-audio-player")
            .build()
            .ok()
        else {
            return Err("failed to create playbin".to_string());
        };

        // Test helper: bypass real audio device to make CI/sandbox verification deterministic.
        if env::var("HIRESTI_RUST_AUDIO_FAKE_SINK")
            .ok()
            .map(|v| matches!(v.as_str(), "1" | "true" | "yes" | "on"))
            .unwrap_or(false)
        {
            if let Some(fake) = gst::ElementFactory::make("fakesink")
                .name("rust-audio-fakesink")
                .build()
                .ok()
            {
                playbin.set_property("audio-sink", &fake);
            }
        }

        let media_epoch = Arc::new(AtomicU64::new(0));
        let media_active = Arc::new(AtomicBool::new(false));
        let eos_stamps: Arc<Mutex<VecDeque<(gst::Message, u64, Arc<FatalAttempt>)>>> =
            Arc::new(Mutex::new(VecDeque::new()));
        let fatal_bus = Arc::new(Mutex::new(FatalBusState::new()));

        let playbin_bin = playbin.clone().downcast::<gst::Bin>()
            .map_err(|_| "playbin is not a GstBin".to_string())?;

        let registration = fatal_bus.clone();
        playbin_bin.connect_deep_element_added(move |_root, _parent, element| {
            if let Ok(mut state) = registration.lock() {
                state.register(element.upcast_ref::<gst::Object>());
            }
        });

        let retirement = fatal_bus.clone();
        playbin_bin.connect_deep_element_removed(move |_root, _parent, element| {
            if let Ok(mut state) = retirement.lock() {
                state.detach(element.upcast_ref::<gst::Object>());
            }
        });

        let source_registration = fatal_bus.clone();
        playbin.connect("source-setup", false, move |values| {
            if let Some(element) = values.get(1)
                .and_then(|value| value.get::<gst::Element>().ok())
            {
                if let Ok(mut state) = source_registration.lock() {
                    state.register(element.upcast_ref::<gst::Object>());
                }
            }
            None
        });

        // Elevate GStreamer streaming thread (decode/demux) priority.
        //
        // GStreamer posts GST_MESSAGE_STREAM_STATUS with type Enter from within
        // the streaming thread just before it starts running.  A sync handler
        // is invoked in the posting thread's context, so `nice(-5)` applies to
        // the streaming thread that called gst_bus_post().  This does not
        // require elevated privileges (nice range [-20,19]; -5 is reachable by
        // any process within its default nice range of [0,19]).
        if let Some(bus) = playbin.bus() {
            let eos_media_epoch = media_epoch.clone();
            let eos_media_active = media_active.clone();
            let eos_posted = eos_stamps.clone();
            let fatal = fatal_bus.clone();

            bus.set_sync_handler(move |_bus, msg| {
                if publish_fatal_bus_message(&fatal, msg) {
                    // The retained publication diagnostic is the single
                    // delivery path for this intercepted error.
                    return gst::BusSyncReply::Drop;
                }
                if let gst::MessageView::StreamStatus(ss) = msg.view() {
                    if ss.get().0 == gst::StreamStatusType::Enter {
                        unsafe { libc::nice(-5) };
                    }
                }
                if let gst::MessageView::Eos(..) = msg.view() {
                    // The synchronous handler runs on the posting thread. It
                    // captures identity before the asynchronous bus pump runs.
                    let epoch = eos_media_epoch.load(Ordering::Acquire);
                    if epoch != 0 && eos_media_active.load(Ordering::Acquire) {
                        if let Ok(state) = fatal.lock() {
                            if let Some(owner) =
                                state.eos_owner(msg.seqnum())
                            {
                                if let Ok(mut pending) = eos_posted.lock() {
                                    if pending.len() >= 64 {
                                        pending.pop_front();
                                    }
                                    pending.push_back((
                                        msg.clone(), epoch, owner.clone(),
                                    ));
                                }
                            }
                        }
                    }
                }
                gst::BusSyncReply::Pass
            });
        } else {
            return Err("playbin has no application bus".to_string());
        }

        let dsp_config = DspGraphConfig::default();
        let mut audio_filter_graph = DspGraphRuntime::build(&dsp_config).ok();
        if let Some(ref mut graph) = audio_filter_graph {
            graph.set_spectrum_messages_enabled(true);
            let _ = graph.apply_config(&dsp_config);
            let elem = graph.bin_element();
            playbin.set_property("audio-filter", &elem);
        }

        Ok(Self {
            playbin,
            audio_filter_graph,
            audio_filter_rebuild_pending: false,
            dsp_config,
            uri: String::new(),
            last_error: None,
            event_cb: None,
            event_cb_v2: None,
            event_user_data: ptr::null_mut(),
            media_epoch,
            media_active,
            eos_stamps,
            fatal_bus,
            completion_delivery: CompletionDelivery::default(),
            playback_rate: 1.0,
            pitch_semitones: 0.0,
            spectrum_seq: 0,
            spectrum_pos_s: 0.0,
            spectrum_vals: [0.0; SPECTRUM_BANDS_MAX],
            spectrum_left_vals: [0.0; SPECTRUM_BANDS_MAX],
            spectrum_right_vals: [0.0; SPECTRUM_BANDS_MAX],
            spectrum_len: 0,
            spectrum_ring_vals: [[0.0; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP],
            spectrum_ring_left_vals: [[0.0; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP],
            spectrum_ring_right_vals: [[0.0; SPECTRUM_BANDS_MAX]; SPECTRUM_RING_CAP],
            spectrum_ring_len: [0; SPECTRUM_RING_CAP],
            spectrum_ring_pos_s: [0.0; SPECTRUM_RING_CAP],
            spectrum_ring_seq: [0; SPECTRUM_RING_CAP],
            spectrum_ring_write: 0,
            spectrum_ring_count: 0,
            spectrum_seen_msgs: 0,
            spectrum_msg_count: 0,
            element_msg_seen: 0,
            fmt_probe_tick: 0,
            last_codec: String::new(),
            last_bitrate: 0,
            last_rate: 0,
            last_depth: 0,
            source_rate: 0,
            source_depth: 0,
            preferred_output_format: String::new(),
            spectrum_enabled: true,
            mmap_sink: None,
            output_mmap_realtime_priority: ALSA_MMAP_RT_PRIORITY_DEFAULT,
            output_driver: String::new(),
            output_device: None,
            output_buffer_us: 100_000,
            output_latency_us: 10_000,
            output_exclusive: false,
        })
    }

    fn set_error(&mut self, msg: impl Into<String>) {
        self.last_error = Some(msg.into());
    }

    fn output_driver_is_mmap(&self) -> bool {
        driver_is_alsa_mmap(&self.output_driver)
    }

    fn cancel_mmap_source(&self) {
        if let Some(mmap) = self.mmap_sink.as_ref() {
            rem2n10g_transition(&mmap.prime_gate, REM2N10G_STOP);
            mmap.intake_fence.cut(MMAP_FENCE_CLOSED, false);
            mmap.playback_intent.store(false, Ordering::Release);
        }
    }

    fn set_state(&mut self, state: gst::State) -> c_int {
        self.completion_delivery.invalidate();
        if let Some(mmap) = self.mmap_sink.as_ref() {
            match state {
                gst::State::Playing => {
                    if mmap.intake_fence.word() & MMAP_FENCE_MASK == MMAP_FENCE_CLOSED {
                        let text = "alsa-mmap source requires completed NULL before replay";
                        self.set_error(text);
                        self.emit_event(EVT_ERROR, text);
                        return -4;
                    }
                }
                gst::State::Paused => rem2n10g_transition(&mmap.prime_gate, REM2N10G_PAUSED),
                _ => self.cancel_mmap_source(),
            }
        }
        match self.playbin.set_state(state) {
            Ok(_) => {
                if let Some(mmap) = self.mmap_sink.as_ref() {
                    if state == gst::State::Playing {
                        rem2n10g_transition(&mmap.prime_gate, REM2N10G_PLAYING);
                    } else if state == gst::State::Null {
                        mmap.intake_fence.cut(MMAP_FENCE_OPEN, false);
                    }
                    mmap.playback_intent
                        .store(state == gst::State::Playing, Ordering::Release);
                }
                self.emit_event(EVT_STATE, &format!("{state:?}"));
                0
            }
            Err(e) => {
                // Fail closed if GStreamer rejects a requested Playing state.
                self.cancel_mmap_source();
                self.set_error(format!("set_state failed: {e}"));
                self.emit_event(EVT_ERROR, &format!("set_state failed: {e}"));
                -4
            }
        }
    }

    fn notification_attempt_id(&self) -> u64 {
        self.fatal_attempt()
            .map_or(0, |attempt| attempt.notification_id)
    }

    fn emit_event_with_provenance(
        &self,
        evt: c_int,
        msg: &str,
        provenance: c_int,
        attempt_id: u64,
    ) {
        if let Some(cb) = self.event_cb_v2 {
            let text = CString::new(msg).ok();
            let pointer = text.as_ref()
                .map_or(ptr::null(), |value| value.as_ptr());
            cb(
                evt,
                pointer,
                provenance,
                attempt_id,
                self.event_user_data,
            );
            return;
        }

        // Preserve the legacy callback contract for old consumers.
        if let Some(cb) = self.event_cb {
            if let Ok(cmsg) = CString::new(msg) {
                cb(evt, cmsg.as_ptr(), self.event_user_data);
            } else {
                cb(evt, ptr::null(), self.event_user_data);
            }
        }
    }

    fn emit_event(&self, evt: c_int, msg: &str) {
        self.emit_event_with_provenance(
            evt,
            msg,
            FD02_NOTIFY_ORDINARY,
            self.notification_attempt_id(),
        );
    }

    fn mmap_writer_failed(&self) -> bool {
        self.mmap_sink.as_ref().is_some_and(|sink| {
            sink.events.lock()
                .map(|state| state.failed)
                .unwrap_or(true)
        })
    }

    fn drain_mmap_events_for_activation(
        &mut self,
        require_live: bool,
    ) {
        let Some(events) = self.mmap_sink.as_ref()
            .map(|sink| sink.events.clone())
        else {
            return;
        };

        let current = self.fatal_attempt();
        let current_id = current.as_ref()
            .map_or(0, |attempt| attempt.notification_id);

        let (drained, unavailable) = match events.lock() {
            Ok(mut state) => take_mmap_worker_notifications(
                &mut state, current_id, require_live,
            ),
            Err(_) => (Vec::new(), require_live),
        };

        for (evt, text, provenance, attempt_id) in drained {
            if evt == EVT_ERROR
                && provenance != FD02_NOTIFY_HISTORICAL
            {
                self.set_error(text.clone());
            }

            self.emit_event_with_provenance(
                evt, &text, provenance, attempt_id,
            );
        }

        if unavailable {
            if let Some(attempt) = current.as_ref() {
                if attempt.veto_without_diagnostic() {
                    let text =
                        "alsa-mmap writer unavailable after terminal failure";

                    self.set_error(text);
                    self.emit_event_with_provenance(
                        EVT_ERROR,
                        text,
                        FD02_NOTIFY_OUTPUT_UNAVAILABLE,
                        current_id,
                    );
                }
            }
        }
    }

    fn drain_mmap_events(&mut self) {
        let require_live =
            self.media_active.load(Ordering::Acquire);

        self.drain_mmap_events_for_activation(require_live);
    }

    fn fatal_attempt(&self) -> Option<Arc<FatalAttempt>> {
        self.fatal_bus.lock().ok()?.current.clone()
    }

    fn ensure_fatal_attempt(&mut self) {
        let diagnostics: Vec<String> = match self.fatal_bus.lock() {
            Ok(mut state) => {
                state.ensure_attempt();
                state.inactive_errors.drain(..).collect()
            }
            Err(_) => return,
        };

        for text in diagnostics {
            // Retained inactive diagnostics have no authority
            // over the newly created attempt.
            if self.event_cb_v2.is_none() {
                self.set_error(text.clone());
            }
            self.emit_event_with_provenance(
                EVT_ERROR, &text, FD02_NOTIFY_HISTORICAL, 0,
            );
        }
    }

    fn prepare_fd02_fresh_play(&mut self) -> c_int {
        let diagnostics = match self.fatal_bus.lock() {
            Ok(mut state) => {
                if !state.needs_fresh_play() {
                    return 0;
                }

                // Preserve errors from the failed activation before
                // retiring it. First Play and ordinary Resume do
                // not take this path.
                let diagnostics = state.take_errors();
                state.retire();
                diagnostics
            }
            Err(_) => return -4,
        };

        self.media_active.store(false, Ordering::Release);
        self.clear_fatal_terminal_stamps();

        for text in diagnostics {
            // These diagnostics belonged to the retired activation.
            if self.event_cb_v2.is_none() {
                self.set_error(text.clone());
            }
            self.emit_event_with_provenance(
                EVT_ERROR, &text, FD02_NOTIFY_HISTORICAL, 0,
            );
        }

        // A terminal attempt is not rearmed over the same live work.
        // Use the existing Engine NULL transition, including mmap
        // cancellation and fence reset, and verify completion.
        let rc = self.set_state(gst::State::Null);

        let rc = if rc == 0 {
            self.checked_fatal_null()
        } else {
            rc
        };

        if rc != 0 {
            if let Ok(mut state) = self.fatal_bus.lock() {
                state.play_failed = true;
            }
            return rc;
        }

        self.ensure_fatal_attempt();
        0
    }

    fn clear_fatal_terminal_stamps(&mut self) {
        if let Ok(mut pending) = self.eos_stamps.lock() {
            pending.clear();
        }

        if let Some(mmap) = self.mmap_sink.as_mut() {
            mmap.aggregate = None;
        }
    }

    fn retire_fatal_attempt(&mut self) {
        if let Ok(mut state) = self.fatal_bus.lock() {
            state.retire();
        }

        self.clear_fatal_terminal_stamps();
    }

    fn observe_fatal_errors(&mut self) {
        let diagnostics = match self.fatal_bus.lock() {
            Ok(mut state) => state.take_provenance_errors(),
            Err(_) => return,
        };

        for (provenance, attempt_id, text) in diagnostics {
            if provenance != FD02_NOTIFY_HISTORICAL
                || self.event_cb_v2.is_none()
            {
                self.set_error(text.clone());
            }
            self.emit_event_with_provenance(
                EVT_ERROR, &text, provenance, attempt_id,
            );
        }
    }

    fn checked_fatal_null(&mut self) -> c_int {
        let result = self.playbin.set_state(gst::State::Null);

        if result.is_err()
            || self.playbin.state(gst::ClockTime::from_mseconds(500)).1
                != gst::State::Null
        {
            let text = "GStreamer NULL transition failed before activation change";
            self.set_error(text);
            self.emit_event(EVT_ERROR, text);
            return -4;
        }

        FatalBusState::confirm_null_producers(
            &self.fatal_bus,
        );

        0
    }

    fn emit_committed_completion(
        &self,
        media: u64,
        attempt_id: u64,
    ) {
        self.emit_event_with_provenance(
            EVT_EOS,
            &format!("eos:epoch:{media}"),
            FD02_NOTIFY_COMMITTED,
            attempt_id,
        );
    }

    fn current_completion_receipt(&self) -> u64 {
        let Some(receipt) = self.completion_delivery.receipt.as_ref() else { return 0; };
        let media = self.media_epoch.load(Ordering::Acquire);
        let sink = self.mmap_sink.as_ref().map(|mmap| (
            &mmap.intake_fence, mmap.prime_gate.load(Ordering::Acquire),
        ));
        receipt.current_id(media, sink)
    }

    fn claim_completion_effect(&mut self, id: u64, effect: u32) -> bool {
        let Some(receipt) = self.completion_delivery.receipt.as_mut() else { return false; };
        let media = self.media_epoch.load(Ordering::Acquire);
        let sink = self.mmap_sink.as_ref().map(|mmap| (
            &mmap.intake_fence, mmap.prime_gate.load(Ordering::Acquire),
        ));
        receipt.claim(id, media, sink, effect)
    }

    fn dispatch_mmap_result(&mut self) {
        let Some(mmap) = self.mmap_sink.as_ref() else { return; };
        let media = self.media_epoch.load(Ordering::Acquire);
        let play = mmap.prime_gate.load(Ordering::Acquire);
        let word = mmap.intake_fence.word();
        if !self.media_active.load(Ordering::Acquire)
            || !rem2n10k_may_drain_eos(media, media, play)
            || mmap.aggregate != Some((media, word))
        {
            return;
        }
        let stamp = mmap.intake_fence.completion_stamp(word)
            .or_else(|| mmap.intake_fence.receipt(word).map(|eos| (eos, 0)));
        let Some((eos, revision)) = stamp else { return; };
        let Some(result) = mmap.intake_fence.take_result(media, word, play) else { return; };
        match result.outcome {
            Ok(frames) => {
                let Some(attempt) = self.fatal_attempt() else { return; };

                let committed = attempt.try_commit(|| {
                    if !self.media_active.load(Ordering::Acquire)
                        || self.media_epoch.load(Ordering::Acquire) != media
                        || mmap.prime_gate.load(Ordering::Acquire) != play
                        || mmap.aggregate != Some((media, word))
                        || self.completion_delivery.last_id == u64::MAX
                        || !mmap.intake_fence.claim_success(word, eos, revision)
                    {
                        return false;
                    }

                    let owner = CompletionMmapOwner {
                        fence: Arc::clone(&mmap.intake_fence),
                        word, play, eos, revision,
                    };

                    self.completion_delivery.publish(media, Some(owner));
                    mmap.playback_intent.store(false, Ordering::Release);
                    self.media_active.store(false, Ordering::Release);
                    true
                });

                if committed {
                    eprintln!("[pi6-2] writer-claim media={media} ns={} frames={frames}", result.completed_ns);
                    self.emit_committed_completion(
                        media, attempt.notification_id,
                    );
                }
            }
            Err(rc) => {
                let text = format!("alsa-mmap natural completion incomplete: {}", format_errno(rc.saturating_neg()));
                self.set_error(text.clone());
                self.emit_event(EVT_ERROR, &text);
            }
        }
    }

    fn pump_events(&mut self) -> c_int {
        self.drain_mmap_events();
        self.observe_fatal_errors();
        let Some(bus) = self.playbin.bus() else {
            return 0;
        };
        let mut count = 0;
        let max_per_tick = 128;
        while let Some(msg) = bus.timed_pop(gst::ClockTime::from_mseconds(0)) {
            count += 1;
            match msg.view() {
                gst::MessageView::Eos(..) => {
                    let stamped = self.eos_stamps.lock().ok().and_then(|mut pending| {
                        let index = pending.iter().position(|(posted, _, _)| {
                            posted.as_ptr() == msg.as_ptr()
                        })?;
                        pending.remove(index)
                    });

                    if let Some((_posted, epoch, attempt)) = stamped {
                        if !self.fatal_attempt().is_some_and(|current| {
                            Arc::ptr_eq(&current, &attempt)
                        }) {
                            continue;
                        }
                        // Drop late EOS after a URI change/stop, even if it
                        // was already posted before the new track began.
                        if eos_epoch_current(epoch, self.media_epoch.load(Ordering::Acquire))
                            && self.media_active.load(Ordering::Acquire)
                        {
                            if self.output_driver_is_mmap() {
                                if let Some(mmap) = self.mmap_sink.as_mut() {
                                    let word = mmap.intake_fence.word();
                                    if mmap.intake_fence.receipt(word) == Some(msg.seqnum()) {
                                        mmap.aggregate = Some((epoch, word));
                                    } else {
                                        eprintln!("[pi6-2] aggregate EOS ownership unresolved media={epoch} word={word}");
                                    }
                                }
                            } else {
                                let committed = attempt.try_commit(|| {
                                    if !self.media_active.load(Ordering::Acquire)
                                        || self.media_epoch.load(Ordering::Acquire) != epoch
                                        || self.completion_delivery.last_id == u64::MAX
                                    {
                                        return false;
                                    }

                                    self.completion_delivery.publish(epoch, None);
                                    self.media_active.store(false, Ordering::Release);
                                    true
                                });

                                if committed {
                                    self.emit_committed_completion(
                                        epoch, attempt.notification_id,
                                    );
                                }
                            }
                        }
                    }
                }
                gst::MessageView::Error(err) => {
                    // This branch is a coverage-failure diagnostic, not
                    // evidence of publication-time producer ownership.
                    let text = format!(
                        "{} ({:?})",
                        err.error(),
                        err.debug().unwrap_or_else(|| "no-debug".into())
                    );

                    eprintln!("[fd02] UNINTERCEPTED_BUS_ERROR: {text}");

                    let deliver = if let Some(attempt) = self.fatal_attempt() {
                        attempt.publish_unresolved(text.clone())
                    } else {
                        self.set_error(text.clone());
                        self.emit_event(EVT_ERROR, &text);
                        false
                    };

                    if deliver {
                        self.observe_fatal_errors();
                    }
                }
                gst::MessageView::StateChanged(sc) => {
                    // Keep only playbin state-change noise.
                    let is_self = msg
                        .src()
                        .map(|s| s.name() == self.playbin.name())
                        .unwrap_or(false);
                    if is_self {
                        self.emit_event(EVT_STATE, &format!("{:?}", sc.current()));
                        // Opportunistically consume a pending DSP rebuild on any
                        // state transition. sync_audio_filter_graph checks is_safe()
                        // internally and no-ops if the new state is not suitable.
                        if self.audio_filter_rebuild_pending {
                            let _ = self.sync_audio_filter_graph();
                        }
                    }
                }
                gst::MessageView::Element(elm) => {
                    if let Some(st) = elm.structure() {
                        self.element_msg_seen = self.element_msg_seen.wrapping_add(1);
                        if self.element_msg_seen <= 4 || self.element_msg_seen % 240 == 0 {
                            self.emit_event(EVT_STATE, &format!("elem-msg:{}", st.name()));
                        }
                        self.parse_spectrum_structure(st, None);
                    }
                }
                gst::MessageView::Tag(t) => {
                    let text = t.tags().to_string();
                    let codec = Self::parse_tag_text_value(&text, "audio-codec")
                        .or_else(|| Self::parse_tag_text_value(&text, "codec"));
                    let bitrate = Self::parse_tag_text_value(&text, "bitrate")
                        .and_then(|v| v.parse::<i32>().ok())
                        .filter(|v| *v > 0);
                    // Prefer extracting source format directly from full TAG payload.
                    let (tr, td) = Self::parse_source_rate_depth_from_codec_text(&text);
                    if let Some(v) = tr {
                        if v > 0 {
                            self.source_rate = v;
                        }
                    }
                    if let Some(v) = td {
                        if v > 0 {
                            self.source_depth = v;
                        }
                    }
                    if let Some(ref c) = codec {
                        let (sr, sd) = Self::parse_source_rate_depth_from_codec_text(c);
                        if let Some(v) = sr {
                            if v > 0 {
                                self.source_rate = v;
                            }
                        }
                        if let Some(v) = sd {
                            if v > 0 {
                                self.source_depth = v;
                            }
                        }
                    }
                    self.maybe_emit_tag_update(codec, bitrate, None, None);
                }
                _ => {}
            }
            if count >= max_per_tick {
                break;
            }
        }
        self.dispatch_mmap_result();
        self.observe_fatal_errors();
        self.fmt_probe_tick = self.fmt_probe_tick.wrapping_add(1);
        if self.fmt_probe_tick % 10 == 0 {
            let (rate, depth) = self.query_output_format();
            self.maybe_emit_tag_update(None, None, rate, depth);
        }
        count
    }

    /// Stop the mmap writer thread (if running) and wait for it to exit.
    /// Must be called after playbin is set to NULL so the appsink sees EOS
    /// and the thread can unblock from pull-sample.
    fn stop_mmap_sink(&mut self) {
        if let Some(mut ms) = self.mmap_sink.take() {
            ms.stop.store(true, Ordering::Relaxed);
            if let Some(t) = ms.thread.take() {
                let _ = t.join();
            }

            // A retired sink cannot authenticate the new output.
            // Preserve diagnostics even when its queue is destroyed.
            let drained = match ms.events.lock() {
                Ok(mut state) => state.pending.drain(..)
                    .collect::<Vec<_>>(),
                Err(_) => Vec::new(),
            };

            for (evt, text, origin) in drained {
                if evt == EVT_ERROR {
                    let id = origin.map_or(
                        0, |origin| origin.attempt_id,
                    );

                    eprintln!(
                        "[fd02] retired mmap worker diagnostic attempt={id}: {text}"
                    );

                    if self.event_cb_v2.is_some() {
                        self.emit_event_with_provenance(
                            EVT_ERROR,
                            &text,
                            FD02_NOTIFY_HISTORICAL,
                            id,
                        );
                    }
                }
            }
        }
    }

    /// Build an `appsink` element whose output is consumed by a background
    /// thread that writes to ALSA via mmap (zero kernel-copy path).
    ///
    /// Caps are fixed to `audio/x-raw, format=S32LE, layout=interleaved`
    /// (rate unconstrained — the thread opens ALSA with the actual source rate).
    /// GStreamer's internal `audioconvert` will handle format conversion upstream.
    ///
    /// Returns `(appsink_element, MmapSink)` on success.
    fn build_appsink_mmap(
        &self,
        device: Option<&str>,
        buffer_us: i32,
        latency_us: i32,
        preferred_output_format: &str,
        realtime_priority: i32,
    ) -> Result<(gst::Element, MmapSink), String> {
        let dev = device.unwrap_or("hw:0,0").to_string();
        let audio_format = mmap_audio_format_from_preference(preferred_output_format);

        let period_us = if latency_us > 0 { latency_us } else { 10_000 };
        let target_buffer_us = if buffer_us > 0 { buffer_us } else { 100_000 };
        let queue_buffers = if target_buffer_us <= 20_000 {
            4u32
        } else {
            8u32
        };
        let accum_capacity_bytes = frames_for_duration_us(
            target_buffer_us.max(period_us * 2),
            ALSA_MMAP_ACCUM_RATE_BUDGET_HZ,
            64,
            192_000,
        )
        .saturating_mul(audio_format.frame_bytes)
        .saturating_mul((queue_buffers as usize).max(4))
        .saturating_mul(2)
        .clamp(256 * 1024, 2 * 1024 * 1024);

        // Build appsink — format is pinned so the mmap writer can copy frames
        // directly into the ALSA ring without an extra repack step.
        let appsink = gst::ElementFactory::make("appsink")
            .name("rust-mmap-appsink")
            .build()
            .map_err(|e| format!("appsink unavailable: {e}"))?;

        let caps = gst::Caps::builder("audio/x-raw")
            .field("format", audio_format.gst_format)
            .field("layout", "interleaved")
            .field("channels", 2i32)
            .build();
        appsink.set_property("caps", &caps);
        // The mmap writer thread already blocks on ALSA hardware pacing, so do
        // not add a second clock gate at appsink.
        appsink.set_property("sync", false);
        // Timed pull mode: the writer thread polls appsink directly so it can
        // react promptly to URI changes and shutdown.
        appsink.set_property("emit-signals", false);
        // Keep bounded headroom so short ALSA hiccups do not stall upstream
        // spectrum/filter production immediately.
        appsink.set_property("max-buffers", queue_buffers);
        // Keep the buffer-count bound authoritative: appsink time
        // accounting can remain above its limit after a flushing seek
        // even when the queue contains no buffers or bytes.
        appsink.set_property("max-time", 0u64);
        appsink.set_property("drop", false);
        appsink.set_property("wait-on-eos", false);

        // Wrap appsink with audiobuffersplit so that large decoder buffers (e.g.
        // FLAC default block size of 4096 samples ≈ 93 ms at 44100 Hz) are split
        // into uniform ~16 ms chunks matching the spectrum element's interval.
        // Without this, spectrum messages arrive in batches separated by long gaps,
        // causing the waveform visualisation to appear over-smoothed.
        // Falls back to bare appsink when the plugin is not available.
        let sink_element: gst::Element = 'build_sink: {
            let Ok(splitter) = gst::ElementFactory::make("audiobuffersplit")
                .name("rust-mmap-bufsplit")
                .build()
            else {
                eprintln!("[alsa-mmap] audiobuffersplit unavailable; spectrum detail may be reduced");
                break 'build_sink appsink.clone();
            };
            // 16 ms matches the spectrum element's interval property.
            let _ = splitter.set_property_from_str("output-buffer-duration", "16/1000");
            let bin = gst::Bin::new();
            // add_many only fails if elements are already in another bin — safe to
            // fall back to bare appsink if so.
            if bin.add_many([&splitter, &appsink]).is_err() {
                eprintln!("[alsa-mmap] audiobuffersplit: bin.add_many failed");
                break 'build_sink appsink.clone();
            }
            // After add_many succeeds, appsink belongs to the bin; always return
            // the bin from this point to avoid orphaning the element.
            let _ = splitter.link(&appsink);
            if let Some(pad) = splitter.static_pad("sink") {
                if let Ok(ghost) = gst::GhostPad::with_target(&pad) {
                    let _ = bin.add_pad(&ghost);
                }
            }
            eprintln!("[alsa-mmap] using audiobuffersplit for uniform 16 ms buffers");
            bin.upcast::<gst::Element>()
        };

        let stop = Arc::new(AtomicBool::new(false));
        let stop_clone = stop.clone();
        let playback_intent = Arc::new(AtomicBool::new(false));
        let playback_intent_clone = playback_intent.clone();
        let prime_gate = Arc::new(AtomicU64::new(REM2N10G_STOP));
        let prime_gate_clone = prime_gate.clone();
        let intake = MmapOrderedIntake::new(&appsink)?;
        let intake_fence = intake.fence.clone();

        let media_epoch_clone = self.media_epoch.clone();
        let fatal_bus_clone = self.fatal_bus.clone();
        let events: ThreadEventQueue =
            Arc::new(Mutex::new(MmapThreadEvents::default()));
        let events_clone = events.clone();
        let diagnostics: MmapThreadDiagnosticsHandle =
            Arc::new(Mutex::new(MmapThreadDiagnostics::default()));
        let diagnostics_clone = diagnostics.clone();
        let appsink_clone = appsink.clone();
        let dev_clone = dev.clone();
        let fd04_delivery = Fd04Delivery::global();

        let t = thread::spawn(move || {
            // Allocate the decoded PCM window before `mlockall(MCL_CURRENT)` so
            // the hot audio buffer is part of the pages we try to pin.
            let accum = AudioByteWindow::with_capacity(accum_capacity_bytes);
            update_mmap_thread_diagnostics(&diagnostics_clone, |state| {
                state.running = true;
            });
            configure_mmap_thread_runtime(&diagnostics_clone, &events_clone, realtime_priority);
            alsa_mmap_writer_thread(
                appsink_clone,
                dev_clone,
                period_us,
                target_buffer_us,
                accum,
                audio_format,
                stop_clone,
                playback_intent_clone,
                prime_gate_clone,
                intake,
                media_epoch_clone,
                fatal_bus_clone,
                events_clone,
                diagnostics_clone.clone(),
                fd04_delivery,
            );
            update_mmap_thread_diagnostics(&diagnostics_clone, |state| {
                state.running = false;
            });
        });

        Ok((
            sink_element,
            MmapSink {
                stop,
                playback_intent,
                prime_gate,
                intake_fence,
                aggregate: None,
                events,
                diagnostics,
                thread: Some(t),
            },
        ))
    }

    fn set_output_tuned(
        &mut self,
        driver: &str,
        device: Option<&str>,
        buffer_us: i32,
        latency_us: i32,
        exclusive: bool,
    ) -> c_int {
        self.completion_delivery.invalidate();
        let cur_state = self.playbin.state(gst::ClockTime::from_mseconds(50)).1;
        let was_active = self.media_active.swap(false, Ordering::AcqRel);
        self.retire_fatal_attempt();
        self.cancel_mmap_source();

        let null_rc = self.checked_fatal_null();
        if null_rc != 0 {
            return null_rc;
        }
        // Stop any running mmap writer thread *after* set_state(Null) so the
        // appsink sees EOS and pull-sample unblocks cleanly.
        self.stop_mmap_sink();
        self.ensure_fatal_attempt();

        let driver_norm = normalized_driver_label(driver);
        self.spectrum_enabled = true;
        if let Err(err) = self.sync_audio_filter_graph() {
            self.set_error(format!("audio-filter setup failed: {err}"));
            self.emit_event(EVT_ERROR, &format!("audio-filter setup failed: {err}"));
        }
        self.emit_event(EVT_STATE, "spectrum-path=enabled");
        let original_device = device
            .map(|d| d.trim().to_string())
            .filter(|d| !d.is_empty());
        let mut resolved_device = original_device.clone();
        if driver_norm.contains("pipewire") {
            if let Some(device_id) = original_device.as_deref() {
                if let Some((card, profile)) = parse_pipewire_card_profile_target(device_id) {
                    match activate_pipewire_card_profile_target(&card, &profile) {
                        Ok(target_sink) => {
                            self.emit_event(
                                EVT_STATE,
                                &format!(
                                    "pipewire-card-profile resolved card={} profile={} sink={}",
                                    card, profile, target_sink
                                ),
                            );
                            resolved_device = Some(target_sink);
                        }
                        Err(e) => {
                            self.set_error(format!("pipewire profile activation failed: {e}"));
                            self.emit_event(
                                EVT_ERROR,
                                &format!("pipewire profile activation failed: {e}"),
                            );
                            return -16;
                        }
                    }
                }
            }
        }
        let device_norm = resolved_device.as_deref();

        let (sink, auto_caps_format) = if driver_norm.is_empty() || driver_norm.starts_with("auto")
        {
            (
                gst::ElementFactory::make("autoaudiosink")
                    .name("rust-auto-sink")
                    .build()
                    .ok(),
                None,
            )
        } else if driver_norm.contains("pipewire") {
            let s = gst::ElementFactory::make("pipewiresink")
                .name("rust-pw-sink")
                .build()
                .ok();
            match s {
                Some(ref elem) => {
                    if let Some(dev) = device_norm {
                        // Best effort: property presence varies by plugin/runtime.
                        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                            elem.set_property("target-object", dev);
                        }));
                    }
                    let target_buffer_us = if buffer_us > 0 { buffer_us } else { 100_000 };
                    let base_quantum = ((target_buffer_us as f64 / 1_000_000.0) * 48_000.0) as i32;
                    let mut quantum = 1024i32;
                    for p in [256i32, 512, 1024, 2048, 4096, 8192] {
                        if (p - base_quantum).abs() < (quantum - base_quantum).abs() {
                            quantum = p;
                        }
                    }
                    quantum = quantum.clamp(512, 8192);
                    // Do not pin sample-rate in stream properties (e.g. ".../48000"),
                    // otherwise PipeWire may keep stream at 48k and defeat auto rate switching.
                    let latency_node = quantum.to_string();
                    // Keep autoconnect enabled even with explicit target-object.
                    // Some PipeWire/WirePlumber setups may not auto-link when this is false,
                    // resulting in "pipeline running + spectrum active but no audible output".
                    let auto_connect = "true";
                    let props = gst::Structure::builder("props")
                        .field("node.latency", &latency_node)
                        .field("node.autoconnect", &auto_connect)
                        .field("media.role", &"Music")
                        .field("resample.quality", &12i32)
                        .build();
                    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        elem.set_property("stream-properties", &props);
                    }));
                    self.emit_event(
                        EVT_STATE,
                        &format!(
                            "pipewire-sink configured target={} autoconnect={} latency={}",
                            device_norm.unwrap_or("default"),
                            auto_connect,
                            latency_node
                        ),
                    );
                    (s, None)
                }
                None => {
                    self.set_error("pipewiresink unavailable");
                    self.emit_event(EVT_ERROR, "pipewiresink unavailable");
                    return -11;
                }
            }
        } else if driver_norm.contains("pulse") {
            let s = gst::ElementFactory::make("pulsesink")
                .name("rust-pa-sink")
                .build()
                .ok();
            match s {
                Some(ref elem) => {
                    if let Some(dev) = device_norm {
                        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                            elem.set_property("device", dev);
                        }));
                    }
                    let target_buffer = if buffer_us > 0 { buffer_us } else { 100_000 };
                    let target_latency = if latency_us > 0 { latency_us } else { 10_000 };
                    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        elem.set_property("buffer-time", i64::from(target_buffer));
                    }));
                    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        elem.set_property("latency-time", i64::from(target_latency));
                    }));
                    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        elem.set_property("provide-clock", true);
                    }));
                    (s, None)
                }
                None => {
                    self.set_error("pulsesink unavailable");
                    self.emit_event(EVT_ERROR, "pulsesink unavailable");
                    return -12;
                }
            }
        } else if driver_is_alsa_mmap(driver) {
            // Zero-copy mmap path: appsink + background writer thread.
            // Caps wrapping is handled by setting caps on the appsink directly.
            match self.build_appsink_mmap(
                device_norm,
                buffer_us,
                latency_us,
                &self.preferred_output_format,
                self.output_mmap_realtime_priority,
            ) {
                Ok((elem, mmap)) => {
                    self.mmap_sink = Some(mmap);
                    let audio_format =
                        mmap_audio_format_from_preference(&self.preferred_output_format);
                    self.emit_event(
                        EVT_STATE,
                        &format!(
                            "alsa-mmap configured device={} format={}",
                            device_norm.unwrap_or("hw:0,0"),
                            audio_format.gst_format
                        ),
                    );
                    // Return None for auto_caps_format: caps are already set on
                    // the appsink element itself, so wrap_sink_with_caps must not
                    // be called (it would conflict with the element-level caps).
                    (Some(elem), None::<String>)
                }
                Err(e) => {
                    self.set_error(format!("alsa-mmap setup failed: {e}"));
                    self.emit_event(EVT_ERROR, &format!("alsa-mmap setup failed: {e}"));
                    return -17;
                }
            }
        } else if driver_norm.contains("alsa") {
            match build_alsa_sink_element(device_norm, buffer_us, latency_us, exclusive) {
                Ok((elem, forced_caps_format)) => (Some(elem), forced_caps_format),
                Err(-13) => {
                    self.set_error("alsasink unavailable");
                    self.emit_event(EVT_ERROR, "alsasink unavailable");
                    return -13;
                }
                Err(_) => {
                    self.set_error("failed to create ALSA sink bin");
                    self.emit_event(EVT_ERROR, "failed to create ALSA sink bin");
                    return -15;
                }
            }
        } else {
            self.set_error(format!("unsupported driver: {driver}"));
            self.emit_event(EVT_ERROR, &format!("unsupported driver: {driver}"));
            return -14;
        };

        let Some(sink_elem) = sink else {
            self.set_error("failed to create audio sink");
            self.emit_event(EVT_ERROR, "failed to create audio sink");
            return -15;
        };

        let preferred_caps_format = self.preferred_output_format.trim().to_string();
        // For alsa_mmap the appsink already has caps set on the element itself;
        // wrapping it inside an audioconvert+capsfilter bin would conflict.
        let is_mmap = driver_is_alsa_mmap(driver);
        let selected_caps_format = if is_mmap {
            None
        } else if !preferred_caps_format.is_empty() {
            Some(preferred_caps_format.as_str())
        } else {
            auto_caps_format.as_deref()
        };
        let final_sink = if let Some(fmt) = selected_caps_format {
            match wrap_sink_with_caps(sink_elem, fmt, "rust-output-convert", "rust-output-caps") {
                Ok(wrapped) => {
                    if preferred_caps_format.is_empty() {
                        self.emit_event(
                            EVT_STATE,
                            &format!(
                                "alsa-exclusive container-adapter format={} device={}",
                                fmt,
                                device_norm.unwrap_or("default")
                            ),
                        );
                    } else {
                        self.emit_event(
                            EVT_STATE,
                            &format!(
                                "output-format preference={} driver={} device={}",
                                fmt,
                                driver,
                                device_norm.unwrap_or("default")
                            ),
                        );
                    }
                    wrapped
                }
                Err(_) => {
                    self.set_error(format!("failed to apply output format {fmt}"));
                    self.emit_event(EVT_ERROR, &format!("failed to apply output format {fmt}"));
                    return -15;
                }
            }
        } else {
            sink_elem
        };

        self.output_driver = driver.to_string();
        self.output_device = resolved_device.clone();
        self.output_buffer_us = buffer_us;
        self.output_latency_us = latency_us;
        self.output_exclusive = exclusive;

        self.playbin.set_property("audio-sink", &final_sink);
        self.emit_event(
            EVT_STATE,
            &format!(
                "output-switched driver={driver} device={}",
                device_norm.unwrap_or("default")
            ),
        );

        // Restore runtime state.
        let target = if was_active && cur_state == gst::State::Playing {
            gst::State::Playing
        } else if was_active && cur_state == gst::State::Paused {
            gst::State::Paused
        } else {
            gst::State::Null
        };

        self.media_active.store(
            was_active && target != gst::State::Null,
            Ordering::Release,
        );

        let rc = self.set_state(target);
        if rc != 0 {
            self.media_active.store(false, Ordering::Release);
        }
        rc
    }

    fn set_output(&mut self, driver: &str, device: Option<&str>) -> c_int {
        self.set_output_tuned(driver, device, 100_000, 10_000, false)
    }

    fn set_mmap_realtime_priority(&mut self, priority: i32) -> c_int {
        self.output_mmap_realtime_priority = priority.max(0);
        0
    }

    fn apply_playback_rate(&mut self) -> c_int {
        // HiFi mode: do not alter transport rate in Rust path.
        self.emit_event(EVT_STATE, "playback-rate=1.000 (hifi-locked)");
        0
    }
}

fn read_running_alsa_hw_params() -> (Option<i32>, Option<i32>) {
    let mut out_rate: Option<i32> = None;
    let mut out_depth: Option<i32> = None;
    let Ok(cards) = std::fs::read_dir("/proc/asound") else {
        return (None, None);
    };
    for c in cards.flatten() {
        let card_name = c.file_name().to_string_lossy().to_string();
        if !card_name.starts_with("card") {
            continue;
        }
        let card_path = c.path();
        let Ok(pcms) = std::fs::read_dir(&card_path) else {
            continue;
        };
        for p in pcms.flatten() {
            let pcm_name = p.file_name().to_string_lossy().to_string();
            if !(pcm_name.starts_with("pcm") && pcm_name.contains('p')) {
                continue;
            }
            let pcm_path = p.path();
            let Ok(subs) = std::fs::read_dir(&pcm_path) else {
                continue;
            };
            for s in subs.flatten() {
                let sub_name = s.file_name().to_string_lossy().to_string();
                if !sub_name.starts_with("sub") {
                    continue;
                }
                let status_path = s.path().join("status");
                let hw_path = s.path().join("hw_params");
                let Ok(status_txt) = std::fs::read_to_string(&status_path) else {
                    continue;
                };
                if !status_txt.to_ascii_uppercase().contains("RUNNING") {
                    continue;
                }
                let Ok(hw_txt) = std::fs::read_to_string(&hw_path) else {
                    continue;
                };
                for ln in hw_txt.lines() {
                    let t = ln.trim();
                    if let Some(rest) = t.strip_prefix("format:") {
                        if let Some(d) = Engine::parse_depth_from_format(rest.trim()) {
                            out_depth = Some(d);
                        }
                    } else if let Some(rest) = t.strip_prefix("rate:") {
                        let tok = rest.trim().split_whitespace().next().unwrap_or("");
                        if let Ok(r) = tok.parse::<i32>() {
                            if r > 0 {
                                out_rate = Some(r);
                            }
                        }
                    }
                }
                if out_rate.is_some() || out_depth.is_some() {
                    return (out_rate, out_depth);
                }
            }
        }
    }
    (out_rate, out_depth)
}

#[no_mangle]
pub extern "C" fn rac_get_spectrum_frame(
    ptr: *const Engine,
    out_vals: *mut f32,
    max_len: c_int,
    out_len: *mut c_int,
    out_pos_s: *mut c_double,
    out_seq: *mut u64,
) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return -1;
    };
    if out_vals.is_null() || out_len.is_null() || out_pos_s.is_null() || out_seq.is_null() {
        return -2;
    }
    let max_n = if max_len <= 0 {
        0usize
    } else {
        max_len as usize
    };
    let n = engine
        .spectrum_len
        .min(max_n)
        .min(engine.spectrum_vals.len());
    if n == 0 {
        unsafe {
            *out_len = 0;
            *out_pos_s = engine.spectrum_pos_s;
            *out_seq = engine.spectrum_seq;
        }
        return 0;
    }
    unsafe {
        ptr::copy_nonoverlapping(engine.spectrum_vals.as_ptr(), out_vals, n);
        *out_len = n as c_int;
        *out_pos_s = engine.spectrum_pos_s;
        *out_seq = engine.spectrum_seq;
    }
    0
}

#[no_mangle]
pub extern "C" fn rac_get_spectrum_frames_since(
    ptr: *const Engine,
    since_seq: u64,
    out_vals: *mut f32,
    max_frames: c_int,
    max_bands: c_int,
    out_frames: *mut c_int,
    out_lens: *mut c_int,
    out_pos_s: *mut c_double,
    out_seq: *mut u64,
) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return -1;
    };
    if out_vals.is_null()
        || out_frames.is_null()
        || out_lens.is_null()
        || out_pos_s.is_null()
        || out_seq.is_null()
    {
        return -2;
    }
    let max_f = if max_frames <= 0 {
        0usize
    } else {
        max_frames as usize
    };
    let max_b = if max_bands <= 0 {
        0usize
    } else {
        max_bands as usize
    };
    if max_f == 0 || max_b == 0 {
        unsafe {
            *out_frames = 0;
        }
        return 0;
    }

    let oldest = if engine.spectrum_ring_count < SPECTRUM_RING_CAP {
        0usize
    } else {
        engine.spectrum_ring_write
    };

    let mut written = 0usize;
    for j in 0..engine.spectrum_ring_count {
        let idx = (oldest + j) % SPECTRUM_RING_CAP;
        let seq = engine.spectrum_ring_seq[idx];
        if seq <= since_seq {
            continue;
        }
        if written >= max_f {
            break;
        }
        let len = (engine.spectrum_ring_len[idx] as usize)
            .min(max_b)
            .min(SPECTRUM_BANDS_MAX);
        let base = written * max_b;
        unsafe {
            ptr::copy_nonoverlapping(
                engine.spectrum_ring_vals[idx].as_ptr(),
                out_vals.add(base),
                len,
            );
            *out_lens.add(written) = len as c_int;
            *out_pos_s.add(written) = engine.spectrum_ring_pos_s[idx];
            *out_seq.add(written) = seq;
        }
        written += 1;
    }

    unsafe {
        *out_frames = written as c_int;
    }
    0
}

#[no_mangle]
pub extern "C" fn rac_get_stereo_spectrum_frames_since(
    ptr: *const Engine,
    since_seq: u64,
    out_mono_vals: *mut f32,
    out_left_vals: *mut f32,
    out_right_vals: *mut f32,
    max_frames: c_int,
    max_bands: c_int,
    out_frames: *mut c_int,
    out_lens: *mut c_int,
    out_pos_s: *mut c_double,
    out_seq: *mut u64,
) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return -1;
    };
    if out_mono_vals.is_null()
        || out_left_vals.is_null()
        || out_right_vals.is_null()
        || out_frames.is_null()
        || out_lens.is_null()
        || out_pos_s.is_null()
        || out_seq.is_null()
    {
        return -2;
    }
    let max_f = if max_frames <= 0 {
        0usize
    } else {
        max_frames as usize
    };
    let max_b = if max_bands <= 0 {
        0usize
    } else {
        max_bands as usize
    };
    if max_f == 0 || max_b == 0 {
        unsafe {
            *out_frames = 0;
        }
        return 0;
    }

    let oldest = if engine.spectrum_ring_count < SPECTRUM_RING_CAP {
        0usize
    } else {
        engine.spectrum_ring_write
    };

    let mut written = 0usize;
    for j in 0..engine.spectrum_ring_count {
        let idx = (oldest + j) % SPECTRUM_RING_CAP;
        let seq = engine.spectrum_ring_seq[idx];
        if seq <= since_seq {
            continue;
        }
        if written >= max_f {
            break;
        }
        let len = (engine.spectrum_ring_len[idx] as usize)
            .min(max_b)
            .min(SPECTRUM_BANDS_MAX);
        let base = written * max_b;
        unsafe {
            ptr::copy_nonoverlapping(
                engine.spectrum_ring_vals[idx].as_ptr(),
                out_mono_vals.add(base),
                len,
            );
            ptr::copy_nonoverlapping(
                engine.spectrum_ring_left_vals[idx].as_ptr(),
                out_left_vals.add(base),
                len,
            );
            ptr::copy_nonoverlapping(
                engine.spectrum_ring_right_vals[idx].as_ptr(),
                out_right_vals.add(base),
                len,
            );
            *out_lens.add(written) = len as c_int;
            *out_pos_s.add(written) = engine.spectrum_ring_pos_s[idx];
            *out_seq.add(written) = seq;
        }
        written += 1;
    }

    unsafe {
        *out_frames = written as c_int;
    }
    0
}

#[no_mangle]
pub extern "C" fn rac_set_spectrum_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_spectrum_filter_enabled(enabled != 0);
    if !engine.spectrum_enabled {
        engine.spectrum_len = 0;
        engine.spectrum_ring_count = 0;
    }
    0
}

fn list_pulseaudio_sinks_detailed() -> Vec<(String, Option<String>, Option<u32>)> {
    fn str_opt_to_string(v: Option<std::borrow::Cow<'_, str>>) -> String {
        v.map(|x| x.into_owned()).unwrap_or_default()
    }

    let Ok((mut mainloop, context)) = pa_connect() else {
        return Vec::new();
    };

    let mut out: Vec<(String, Option<String>, Option<u32>)> = Vec::new();
    let shared: Rc<RefCell<Vec<(String, Option<String>, Option<u32>)>>> =
        Rc::new(RefCell::new(Vec::new()));
    let done = Rc::new(Cell::new(false));

    let shared_cb = Rc::clone(&shared);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_sink_info_list(move |res| match res {
            ListResult::Item(info) => {
                let dev = str_opt_to_string(info.name.as_ref().cloned());
                if dev.is_empty() || dev.ends_with(".monitor") {
                    return;
                }
                let desc = str_opt_to_string(info.description.as_ref().cloned());
                let name = if desc.is_empty() { dev.clone() } else { desc };
                shared_cb.borrow_mut().push((name, Some(dev), info.card));
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });

    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    out.extend(shared.borrow().iter().cloned());
    out
}

fn list_pulseaudio_sinks() -> Vec<(String, Option<String>)> {
    list_pulseaudio_sinks_detailed()
        .into_iter()
        .map(|(name, dev_id, _card)| (name, dev_id))
        .collect()
}

fn pulseaudio_alsa_card_index_from_sink_name(sink_name: &str) -> Option<String> {
    fn str_opt_to_string(v: Option<std::borrow::Cow<'_, str>>) -> String {
        v.map(|x| x.into_owned()).unwrap_or_default()
    }

    let Ok((mut mainloop, context)) = pa_connect() else {
        return None;
    };
    let target = sink_name.trim().to_string();
    if target.is_empty() {
        return None;
    }

    let found = Rc::new(RefCell::new(String::new()));
    let done = Rc::new(Cell::new(false));

    let found_cb = Rc::clone(&found);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_sink_info_list(move |res| match res {
            ListResult::Item(info) => {
                let name = str_opt_to_string(info.name.as_ref().cloned());
                if name != target {
                    return;
                }
                let alsa_card = info.proplist.get_str("alsa.card").unwrap_or_default();
                let alsa_card = alsa_card.trim();
                if !alsa_card.is_empty() {
                    *found_cb.borrow_mut() = alsa_card.to_string();
                }
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });
    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    let out = found.borrow().clone();
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

fn pulseaudio_alsa_card_index_from_card_name(card: &str) -> Option<String> {
    fn str_opt_to_string(v: Option<std::borrow::Cow<'_, str>>) -> String {
        v.map(|x| x.into_owned()).unwrap_or_default()
    }

    let Ok((mut mainloop, context)) = pa_connect() else {
        return None;
    };
    let target = card.trim().to_string();
    if target.is_empty() {
        return None;
    }

    let found = Rc::new(RefCell::new(String::new()));
    let done = Rc::new(Cell::new(false));

    let found_cb = Rc::clone(&found);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_card_info_list(move |res| match res {
            ListResult::Item(info) => {
                let name = str_opt_to_string(info.name.as_ref().cloned());
                if name != target {
                    return;
                }
                let alsa_card = info.proplist.get_str("alsa.card").unwrap_or_default();
                let alsa_card = alsa_card.trim();
                if !alsa_card.is_empty() {
                    *found_cb.borrow_mut() = alsa_card.to_string();
                }
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });
    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    let out = found.borrow().clone();
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

fn pa_connect() -> Result<(PaMainloop, PaContext), String> {
    let mut mainloop =
        PaMainloop::new().ok_or_else(|| "pulseaudio mainloop init failed".to_string())?;
    let mut context = PaContext::new(&mainloop, "hiresTI")
        .ok_or_else(|| "pulseaudio context init failed".to_string())?;
    context
        .connect(None, PaContextFlagSet::NOFLAGS, None)
        .map_err(|e| format!("pulseaudio connect failed: {e}"))?;
    loop {
        match context.get_state() {
            PaContextState::Ready => return Ok((mainloop, context)),
            PaContextState::Failed | PaContextState::Terminated => {
                return Err(format!(
                    "pulseaudio context state: {:?}",
                    context.get_state()
                ));
            }
            _ => {
                let _ = mainloop.iterate(false);
            }
        }
    }
}

fn pa_wait_for_list<T: ?Sized>(
    mainloop: &mut PaMainloop,
    context: &PaContext,
    done: &Rc<Cell<bool>>,
    op: &mut pulse::operation::Operation<T>,
) {
    while !done.get() {
        match context.get_state() {
            PaContextState::Failed | PaContextState::Terminated => break,
            _ => {}
        }
        if op.get_state() != PaOperationState::Running {
            break;
        }
        let _ = mainloop.iterate(false);
    }
}

fn list_pipewire_sinks() -> Vec<(String, Option<String>)> {
    Engine::ensure_pw_init();
    let result = (|| -> Result<Vec<(String, Option<String>)>, String> {
        let mainloop = PwMainLoop::new(None).map_err(|e| format!("pw mainloop: {e}"))?;
        let context = PwContext::new(&mainloop).map_err(|e| format!("pw context: {e}"))?;
        let core = context
            .connect(None)
            .map_err(|e| format!("pw connect: {e}"))?;
        let registry = core
            .get_registry()
            .map_err(|e| format!("pw registry: {e}"))?;

        let done = Rc::new(Cell::new(false));
        let sinks: Rc<RefCell<Vec<(String, Option<String>)>>> = Rc::new(RefCell::new(Vec::new()));

        let done_clone = done.clone();
        let loop_clone = mainloop.clone();
        let sinks_clone = sinks.clone();

        let _listener_reg = registry
            .add_listener_local()
            .global(move |global| {
                if global.type_ != ObjectType::Node {
                    return;
                }
                let Some(props) = global.props else {
                    return;
                };
                let media_class = props.get("media.class").unwrap_or("");
                // Only output sink nodes are valid target-object candidates.
                if !media_class.starts_with("Audio/Sink") {
                    return;
                }
                let node_name = props.get("node.name").unwrap_or("");
                // Skip monitor endpoints from sink list.
                if !node_name.is_empty() && node_name.contains(".monitor") {
                    return;
                }
                let object_serial = props.get("object.serial").unwrap_or("");
                let Some(target_id) = pipewire_target_id_from_props(node_name, object_serial)
                else {
                    return;
                };
                let name = pipewire_display_name_from_strings(
                    props
                        .get("node.description")
                        .or_else(|| props.get("device.description"))
                        .unwrap_or(""),
                    props.get("node.nick").unwrap_or(""),
                    props
                        .get("node.name")
                        .or_else(|| props.get("object.serial"))
                        .unwrap_or("Audio Sink"),
                );
                let dev_id = Some(target_id);
                sinks_clone.borrow_mut().push((name, dev_id));
            })
            .register();

        let pending = core.sync(0).map_err(|e| format!("pw sync: {e}"))?;
        let _listener_core = core
            .add_listener_local()
            .done(move |id, seq| {
                if id == pw::core::PW_ID_CORE && seq == pending {
                    done_clone.set(true);
                    loop_clone.quit();
                }
            })
            .register();

        while !done.get() {
            mainloop.run();
        }

        let mut out = sinks.borrow().clone();
        out.sort_by_key(|(n, dev)| {
            let hay = format!(
                "{} {}",
                n.to_ascii_uppercase(),
                dev.clone().unwrap_or_default().to_ascii_uppercase()
            );
            if hay.contains("USB") {
                0
            } else {
                1
            }
        });
        out.dedup_by(|a, b| a.1 == b.1 && a.0 == b.0);
        Ok(out)
    })();
    result.unwrap_or_default()
}

fn pipewire_target_id_from_props(node_name: &str, object_serial: &str) -> Option<String> {
    let node = node_name.trim();
    if !node.is_empty() {
        if node.contains(".monitor") {
            return None;
        }
        return Some(node.to_string());
    }
    let serial = object_serial.trim();
    if serial.is_empty() {
        return None;
    }
    Some(serial.to_string())
}

fn merge_output_device_lists(
    primary: Vec<(String, Option<String>)>,
    extras: Vec<(String, Option<String>)>,
) -> Vec<(String, Option<String>)> {
    let mut out: Vec<(String, Option<String>)> = Vec::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut seen_names_without_id: HashSet<String> = HashSet::new();

    for (name, dev_id) in primary.into_iter().chain(extras.into_iter()) {
        let clean_name = name.trim().to_string();
        if clean_name.is_empty() {
            continue;
        }
        let clean_id = dev_id.and_then(|v| {
            let s = v.trim().to_string();
            if s.is_empty() {
                None
            } else {
                Some(s)
            }
        });
        if let Some(ref id) = clean_id {
            if !seen_ids.insert(id.clone()) {
                continue;
            }
        } else {
            let key = clean_name.to_ascii_uppercase();
            if !seen_names_without_id.insert(key) {
                continue;
            }
        }
        out.push((clean_name, clean_id));
    }

    out
}

fn pulseaudio_sink_card_indices() -> HashSet<u32> {
    list_pulseaudio_sinks_detailed()
        .into_iter()
        .filter_map(|(_name, _dev_id, card)| card)
        .collect()
}

fn pipewire_display_name_from_strings(description: &str, nick: &str, fallback: &str) -> String {
    fn normalize_ws(text: &str) -> String {
        text.split_whitespace().collect::<Vec<_>>().join(" ")
    }

    fn is_generic_pipewire_name(text: &str) -> bool {
        let clean = normalize_ws(text);
        if clean.is_empty() {
            return true;
        }
        let lower = clean.to_ascii_lowercase();
        if lower == "analog stereo" || lower == "digital stereo" {
            return true;
        }
        if lower == "built-in audio" || lower == "built-in pro audio" || lower == "built-in audio pro" {
            return true;
        }
        if let Some(rest) = lower.strip_prefix("built-in audio pro ") {
            return !rest.is_empty() && rest.chars().all(|c| c.is_ascii_digit());
        }
        false
    }

    fn profile_label_from_node_name(node_name: &str) -> Option<String> {
        let node = node_name.trim();
        if !node.starts_with("alsa_output.") {
            return None;
        }
        let (_base, profile) = node["alsa_output.".len()..].rsplit_once('.')?;
        let label = match profile {
            "analog-stereo" => "Analog",
            "iec958-stereo" => "Digital",
            "hdmi-stereo" => "HDMI 0",
            p if p.starts_with("hdmi-stereo-extra") => {
                let idx = p["hdmi-stereo-extra".len()..].trim();
                if idx.is_empty() || !idx.chars().all(|c| c.is_ascii_digit()) {
                    return None;
                }
                return Some(format!("HDMI {idx}"));
            }
            p if p.starts_with("pro-output-") => {
                let idx = p["pro-output-".len()..].trim();
                if idx == "0" {
                    "Analog"
                } else if !idx.is_empty() && idx.chars().all(|c| c.is_ascii_digit()) {
                    return Some(format!("Output {idx}"));
                } else {
                    return None;
                }
            }
            _ => return None,
        };
        Some(label.to_string())
    }

    fn card_label_from_node_name(node_name: &str) -> Option<String> {
        let node = node_name.trim();
        let Some(rest) = node.strip_prefix("alsa_output.") else {
            return None;
        };
        let (base, _profile) = rest.rsplit_once('.')?;
        let usb = base.strip_prefix("usb-")?;
        // Strip only the trailing USB bus index "-NN" (last hyphen + all-digit suffix).
        let usb = if let Some(pos) = usb.rfind('-') {
            let suffix = &usb[pos + 1..];
            if !suffix.is_empty() && suffix.chars().all(|c: char| c.is_ascii_digit()) {
                &usb[..pos]
            } else {
                usb
            }
        } else {
            usb
        };
        if usb.is_empty() {
            return None;
        }
        let spaced = usb.replace(['_', '.'], " ");
        let clean = normalize_ws(&spaced);
        if clean.is_empty() {
            return None;
        }
        if let Some(prefix) = clean.strip_suffix(" USB Audio") {
            let prefix = prefix.trim();
            if !prefix.is_empty() {
                return Some(format!("{prefix} / USB Audio"));
            }
        }
        Some(clean)
    }

    let desc = normalize_ws(description.trim());
    let nick = normalize_ws(nick.trim());
    let fallback = fallback.trim();
    let fallback_card = card_label_from_node_name(fallback);
    let fallback_profile = profile_label_from_node_name(fallback);

    if let Some(card) = fallback_card.as_ref() {
        if desc.to_ascii_lowercase().ends_with("analog stereo") || is_generic_pipewire_name(&desc) {
            // Prefer nick when it carries the real model name (e.g. "Monitor 09"),
            // rather than returning a fallback derived from the node path.
            if desc.to_ascii_lowercase().ends_with("analog stereo")
                && !nick.is_empty()
                && !is_generic_pipewire_name(&nick)
            {
                return nick.clone();
            }
            return card.clone();
        }
    }

    if !desc.is_empty() && !nick.is_empty() {
        if desc.eq_ignore_ascii_case(&nick) {
            if is_generic_pipewire_name(&desc) {
                if let Some(card) = fallback_card {
                    return card;
                }
                if let Some(profile) = fallback_profile {
                    return format!("Built-in Audio / {profile}");
                }
            }
            return desc;
        }
        if is_generic_pipewire_name(&desc) && !is_generic_pipewire_name(&nick) {
            let base = fallback_card.unwrap_or_else(|| "Built-in Audio".to_string());
            return format!("{base} / {nick}");
        }
        return format!("{desc} / {nick}");
    }
    if !desc.is_empty() {
        if is_generic_pipewire_name(&desc) {
            if let Some(card) = fallback_card {
                return card;
            }
            if let Some(profile) = fallback_profile {
                return format!("Built-in Audio / {profile}");
            }
        }
        return desc;
    }
    if !nick.is_empty() {
        if let Some(card) = fallback_card {
            if !is_generic_pipewire_name(&nick) {
                return format!("{card} / {nick}");
            }
            return card;
        }
        return nick;
    }
    if let Some(card) = fallback_card {
        return card;
    }
    if let Some(profile) = fallback_profile {
        return format!("Built-in Audio / {profile}");
    }
    fallback.to_string()
}

fn choose_pipewire_output_profile_from_entries(
    active_profile: Option<&str>,
    profiles: &[(String, u32, u32, bool)],
) -> Option<String> {
    if let Some(active) = active_profile {
        let active_trim = active.trim();
        if !active_trim.is_empty()
            && profiles
                .iter()
                .any(|(name, sinks, _priority, _available)| *sinks > 0 && name == active_trim)
        {
            return Some(active_trim.to_string());
        }
    }

    let mut best_available: Option<(String, u32)> = None;
    let mut best_any: Option<(String, u32)> = None;
    for (name, sinks, priority, available) in profiles {
        let profile_name = name.trim();
        if *sinks == 0 || profile_name.is_empty() {
            continue;
        }
        if *available {
            let replace = best_available
                .as_ref()
                .map(|(_, prio)| *prio < *priority)
                .unwrap_or(true);
            if replace {
                best_available = Some((profile_name.to_string(), *priority));
            }
        }
        let replace_any = best_any
            .as_ref()
            .map(|(_, prio)| *prio < *priority)
            .unwrap_or(true);
        if replace_any {
            best_any = Some((profile_name.to_string(), *priority));
        }
    }

    best_available.or(best_any).map(|(name, _)| name)
}

fn list_pipewire_card_fallbacks() -> Vec<(String, Option<String>)> {
    let active_cards = pulseaudio_sink_card_indices();
    let Ok((mut mainloop, context)) = pa_connect() else {
        return Vec::new();
    };

    let shared: Rc<RefCell<Vec<(String, Option<String>)>>> = Rc::new(RefCell::new(Vec::new()));
    let done = Rc::new(Cell::new(false));

    let shared_cb = Rc::clone(&shared);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_card_info_list(move |res| match res {
            ListResult::Item(info) => {
                if active_cards.contains(&info.index) {
                    return;
                }
                let card_name = info
                    .name
                    .as_ref()
                    .map(|v| v.to_string())
                    .unwrap_or_default();
                if card_name.trim().is_empty() {
                    return;
                }
                let active_profile = info
                    .active_profile
                    .as_ref()
                    .and_then(|p| p.name.as_ref().map(|v| v.to_string()));
                let profiles: Vec<(String, u32, u32, bool)> = info
                    .profiles
                    .iter()
                    .filter_map(|p| {
                        let name = p.name.as_ref()?.to_string();
                        Some((name, p.n_sinks, p.priority, p.available))
                    })
                    .collect();
                let preferred_profile = profiles.iter().find_map(|(name, sinks, _priority, available)| {
                    if name.trim() == "pro-audio" && *sinks > 0 && *available {
                        return Some(name.trim().to_string());
                    }
                    None
                });
                let Some(profile_name) = preferred_profile.or_else(|| {
                    choose_pipewire_output_profile_from_entries(
                        active_profile.as_deref(),
                        &profiles,
                    )
                }) else {
                    return;
                };
                let label = pipewire_display_name_from_strings(
                    &info
                        .proplist
                        .get_str(pa_props::DEVICE_DESCRIPTION)
                        .unwrap_or_default(),
                    &info.proplist.get_str("device.nick").unwrap_or_default(),
                    &card_name,
                );
                if label.trim().is_empty() {
                    return;
                }
                shared_cb.borrow_mut().push((
                    label,
                    Some(build_pipewire_card_profile_target(
                        &card_name,
                        &profile_name,
                    )),
                ));
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });

    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    let mut out = shared.borrow().clone();
    out.sort_by_key(|(name, dev)| {
        let hay = format!(
            "{} {}",
            name.to_ascii_uppercase(),
            dev.clone().unwrap_or_default().to_ascii_uppercase()
        );
        (
            if hay.contains("USB") { 0 } else { 1 },
            name.to_ascii_uppercase(),
            dev.clone().unwrap_or_default(),
        )
    });
    out.dedup_by(|a, b| a.1 == b.1);
    out
}

fn pulseaudio_card_index(card: &str) -> Option<u32> {
    let Ok((mut mainloop, context)) = pa_connect() else {
        return None;
    };
    let target = card.trim().to_string();
    if target.is_empty() {
        return None;
    }

    let found = Rc::new(Cell::new(u32::MAX));
    let done = Rc::new(Cell::new(false));

    let found_cb = Rc::clone(&found);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_card_info_list(move |res| match res {
            ListResult::Item(info) => {
                let name = info
                    .name
                    .as_ref()
                    .map(|v| v.to_string())
                    .unwrap_or_default();
                if name == target {
                    found_cb.set(info.index);
                }
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });
    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    match found.get() {
        u32::MAX => None,
        idx => Some(idx),
    }
}

fn pulseaudio_resolve_sink_name_for_card(
    card: &str,
    prefer_profile: Option<&str>,
) -> Option<String> {
    let card_index = pulseaudio_card_index(card)?;
    let Ok((mut mainloop, context)) = pa_connect() else {
        return None;
    };
    let preferred = prefer_profile.unwrap_or("").trim().to_string();
    let matches: Rc<RefCell<Vec<(u8, String)>>> = Rc::new(RefCell::new(Vec::new()));
    let done = Rc::new(Cell::new(false));

    let matches_cb = Rc::clone(&matches);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_sink_info_list(move |res| match res {
            ListResult::Item(info) => {
                if info.card != Some(card_index) {
                    return;
                }
                let sink_name = info
                    .name
                    .as_ref()
                    .map(|v| v.to_string())
                    .unwrap_or_default();
                if sink_name.trim().is_empty() || sink_name.ends_with(".monitor") {
                    return;
                }
                let sink_profile = info
                    .proplist
                    .get_str(pa_props::DEVICE_PROFILE_NAME)
                    .unwrap_or_default();
                let score = if !preferred.is_empty() && sink_profile == preferred {
                    2
                } else if preferred.is_empty() || sink_profile.is_empty() {
                    1
                } else {
                    0
                };
                matches_cb.borrow_mut().push((score, sink_name));
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });
    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    let mut found = matches.borrow().clone();
    found.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    found.into_iter().next().map(|(_, sink_name)| sink_name)
}

fn activate_pipewire_card_profile_target(card: &str, profile: &str) -> Result<String, String> {
    let card_name = card.trim();
    let profile_name = profile.trim();
    if card_name.is_empty() || profile_name.is_empty() {
        return Err("invalid PipeWire card/profile target".to_string());
    }

    let active = pulseaudio_card_active_profile(card_name).unwrap_or_default();
    if active != profile_name {
        pulseaudio_set_card_profile(card_name, profile_name)?;
        thread::sleep(Duration::from_millis(120));
    }

    for _attempt in 0..8 {
        if let Some(sink_name) =
            pulseaudio_resolve_sink_name_for_card(card_name, Some(profile_name))
        {
            return Ok(sink_name);
        }
        thread::sleep(Duration::from_millis(80));
    }

    Err(format!(
        "no sink node became available for card={} profile={}",
        card_name, profile_name
    ))
}

fn parse_alsa_card_labels(content: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for raw in content.lines() {
        let line = raw.trim_start();
        if line.is_empty() {
            continue;
        }
        let first = line.split_whitespace().next().unwrap_or("");
        if !first.chars().all(|c| c.is_ascii_digit()) {
            continue;
        }
        let idx = first.to_string();
        let dash_pos = match line.rfind(" - ") {
            Some(v) => v,
            None => continue,
        };
        let label = line[(dash_pos + 3)..].trim();
        if label.is_empty() {
            continue;
        }
        out.insert(idx, label.to_string());
    }
    out
}

fn parse_alsa_playback_pcm_index(entry_name: &str) -> Option<String> {
    if !(entry_name.starts_with("pcm") && entry_name.ends_with('p')) {
        return None;
    }
    let middle = &entry_name[3..(entry_name.len() - 1)];
    if middle.is_empty() || !middle.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    Some(middle.to_string())
}

fn parse_alsa_hw_device_id(device_id: &str) -> Option<(String, Option<String>)> {
    let trimmed = device_id.trim();
    let rest = trimmed.strip_prefix("hw:")?;
    let mut parts = rest.split(',');
    let card_idx = parts.next()?.trim();
    if card_idx.is_empty() || !card_idx.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let pcm_idx = parts
        .next()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty() && v.chars().all(|c| c.is_ascii_digit()));
    Some((card_idx.to_string(), pcm_idx))
}

fn parse_alsa_playback_formats_from_stream_text(content: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut in_playback = false;
    for raw in content.lines() {
        let line = raw.trim();
        if line.eq_ignore_ascii_case("Playback:") {
            in_playback = true;
            continue;
        }
        if line.eq_ignore_ascii_case("Capture:") {
            in_playback = false;
            continue;
        }
        if !in_playback {
            continue;
        }
        if let Some(rest) = line.strip_prefix("Format:") {
            let fmt = rest.trim().to_ascii_uppercase();
            if !fmt.is_empty() {
                out.push(fmt);
            }
        }
    }
    out.sort();
    out.dedup();
    out
}

fn read_alsa_card_playback_formats_from_proc_root(proc_root: &Path, card_idx: &str) -> Vec<String> {
    let mut out = Vec::new();
    let card_path = proc_root.join(format!("card{card_idx}"));
    let Ok(entries) = std::fs::read_dir(card_path) else {
        return out;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !(name.starts_with("stream") && name[6..].chars().all(|c| c.is_ascii_digit())) {
            continue;
        }
        let Ok(content) = std::fs::read_to_string(entry.path()) else {
            continue;
        };
        out.extend(parse_alsa_playback_formats_from_stream_text(&content));
    }
    out.sort();
    out.dedup();
    out
}

fn normalize_alsa_caps_container_format(playback_format: &str) -> Option<&'static str> {
    match playback_format.trim().to_ascii_uppercase().as_str() {
        "S32_LE" => Some("S32LE"),
        "S24_32_LE" => Some("S24_32LE"),
        _ => None,
    }
}

fn detect_alsa_exclusive_caps_format_from_proc_root(
    proc_root: &Path,
    device_id: &str,
) -> Option<String> {
    let (card_idx, _pcm_idx) = parse_alsa_hw_device_id(device_id)?;
    let formats = read_alsa_card_playback_formats_from_proc_root(proc_root, &card_idx);
    if formats.is_empty() {
        return None;
    }
    let mut forced: Option<&'static str> = None;
    for fmt in formats {
        let normalized = normalize_alsa_caps_container_format(&fmt)?;
        match forced {
            Some(cur) if cur != normalized => return None,
            Some(_) => {}
            None => forced = Some(normalized),
        }
    }
    forced.map(str::to_string)
}

fn gst_output_format_from_playback_format(playback_format: &str) -> Option<&'static str> {
    match playback_format.trim().to_ascii_uppercase().as_str() {
        "S16_LE" | "S16LE" => Some("S16LE"),
        "S24_LE" | "S24LE" | "S24_3LE" => Some("S24LE"),
        "S24_32_LE" | "S24_32LE" => Some("S24_32LE"),
        "S32_LE" | "S32LE" => Some("S32LE"),
        _ => None,
    }
}

fn supported_output_formats_from_playback_formats(formats: &[String]) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for fmt in formats {
        let Some(mapped) = gst_output_format_from_playback_format(fmt) else {
            continue;
        };
        if !out.iter().any(|v| v == mapped) {
            out.push(mapped.to_string());
        }
    }
    out
}

fn supported_output_depths_from_formats(formats: &[String]) -> Vec<i32> {
    let mut out: Vec<i32> = Vec::new();
    for fmt in formats {
        let Some(depth) = Engine::parse_depth_from_format(fmt) else {
            continue;
        };
        if !out.iter().any(|v| *v == depth) {
            out.push(depth);
        }
    }
    out.sort_unstable();
    out
}

fn wrap_sink_with_caps(
    sink_elem: gst::Element,
    format_name: &str,
    convert_name: &str,
    caps_name: &str,
) -> Result<gst::Element, c_int> {
    let convert = gst::ElementFactory::make("audioconvert")
        .name(convert_name)
        .build()
        .map_err(|_| -15)?;
    let capsfilter = gst::ElementFactory::make("capsfilter")
        .name(caps_name)
        .build()
        .map_err(|_| -15)?;
    let caps = gst::Caps::builder("audio/x-raw")
        .field("format", format_name)
        .field("layout", "interleaved")
        .build();
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        capsfilter.set_property("caps", &caps);
    }));

    let bin = gst::Bin::new();
    if bin.add(&convert).is_err() || bin.add(&capsfilter).is_err() || bin.add(&sink_elem).is_err() {
        return Err(-15);
    }
    if convert.link(&capsfilter).is_err() || capsfilter.link(&sink_elem).is_err() {
        return Err(-15);
    }
    let sink_pad = convert.static_pad("sink").ok_or(-15)?;
    let ghost_sink = gst::GhostPad::with_target(&sink_pad).map_err(|_| -15)?;
    if bin.add_pad(&ghost_sink).is_err() {
        return Err(-15);
    }
    Ok(bin.upcast::<gst::Element>())
}

fn read_alsa_pcm_label(info_path: &Path) -> Option<String> {
    let Ok(content) = std::fs::read_to_string(info_path) else {
        return None;
    };
    for raw in content.lines() {
        let line = raw.trim();
        if let Some(rest) = line.strip_prefix("name:") {
            let label = rest.trim();
            if !label.is_empty() {
                return Some(label.to_string());
            }
        }
    }
    None
}

fn format_alsa_playback_label(
    card_label: &str,
    card_idx: &str,
    pcm_idx: &str,
    pcm_label: Option<&str>,
) -> String {
    match pcm_label.map(|v| v.trim()).filter(|v| !v.is_empty()) {
        Some(label) if !label.eq_ignore_ascii_case(card_label) => {
            format!("{card_label} / {label} (hw:{card_idx},{pcm_idx})")
        }
        _ => format!("{card_label} (PCM {pcm_idx}, Card {card_idx})"),
    }
}

fn list_alsa_cards_from_proc_root(proc_root: &Path) -> Vec<(String, Option<String>)> {
    let card_labels = std::fs::read_to_string(proc_root.join("cards"))
        .ok()
        .map(|v| parse_alsa_card_labels(&v))
        .unwrap_or_default();
    let mut out: Vec<(String, Option<String>)> = Vec::new();
    let Ok(entries) = std::fs::read_dir(proc_root) else {
        return out;
    };
    for entry in entries.flatten() {
        let entry_name = entry.file_name().to_string_lossy().to_string();
        let Some(card_idx) = entry_name
            .strip_prefix("card")
            .filter(|v| !v.is_empty() && v.chars().all(|c| c.is_ascii_digit()))
        else {
            continue;
        };
        let card_idx = card_idx.to_string();
        let card_label = card_labels
            .get(&card_idx)
            .cloned()
            .unwrap_or_else(|| format!("ALSA Card {card_idx}"));
        let mut saw_playback_pcm = false;
        let Ok(pcms) = std::fs::read_dir(entry.path()) else {
            continue;
        };
        for pcm in pcms.flatten() {
            let pcm_entry = pcm.file_name().to_string_lossy().to_string();
            let Some(pcm_idx) = parse_alsa_playback_pcm_index(&pcm_entry) else {
                continue;
            };
            let pcm_info_path = pcm.path().join("info");
            let pcm_label = read_alsa_pcm_label(&pcm_info_path);
            let friendly =
                format_alsa_playback_label(&card_label, &card_idx, &pcm_idx, pcm_label.as_deref());
            let hw_id = format!("hw:{card_idx},{pcm_idx}");
            out.push((friendly, Some(hw_id)));
            saw_playback_pcm = true;
        }
        if !saw_playback_pcm {
            let friendly = format!("{card_label} (Card {card_idx})");
            let hw_id = format!("hw:{card_idx},0");
            out.push((friendly, Some(hw_id)));
        }
    }
    if out.is_empty() {
        for (idx, label) in card_labels {
            let friendly = format!("{label} (Card {idx})");
            let hw_id = format!("hw:{idx},0");
            out.push((friendly, Some(hw_id)));
        }
    }
    out.sort_by_key(|(name, dev)| {
        let hay = format!(
            "{} {}",
            name.to_ascii_uppercase(),
            dev.clone().unwrap_or_default().to_ascii_uppercase()
        );
        (
            if hay.contains("USB") { 0 } else { 1 },
            name.to_ascii_uppercase(),
            dev.clone().unwrap_or_default(),
        )
    });
    out.dedup_by(|a, b| a.1 == b.1);
    out
}

fn list_alsa_cards() -> Vec<(String, Option<String>)> {
    list_alsa_cards_from_proc_root(Path::new("/proc/asound"))
}

fn build_alsa_sink_element(
    device: Option<&str>,
    buffer_us: i32,
    latency_us: i32,
    exclusive: bool,
) -> Result<(gst::Element, Option<String>), c_int> {
    let alsa_sink = gst::ElementFactory::make("alsasink")
        .name("rust-alsa-sink")
        .build()
        .map_err(|_| -13)?;

    if let Some(dev) = device {
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            alsa_sink.set_property("device", dev);
        }));
    }
    let target_buffer = if buffer_us > 0 { buffer_us } else { 100_000 };
    let target_latency = if latency_us > 0 { latency_us } else { 10_000 };
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        alsa_sink.set_property("buffer-time", i64::from(target_buffer));
    }));
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        alsa_sink.set_property("latency-time", i64::from(target_latency));
    }));
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        alsa_sink.set_property("provide-clock", true);
    }));
    if exclusive {
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            // `slave-method` is an enum property on GstAlsaSink.
            // Setting it as integer can panic in Rust bindings
            // (type mismatch). Use enum nick string instead.
            if alsa_sink.find_property("slave-method").is_some() {
                alsa_sink.set_property_from_str("slave-method", "none");
            }
        }));
    }

    let forced_caps_format = if exclusive {
        device.and_then(|dev| {
            detect_alsa_exclusive_caps_format_from_proc_root(Path::new("/proc/asound"), dev)
        })
    } else {
        None
    };
    Ok((alsa_sink, forced_caps_format))
}

fn devices_for_driver(driver: &str) -> Vec<(String, Option<String>)> {
    let d = normalized_driver_label(driver);
    if d == "auto(default)" || d == "auto" {
        return vec![("Default Output".to_string(), None)];
    }
    if d == "pipewire" {
        let mut out = vec![("Default System Output".to_string(), None)];
        // Merge raw PipeWire sink nodes with the PulseAudio-compat compatibility
        // view. Some WirePlumber/PipeWire setups expose a fuller sink list via the
        // pulse server even though the selectable target remains the same node name.
        let merged = merge_output_device_lists(
            merge_output_device_lists(list_pipewire_sinks(), list_pulseaudio_sinks()),
            list_pipewire_card_fallbacks(),
        );
        out.extend(merged);
        return out;
    }
    if d == "pulseaudio" {
        let mut out = vec![("Default System Output".to_string(), None)];
        out.extend(list_pulseaudio_sinks());
        return out;
    }
    if driver_is_alsa_family(driver) {
        return list_alsa_cards();
    }
    Vec::new()
}

fn card_from_pipewire_output_node(device_id: &str) -> Option<String> {
    let dev = device_id.trim();
    if !dev.starts_with("alsa_output.") {
        return None;
    }
    let mut core = dev["alsa_output.".len()..].to_string();
    let suffixes = [
        ".analog-stereo",
        ".multichannel-output",
        ".iec958-stereo",
    ];
    for sx in suffixes {
        if core.ends_with(sx) {
            let len = core.len() - sx.len();
            core.truncate(len);
            break;
        }
    }
    // Strip .pro-output-N or .pro-output-N.M (e.g. .pro-output-0.2)
    if let Some(pos) = core.rfind(".pro-output-") {
        let rest = &core[pos + ".pro-output-".len()..];
        let valid = !rest.is_empty()
            && rest
                .split('.')
                .all(|p| !p.is_empty() && p.chars().all(|c| c.is_ascii_digit()));
        if valid {
            core.truncate(pos);
        }
    }
    if core.is_empty() {
        return None;
    }
    Some(format!("alsa_card.{core}"))
}

fn supported_output_formats_for_driver_device(
    driver: &str,
    device_id: Option<&str>,
) -> Vec<String> {
    let drv = normalized_driver_label(driver);
    let dev = device_id.unwrap_or("").trim();
    if dev.is_empty() {
        return Vec::new();
    }

    let alsa_card_idx = if driver_is_alsa_family(driver) {
        parse_alsa_hw_device_id(dev).map(|(card_idx, _)| card_idx)
    } else if drv == "pipewire" {
        parse_pipewire_card_profile_target(dev)
            .and_then(|(card, _)| pulseaudio_alsa_card_index_from_card_name(&card))
            .or_else(|| {
                card_from_pipewire_output_node(dev)
                    .and_then(|card| pulseaudio_alsa_card_index_from_card_name(&card))
            })
            .or_else(|| pulseaudio_alsa_card_index_from_sink_name(dev))
    } else if drv == "pulseaudio" {
        pulseaudio_alsa_card_index_from_sink_name(dev)
    } else {
        None
    };

    let Some(card_idx) = alsa_card_idx else {
        return Vec::new();
    };
    let playback_formats =
        read_alsa_card_playback_formats_from_proc_root(Path::new("/proc/asound"), &card_idx);
    supported_output_formats_from_playback_formats(&playback_formats)
}

fn pulseaudio_card_active_profile(card: &str) -> Option<String> {
    fn str_opt_to_string(v: Option<std::borrow::Cow<'_, str>>) -> String {
        v.map(|x| x.into_owned()).unwrap_or_default()
    }

    let Ok((mut mainloop, context)) = pa_connect() else {
        return None;
    };

    let target = card.trim().to_string();
    if target.is_empty() {
        return None;
    }

    let found = Rc::new(RefCell::new(None::<String>));
    let done = Rc::new(Cell::new(false));

    let found_cb = Rc::clone(&found);
    let done_cb = Rc::clone(&done);
    let mut op = context
        .introspect()
        .get_card_info_list(move |res| match res {
            ListResult::Item(info) => {
                let name = str_opt_to_string(info.name.as_ref().cloned());
                if name != target {
                    return;
                }
                let profile = info
                    .active_profile
                    .as_ref()
                    .map(|p| str_opt_to_string(p.name.as_ref().cloned()))
                    .unwrap_or_default();
                if !profile.is_empty() {
                    *found_cb.borrow_mut() = Some(profile);
                }
            }
            ListResult::End | ListResult::Error => {
                done_cb.set(true);
            }
        });
    pa_wait_for_list(&mut mainloop, &context, &done, &mut op);
    let result = found.borrow().clone();
    result
}

fn pulseaudio_set_card_profile(card: &str, profile: &str) -> Result<(), String> {
    let (mut mainloop, context) = pa_connect()?;
    let done = Rc::new(Cell::new(false));
    let ok = Rc::new(Cell::new(false));

    let done_cb = Rc::clone(&done);
    let ok_cb = Rc::clone(&ok);
    let op = context.introspect().set_card_profile_by_name(
        card,
        profile,
        Some(Box::new(move |success| {
            ok_cb.set(success);
            done_cb.set(true);
        })),
    );

    while !done.get() {
        match context.get_state() {
            PaContextState::Failed | PaContextState::Terminated => break,
            _ => {}
        }
        if op.get_state() != PaOperationState::Running {
            break;
        }
        let _ = mainloop.iterate(false);
    }

    if ok.get() {
        return Ok(());
    }
    Err(format!(
        "set card profile failed for card={} profile={}",
        card, profile
    ))
}

fn ensure_pipewire_pro_audio_for_device(device_id: &str) -> Result<String, String> {
    let card = card_from_pipewire_output_node(device_id)
        .or_else(|| parse_pipewire_card_profile_target(device_id).map(|(card, _)| card))
        .ok_or_else(|| "unsupported or empty device id".to_string())?;
    if let Some(active) = pulseaudio_card_active_profile(&card) {
        if active == "pro-audio" {
            return Ok(card);
        }
    }
    let mut last_err = String::new();
    for _ in 0..3 {
        if let Err(e) = pulseaudio_set_card_profile(&card, "pro-audio") {
            last_err = e;
        }
        thread::sleep(Duration::from_millis(120));
        if let Some(active) = pulseaudio_card_active_profile(&card) {
            if active == "pro-audio" {
                return Ok(card);
            }
        }
    }
    Err(format!("failed to switch {card} to pro-audio: {last_err}"))
}

fn as_mut_engine<'a>(ptr: *mut Engine) -> Option<&'a mut Engine> {
    if ptr.is_null() {
        None
    } else {
        // SAFETY: Caller owns pointer returned by rac_new.
        Some(unsafe { &mut *ptr })
    }
}

fn as_engine<'a>(ptr: *const Engine) -> Option<&'a Engine> {
    if ptr.is_null() {
        None
    } else {
        // SAFETY: Caller owns pointer returned by rac_new.
        Some(unsafe { &*ptr })
    }
}

#[no_mangle]
pub extern "C" fn rac_new() -> *mut Engine {
    match Engine::new() {
        Ok(e) => Box::into_raw(Box::new(e)),
        Err(_) => ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn rac_free(ptr: *mut Engine) {
    if ptr.is_null() {
        return;
    }
    // SAFETY: Pointer was allocated by Box::into_raw in rac_new.
    unsafe {
        let mut boxed = Box::from_raw(ptr);
        boxed.retire_fatal_attempt();
        boxed.cancel_mmap_source();
        let _ = boxed.playbin.set_state(gst::State::Null);
        boxed.stop_mmap_sink();
    }
}

#[no_mangle]
pub extern "C" fn rac_set_uri(ptr: *mut Engine, uri: *const c_char) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if uri.is_null() {
        engine.set_error("rac_set_uri: null uri");
        return -2;
    }

    // SAFETY: uri is expected to be valid nul-terminated string from caller.
    let c_uri = unsafe { CStr::from_ptr(uri) };
    let s = match c_uri.to_str() {
        Ok(v) => v,
        Err(_) => {
            engine.set_error("rac_set_uri: invalid utf-8");
            engine.emit_event(EVT_ERROR, "rac_set_uri: invalid utf-8");
            return -3;
        }
    };

    // Retire publication ownership before changing the active source.
    engine.retire_fatal_attempt();
    // Invalidate EOS from the outgoing media before changing the playbin.
    engine.media_active.store(false, Ordering::Release);
    engine.media_epoch.fetch_add(1, Ordering::AcqRel);
    if let Ok(mut pending) = engine.eos_stamps.lock() {
        pending.clear();
    }

    if engine.output_driver_is_mmap() {
        // URI replacement must not restore outgoing playback
        // while the mmap output is rebuilt. Transition through
        // the Engine wrapper so playback_intent is cleared.
        let transition_rc = engine.set_state(gst::State::Null);
        if transition_rc != 0 {
            return transition_rc;
        }
        let driver = engine.output_driver.clone();
        let device = engine.output_device.clone();
        let buffer_us = engine.output_buffer_us;
        let latency_us = engine.output_latency_us;
        let exclusive = engine.output_exclusive;
        engine.emit_event(EVT_STATE, "alsa-mmap set_uri: rebuilding output");
        let rc =
            engine.set_output_tuned(&driver, device.as_deref(), buffer_us, latency_us, exclusive);
        if rc != 0 {
            engine.set_error(format!("alsa-mmap set_uri rebind failed rc={rc}"));
            engine.emit_event(
                EVT_ERROR,
                &format!("alsa-mmap set_uri rebind failed rc={rc}"),
            );
            return rc;
        }
        let null_rc = engine.checked_fatal_null();
        if null_rc != 0 {
            return null_rc;
        }
    } else {
        let null_rc = engine.checked_fatal_null();
        if null_rc != 0 {
            return null_rc;
        }
    }

    engine.ensure_fatal_attempt();
    engine.reset_spectrum_timeline();
    engine.playbin.set_property("uri", s);
    engine.uri = s.to_string();
    engine.last_codec.clear();
    engine.last_bitrate = 0;
    engine.last_rate = 0;
    engine.last_depth = 0;
    engine.source_rate = 0;
    engine.source_depth = 0;
    // Re-attach the DSP bin while still in Null state so it is ready when
    // rac_play transitions the pipeline to Playing.
    if let Err(err) = engine.sync_audio_filter_graph() {
        // A failure here means the audio-filter (including the spectrum element)
        // will not be attached when the pipeline transitions to Playing.  Emit an
        // error event so the Python layer can detect the stall and recover.
        let diagnostic = format!("audio-filter sync failed after set_uri: {err}");

        // Initialization failed. Neither a later Play nor a terminal
        // message may certify this unsuccessfully installed URI.
        if let Some(attempt) = engine.fatal_attempt() {
            let _ = attempt.veto_without_diagnostic();
        }

        engine.media_active.store(false, Ordering::Release);
        engine.clear_fatal_terminal_stamps();

        // rac_play already rejects an empty Engine URI. A successful
        // subsequent rac_set_uri installs a new independent attempt.
        engine.uri.clear();

        engine.set_error(diagnostic.clone());
        engine.emit_event_with_provenance(
            EVT_ERROR,
            &diagnostic,
            FD02_NOTIFY_INITIALIZATION,
            engine.notification_attempt_id(),
        );
        return -5;
    }
    0
}

#[no_mangle]
pub extern "C" fn rac_play(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if engine.uri.is_empty() {
        engine.set_error("rac_play: empty uri");
        engine.emit_event(EVT_ERROR, "rac_play: empty uri");
        return -2;
    }
    let prepare_rc = engine.prepare_fd02_fresh_play();

    if prepare_rc != 0 {
        return prepare_rc;
    }

    engine.ensure_fatal_attempt();

    if engine.mmap_writer_failed() {
        engine.drain_mmap_events_for_activation(true);
        engine.media_active.store(false, Ordering::Release);
        engine.set_error("alsa-mmap writer unavailable");
        return -4;
    }

    engine.media_active.store(true, Ordering::Release);
    let rc = engine.set_state(gst::State::Playing);

    if let Ok(mut state) = engine.fatal_bus.lock() {
        state.play_failed = rc != 0;
    }

    if rc != 0 {
        engine.media_active.store(false, Ordering::Release);
    }
    if rc == 0 && (engine.playback_rate - 1.0).abs() > f64::EPSILON {
        let _ = engine.apply_playback_rate();
    }
    rc
}

#[no_mangle]
pub extern "C" fn rac_pause(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    let rc = engine.set_state(gst::State::Paused);
    // Apply any pending DSP structural rebuild now that the pipeline is paused.
    if engine.audio_filter_rebuild_pending {
        let _ = engine.sync_audio_filter_graph();
    }
    rc
}

#[no_mangle]
pub extern "C" fn rac_stop(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.retire_fatal_attempt();
    engine.media_active.store(false, Ordering::Release);
    engine.media_epoch.fetch_add(1, Ordering::AcqRel);
    if let Ok(mut pending) = engine.eos_stamps.lock() {
        pending.clear();
    }
    engine.reset_spectrum_timeline();
    let rc = engine.set_state(gst::State::Null);
    rc
}

#[no_mangle]
pub extern "C" fn rac_seek(ptr: *mut Engine, pos_s: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    let clamped = if pos_s.is_finite() {
        pos_s.max(0.0)
    } else {
        0.0
    };
    let seek = gst::event::Seek::new(
        1.0,
        gst::SeekFlags::FLUSH | gst::SeekFlags::KEY_UNIT,
        gst::SeekType::Set,
        gst::ClockTime::from_nseconds(
            (clamped * 1_000_000_000.0) as u64,
        ),
        gst::SeekType::None,
        gst::ClockTime::NONE,
    );
    let requested_seqnum = seek.seqnum();

    let (previous_attempt, mmap_before_seek) = match engine.fatal_bus.lock() {
        Ok(mut state) => {
            let mmap_before_seek = engine.mmap_sink.as_ref().map(|mmap| {
                let fence = mmap.intake_fence.clone();
                let word = fence.word();
                (fence, word)
            });

            let previous = state.begin_seek();
            state.tentative_eos_seqnum = Some(requested_seqnum);
            (previous, mmap_before_seek)
        }
        Err(_) => return -4,
    };

    // Preserve the existing mmap fence as an additional authority.
    // The seek event's own seqnum identifies its resulting segment.
    let rc = if engine.playbin.send_event(seek) {
        Ok(())
    } else {
        Err(())
    };
    if let Ok(mut state) = engine.fatal_bus.lock() {
        let attempted = state.current.clone();

        if rc.is_ok() {
            if let Some((fence, word)) = mmap_before_seek.as_ref() {
                fence.retire_seek_generation(*word);
            }
        }

        state.finish_seek(previous_attempt, rc.is_ok());

        if let (Some(current), Some(attempted)) =
            (state.current.as_ref(), attempted.as_ref())
        {
            if let Ok(mut pending) = engine.eos_stamps.lock() {
                reconcile_fd02_seek_stamps(
                    &mut pending, current, attempted, rc.is_ok(),
                );
            }
        }
    }

    if rc.is_ok() {
        if let Some(mmap) = engine.mmap_sink.as_mut() {
            mmap.aggregate = None;
        }

        engine.completion_delivery.invalidate();
        engine.reset_spectrum_timeline();
        0
    } else {
        engine.set_error("seek failed");
        engine.emit_event(EVT_ERROR, "seek failed");
        -3
    }
}

#[no_mangle]
pub extern "C" fn rac_set_volume(ptr: *mut Engine, vol: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    let v = if vol.is_finite() {
        vol.clamp(0.0, 1.5)
    } else {
        1.0
    };
    engine.playbin.set_property("volume", v);
    0
}

#[no_mangle]
pub extern "C" fn rac_get_position(ptr: *const Engine, pos_out: *mut c_double) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return -1;
    };
    if pos_out.is_null() {
        return -2;
    }

    let pos = match engine.playbin.query_position::<gst::ClockTime>() {
        Some(p) => (p.nseconds() as f64) / 1_000_000_000.0,
        None => 0.0,
    };

    // SAFETY: pos_out is a valid output pointer from caller.
    unsafe {
        *pos_out = pos;
    }
    0
}

const RAC_POSITION_INVALID_ARGUMENT: c_int = -1;
const RAC_POSITION_OK: c_int = 0;
const RAC_POSITION_UNAVAILABLE: c_int = 1;
const RAC_POSITION_QUERY_FAILED: c_int = 2;
const RAC_POSITION_STALE_EPOCH: c_int = 3;
const RAC_POSITION_EPOCH_CHANGED: c_int = 4;

fn sample_checked_position(
    media_epoch: &AtomicU64,
    expected_epoch: u64,
    pos_out: &mut MaybeUninit<c_double>,
    epoch_out: &mut MaybeUninit<u64>,
    run_query: impl FnOnce(&mut gst::query::Position<gst::Query>) -> bool,
) -> c_int {
    let epoch = media_epoch.load(Ordering::Acquire);
    if epoch != expected_epoch {
        return RAC_POSITION_STALE_EPOCH;
    }

    let mut query = gst::query::Position::new(gst::Format::Time);
    let position_ns = if run_query(&mut query) && query.format() == gst::Format::Time {
        Some(query.result().value())
    } else {
        None
    };

    if media_epoch.load(Ordering::Acquire) != epoch {
        return RAC_POSITION_EPOCH_CHANGED;
    }

    let position_ns = match position_ns {
        Some(-1) => return RAC_POSITION_UNAVAILABLE,
        Some(ns) if ns >= 0 => ns,
        _ => return RAC_POSITION_QUERY_FAILED,
    };

    pos_out.write((position_ns as f64) / 1_000_000_000.0);
    epoch_out.write(epoch);
    RAC_POSITION_OK
}

/// Query a position for a caller-owned media epoch.
/// Both outputs are written only on `RAC_POSITION_OK`.
///
/// # Safety
/// A non-null `ptr` must be a live handle returned by `rac_new`. The caller
/// must serialize this call with all other calls on that handle, including
/// `rac_free`, and must not call it from a synchronous callback on the handle.
/// Non-null output pointers must be aligned and writable, with storage
/// disjoint from each other and from the engine. Outputs may be uninitialized.
#[no_mangle]
pub unsafe extern "C" fn rac_get_position_checked(
    ptr: *const Engine,
    expected_epoch: u64,
    pos_out: *mut c_double,
    epoch_out: *mut u64,
) -> c_int {
    if ptr.is_null() || expected_epoch == 0 || pos_out.is_null() || epoch_out.is_null() {
        return RAC_POSITION_INVALID_ARGUMENT;
    }

    // SAFETY: The caller supplies a live, serialized handle and distinct
    // writable outputs. MaybeUninit permits output storage without a value.
    unsafe {
        let engine = &*ptr;
        sample_checked_position(
            &engine.media_epoch,
            expected_epoch,
            &mut *pos_out.cast::<MaybeUninit<c_double>>(),
            &mut *epoch_out.cast::<MaybeUninit<u64>>(),
            |query| engine.playbin.query(query.query_mut()),
        )
    }
}

#[cfg(test)]
mod checked_position_tests {
    use super::*;

    const INITIAL_POSITION: c_double = -99.0;
    const INITIAL_EPOCH: u64 = 99;

    fn sample(
        media_epoch: &AtomicU64,
        expected_epoch: u64,
        run_query: impl FnOnce(&mut gst::query::Position<gst::Query>) -> bool,
    ) -> (c_int, c_double, u64) {
        gst::init().expect("initialize GStreamer for position query tests");
        let mut position = MaybeUninit::new(INITIAL_POSITION);
        let mut epoch = MaybeUninit::new(INITIAL_EPOCH);
        let status = sample_checked_position(
            media_epoch,
            expected_epoch,
            &mut position,
            &mut epoch,
            run_query,
        );

        // SAFETY: Both outputs were initialized before the call.
        unsafe { (status, position.assume_init(), epoch.assume_init()) }
    }

    fn assert_no_sample(result: (c_int, c_double, u64), expected_status: c_int) {
        assert_eq!(result, (expected_status, INITIAL_POSITION, INITIAL_EPOCH));
    }

    #[test]
    fn checked_position_preserves_zero_and_converts_positive_time() {
        let epoch = AtomicU64::new(7);
        for (nanoseconds, seconds) in [(0, 0.0), (1_250_000_000, 1.25)] {
            let result = sample(&epoch, 7, |query| {
                query.set(gst::ClockTime::from_nseconds(nanoseconds));
                true
            });
            assert_eq!(result, (RAC_POSITION_OK, seconds, 7));
        }
    }

    #[test]
    fn checked_position_distinguishes_undefined_time_and_failed_query() {
        let epoch = AtomicU64::new(7);
        assert_no_sample(sample(&epoch, 7, |_| true), RAC_POSITION_UNAVAILABLE);

        let rejected = sample(&epoch, 7, |query| {
            query.set(gst::ClockTime::ZERO);
            false
        });
        assert_no_sample(rejected, RAC_POSITION_QUERY_FAILED);
    }

    #[test]
    fn checked_position_rejects_wrong_format_and_malformed_time() {
        let epoch = AtomicU64::new(7);
        let wrong_format = sample(&epoch, 7, |query| {
            *query = gst::query::Position::new(gst::Format::Bytes);
            true
        });
        assert_no_sample(wrong_format, RAC_POSITION_QUERY_FAILED);

        let malformed_time = sample(&epoch, 7, |query| {
            // This value round-trips through GStreamer's signed field as -2.
            query.set(gst::ClockTime::from_nseconds(u64::MAX - 1));
            true
        });
        assert_no_sample(malformed_time, RAC_POSITION_QUERY_FAILED);
    }

    #[test]
    fn checked_position_skips_query_for_mismatched_epoch() {
        let epoch = AtomicU64::new(8);
        let result = sample(&epoch, 7, |_| panic!("stale epoch reached query"));
        assert_no_sample(result, RAC_POSITION_STALE_EPOCH);
    }

    #[test]
    fn checked_position_discards_any_result_if_epoch_changes_during_query() {
        for answered in [true, false] {
            let epoch = AtomicU64::new(7);
            let result = sample(&epoch, 7, |query| {
                query.set(gst::ClockTime::ZERO);
                epoch.fetch_add(1, Ordering::AcqRel);
                answered
            });
            assert_no_sample(result, RAC_POSITION_EPOCH_CHANGED);
        }
    }

    #[test]
    fn checked_position_ffi_rejects_null_engine_and_preserves_outputs() {
        let mut position = INITIAL_POSITION;
        let mut epoch = INITIAL_EPOCH;
        // SAFETY: A null engine is rejected before any pointer is dereferenced.
        let status = unsafe {
            rac_get_position_checked(ptr::null(), 7, &mut position, &mut epoch)
        };
        assert_no_sample((status, position, epoch), RAC_POSITION_INVALID_ARGUMENT);
    }
}

#[no_mangle]
pub extern "C" fn rac_get_duration(ptr: *const Engine, dur_out: *mut c_double) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return -1;
    };
    if dur_out.is_null() {
        return -2;
    }

    let dur = match engine.playbin.query_duration::<gst::ClockTime>() {
        Some(d) => (d.nseconds() as f64) / 1_000_000_000.0,
        None => 0.0,
    };

    // SAFETY: dur_out is a valid output pointer from caller.
    unsafe {
        *dur_out = dur;
    }
    0
}

fn probe_latency(engine: &Engine) -> (f64, &'static str) {
    // Primary path: standard GStreamer latency query.
    let mut q = gst::query::Latency::new();
    if engine.playbin.query(&mut q) {
        let (_live, min_lat, max_lat) = q.result();
        let min_ns = min_lat.nseconds();
        let max_ns = max_lat.map(|v| v.nseconds()).unwrap_or(0);
        // For A/V sync, prefer the effective upper bound when available.
        // Many pipelines (network + decode + queue + sink) report a much more
        // realistic playout delay in max-latency than in min-latency.
        if max_ns > 0 && max_ns < 5_000_000_000 {
            return ((max_ns as f64) / 1_000_000_000.0, "gst-query-max");
        }
        if min_ns > 0 && min_ns < 5_000_000_000 {
            return ((min_ns as f64) / 1_000_000_000.0, "gst-query-min");
        }
    }

    // Fallback: read sink latency/buffer properties when query reports 0.
    let sink: Option<gst::Element> = engine.playbin.property("audio-sink");
    if let Some(sink) = sink {
        if sink.find_property("latency-time").is_some() {
            let v: i64 = sink.property("latency-time");
            if v > 0 {
                return ((v as f64) / 1_000_000.0, "sink-latency-time");
            }
        }
        if sink.find_property("buffer-time").is_some() {
            let v: i64 = sink.property("buffer-time");
            if v > 0 {
                return ((v as f64) / 1_000_000.0, "sink-buffer-time");
            }
        }
    }
    (0.0, "none")
}

#[no_mangle]
pub extern "C" fn rac_get_latency(ptr: *const Engine, lat_out: *mut c_double) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return -1;
    };
    if lat_out.is_null() {
        return -2;
    }
    let (latency_s, _src) = probe_latency(engine);

    unsafe {
        *lat_out = if latency_s.is_finite() && latency_s > 0.0 {
            latency_s
        } else {
            0.0
        };
    }
    0
}

#[no_mangle]
pub extern "C" fn rac_get_latency_probe_json(ptr: *const Engine) -> *mut c_char {
    let Some(engine) = as_engine(ptr) else {
        return ptr::null_mut();
    };
    let (latency_s, src) = probe_latency(engine);
    let s = format!(
        "{{\"latency_s\":{},\"source\":\"{}\"}}",
        if latency_s.is_finite() && latency_s > 0.0 {
            latency_s
        } else {
            0.0
        },
        src
    );
    match CString::new(s) {
        Ok(c) => c.into_raw(),
        Err(_) => ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn rac_is_playing(ptr: *const Engine) -> c_int {
    let Some(engine) = as_engine(ptr) else {
        return 0;
    };
    let (_, state, _) = engine.playbin.state(gst::ClockTime::from_mseconds(50));
    if state == gst::State::Playing {
        1
    } else {
        0
    }
}

#[no_mangle]
pub extern "C" fn rac_get_last_error(ptr: *const Engine) -> *mut c_char {
    let Some(engine) = as_engine(ptr) else {
        return ptr::null_mut();
    };
    let msg = engine.last_error.as_deref().unwrap_or("");
    match CString::new(msg) {
        Ok(s) => s.into_raw(),
        Err(_) => ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn rac_free_string(s: *mut c_char) {
    if s.is_null() {
        return;
    }
    // SAFETY: s was allocated by CString::into_raw in this library.
    unsafe {
        let _ = CString::from_raw(s);
    }
}

#[no_mangle]
pub extern "C" fn rac_set_event_callback(
    ptr: *mut Engine,
    cb: Option<EventCallback>,
    user_data: *mut c_void,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.event_cb_v2 = None;
    engine.event_cb = cb;
    engine.event_user_data = user_data;
    0
}

#[no_mangle]
pub extern "C" fn rac_set_event_callback_v2(
    ptr: *mut Engine,
    cb: Option<EventCallbackV2>,
    user_data: *mut c_void,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };

    engine.event_cb = None;
    engine.event_cb_v2 = cb;
    engine.event_user_data = user_data;

    0
}

#[no_mangle]
pub extern "C" fn rac_get_notification_attempt(
    ptr: *mut Engine,
) -> u64 {
    let Some(engine) = as_mut_engine(ptr) else {
        return 0;
    };

    engine.notification_attempt_id()
}


/// Return the current native media epoch without changing any existing C ABI.
/// A missing symbol in an older shared library causes Python to fail closed.
#[no_mangle]
pub extern "C" fn rac_get_media_epoch(ptr: *mut Engine) -> u64 {
    let Some(engine) = as_mut_engine(ptr) else {
        return 0;
    };
    engine.media_epoch.load(Ordering::Acquire)
}

/// Opaque identity of the latest still-owned completion, or zero. The client
/// must serialize this query with Engine calls and query outside event callbacks.
#[no_mangle]
pub extern "C" fn rac_get_completion_receipt(ptr: *const Engine) -> u64 {
    as_engine(ptr).map_or(0, Engine::current_completion_receipt)
}

/// Grant one of eight application effect slots on this Engine's receipt.
/// The caller owns Engine serialization and must call outside an Engine callback.
#[no_mangle]
pub extern "C" fn rac_claim_completion_effect(ptr: *mut Engine, id: u64, effect: u32) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else { return 0; };
    if engine.claim_completion_effect(id, effect) { 1 } else { 0 }
}

#[no_mangle]
pub extern "C" fn rac_pump_events(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.pump_events()
}

#[no_mangle]
pub extern "C" fn rac_set_output(
    ptr: *mut Engine,
    driver: *const c_char,
    device: *const c_char,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if driver.is_null() {
        engine.set_error("rac_set_output: null driver");
        engine.emit_event(EVT_ERROR, "rac_set_output: null driver");
        return -2;
    }

    // SAFETY: caller provides nul-terminated strings.
    let drv = unsafe { CStr::from_ptr(driver) };
    let drv_str = match drv.to_str() {
        Ok(s) => s,
        Err(_) => {
            engine.set_error("rac_set_output: invalid driver utf-8");
            engine.emit_event(EVT_ERROR, "rac_set_output: invalid driver utf-8");
            return -3;
        }
    };

    let dev_opt = if device.is_null() {
        None
    } else {
        // SAFETY: caller provides nul-terminated strings.
        let d = unsafe { CStr::from_ptr(device) };
        d.to_str().ok()
    };

    engine.set_output(drv_str, dev_opt)
}

#[no_mangle]
pub extern "C" fn rac_set_output_tuned(
    ptr: *mut Engine,
    driver: *const c_char,
    device: *const c_char,
    buffer_us: c_int,
    latency_us: c_int,
    exclusive: c_int,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if driver.is_null() {
        engine.set_error("rac_set_output_tuned: null driver");
        engine.emit_event(EVT_ERROR, "rac_set_output_tuned: null driver");
        return -2;
    }

    let drv = unsafe { CStr::from_ptr(driver) };
    let drv_str = match drv.to_str() {
        Ok(s) => s,
        Err(_) => {
            engine.set_error("rac_set_output_tuned: invalid driver utf-8");
            engine.emit_event(EVT_ERROR, "rac_set_output_tuned: invalid driver utf-8");
            return -3;
        }
    };

    let dev_opt = if device.is_null() {
        None
    } else {
        let d = unsafe { CStr::from_ptr(device) };
        d.to_str().ok()
    };

    engine.set_output_tuned(drv_str, dev_opt, buffer_us, latency_us, exclusive != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_mmap_realtime_priority(ptr: *mut Engine, priority: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_mmap_realtime_priority(priority)
}

#[no_mangle]
pub extern "C" fn rac_set_preferred_output_format(
    ptr: *mut Engine,
    format_name: *const c_char,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if format_name.is_null() {
        engine.preferred_output_format.clear();
        return 0;
    }
    let fmt = unsafe { CStr::from_ptr(format_name) };
    match fmt.to_str() {
        Ok(s) => {
            engine.preferred_output_format = s.trim().to_ascii_uppercase();
            0
        }
        Err(_) => {
            engine.set_error("rac_set_preferred_output_format: invalid utf-8");
            engine.emit_event(EVT_ERROR, "rac_set_preferred_output_format: invalid utf-8");
            -2
        }
    }
}

#[no_mangle]
pub extern "C" fn rac_set_peq_band_gain(
    ptr: *mut Engine,
    band_index: c_int,
    gain_db: c_double,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !gain_db.is_finite() {
        engine.set_error("rac_set_peq_band_gain: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_peq_band_gain: non-finite value");
        return -2;
    }
    if band_index < 0 || (band_index as usize) >= PEQ_BAND_COUNT {
        engine.set_error("rac_set_peq_band_gain: band index out of range");
        engine.emit_event(EVT_ERROR, "rac_set_peq_band_gain: band index out of range");
        return -3;
    }
    engine.set_peq_band_gain(band_index as usize, gain_db)
}

#[no_mangle]
pub extern "C" fn rac_reset_peq(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.reset_peq()
}

#[no_mangle]
pub extern "C" fn rac_set_dsp_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_dsp_master_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_dsp_order(ptr: *mut Engine, order_csv: *const c_char) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if order_csv.is_null() {
        engine.set_error("rac_set_dsp_order: null order");
        engine.emit_event(EVT_ERROR, "rac_set_dsp_order: null order");
        return -2;
    }
    match unsafe { CStr::from_ptr(order_csv) }.to_str() {
        Ok(value) => engine.set_dsp_order(value),
        Err(_) => {
            engine.set_error("rac_set_dsp_order: invalid utf-8");
            engine.emit_event(EVT_ERROR, "rac_set_dsp_order: invalid utf-8");
            -3
        }
    }
}

#[no_mangle]
pub extern "C" fn rac_set_peq_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_peq_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_convolver_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_convolver_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_convolver_mix(ptr: *mut Engine, mix: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !mix.is_finite() {
        engine.set_error("rac_set_convolver_mix: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_convolver_mix: non-finite value");
        return -2;
    }
    engine.set_convolver_mix(mix)
}

#[no_mangle]
pub extern "C" fn rac_set_convolver_pre_delay(ptr: *mut Engine, ms: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !ms.is_finite() {
        engine.set_error("rac_set_convolver_pre_delay: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_convolver_pre_delay: non-finite value");
        return -2;
    }
    engine.set_convolver_pre_delay(ms)
}

#[no_mangle]
pub extern "C" fn rac_set_limiter_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_limiter_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_limiter_threshold(ptr: *mut Engine, threshold: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !threshold.is_finite() {
        engine.set_error("rac_set_limiter_threshold: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_limiter_threshold: non-finite value");
        return -2;
    }
    engine.set_limiter_threshold(threshold)
}

#[no_mangle]
pub extern "C" fn rac_set_limiter_ratio(ptr: *mut Engine, ratio: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !ratio.is_finite() {
        engine.set_error("rac_set_limiter_ratio: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_limiter_ratio: non-finite value");
        return -2;
    }
    engine.set_limiter_ratio(ratio)
}

#[no_mangle]
pub extern "C" fn rac_set_resampler_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_resampler_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_resampler_target_rate(ptr: *mut Engine, rate: c_uint) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_resampler_target_rate(rate)
}

#[no_mangle]
pub extern "C" fn rac_set_resampler_quality(ptr: *mut Engine, quality: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_resampler_quality(quality)
}

#[no_mangle]
pub extern "C" fn rac_set_tape_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tape_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_tape_drive(ptr: *mut Engine, drive: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tape_drive(drive)
}

#[no_mangle]
pub extern "C" fn rac_set_tape_tone(ptr: *mut Engine, tone: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tape_tone(tone)
}

#[no_mangle]
pub extern "C" fn rac_set_tape_warmth(ptr: *mut Engine, warmth: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tape_warmth(warmth)
}

#[no_mangle]
pub extern "C" fn rac_set_tube_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tube_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_tube_drive(ptr: *mut Engine, drive: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tube_drive(drive)
}

#[no_mangle]
pub extern "C" fn rac_set_tube_bias(ptr: *mut Engine, bias: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tube_bias(bias)
}

#[no_mangle]
pub extern "C" fn rac_set_tube_sag(ptr: *mut Engine, sag: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tube_sag(sag)
}

#[no_mangle]
pub extern "C" fn rac_set_tube_air(ptr: *mut Engine, air: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_tube_air(air)
}

#[no_mangle]
pub extern "C" fn rac_set_widener_enabled(ptr: *mut Engine, enabled: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_widener_enabled(enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_set_widener_width(ptr: *mut Engine, width: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_widener_width(width)
}

#[no_mangle]
pub extern "C" fn rac_set_widener_bass_mono_freq(ptr: *mut Engine, freq: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_widener_bass_mono_freq(freq)
}

#[no_mangle]
pub extern "C" fn rac_set_widener_bass_mono_amount(ptr: *mut Engine, amount: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.set_widener_bass_mono_amount(amount)
}

/// Add a new LV2 slot. On success, writes the slot_id string into *out_slot_id_ptr
/// (caller must free with rac_lv2_free_string). Returns 0 on success, negative on error.
#[no_mangle]
pub extern "C" fn rac_lv2_add_slot(
    ptr: *mut Engine,
    uri: *const c_char,
    out_slot_id_ptr: *mut *mut c_char,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if uri.is_null() || out_slot_id_ptr.is_null() {
        return -1;
    }
    let uri_str = unsafe {
        match std::ffi::CStr::from_ptr(uri).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        }
    };
    match engine.lv2_add_slot(uri_str) {
        Ok(slot_id) => {
            let c_str = match std::ffi::CString::new(slot_id) {
                Ok(s) => s,
                Err(_) => return -2,
            };
            unsafe { *out_slot_id_ptr = c_str.into_raw() };
            0
        }
        Err(rc) => rc,
    }
}

/// Restore a previously saved LV2 slot (e.g., on startup).
#[no_mangle]
pub extern "C" fn rac_lv2_restore_slot(
    ptr: *mut Engine,
    slot_id: *const c_char,
    uri: *const c_char,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if slot_id.is_null() || uri.is_null() {
        return -1;
    }
    let (slot_id_str, uri_str) = unsafe {
        let s = match std::ffi::CStr::from_ptr(slot_id).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        };
        let u = match std::ffi::CStr::from_ptr(uri).to_str() {
            Ok(u) => u,
            Err(_) => return -1,
        };
        (s, u)
    };
    engine.lv2_restore_slot(slot_id_str, uri_str)
}

#[no_mangle]
pub extern "C" fn rac_lv2_clear_slots_for_restore(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.lv2_clear_slots_for_restore()
}

#[no_mangle]
pub extern "C" fn rac_lv2_restore_slot_deferred(
    ptr: *mut Engine,
    slot_id: *const c_char,
    uri: *const c_char,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if slot_id.is_null() || uri.is_null() {
        return -1;
    }
    let (slot_id_str, uri_str) = unsafe {
        let s = match std::ffi::CStr::from_ptr(slot_id).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        };
        let u = match std::ffi::CStr::from_ptr(uri).to_str() {
            Ok(u) => u,
            Err(_) => return -1,
        };
        (s, u)
    };
    engine.lv2_restore_slot_deferred(slot_id_str, uri_str)
}

#[no_mangle]
pub extern "C" fn rac_lv2_finish_restore_slots(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.lv2_finish_restore_slots()
}

#[no_mangle]
pub extern "C" fn rac_lv2_remove_slot(ptr: *mut Engine, slot_id: *const c_char) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if slot_id.is_null() {
        return -1;
    }
    let slot_id_str = unsafe {
        match std::ffi::CStr::from_ptr(slot_id).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        }
    };
    engine.lv2_remove_slot(slot_id_str)
}

#[no_mangle]
pub extern "C" fn rac_lv2_set_slot_enabled(
    ptr: *mut Engine,
    slot_id: *const c_char,
    enabled: c_int,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if slot_id.is_null() {
        return -1;
    }
    let slot_id_str = unsafe {
        match std::ffi::CStr::from_ptr(slot_id).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        }
    };
    engine.lv2_set_slot_enabled(slot_id_str, enabled != 0)
}

#[no_mangle]
pub extern "C" fn rac_lv2_set_port_value(
    ptr: *mut Engine,
    slot_id: *const c_char,
    symbol: *const c_char,
    value: f32,
) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if slot_id.is_null() || symbol.is_null() {
        return -1;
    }
    let (slot_id_str, symbol_str) = unsafe {
        let s = match std::ffi::CStr::from_ptr(slot_id).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        };
        let sym = match std::ffi::CStr::from_ptr(symbol).to_str() {
            Ok(s) => s,
            Err(_) => return -1,
        };
        (s, sym)
    };
    engine.lv2_set_port_value(slot_id_str, symbol_str, value)
}

/// Scan all installed LV2 plugins. Returns a JSON string (caller must free with rac_lv2_free_string).
#[no_mangle]
pub extern "C" fn rac_lv2_scan_plugins(_ptr: *mut Engine) -> *mut c_char {
    use crate::dsp::lv2_scan_plugins;
    let json = lv2_scan_plugins();
    match std::ffi::CString::new(json) {
        Ok(c_str) => c_str.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

/// Free a string returned by rac_lv2_add_slot or rac_lv2_scan_plugins.
#[no_mangle]
pub extern "C" fn rac_lv2_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        unsafe { drop(std::ffi::CString::from_raw(ptr)) };
    }
}

#[no_mangle]
pub extern "C" fn rac_load_convolver_ir(ptr: *mut Engine, path: *const c_char) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if path.is_null() {
        engine.set_error("rac_load_convolver_ir: null path");
        engine.emit_event(EVT_ERROR, "rac_load_convolver_ir: null path");
        return -2;
    }
    match unsafe { CStr::from_ptr(path) }.to_str() {
        Ok(value) => engine.load_convolver_ir(value),
        Err(_) => {
            engine.set_error("rac_load_convolver_ir: invalid utf-8");
            engine.emit_event(EVT_ERROR, "rac_load_convolver_ir: invalid utf-8");
            -3
        }
    }
}

#[no_mangle]
pub extern "C" fn rac_clear_convolver_ir(ptr: *mut Engine) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    engine.clear_convolver_ir()
}

#[no_mangle]
pub extern "C" fn rac_set_speed(ptr: *mut Engine, speed: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !speed.is_finite() {
        engine.set_error("rac_set_speed: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_speed: non-finite value");
        return -2;
    }
    engine.playback_rate = 1.0;
    let _ = speed; // API kept for compatibility; disabled in HiFi mode.
    engine.emit_event(EVT_STATE, "playback-rate request ignored (hifi-locked)");
    0
}

#[no_mangle]
pub extern "C" fn rac_set_pitch(ptr: *mut Engine, semitones: c_double) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if !semitones.is_finite() {
        engine.set_error("rac_set_pitch: non-finite value");
        engine.emit_event(EVT_ERROR, "rac_set_pitch: non-finite value");
        return -2;
    }
    engine.pitch_semitones = 0.0;
    let _ = semitones; // API kept for compatibility; disabled in HiFi mode.
    engine.emit_event(EVT_STATE, "pitch request ignored (hifi-locked)");
    0
}

#[no_mangle]
pub extern "C" fn rac_set_pipewire_clock_rate(ptr: *mut Engine, rate: c_int) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    match Engine::pipewire_set_clock_force_rate(rate) {
        Ok(()) => {
            engine.emit_event(EVT_STATE, &format!("pipewire clock.force-rate={}", rate));
            0
        }
        Err(e) => {
            engine.set_error(format!("pipewire clock.force-rate failed: {e}"));
            engine.emit_event(EVT_ERROR, &format!("pipewire clock.force-rate failed: {e}"));
            -2
        }
    }
}

#[no_mangle]
pub extern "C" fn rac_set_pipewire_allowed_rates(ptr: *mut Engine, csv: *const c_char) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if csv.is_null() {
        engine.set_error("null allowed-rates csv");
        return -2;
    }
    let csv_s = unsafe { CStr::from_ptr(csv) }.to_string_lossy().to_string();
    match Engine::pipewire_set_clock_allowed_rates_csv(&csv_s) {
        Ok(_) => {
            engine.emit_event(
                EVT_STATE,
                &format!("pipewire clock.allowed-rates={}", csv_s),
            );
            0
        }
        Err(e) => {
            engine.set_error(format!("pipewire clock.allowed-rates failed: {e}"));
            engine.emit_event(
                EVT_ERROR,
                &format!("pipewire clock.allowed-rates failed: {e}"),
            );
            -3
        }
    }
}

#[no_mangle]
pub extern "C" fn rac_set_pipewire_pro_audio(ptr: *mut Engine, device: *const c_char) -> c_int {
    let Some(engine) = as_mut_engine(ptr) else {
        return -1;
    };
    if device.is_null() {
        engine.set_error("null device for pro-audio switch");
        return -2;
    }
    let dev_s = unsafe { CStr::from_ptr(device) }
        .to_string_lossy()
        .to_string();
    match ensure_pipewire_pro_audio_for_device(&dev_s) {
        Ok(card) => {
            engine.emit_event(
                EVT_STATE,
                &format!("pipewire card profile=pro-audio card={card}"),
            );
            0
        }
        Err(e) => {
            engine.set_error(format!("pipewire pro-audio switch failed: {e}"));
            engine.emit_event(EVT_ERROR, &format!("pipewire pro-audio switch failed: {e}"));
            -3
        }
    }
}

#[no_mangle]
pub extern "C" fn rac_list_devices(ptr: *mut Engine, driver: *const c_char) -> *mut c_char {
    let Some(engine) = as_mut_engine(ptr) else {
        return ptr::null_mut();
    };
    if driver.is_null() {
        engine.set_error("rac_list_devices: null driver");
        return ptr::null_mut();
    }
    // SAFETY: caller provides nul-terminated string.
    let drv_c = unsafe { CStr::from_ptr(driver) };
    let drv_str = match drv_c.to_str() {
        Ok(s) => s,
        Err(_) => {
            engine.set_error("rac_list_devices: invalid driver utf-8");
            return ptr::null_mut();
        }
    };

    let devices = devices_for_driver(drv_str);
    let mut s = String::from("[");
    for (i, (name, dev_id)) in devices.into_iter().enumerate() {
        if i > 0 {
            s.push(',');
        }
        let supported_formats =
            supported_output_formats_for_driver_device(drv_str, dev_id.as_deref());
        let supported_bit_depths = supported_output_depths_from_formats(&supported_formats);
        s.push_str("{\"name\":\"");
        s.push_str(&json_escape(&name));
        s.push_str("\",\"device_id\":");
        match dev_id {
            Some(v) => {
                s.push('"');
                s.push_str(&json_escape(&v));
                s.push('"');
            }
            None => s.push_str("null"),
        }
        s.push_str(",\"supported_formats\":[");
        for (fmt_idx, fmt) in supported_formats.iter().enumerate() {
            if fmt_idx > 0 {
                s.push(',');
            }
            s.push('"');
            s.push_str(&json_escape(fmt));
            s.push('"');
        }
        s.push(']');
        s.push_str(",\"supported_bit_depths\":[");
        for (depth_idx, depth) in supported_bit_depths.iter().enumerate() {
            if depth_idx > 0 {
                s.push(',');
            }
            s.push_str(&depth.to_string());
        }
        s.push(']');
        s.push('}');
    }
    s.push(']');

    match CString::new(s) {
        Ok(c) => c.into_raw(),
        Err(_) => ptr::null_mut(),
    }
}

/// Read the server clock settings without borrowing or using an Engine.
#[no_mangle]
pub extern "C" fn rac_get_pipewire_clock_metadata() -> *mut c_char {
    let Ok((force_rate, allowed, _, _)) = Engine::pipewire_read_settings_metadata() else {
        return ptr::null_mut();
    };
    let force_rate = force_rate.map_or_else(|| "null".into(), |rate| rate.to_string());
    let json = format!(
        "{{\"force_rate\":{},\"allowed_rates_raw\":\"{}\"}}", force_rate, json_escape(&allowed),
    );
    CString::new(json).map_or(ptr::null_mut(), CString::into_raw)
}

#[no_mangle]
pub extern "C" fn rac_get_runtime_snapshot(ptr: *const Engine) -> *mut c_char {
    let Some(engine) = as_engine(ptr) else {
        return ptr::null_mut();
    };
    let (session_rate, session_depth) = engine.query_output_format();
    let (hw_rate, hw_depth) = read_running_alsa_hw_params();
    let (pw_force_rate, pw_allowed_raw, pw_quantum, pw_rate) =
        Engine::pipewire_read_settings_metadata().unwrap_or((None, String::new(), 0, 0));
    let mut pw_latency_ms = Engine::pipewire_query_app_node_latency_ms().unwrap_or(-1.0);
    if pw_latency_ms < 0.0 && pw_quantum > 0 && pw_rate > 0 {
        pw_latency_ms = (pw_quantum as f64 / pw_rate as f64) * 1000.0;
    }
    let mmap_diag = engine
        .mmap_sink
        .as_ref()
        .and_then(|sink| sink.diagnostics.lock().ok().map(|state| state.clone()));

    let mut s = String::from("{");
    s.push_str("\"pipewire\":{");
    s.push_str(&format!("\"force_rate\":{},", pw_force_rate.unwrap_or(0)));
    s.push_str(&format!(
        "\"quantum\":{},\"rate\":{},",
        pw_quantum.max(0),
        pw_rate.max(0)
    ));
    s.push_str(&format!(
        "\"latency_ms\":{},",
        if pw_latency_ms >= 0.0 {
            pw_latency_ms
        } else {
            -1.0
        }
    ));
    s.push_str("\"allowed_rates_raw\":\"");
    s.push_str(&json_escape(&pw_allowed_raw));
    s.push_str("\"},");

    s.push_str("\"output\":{");
    s.push_str(&format!(
        "\"session_rate\":{},\"session_depth\":{},\"hardware_rate\":{},\"hardware_depth\":{}",
        session_rate.unwrap_or(0),
        session_depth.unwrap_or(0),
        hw_rate.unwrap_or(0),
        hw_depth.unwrap_or(0),
    ));
    s.push_str("},");
    s.push_str("\"mmap_thread\":");
    match mmap_diag {
        Some(diag) => {
            s.push('{');
            s.push_str(&format!(
                "\"running\":{},\"realtime_attempted\":{},\"realtime_enabled\":{},\"realtime_policy\":\"{}\",\"realtime_priority\":{},\"realtime_error\":\"{}\",\
                 \"memlock_attempted\":{},\"memlock_enabled\":{},\"memlock_mode\":\"{}\",\"memlock_error\":\"{}\",\
                 \"negotiated_rate\":{},\"period_frames\":{},\"buffer_frames\":{},\"open_failures\":{},\"device_resets\":{}",
                diag.running,
                diag.realtime_attempted,
                diag.realtime_enabled,
                json_escape(&diag.realtime_policy),
                diag.realtime_priority,
                json_escape(&diag.realtime_error),
                diag.memlock_attempted,
                diag.memlock_enabled,
                json_escape(&diag.memlock_mode),
                json_escape(&diag.memlock_error),
                diag.negotiated_rate,
                diag.period_frames,
                diag.buffer_frames,
                diag.open_failures,
                diag.device_resets,
            ));
            s.push('}');
        }
        None => s.push_str("null"),
    }
    s.push(',');
    s.push_str("\"source\":{");
    let source_rate = if engine.source_rate > 0 {
        engine.source_rate
    } else if engine.last_rate > 0 {
        engine.last_rate
    } else if session_rate.unwrap_or(0) > 0 {
        session_rate.unwrap_or(0)
    } else {
        0
    };
    let source_depth = if engine.source_depth > 0 {
        engine.source_depth
    } else if engine.last_depth > 0 {
        engine.last_depth
    } else if session_depth.unwrap_or(0) > 0 {
        session_depth.unwrap_or(0)
    } else {
        0
    };
    s.push_str("\"codec\":\"");
    s.push_str(&json_escape(&engine.last_codec));
    s.push_str("\",");
    s.push_str(&format!(
        "\"bitrate\":{},\"rate\":{},\"depth\":{}",
        engine.last_bitrate.max(0),
        source_rate.max(0),
        source_depth.max(0),
    ));
    s.push_str("}}");

    match CString::new(s) {
        Ok(c) => c.into_raw(),
        Err(_) => ptr::null_mut(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::time::{SystemTime, UNIX_EPOCH};

    struct TempProcRoot {
        path: PathBuf,
    }

    impl TempProcRoot {
        fn new(name: &str) -> Self {
            let unique = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let path = std::env::temp_dir().join(format!(
                "rust_audio_core_{name}_{}_{}",
                std::process::id(),
                unique
            ));
            fs::create_dir_all(&path).expect("create temp proc root");
            Self { path }
        }

        fn path(&self) -> &Path {
            &self.path
        }

        fn write(&self, rel: &str, content: &str) {
            let path = self.path.join(rel);
            if let Some(parent) = path.parent() {
                fs::create_dir_all(parent).expect("create temp proc parent");
            }
            fs::write(path, content).expect("write temp proc file");
        }
    }

    impl Drop for TempProcRoot {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.path);
        }
    }

    #[test]
    fn audio_byte_window_reuses_stale_prefix_before_growing() {
        let mut window = AudioByteWindow::with_capacity(16);
        window.append(&[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]);
        window.consume(8);

        let cap_before = window.buf.capacity();
        window.append(&[13, 14, 15, 16, 17, 18]);

        assert_eq!(window.buf.capacity(), cap_before);
        assert_eq!(window.len(), 10);
        assert_eq!(
            window.peek_prefix(10),
            Some(&[9, 10, 11, 12, 13, 14, 15, 16, 17, 18][..])
        );
    }

    #[test]
    fn audio_byte_window_resets_offsets_when_fully_consumed() {
        let mut window = AudioByteWindow::with_capacity(8);
        window.append(&[1, 2, 3, 4]);
        window.consume(4);

        assert_eq!(window.start, 0);
        assert_eq!(window.len(), 0);

        window.append(&[5, 6, 7]);
        assert_eq!(window.peek_prefix(3), Some(&[5, 6, 7][..]));
    }

    #[test]
    fn frames_for_duration_us_tracks_stream_rate() {
        assert_eq!(frames_for_duration_us(10_000, 44_100, 64, 4096), 441);
        assert_eq!(frames_for_duration_us(10_000, 48_000, 64, 4096), 480);
        assert_eq!(frames_for_duration_us(10_000, 96_000, 64, 4096), 960);
    }

    #[test]
    fn alsa_mmap_recover_from_xrun_requires_restart() {
        let mut ctx = AlsaMmapCtx {
            pcm: AlsaHandle(std::ptr::null_mut()),
            period_frames: 480,
            buffer_frames: 1920,
            frame_bytes: 8,
            rate: 48_000,
            primed_frames: 1440,
            started: true,
            start_fail_count: 2,
            startup_silence_sent: true,
            format_label: "S32_LE",
        };

        assert!(AlsaMmapCtx::recover_requires_restart(-libc::EPIPE));
        ctx.reset_start_sequence();

        assert_eq!(ctx.primed_frames, 0);
        assert!(!ctx.started);
        assert_eq!(ctx.start_fail_count, 0);
    }

    #[test]
    fn alsa_mmap_recover_from_interrupt_keeps_running_state() {
        assert!(!AlsaMmapCtx::recover_requires_restart(-libc::EINTR));
    }

    #[test]
    fn peq_config_enables_processing_when_any_band_moves() {
        let mut config = dsp::PeqConfig::default();
        assert!(config.is_flat());
        assert!(!config.is_active());

        let gain = config.set_band_gain(3, 4.5).expect("set band gain");

        assert_eq!(gain, 4.5);
        assert!(!config.is_flat());
        assert!(config.is_active());

        config.reset();
        assert!(config.is_flat());
        assert!(!config.is_active());
    }

    #[test]
    fn dsp_graph_config_requires_master_and_active_node() {
        let mut config = DspGraphConfig::default();
        assert!(!config.has_active_processing());

        let _ = config.peq.set_band_gain(0, 3.0);
        assert!(config.has_active_processing());

        config.enabled = false;
        assert!(!config.has_active_processing());
        assert!(!config.effective_peq_config().enabled);

        config.enabled = true;
        assert!(config.has_active_processing());
        assert!(config.effective_peq_config().enabled);
    }

    #[test]
    fn frames_for_duration_us_respects_clamps() {
        assert_eq!(frames_for_duration_us(2_000, 44_100, 128, 4096), 128);
        assert_eq!(frames_for_duration_us(500_000, 192_000, 64, 4096), 4096);
    }

    #[test]
    fn alsa_enum_uses_real_playback_pcm_indices() {
        let proc_root = TempProcRoot::new("alsa_pcm_enum");
        proc_root.write("cards", " 2 [USB            ]: USB-Audio - Fancy DAC\n");
        proc_root.write(
            "card2/pcm7p/info",
            "card: 2\ndevice: 7\nname: USB Audio Output\nsubdevices_count: 1\n",
        );

        let devices = list_alsa_cards_from_proc_root(proc_root.path());

        assert_eq!(
            devices,
            vec![(
                "Fancy DAC / USB Audio Output (hw:2,7)".to_string(),
                Some("hw:2,7".to_string()),
            )]
        );
    }

    #[test]
    fn alsa_enum_falls_back_to_card_zero_when_pcm_dirs_missing() {
        let proc_root = TempProcRoot::new("alsa_card_fallback");
        proc_root.write("cards", " 1 [PCH            ]: HDA-Intel - HDA Intel PCH\n");
        fs::create_dir_all(proc_root.path().join("card1")).expect("create fallback card dir");

        let devices = list_alsa_cards_from_proc_root(proc_root.path());

        assert_eq!(
            devices,
            vec![(
                "HDA Intel PCH (Card 1)".to_string(),
                Some("hw:1,0".to_string()),
            )]
        );
    }

    #[test]
    fn alsa_stream_parser_reads_playback_formats_only() {
        let text = r#"MUSILAND Monitor 09 at usb-0000:00:14.0-2, high speed : USB Audio

Playback:
  Status: Stop
  Interface 1
    Altset 1
    Format: S32_LE
    Channels: 2

Capture:
  Status: Stop
  Interface 2
    Altset 1
    Format: S16_LE
"#;

        let formats = parse_alsa_playback_formats_from_stream_text(text);

        assert_eq!(formats, vec!["S32_LE".to_string()]);
    }

    #[test]
    fn alsa_exclusive_caps_format_detects_s32_only_device() {
        let proc_root = TempProcRoot::new("alsa_stream_caps_s32");
        proc_root.write(
            "card2/stream0",
            r#"USB DAC at usb-1, high speed : USB Audio

Playback:
  Interface 1
    Altset 1
    Format: S32_LE
    Channels: 2
    Rates: 44100, 48000
"#,
        );

        let fmt = detect_alsa_exclusive_caps_format_from_proc_root(proc_root.path(), "hw:2,0");

        assert_eq!(fmt, Some("S32LE".to_string()));
    }

    #[test]
    fn alsa_exclusive_caps_format_skips_mixed_format_device() {
        let proc_root = TempProcRoot::new("alsa_stream_caps_mixed");
        proc_root.write(
            "card2/stream0",
            r#"USB DAC at usb-1, high speed : USB Audio

Playback:
  Interface 1
    Altset 1
    Format: S16_LE
    Channels: 2
  Interface 1
    Altset 2
    Format: S32_LE
    Channels: 2
"#,
        );

        let fmt = detect_alsa_exclusive_caps_format_from_proc_root(proc_root.path(), "hw:2,0");

        assert_eq!(fmt, None);
    }

    #[test]
    fn supported_output_formats_map_known_alsa_formats() {
        let formats = supported_output_formats_from_playback_formats(&vec![
            "S16_LE".to_string(),
            "S24_3LE".to_string(),
            "S24_32_LE".to_string(),
            "S32_LE".to_string(),
        ]);

        assert_eq!(
            formats,
            vec![
                "S16LE".to_string(),
                "S24LE".to_string(),
                "S24_32LE".to_string(),
                "S32LE".to_string(),
            ]
        );
    }

    #[test]
    fn supported_output_depths_dedupe_container_formats() {
        let depths = supported_output_depths_from_formats(&vec![
            "S24LE".to_string(),
            "S24_32LE".to_string(),
            "S16LE".to_string(),
            "S32LE".to_string(),
        ]);

        assert_eq!(depths, vec![16, 24, 32]);
    }

    #[test]
    fn pipewire_target_id_prefers_node_name_and_falls_back_to_serial() {
        assert_eq!(
            pipewire_target_id_from_props("alsa_output.usb-DAC.pro-output-0", "701"),
            Some("alsa_output.usb-DAC.pro-output-0".to_string())
        );
        assert_eq!(
            pipewire_target_id_from_props("", "701"),
            Some("701".to_string())
        );
        assert_eq!(pipewire_target_id_from_props("", ""), None);
        assert_eq!(
            pipewire_target_id_from_props("alsa_output.usb-DAC.monitor", "701"),
            None
        );
    }

    #[test]
    fn merge_output_device_lists_prefers_primary_and_adds_missing_entries() {
        let merged = merge_output_device_lists(
            vec![
                (
                    "USB DAC".to_string(),
                    Some("alsa_output.usb-DAC.pro-output-0".to_string()),
                ),
                ("Serial Only Sink".to_string(), Some("701".to_string())),
            ],
            vec![
                (
                    "USB DAC via Pulse".to_string(),
                    Some("alsa_output.usb-DAC.pro-output-0".to_string()),
                ),
                (
                    "HDMI Sink".to_string(),
                    Some("alsa_output.pci-HDMI.iec958-stereo".to_string()),
                ),
                ("Serial Only Duplicate".to_string(), Some("701".to_string())),
                ("Fallback Sink".to_string(), None),
                ("Fallback Sink".to_string(), None),
            ],
        );

        assert_eq!(
            merged,
            vec![
                (
                    "USB DAC".to_string(),
                    Some("alsa_output.usb-DAC.pro-output-0".to_string())
                ),
                ("Serial Only Sink".to_string(), Some("701".to_string())),
                (
                    "HDMI Sink".to_string(),
                    Some("alsa_output.pci-HDMI.iec958-stereo".to_string())
                ),
                ("Fallback Sink".to_string(), None),
            ]
        );
    }

    #[test]
    fn pipewire_card_profile_target_round_trips() {
        let built = build_pipewire_card_profile_target("alsa_card.pci-0000_00_03.0", "pro-audio");
        assert_eq!(
            built,
            "pwcardprofile:alsa_card.pci-0000_00_03.0|pro-audio".to_string()
        );
        assert_eq!(
            parse_pipewire_card_profile_target(&built),
            Some((
                "alsa_card.pci-0000_00_03.0".to_string(),
                "pro-audio".to_string()
            ))
        );
        assert_eq!(
            parse_pipewire_card_profile_target("pwcardprofile:bad"),
            None
        );
    }

    #[test]
    fn pipewire_display_name_combines_description_and_nick() {
        assert_eq!(
            pipewire_display_name_from_strings(
                "Built-in Audio Pro 1",
                "CS4208 Digital",
                "alsa_output.pci-0000_00_1b.0.pro-output-1",
            ),
            "Built-in Audio / CS4208 Digital".to_string()
        );
        assert_eq!(
            pipewire_display_name_from_strings(
                "Built-in Audio Pro",
                "Built-in Audio Pro",
                "alsa_output.pci-0000_00_1b.0.analog-stereo"
            ),
            "Built-in Audio / Analog".to_string()
        );
        assert_eq!(
            pipewire_display_name_from_strings("", "CS4208 Digital", "fallback"),
            "CS4208 Digital".to_string()
        );
        assert_eq!(
            pipewire_display_name_from_strings(
                "Monitor 09 Analog Stereo",
                "",
                "alsa_output.usb-Monitor_09_USB_Audio-00.analog-stereo",
            ),
            "Monitor 09 / USB Audio".to_string()
        );
        assert_eq!(
            pipewire_display_name_from_strings(
                "Built-in Audio Pro 7",
                "",
                "alsa_output.pci-0000_00_03.0.hdmi-stereo-extra1",
            ),
            "Built-in Audio / HDMI 1".to_string()
        );
        // Actual MUSILAND Monitor 09: nick carries the real model name, desc adds
        // "Analog Stereo" suffix — should return nick directly, not the fallback
        // card label derived from the node path.
        assert_eq!(
            pipewire_display_name_from_strings(
                "Monitor 09 Analog Stereo",
                "Monitor 09",
                "alsa_output.usb-MUSILAND_Monitor_09-00.analog-stereo",
            ),
            "Monitor 09".to_string()
        );
    }

    #[test]
    fn choose_pipewire_output_profile_prefers_active_then_available() {
        let profiles = vec![
            ("output:hdmi-stereo".to_string(), 1, 5900, false),
            ("pro-audio".to_string(), 3, 1, true),
        ];
        assert_eq!(
            choose_pipewire_output_profile_from_entries(Some("output:hdmi-stereo"), &profiles),
            Some("output:hdmi-stereo".to_string())
        );
        assert_eq!(
            choose_pipewire_output_profile_from_entries(Some("off"), &profiles),
            Some("pro-audio".to_string())
        );
    }

}

#[cfg(test)]
mod pi6_1_tests {
    use super::*;

    fn running() -> AlsaMmapCtx {
        AlsaMmapCtx {
            pcm: AlsaHandle(ptr::null_mut()), period_frames: 8, buffer_frames: 32,
            frame_bytes: 4, rate: 48_000, primed_frames: 24, started: true,
            start_fail_count: 0, startup_silence_sent: true, format_label: "S16_LE",
        }
    }

    fn script(markers: &[u8], steps: &[(usize, MmapChunk)], commands: &[(MmapOp, i32)])
        -> (MmapWriteReport, Vec<u8>)
    {
        let mut steps = steps.iter().copied();
        let mut commands = commands.iter().copied();
        let mut accepted = Vec::new();
        let out = running().mmap_write_loop(
            markers.len(), &|| false,
            |at, left| {
                let (expected, chunk) = steps.next().unwrap();
                assert_eq!((at, left), (expected, markers.len() - expected));
                if let MmapChunk::Commit(offered, n) = chunk {
                    if n > 0 && n as usize <= offered && offered <= left {
                        accepted.extend_from_slice(&markers[at..at + n as usize]);
                    }
                }
                chunk
            },
            |op| {
                let (expected, rc) = commands.next().unwrap();
                assert_eq!(op, expected);
                rc
            },
        );
        assert!(steps.next().is_none() && commands.next().is_none());
        (out, accepted)
    }

    #[test]
    fn full_and_short_commits_keep_marker_order() {
        use MmapChunk::Commit;
        let markers = [11, 23, 37, 54, 79];
        for steps in [&[(0, Commit(5, 5))][..], &[(0, Commit(5, 2)), (2, Commit(3, 3))][..]] {
            let (out, accepted) = script(&markers, steps, &[]);
            assert_eq!((out.status, out.progress.accepted), (Ok(()), 5));
            assert_eq!(accepted, markers);
        }
    }

    #[test]
    fn earlier_commit_is_consumed_and_only_suffix_is_retried() {
        use MmapChunk::Commit;
        let markers = [11, 23, 37, 54, 79];
        let error = -libc::EIO;
        let (first, mut accepted) = script(&markers, &[(0, Commit(5, 2)), (2, Commit(3, error.into()))],
            &[(MmapOp::Recover(error), error)]);
        let mut window = AudioByteWindow::with_capacity(5);
        window.append(&markers);
        let mut music = MmapMusicProgress { received: 5, ..MmapMusicProgress::default() };
        assert_eq!(music.account(first, &mut window, None, 1), Err(error));
        assert_eq!(window.peek_prefix(3), Some(&markers[2..]));
        let (last, rest) = script(window.peek_prefix(3).unwrap(), &[(0, Commit(3, 3))], &[]);
        accepted.extend(rest);
        assert_eq!(music.account(last, &mut window, None, 1), Ok(()));
        assert_eq!((accepted, music.submitted, window.len()), (markers.to_vec(), 5, 0));
    }

    #[test]
    fn zero_and_impossible_commits_never_move_source() {
        use MmapChunk::Commit;
        let (out, bytes) = script(&[1, 5, 8], &[(0, Commit(3, 0)), (0, Commit(3, 4))],
            &[(MmapOp::Wait, 1)]);
        assert_eq!((out.status, out.progress.accepted), (Err(-libc::EPROTO), 0));
        assert!(bytes.is_empty());
    }

    #[test]
    fn zero_progress_stops_at_the_injected_deadline() {
        let now = Cell::new(Duration::ZERO);
        let out = running().mmap_write_loop_with_clock(3, &|| false,
            |at, left| { assert_eq!((at, left), (0, 3)); MmapChunk::Commit(3, 0) },
            |op| { assert_eq!(op, MmapOp::Wait); now.set(Duration::from_secs(1)); 1 },
            || now.get());
        assert_eq!((out.status, out.progress.accepted), (Err(-libc::ETIMEDOUT), 0));
    }

    #[test]
    fn cancellation_before_and_after_positive_commit() {
        for early in [true, false] {
            let cancelled = Cell::new(early);
            let out = running().mmap_write_loop(4, &|| cancelled.get(),
                |at, left| {
                    assert!(!early && (at, left) == (0, 4));
                    cancelled.set(true);
                    MmapChunk::Commit(4, 2)
                },
                |_| panic!("no recovery after cancellation"));
            assert_eq!((out.status, out.progress.accepted),
                (Err(-libc::ECANCELED), if early { 0 } else { 2 }));
        }
    }

    #[test]
    fn recovery_tracks_destructive_prefix_but_keeps_successful_resume() {
        use MmapChunk::Commit;
        for rc in [-libc::EPIPE, -libc::ESTRPIPE] {
            let (out, bytes) = script(&[19, 27, 34, 42], &[
                (0, Commit(4, 2)), (2, Commit(2, rc.into())), (2, Commit(2, 2)),
            ], &[(MmapOp::Recover(rc), 0)]);
            let destructive = rc == -libc::EPIPE;
            assert_eq!(out.status, Ok(()));
            assert_eq!(out.progress.invalidated_through, destructive.then_some(2));
            assert_eq!(bytes, [19, 27, 34, 42]);
            let mut window = AudioByteWindow::with_capacity(4);
            window.append(&bytes);
            let mut music = MmapMusicProgress { received: 4, ..MmapMusicProgress::default() };
            music.account(out, &mut window, None, 1).unwrap();
            assert_eq!((music.submitted, music.exposed, music.uncertain), (4, true, destructive));
        }
    }

    #[test]
    fn fd04_first_recovery_depends_on_prior_music_exposure() {
        use MmapChunk::{AccessError, Commit};
        for exposed in [false, true] {
            let (report, bytes) = script(&[11, 22, 33, 44], &[
                (0, AccessError("mmap_begin", (-libc::EPIPE).into())),
                (0, Commit(4, 2)),
                (2, Commit(2, (-libc::ESTRPIPE).into())),
                (2, Commit(2, 2)),
            ], &[
                (MmapOp::Recover(-libc::EPIPE), 0),
                (MmapOp::Wait, 1),
                (MmapOp::Recover(-libc::ESTRPIPE), -libc::EIO),
                (MmapOp::Prepare, 0),
            ]);

            assert_eq!(report.status, Ok(()));
            assert_eq!(report.progress.accepted, 4);
            assert_eq!(report.progress.invalidated_through, Some(2));
            assert_eq!(bytes, [11, 22, 33, 44]);

            let first = report.progress.fd04_first.unwrap();
            let positive = report.progress.fd04_first_positive.unwrap();

            assert_eq!((first.op, first.op_rc, first.through),
                ("mmap_begin", i64::from(-libc::EPIPE), 0));
            assert_eq!((positive.op, positive.op_rc, positive.through),
                ("mmap_commit", i64::from(-libc::ESTRPIPE), 2));
            assert_eq!(positive.recovery.unwrap().rc, -libc::EIO);
            assert_eq!(positive.prepare_rc, Some(0));

            let mut window = AudioByteWindow::with_capacity(4);
            window.append(&bytes);
            let earlier = u64::from(exposed);
            let mut music = MmapMusicProgress {
                received: 4 + earlier,
                submitted: earlier,
                exposed,
                ..Default::default()
            };

            let before = Fd04Trace::before(&music);
            let detail = Fd04Detail::write(&report, exposed);
            let site = Fd04Site {
                media: 28, attempt: Some(14), word: 13, play: Some(9),
                handle: Some(2), rate: Some(44100),
            };

            assert_eq!(music.account(report, &mut window, None, 1), Ok(()));
            let mut trace = Fd04Trace::default();
            trace.capture(before, &music, &window, None, 1, site, "stream", detail);
            let record = trace.first.unwrap();

            assert_eq!(record.detail.stamp.unwrap().through, if exposed { 0 } else { 2 });
            assert_eq!(record.detail.report_through, Some(2));
            assert_eq!((record.received, record.submitted, record.rejected, record.pending),
                (4 + earlier, 4 + earlier, 0, Some(0)));
            assert_eq!(record.site.attempt, Some(14));
            assert_eq!(record.site.word, 13);
            assert_eq!(record.site.handle, Some(2));
            assert!(music.uncertain && music.exposed);

            // A later retirement must not replace the first cause.
            let before = Fd04Trace::before(&music);
            music.retire();
            trace.capture(before, &music, &window, None, 1,
                Fd04Site { handle: Some(3), ..site }, "retry",
                Fd04Detail::reason("forced_handle_drop", Some(-libc::EIO)));
            assert_eq!(trace.first.unwrap().site.handle, Some(2));
            assert_eq!(trace.first.unwrap().phase, "stream");

            // A later successful retirement cannot redeem old uncertainty.
            music.finish_retirement(Ok(()));
            assert!(music.uncertain);
        }
    }

    #[test]
    fn fd04_suspend_recovery_outcome_matrix() {
        for (raw, prepare, expected_status) in [
            (Some(0), None, Ok(())),
            (Some(-libc::EIO), Some(0), Ok(())),
            (Some(-libc::EIO), Some(-libc::ENODEV), Err(-libc::ENODEV)),
            (Some(-libc::EAGAIN), None, Err(-libc::ESTRPIPE)),
            (None, None, Err(-libc::ESTRPIPE)),
        ] {
            let mut transfers = 0;
            let mut recover_calls = 0;
            let mut prepare_calls = 0;

            let report = running().mmap_write_loop_observed(
                4, &|| false,
                |at, remaining| {
                    transfers += 1;
                    match transfers {
                        1 => {
                            assert_eq!((at, remaining), (0, 4));
                            MmapChunk::Commit(4, 2)
                        }
                        2 => {
                            assert_eq!((at, remaining), (2, 2));
                            MmapChunk::Commit(2, (-libc::ESTRPIPE).into())
                        }
                        3 => {
                            assert_eq!((at, remaining), (2, 2));
                            MmapChunk::Commit(2, 2)
                        }
                        _ => panic!("unexpected transfer"),
                    }
                },
                |op| {
                    match op {
                        MmapOp::Recover(rc) => {
                            assert_eq!(rc, -libc::ESTRPIPE);
                            recover_calls += 1;
                            Fd04IoResult::resume(raw)
                        }
                        MmapOp::Prepare => {
                            prepare_calls += 1;
                            Fd04IoResult::from(prepare.expect("unexpected prepare"))
                        }
                        _ => panic!("unexpected ALSA operation: {op:?}"),
                    }
                },
            );

            assert_eq!(recover_calls, 1);
            assert_eq!(prepare_calls, usize::from(prepare.is_some()));
            assert_eq!(report.status, expected_status);

            let accepted = if expected_status.is_ok() { 4 } else { 2 };

            assert_eq!(report.progress.accepted, accepted);
            assert_eq!(transfers, if expected_status.is_ok() { 3 } else { 2 });

            let invalidated = raw != Some(0);

            assert_eq!(
                report.progress.invalidated_through,
                invalidated.then_some(2)
            );

            if invalidated {
                let stamp = report.progress.fd04_first_positive.unwrap();
                assert_eq!(stamp.op, "mmap_commit");
                assert_eq!(stamp.op_rc, i64::from(-libc::ESTRPIPE));
                assert_eq!(stamp.through, 2);
                assert_eq!(stamp.recovery.unwrap().resume_raw, raw);
                assert_eq!(stamp.recovery.unwrap().called, raw.is_some());
                assert_eq!(stamp.prepare_rc, prepare);

                let normalized = match raw {
                    Some(rc) if rc != -libc::EAGAIN => rc,
                    _ => -libc::ESTRPIPE,
                };

                assert_eq!(stamp.recovery.unwrap().rc, normalized);
            } else {
                assert!(report.progress.fd04_first.is_none());
                assert!(report.progress.fd04_first_positive.is_none());
            }

            let mut window = AudioByteWindow::with_capacity(4);
            window.append(&[11, 22, 33, 44]);

            let mut music = MmapMusicProgress {
                received: 4,
                ..Default::default()
            };

            let before = Fd04Trace::before(&music);
            let detail = Fd04Detail::write(&report, before.1);

            assert_eq!(
                music.account(report, &mut window, None, 1),
                expected_status
            );

            let mut trace = Fd04Trace::default();

            trace.capture(before, &music, &window, None, 1,
                Fd04Site::default(), "tail", detail);

            assert_eq!(music.uncertain, invalidated);
            assert_eq!(music.submitted, accepted as u64);
            assert_eq!(window.len(), 4 - accepted);
            assert_eq!(music.rejected, 0);
            assert_eq!(trace.first.is_some(), invalidated);

            if let Some(record) = trace.first {
                assert_eq!(record.phase, "tail");
                assert_eq!(record.pending, Some((4 - accepted) as u64));
                assert_eq!(record.detail.accepted, Some(accepted));
            }
        }
    }

    #[test]
    fn fd04_wait_recovery_retains_the_committed_prefix() {
        use MmapChunk::Commit;

        let (report, bytes) = script(&[11, 22, 33, 44], &[
            (0, Commit(4, 2)),
            (2, Commit(2, 0)),
            (2, Commit(2, 2)),
        ], &[
            (MmapOp::Wait, -libc::EPIPE),
            (MmapOp::Recover(-libc::EPIPE), 0),
        ]);

        assert_eq!(report.status, Ok(()));
        assert_eq!(report.progress.accepted, 4);
        assert_eq!(report.progress.invalidated_through, Some(2));
        assert_eq!(bytes, [11, 22, 33, 44]);

        let stamp = report.progress.fd04_first_positive.unwrap();

        assert_eq!(stamp.op, "wait");
        assert_eq!(stamp.op_rc, i64::from(-libc::EPIPE));
        assert_eq!(stamp.through, 2);
        assert_eq!(stamp.recovery.unwrap().rc, 0);

        let mut window = AudioByteWindow::with_capacity(4);
        window.append(&bytes);

        let mut music = MmapMusicProgress {
            received: 4,
            ..Default::default()
        };

        let before = Fd04Trace::before(&music);
        let detail = Fd04Detail::write(&report, before.1);

        music.account(report, &mut window, None, 1).unwrap();

        let mut trace = Fd04Trace::default();

        trace.capture(before, &music, &window, None, 1,
            Fd04Site::default(), "stream", detail);

        assert!(music.uncertain);
        assert_eq!(music.submitted, 4);
        assert_eq!(music.rejected, 0);
        assert_eq!(window.len(), 0);
        assert_eq!(trace.first.unwrap().detail.stamp.unwrap().op, "wait");
    }

    #[test]
    fn fd04_forced_drop_preserves_suffix_and_first_handle() {
        use MmapChunk::Commit;

        let markers = [11, 22, 33, 44];

        let (report, mut accepted_bytes) = script(&markers, &[
            (0, Commit(4, 2)),
            (2, Commit(2, (-libc::EIO).into())),
        ], &[
            (MmapOp::Recover(-libc::EIO), -libc::EIO),
        ]);

        let mut window = AudioByteWindow::with_capacity(4);
        window.append(&markers);

        let mut music = MmapMusicProgress {
            received: 4,
            ..Default::default()
        };

        let mut trace = Fd04Trace::default();

        let site = Fd04Site {
            media: 28,
            attempt: Some(14),
            word: 13,
            play: Some(9),
            handle: Some(1),
            rate: Some(44100),
        };

        let (rc, detail) = trace.account_write(report, &mut music, &mut window, None, 1,
            site, "stream").unwrap_err();
        assert_eq!(rc, -libc::EIO);
        assert!(music.exposed && !music.uncertain);
        assert!(trace.first.is_none());
        assert_eq!(window.peek_prefix(2), Some(&markers[2..]));

        let before = Fd04Trace::before(&music);
        music.retire();

        trace.capture(before, &music, &window, None, 1,
            site, "retry",
            Fd04Detail::write_failure(detail, "forced_handle_drop", rc));

        let first = trace.first.unwrap();

        assert_eq!(first.site.handle, Some(1));
        assert_eq!(first.phase, "retry");
        assert_eq!(first.submitted, 2);
        assert_eq!(first.pending, Some(2));
        let stamp = first.detail.stamp.unwrap();
        assert_eq!((stamp.op, stamp.op_rc, stamp.through),
            ("mmap_commit", i64::from(-libc::EIO), 2));
        assert_eq!(stamp.recovery.unwrap().rc, -libc::EIO);
        assert!(music.uncertain);

        let (last, suffix) = script(
            window.peek_prefix(2).unwrap(),
            &[(0, Commit(2, 2))],
            &[],
        );

        accepted_bytes.extend(suffix);

        assert_eq!(music.account(last, &mut window, None, 1), Ok(()));
        assert_eq!(accepted_bytes, markers);
        assert_eq!(music.received, 4);
        assert_eq!(music.submitted, 4);
        assert_eq!(music.rejected, 0);

        let before = Fd04Trace::before(&music);

        music.finish_retirement(Ok(()));

        trace.capture(before, &music, &window, None, 1,
            Fd04Site { handle: Some(2), ..site }, "terminal",
            Fd04Detail::reason("later_retirement", Some(0)));

        assert!(music.uncertain);
        assert!(!music.exposed);
        assert_eq!(trace.first.unwrap().site.handle, Some(1));
    }

    #[test]
    fn fd04_access_commit_and_wait_failures_survive_late_uncertainty() {
        use MmapChunk::{AccessError, Commit};

        for (op, chunk, wait) in [
            ("avail_update", AccessError("avail_update", (-libc::EIO).into()), false),
            ("mmap_begin", AccessError("mmap_begin", (-libc::EIO).into()), false),
            ("mmap_commit", Commit(2, (-libc::EIO).into()), false),
            ("wait", Commit(2, 0), true),
        ] {
            for tail in [false, true] {
                let mut commands = Vec::new();
                if wait {
                    commands.push((MmapOp::Wait, -libc::EIO));
                }
                commands.push((MmapOp::Recover(-libc::EIO), -libc::EACCES));
                let source = [11, 22, 33, 44];
                let (report, accepted) = script(&source,
                    &[(0, Commit(4, 2)), (2, chunk)], &commands);
                assert_eq!(accepted, source[..2]);
                let mut window = AudioByteWindow::with_capacity(4);
                window.append(&source);
                let mut music = MmapMusicProgress { received: 4, ..Default::default() };
                let site = Fd04Site {
                    media: 28, attempt: Some(14), word: 13, play: Some(9),
                    handle: Some(1), rate: Some(44100),
                };
                let mut trace = Fd04Trace::default();
                let (rc, detail) = trace.account_write(report, &mut music, &mut window, None,
                    1, site, if tail { "tail" } else { "stream" }).unwrap_err();
                assert_eq!(rc, -libc::EACCES);
                assert!(music.exposed && !music.uncertain && trace.first.is_none());

                let before = Fd04Trace::before(&music);
                let (phase, reason) = if tail {
                    music.uncertain = true;
                    ("tail", "tail_write_failure")
                } else {
                    music.retire();
                    ("retry", "forced_handle_drop")
                };
                trace.capture(before, &music, &window, None, 1, site, phase,
                    Fd04Detail::write_failure(detail, reason, rc));
                let first = trace.first.unwrap();
                let stamp = first.detail.stamp.unwrap();
                assert_eq!(stamp.op, op);
                assert_eq!((stamp.op_rc, stamp.through), (i64::from(-libc::EIO), 2));
                let recovery = stamp.recovery.unwrap();
                assert!(recovery.called);
                assert_eq!(recovery.rc, -libc::EACCES);
                assert_eq!(first.detail.reason, reason);
                assert_eq!(first.detail.report_rc, Some(-libc::EACCES));
                assert_eq!(first.detail.outcome_rc, Some(-libc::EACCES));
                assert_eq!(first.detail.accepted, Some(2));
                assert_eq!(first.detail.report_through, None);
                assert_eq!((first.received, first.submitted, first.pending), (4, 2, Some(2)));
                assert_eq!((first.site.media, first.site.attempt, first.site.handle),
                    (28, Some(14), Some(1)));
                assert_eq!(window.peek_prefix(2), Some(&source[2..]));

                let (later, _) = script(&source[2..],
                    &[(0, Commit(2, (-libc::EPIPE).into()))],
                    &[(MmapOp::Recover(-libc::EPIPE), -libc::EPIPE)]);
                assert!(trace.account_write(later, &mut music, &mut window, None, 1,
                    Fd04Site { handle: Some(2), ..site }, "stream").is_err());
                assert_eq!(trace.first.unwrap().detail.stamp.unwrap().op, op);
                assert_eq!(trace.first.unwrap().site.handle, Some(1));
                eprintln!("causal late capture: phase={phase} op={op} raw={} recovery={} accepted=2 pending=2",
                    stamp.op_rc, recovery.rc);
            }
        }
    }

    #[test]
    fn fd04_start_failure_retains_recovery_or_skipped_recovery() {
        for (start_rc, expected_recovery) in [(-libc::EIO, Some(0)), (-libc::EAGAIN, None)] {
            let mut ctx = running();
            ctx.started = false;
            ctx.primed_frames = ctx.period_frames * 3 - 1;
            ctx.start_fail_count = 4;
            let mut recovery_calls = 0;
            let report = ctx.mmap_write_loop(2, &|| false,
                |accepted, remaining| {
                    assert_eq!((accepted, remaining), (0, 2));
                    MmapChunk::Commit(2, 1)
                },
                |op| match op {
                    MmapOp::Start => start_rc,
                    MmapOp::Recover(rc) => {
                        assert_eq!(rc, start_rc);
                        recovery_calls += 1;
                        0
                    }
                    op => panic!("unexpected operation {op:?}"),
                });
            assert_eq!(report.status, Err(start_rc));
            assert_eq!(ctx.start_fail_count, 5);
            assert_eq!(report.progress.invalidated_through, None);
            let stamp = report.progress.fd04_failure.unwrap();
            assert_eq!((stamp.op, stamp.op_rc, stamp.through), ("start", i64::from(start_rc), 1));
            assert_eq!(stamp.recovery.map(|recovery| (recovery.called, recovery.rc)),
                expected_recovery.map(|rc| (true, rc)));
            assert_eq!(recovery_calls, usize::from(expected_recovery.is_some()));
        }
    }

    #[test]
    fn fd04_protocol_commit_failure_reports_raw_result_without_recovery() {
        let mut window = AudioByteWindow::with_capacity(4);
        window.append(&[11, 22, 33, 44]);
        let (report, _) = script(&[11, 22, 33, 44], &[
            (0, MmapChunk::Commit(4, 2)),
            (2, MmapChunk::Commit(2, 3)),
        ], &[]);
        let mut music = MmapMusicProgress { received: 4, ..Default::default() };
        let mut trace = Fd04Trace::default();
        assert!(trace.account_write(report, &mut music, &mut window, None, 1,
            Fd04Site::default(), "stream").is_err());
        let first = trace.first.unwrap();
        let stamp = first.detail.stamp.unwrap();
        assert_eq!((stamp.op, stamp.op_rc, stamp.through), ("mmap_commit", 3, 2));
        assert!(stamp.recovery.is_none());
        assert!(first.journal_entry().contains("op=mmap_commit op_rc=3 recovery_called=false recovery_rc=na"));
    }

    #[test]
    fn fd04_terminal_result_and_deferred_emission() {
        use MmapChunk::Commit;

        for destructive in [false, true] {
            let fence = super::pi6_2_tests::armed();

            let (report, bytes) = if destructive {
                script(&[11, 22, 33, 44], &[
                    (0, Commit(4, 2)),
                    (2, Commit(2, (-libc::EPIPE).into())),
                    (2, Commit(2, 2)),
                ], &[
                    (MmapOp::Recover(-libc::EPIPE), 0),
                ])
            } else {
                script(&[11, 22, 33, 44],
                    &[(0, Commit(4, 4))], &[])
            };

            let mut window = AudioByteWindow::with_capacity(4);
            window.append(&bytes);

            let mut music = MmapMusicProgress {
                received: 4,
                ..Default::default()
            };

            let site = Fd04Site {
                media: 1,
                attempt: Some(14),
                word: fence.word(),
                play: Some(5),
                handle: Some(1),
                rate: Some(44100),
            };

            let before = Fd04Trace::before(&music);
            let detail = Fd04Detail::write(&report, before.1);

            music.account(report, &mut window, None, 1).unwrap();

            let mut trace = Fd04Trace::default();

            trace.capture(before, &music, &window, None, 1,
                site, "tail", detail);

            assert_eq!(trace.first.is_some(), destructive);

            // Simulate the existing successful retirement result.
            // This must not clear uncertainty caused by earlier recovery.
            music.finish_retirement(Ok(()));

            assert_eq!(music.uncertain, destructive);

            let mut context = None;

            complete_mmap_writer_observed(
                &fence, &mut context, &mut music, &window, 1,
                1, fence.word(), 5, &|| false, &|| false,
                Some((&mut trace, site)),
            ).unwrap();

            let result = fence.take_result(1, fence.word(), 5).unwrap();

            assert_eq!(
                result.outcome,
                if destructive { Err(-libc::ENODATA) } else { Ok(4) }
            );

            assert!(trace.first.is_none());

            // Emission consumes the record. A repeat cannot emit it again.
            trace.emit();

            assert!(trace.first.is_none());
            assert!(fence.take_result(1, fence.word(), 5).is_none());
        }
    }

    #[test]
    fn fd04_blocked_and_failed_sink_does_not_hold_writer_operations() {
        use std::sync::mpsc::{channel, Sender, TryRecvError};

        const DEADLINE: Duration = Duration::from_secs(2);

        struct InstrumentedPcm(u64, Sender<u64>);
        impl Drop for InstrumentedPcm {
            fn drop(&mut self) {
                self.1.send(self.0).unwrap();
            }
        }

        fn record(media: u64, word: u64, phase: &'static str) -> Fd04Record {
            Fd04Record {
                site: Fd04Site {
                    media, attempt: Some(media + 10), word, play: Some(5),
                    handle: Some(media + 20), rate: Some(44100),
                },
                phase,
                detail: Fd04Detail::reason("test_uncertainty", None),
                received: 4, submitted: 4, rejected: 0, pending: Some(0),
                exposed_before: true,
            }
        }

        let (blocked, entered) = channel();
        let (unblock, release) = channel();
        let (attempted, attempts) = channel();
        let (socket, peer) = UnixDatagram::pair().unwrap();
        drop(peer); // Every actual send fails on the disconnected private sink.
        let delivery = Fd04Delivery::start(move |record| {
            if record.site.media == 99 {
                blocked.send(()).unwrap();
                release.recv_timeout(DEADLINE * 2).unwrap();
            }
            let result = socket.send(record.journal_entry().as_bytes());
            attempted.send((record, result.as_ref().err().and_then(io::Error::raw_os_error)))
                .unwrap();
            result.map(|_| ())
        }).unwrap();

        // Seed under the queue lock so the consumer is known to be blocked
        // before the writer starts. All later insertions use the real handoff.
        {
            let mut pending = delivery.pending.lock().unwrap();
            pending.push_back(record(99, 13, "seed"));
            delivery.ready.notify_one();
        }
        entered.recv_timeout(DEADLINE).unwrap();

        let failure = Arc::new(super::pi6_2_tests::armed());
        let success = Arc::new(super::pi6_2_tests::armed());
        let failure_worker = Arc::clone(&failure);
        let success_worker = Arc::clone(&success);
        let worker_delivery = Arc::clone(&delivery);
        let (dropped, drops) = channel();

        let writer = thread::spawn(move || {
            let window = AudioByteWindow::with_capacity(4);
            for (uncertain, fence) in [(true, failure_worker), (false, success_worker)] {
                let mut music = MmapMusicProgress {
                    received: 4, submitted: 4, exposed: uncertain, ..Default::default()
                };
                let terminal = record(1, fence.word(), "terminal");
                let mut trace = Fd04Trace::new(Some(&worker_delivery));
                let before = Fd04Trace::before(&music);
                music.retire();
                trace.capture(before, &music, &window, None, 1,
                    terminal.site, terminal.phase, terminal.detail);
                complete_mmap_writer_observed(
                    &fence, &mut None, &mut music, &window, 1, 1, fence.word(), 5,
                    &|| false, &|| false, Some((&mut trace, terminal.site)),
                ).unwrap();
                trace.emit(); // Consumed by terminal publication, so never queued twice.
            }

            // These are the actual source-cut/final-exit release boundary
            // with instrumented context destruction instead of a live ALSA handle.
            for (media, phase) in [(2, "fence"), (3, "exit")] {
                let outgoing = record(media, 13, phase);
                let mut trace = Fd04Trace::new(Some(&worker_delivery));
                let mut music = MmapMusicProgress {
                    received: 4, submitted: 4, exposed: true, ..Default::default()
                };
                let before = Fd04Trace::before(&music);
                music.retire();
                trace.capture(before, &music, &window, None, 1,
                    outgoing.site, outgoing.phase, outgoing.detail);
                let mut context = Some(InstrumentedPcm(media, dropped.clone()));
                trace.release_context(&mut context);
                assert!(context.is_none());
                trace.emit();
            }
            for index in 3..FD04_QUEUE_CAPACITY {
                worker_delivery.submit(record(index as u64 + 10, 13, "fill"));
            }
        });
        let (joined, join_result) = channel();
        thread::spawn(move || joined.send(writer.join()).unwrap());

        // Observe all required operations before releasing the sink.
        join_result.recv_timeout(DEADLINE).unwrap().unwrap();
        assert_eq!(failure.take_result(1, failure.word(), 5).unwrap().outcome, Err(-libc::ENODATA));
        assert_eq!(success.take_result(1, success.word(), 5).unwrap().outcome, Ok(4));
        assert_eq!(drops.recv_timeout(DEADLINE).unwrap(), 2);
        assert_eq!(drops.recv_timeout(DEADLINE).unwrap(), 3);
        assert!(matches!(attempts.try_recv(), Err(TryRecvError::Empty)));
        eprintln!("blocked sink: incomplete and successful results visible, both contexts dropped, writer joined");

        let mut overflow = Fd04Trace::new(Some(&delivery));
        overflow.first = Some(record(100, 13, "overflow"));
        overflow.emit();
        assert!(overflow.first.is_none());
        let queued: Vec<_> = delivery.pending.lock().unwrap().iter()
            .map(|record| record.site.media).collect();
        let expected: Vec<_> = [1, 2, 3].into_iter()
            .chain((3..FD04_QUEUE_CAPACITY).map(|index| index as u64 + 10))
            .collect();
        assert_eq!(queued, expected);
        eprintln!("saturation: {} records queued and one in flight; excess dropped", queued.len());

        unblock.send(()).unwrap();
        for media in [99].into_iter().chain(expected) {
            let (attempt, error) = attempts.recv_timeout(DEADLINE).unwrap();
            assert!(matches!(error, Some(libc::ECONNREFUSED | libc::ENOTCONN)));
            assert_eq!(attempt.site.media, media);
            assert_eq!(attempt.site.attempt, Some(media + 10));
            assert_eq!(attempt.site.handle, Some(media + 20));
            assert_eq!(attempt.site.word, if media == 1 { failure.word() } else { 13 });
            eprintln!("failed sink: one attempt media={media} attempt={} phase={} errno={error:?}",
                attempt.site.attempt.unwrap(), attempt.phase);
        }
        overflow.emit(); // A dropped record cannot be submitted after space frees.
        assert!(delivery.pending.lock().unwrap().is_empty());
        assert!(matches!(attempts.try_recv(), Err(TryRecvError::Empty)));
    }

    #[test]
    fn fd04_resume_adapter_preserves_raw_and_normalized_results() {
        let deferred = Fd04IoResult::resume(Some(-libc::EAGAIN));
        assert_eq!(deferred.rc, -libc::ESTRPIPE);
        assert_eq!(deferred.resume_raw, Some(-libc::EAGAIN));
        assert!(deferred.called);

        let guarded = Fd04IoResult::resume(None);
        assert_eq!(guarded.rc, -libc::ESTRPIPE);
        assert_eq!(guarded.resume_raw, None);
        assert!(!guarded.called);

        let successful = Fd04IoResult::resume(Some(0));
        assert_eq!(successful.rc, 0);
        assert_eq!(successful.resume_raw, Some(0));
        assert!(successful.called);

        let failed = Fd04IoResult::resume(Some(-libc::EIO));
        assert_eq!(failed.rc, -libc::EIO);
        assert_eq!(failed.resume_raw, Some(-libc::EIO));
    }

    #[test]
    fn fd04_zero_prefix_without_previous_exposure_does_not_latch() {
        let (report, bytes) = script(&[17, 23], &[
            (0, MmapChunk::AccessError("mmap_begin", (-libc::EPIPE).into())),
            (0, MmapChunk::Commit(2, 2)),
        ], &[
            (MmapOp::Recover(-libc::EPIPE), 0),
            (MmapOp::Wait, 1),
        ]);

        assert_eq!(report.progress.invalidated_through, Some(0));
        assert_eq!(report.progress.fd04_first.unwrap().through, 0);
        assert!(report.progress.fd04_first_positive.is_none());

        let mut window = AudioByteWindow::with_capacity(2);
        window.append(&bytes);
        let mut music = MmapMusicProgress { received: 2, ..Default::default() };
        let before = Fd04Trace::before(&music);
        let detail = Fd04Detail::write(&report, before.1);

        assert_eq!(music.account(report, &mut window, None, 1), Ok(()));
        let mut trace = Fd04Trace::default();
        trace.capture(before, &music, &window, None, 1,
            Fd04Site::default(), "stream", detail);

        assert!(trace.first.is_none());
        assert!(!music.uncertain);
        assert_eq!(music.submitted, 2);
        assert!(music.exposed);
    }

    #[test]
    fn fd04_suspend_prepare_cancellation_retains_first_stamp() {
        let cancelled = Cell::new(false);
        let report = running().mmap_write_loop_observed(
            4, &|| cancelled.get(),
            |at, _| {
                if at == 0 {
                    MmapChunk::Commit(4, 2)
                } else {
                    MmapChunk::Commit(2, (-libc::ESTRPIPE).into())
                }
            },
            |op| {
                assert_eq!(op, MmapOp::Recover(-libc::ESTRPIPE));
                cancelled.set(true);
                Fd04IoResult::resume(Some(-libc::EIO))
            },
        );

        assert_eq!(report.status, Err(-libc::ECANCELED));
        assert_eq!(report.progress.accepted, 2);
        assert_eq!(report.progress.invalidated_through, Some(2));

        let stamp = report.progress.fd04_first_positive.unwrap();
        assert_eq!(stamp.op, "mmap_commit");
        assert_eq!(stamp.recovery.unwrap().resume_raw, Some(-libc::EIO));
        assert_eq!(stamp.prepare_rc, None);
    }

    #[test]
    fn fd04_retirement_capture_keeps_outgoing_identity() {
        let window = AudioByteWindow::with_capacity(8);
        let site = Fd04Site {
            media: 65, attempt: Some(41), word: 13, play: Some(9),
            handle: Some(4), rate: Some(44100),
        };

        for phase in ["pause", "gap", "rate", "terminal"] {
            let mut music = MmapMusicProgress {
                received: 1, submitted: 1, exposed: true,
                ..Default::default()
            };
            let mut trace = Fd04Trace::default();

            // The existing missing-context EPROTO defense is retained.
            let outcome = trace.retire(&mut None, &mut music, phase == "pause",
                &|| false, &window, None, 8, site, phase);
            assert_eq!(outcome, Err(-libc::EPROTO));
            assert!(music.uncertain && !music.exposed);

            let record = trace.first.unwrap();
            assert_eq!(record.site.media, 65);
            assert_eq!(record.site.attempt, Some(41));
            assert_eq!(record.phase, phase);
            assert_eq!(record.pending, Some(0));
            assert_eq!(record.detail.outcome_rc, Some(-libc::EPROTO));

            // New interval: no outgoing record or uncertainty is inherited.
            let mut successor = Fd04Trace::default();
            let mut clean = MmapMusicProgress {
                received: 1, submitted: 1, ..Default::default()
            };
            assert_eq!(successor.retire(&mut None, &mut clean, false,
                &|| false, &window, None, 8,
                Fd04Site { media: 66, word: 17, ..site }, "terminal"), Ok(()));
            assert!(successor.first.is_none());
            assert!(!clean.uncertain);
        }
    }

    #[test]
    fn primer_prefix_does_not_enter_music_accounting() {
        let mut primer = MmapProgress::default();
        primer.append_primer(MmapProgress { accepted: 8, invalidated_through: None, ..MmapProgress::default() }).unwrap();
        primer.append_primer(MmapProgress { accepted: 3, invalidated_through: Some(2), ..MmapProgress::default() }).unwrap();
        assert_eq!((primer.accepted, primer.invalidated_through), (11, Some(10)));
        let mut music = MmapMusicProgress { received: 1, ..MmapMusicProgress::default() };
        let mut window = AudioByteWindow::with_capacity(4);
        window.append(&[79, 31, 24, 57]);
        music.account(MmapWriteReport::new(), &mut window, None, 4).unwrap();
        assert_eq!(music.submitted, 0);
        assert_eq!(window.peek_prefix(4), Some(&[79, 31, 24, 57][..]));
    }

    #[test]
    fn held_cursor_preserves_older_residual_and_exact_marker_sequence() {
        gst::init().unwrap();
        let caps = gst::Caps::builder("audio/x-raw").field("format", "S16LE")
            .field("layout", "interleaved").field("channels", 2i32).field("rate", 48_000i32).build();
        let frames = [21, 22, 23, 24, 31, 32, 33, 34];
        let buffer = gst::Buffer::from_slice(frames.to_vec());
        let sample = gst::Sample::builder().caps(&caps).buffer(&buffer).build();
        assert!(MmapHeldSample::new(sample.clone(), mmap_audio_format_from_preference("S32LE")).is_err());
        let incoming = MmapHeldSample::new(sample, mmap_audio_format_from_preference("S16LE")).unwrap();
        let mut held = None;
        let mut window = AudioByteWindow::with_capacity(8);
        assert_eq!(window.buf.capacity(), 8);
        window.append(&[11, 12, 13, 14]);
        let mut music = MmapMusicProgress { received: 1, ..MmapMusicProgress::default() };
        music.admit(incoming, &window, &mut held, 4).unwrap();
        assert!(!held.as_mut().unwrap().stage(&mut window, 4).unwrap());
        assert_eq!(held.as_ref().unwrap().cursor, 4);
        music.check(&window, held.as_ref(), 4).unwrap();
        let before = window.peek_prefix(8).unwrap().to_vec();
        let report = MmapWriteReport {
            progress: MmapProgress { accepted: 2, invalidated_through: None, ..MmapProgress::default() }, status: Ok(()),
        };
        music.account(report, &mut window, held.as_ref(), 4).unwrap();
        assert!(held.as_mut().unwrap().stage(&mut window, 4).unwrap());
        assert_eq!(held.take().unwrap().cursor, 8);
        music.check(&window, None, 4).unwrap();
        assert_eq!(before, [11, 12, 13, 14, 21, 22, 23, 24]);
        assert_eq!(window.peek_prefix(4), Some(&frames[4..]));
        assert_eq!(stage_mmap_cursor(&mut window, 4, &frames, 1), Err(-libc::EINVAL));
    }

    fn sample_bytes(bytes: &[u8]) -> gst::Sample {
        let caps = gst::Caps::builder("audio/x-raw").field("format", "S16LE")
            .field("layout", "interleaved").field("channels", 2i32).field("rate", 48_000i32).build();
        let buffer = gst::Buffer::from_slice(bytes.to_vec());
        gst::Sample::builder().caps(&caps).buffer(&buffer).build()
    }

    fn segment(word: u64) -> gst::MiniObject {
        let time = gst::FormattedSegment::<gst::ClockTime>::new();
        mmap_stamp_event(&gst::event::Segment::new(&time), word).upcast()
    }

    #[test]
    fn straddling_pull_consumes_new_boundary_and_keeps_first_incoming_marker() {
        gst::init().unwrap();
        let fence = MmapIntakeFence::new();
        let old = fence.word();
        let mut order = MmapIntakeOrder::default();
        assert!(matches!(order.classify(segment(old), old, old), Ok(MmapPulled::Event)));
        fence.cut(MMAP_FENCE_FLUSHING, true);
        let new = fence.pad_flush_stop().unwrap();
        let flush = mmap_stamp_event(&gst::event::FlushStop::new(true), new);
        assert!(matches!(order.classify(flush.upcast(), old, new), Ok(MmapPulled::Event)));
        assert!(!order.allows(new, new));
        assert!(matches!(order.classify(segment(old), old, new), Ok(MmapPulled::Event)));
        assert!(!order.allows(new, new));
        assert!(matches!(order.classify(segment(new), new, new), Ok(MmapPulled::Event)));
        let first = [71, 73, 79, 83];
        let Ok(MmapPulled::Sample(sample)) = order.classify(sample_bytes(&first).upcast(), new, new)
            else { panic!("first incoming sample was not admitted"); };
        let incoming = MmapHeldSample::new(sample, mmap_audio_format_from_preference("S16LE")).unwrap();
        let mut window = AudioByteWindow::with_capacity(4);
        let mut held = None;
        let mut music = MmapMusicProgress::default();
        music.admit(incoming, &window, &mut held, 4).unwrap();
        assert!(held.take().unwrap().stage(&mut window, 4).unwrap());
        music.check(&window, None, 4).unwrap();
        assert_eq!(window.peek_prefix(4), Some(&first[..]));
    }

    #[test]
    fn old_held_source_is_rejected_once_without_consuming_incoming_pcm() {
        gst::init().unwrap();
        let fence = MmapIntakeFence::new();
        let old = fence.word();
        let mut order = MmapIntakeOrder::default();
        assert!(matches!(order.classify(segment(old), old, old), Ok(MmapPulled::Event)));
        let old_marker = [11, 19, 23, 29, 31, 37, 41, 43];
        let mut held = None;
        let mut window = AudioByteWindow::with_capacity(4);
        let mut music = MmapMusicProgress::default();
        let format = mmap_audio_format_from_preference("S16LE");
        let incoming = MmapHeldSample::new(sample_bytes(&old_marker), format).unwrap();
        music.admit(incoming, &window, &mut held, 4).unwrap();
        assert!(!held.as_mut().unwrap().stage(&mut window, 4).unwrap());
        music.check(&window, held.as_ref(), 4).unwrap();
        fence.cut(MMAP_FENCE_FLUSHING, true);
        let new = fence.pad_flush_stop().unwrap();
        let Ok(MmapPulled::Stale(sample)) = order.classify(sample_bytes(&[47, 53, 59, 61]).upcast(), old, new)
            else { panic!("old in-flight sample was admitted"); };
        let frames = mmap_count_frames(mmap_attributable_bytes(&sample, format).unwrap(), 4).unwrap();
        music.reject_arrival(frames, &window, held.as_ref(), 4).unwrap();
        music.reject_pending(&mut window, &mut held, 4).unwrap();
        music.reject_pending(&mut window, &mut held, 4).unwrap();
        assert_eq!((music.received, music.submitted, music.rejected, window.len()), (3, 0, 3, 0));
    }

    #[test]
    fn overcommit_and_unattributed_window_are_rejected_without_consumption() {
        let marker = [7, 13, 17, 19];
        let mut window = AudioByteWindow::with_capacity(4);
        window.append(&marker);
        let mut music = MmapMusicProgress::default();
        assert_eq!(music.check(&window, None, 4), Err(-libc::EPROTO));
        music.received = 1;
        let report = MmapWriteReport {
            progress: MmapProgress { accepted: 2, invalidated_through: None, ..MmapProgress::default() }, status: Ok(()),
        };
        assert_eq!(music.account(report, &mut window, None, 4), Err(-libc::EPROTO));
        assert_eq!(music.submitted, 0);
        assert_eq!(window.peek_prefix(4), Some(&marker[..]));
        music.check(&window, None, 4).unwrap();
    }
}

#[cfg(test)]
mod pi6_2_tests {
    use super::*;

    #[test]
    fn prepared_null_and_already_setup_have_distinct_witnesses() {
        assert_eq!(MmapDrainProof::new(2, 4).unwrap().observe(0, 1), Ok(true));
        assert_eq!(MmapDrainProof::new(1, 4).err(), Some(-libc::ENODATA));
        assert_eq!(MmapDrainProof::new(2, 4).unwrap().observe(-libc::EAGAIN, 1), Err(-libc::ENODATA));
        assert_eq!(MmapDrainProof::new(3, 5).unwrap().observe(0, 1), Err(-libc::ENODATA));
    }

    pub(super) fn armed() -> MmapIntakeFence {
        let fence = MmapIntakeFence::new();
        fence.pad_segment.store(fence.word(), Ordering::Release);
        *fence.pad_eos.lock().unwrap() = Some((fence.word(), gst::Seqnum::next()));
        fence
    }

    #[test]
    fn cancellation_during_completion_leaves_no_writer_receipt() {
        let fence = armed();
        let mut music = MmapMusicProgress { received: 1, submitted: 1, ..Default::default() };
        let result = complete_mmap_writer(&fence, &mut None, &mut music,
            &AudioByteWindow::with_capacity(8), 8, 1, fence.word(), 5, &|| true, &|| true);
        assert_eq!(result, Err(-libc::ECANCELED));
        assert!(fence.take_result(1, 5, 5).is_none());
    }

    #[test]
    fn both_primers_preserve_the_same_source_account_and_one_result() {
        for primer in [0, 20] {
            let fence = armed();
            let mut output_silence = 0;
            rem2n10_submit_silence(48_000, primer, 480, 8, |zeros, frames| {
                assert!(zeros.iter().all(|sample| *sample == 0));
                output_silence += frames;
                Ok::<(), i32>(())
            }).unwrap();
            assert_eq!(output_silence, if primer == 0 { 0 } else { 960 });
            let mut music = MmapMusicProgress { received: 3, submitted: 3, ..Default::default() };
            complete_mmap_writer(&fence, &mut None, &mut music,
                &AudioByteWindow::with_capacity(8), 8, 1, fence.word(), 5, &|| false, &|| false).unwrap();
            let result = fence.take_result(1, 5, 5).unwrap();
            assert_eq!(result.outcome, Ok(3));
            let (eos, revision) = fence.completion_stamp(result.word)
                .expect("existing writer result must have a live EOS stamp");
            assert_ne!(revision, 0);
            // An incorrect endpoint revision cannot consume the success claim.
            assert!(!fence.claim_success(result.word, eos, revision.wrapping_add(1)));
            assert!(fence.claim_success(result.word, eos, revision));
            assert!(!fence.claim_success(result.word, eos, revision));
            assert!(fence.take_result(1, 5, 5).is_none());
        }
    }

    #[test]
    fn stale_writer_result_cannot_cross_a_source_cut() {
        let fence = armed();
        let mut music = MmapMusicProgress { received: 1, submitted: 1, ..Default::default() };
        complete_mmap_writer(&fence, &mut None, &mut music,
            &AudioByteWindow::with_capacity(8), 8, 1, fence.word(), 5, &|| false, &|| false).unwrap();
        fence.cut(MMAP_FENCE_FLUSHING, true);
        assert!(fence.take_result(1, 5, 5).is_none());
    }

    #[test]
    fn earlier_context_loss_outlives_clean_final_retirement() {
        let fence = armed();
        let mut music = MmapMusicProgress { received: 4, submitted: 4, exposed: true,
            ..Default::default() };
        music.retire();
        complete_mmap_writer(&fence, &mut None, &mut music,
            &AudioByteWindow::with_capacity(8), 8, 1, fence.word(), 5, &|| false, &|| false).unwrap();
        assert_eq!(fence.take_result(1, 5, 5).unwrap().outcome, Err(-libc::ENODATA));
    }

    #[test]
    fn eos_services_exact_residual_after_context_release() {
        let mut window = AudioByteWindow::with_capacity(4096);
        let expected = vec![27; 384 * 8];
        window.append(&expected);
        let mut music = MmapMusicProgress { received: 2304, submitted: 1920, ..Default::default() };
        let mut context = None;
        retire_mmap_output(&mut context, &mut music, false, &|| false).unwrap();
        assert_eq!(mmap_eos_residual(window.len(), 8, context.is_some()), Ok((384, true)));
        assert_eq!(mmap_eos_residual(window.len(), 8, true), Ok((384, false)));
        assert_eq!(mmap_eos_residual(0, 8, false), Ok((0, false)));
        assert_eq!(window.peek_prefix(384 * 8), Some(expected.as_slice()));
        let report = MmapWriteReport { status: Ok(()), progress:
            MmapProgress { accepted: 384, invalidated_through: None, ..MmapProgress::default() } };
        music.account(report, &mut window, None, 8).unwrap();
        assert_eq!((music.received, music.submitted, window.len()), (2304, 2304, 0));
    }

    #[test]
    fn tail_failure_keeps_exact_unaccepted_bytes() {
        let mut window = AudioByteWindow::with_capacity(8);
        window.append(&[1, 2, 3, 4, 5, 6]);
        let mut music = MmapMusicProgress { received: 3, ..Default::default() };
        let report = MmapWriteReport { status: Err(-libc::EIO), progress:
            MmapProgress { accepted: 2, invalidated_through: None, ..MmapProgress::default() } };
        assert_eq!(music.account(report, &mut window, None, 2), Err(-libc::EIO));
        assert_eq!(window.peek_prefix(2), Some(&[5, 6][..]));
        assert_eq!((music.submitted, music.rejected), (2, 0));
    }
}

#[cfg(test)]
mod pi6_2_r_pause_tests {
    use super::*;

    #[test]
    fn pause_and_resume_keep_output_owner_until_a_source_invalidation() {
        let fence = MmapIntakeFence::new();
        let word = fence.word();
        let gate = AtomicU64::new(REM2N10G_STOP);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        let play = gate.load(Ordering::Acquire);
        rem2n10g_transition(&gate, REM2N10G_PAUSED);
        assert!(!rem2n10g_is_current_play(&gate, play));
        let live = |stopping, current_media| mmap_output_owner_live(
            stopping, word, fence.word(), 7, current_media, gate.load(Ordering::Acquire),
        );
        assert!(live(false, 7));
        assert!(!live(true, 7));
        assert!(!live(false, 8));
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        assert!(live(false, 7));
        assert!(!rem2n10g_is_current_play(&gate, play));
        rem2n10g_transition(&gate, REM2N10G_STOP);
        assert!(!live(false, 7));
        fence.cut(MMAP_FENCE_FLUSHING, true);
        rem2n10g_transition(&gate, REM2N10G_PLAYING);
        assert!(!live(false, 7));
    }

    #[test]
    fn pause_releases_qualified_exposure_and_resume_uses_the_exact_suffix() {
        let marker = [11, 12, 21, 22, 31, 32];
        let mut window = AudioByteWindow::with_capacity(8);
        window.append(&marker);
        let mut music = MmapMusicProgress { received: 3, ..Default::default() };
        let first = MmapWriteReport { status: Err(-libc::ECANCELED), progress:
            MmapProgress { accepted: 1, invalidated_through: None, ..MmapProgress::default() } };
        assert_eq!(music.account(first, &mut window, None, 2), Err(-libc::ECANCELED));
        assert!(music.exposed);
        let mut proof = MmapDrainProof::new(2, 4).unwrap();
        assert_eq!(proof.observe(0, 1), Ok(true));
        music.finish_retirement(Ok(()));
        assert!(!music.exposed && !music.uncertain);
        assert_eq!(window.peek_prefix(4), Some(&marker[2..]));
        let resumed = MmapWriteReport { status: Ok(()), progress:
            MmapProgress { accepted: 2, invalidated_through: None, ..MmapProgress::default() } };
        music.account(resumed, &mut window, None, 2).unwrap();
        assert_eq!((music.received, music.submitted, music.rejected, window.len()), (3, 3, 0, 0));
    }

    #[test]
    fn ambiguous_or_cancelled_pause_drain_never_clears_prior_incompleteness() {
        for outcome in [MmapDrainProof::new(3, 5).unwrap().observe(-libc::EAGAIN, 1),
                        Err(-libc::ECANCELED)] {
            let mut music = MmapMusicProgress { exposed: true, ..Default::default() };
            assert!(outcome.is_err());
            music.finish_retirement(outcome.map(|_| ()));
            assert!(!music.exposed && music.uncertain);
            music.exposed = true;
            music.finish_retirement(Ok(()));
            assert!(!music.exposed && music.uncertain);
        }
    }

    #[test]
    fn pause_disallows_publication_after_an_owned_output_checkpoint() {
        let fence = MmapIntakeFence::new();
        let window = AudioByteWindow::with_capacity(8);
        let mut music = MmapMusicProgress { received: 1, submitted: 1, ..Default::default() };
        let checked_output = std::cell::Cell::new(false);
        let result = complete_mmap_writer(&fence, &mut None, &mut music, &window, 8,
            7, fence.word(), 5, &|| true, &|| { checked_output.set(true); false });
        assert!(checked_output.get());
        assert_eq!(result, Err(-libc::ECANCELED));
        assert!(fence.take_result(7, fence.word(), 5).is_none());
        assert!(!music.uncertain);
    }

    #[test]
    fn pause_drain_budget_accounts_for_ring_without_exceeding_k3() {
        assert_eq!(mmap_pause_drain_budget(4_800, 48_000), Duration::from_millis(200));
        assert_eq!(mmap_pause_drain_budget(16_384, 1), MMAP_DRAIN_MAX);
    }
}

#[cfg(test)]
mod pi63a_receipt_tests {
    use super::*;

    fn mmap_owner() -> CompletionMmapOwner {
        let fence = Arc::new(MmapIntakeFence::new());
        let word = fence.word();
        let eos = gst::Seqnum::next();
        fence.pad_segment.store(word, Ordering::Release);
        *fence.pad_eos.lock().unwrap() = Some((word, eos));
        let revision = fence.completion_stamp(word).unwrap().1;
        CompletionMmapOwner { fence, word, play: REM2N10G_PLAYING, eos, revision }
    }

    #[test]
    fn epochs_and_control_invalidation_do_not_reuse_receipts() {
        let mut delivery = CompletionDelivery::default();
        delivery.publish(4, None);
        assert_eq!(delivery.receipt.as_ref().unwrap().current_id(4, None), 1);
        assert_eq!(delivery.receipt.as_ref().unwrap().current_id(5, None), 0);
        delivery.invalidate();
        assert!(delivery.receipt.is_none());
        delivery.publish(4, None);
        assert_eq!(delivery.receipt.as_ref().unwrap().current_id(4, None), 2);
    }

    #[test]
    fn mmap_receipt_requires_the_exact_endpoint_and_play_token() {
        let owner = mmap_owner();
        let other = mmap_owner();
        assert!(owner.is_current(&owner.fence, owner.play));
        assert!(!owner.is_current(&other.fence, owner.play));
        assert!(!owner.is_current(&owner.fence, owner.play + 4));
    }

    #[test]
    fn mmap_receipt_rejects_flush_and_replaced_end_marker() {
        let owner = mmap_owner();
        *owner.fence.pad_eos.lock().unwrap() = Some((owner.word, gst::Seqnum::next()));
        assert!(!owner.is_current(&owner.fence, owner.play));
        *owner.fence.pad_eos.lock().unwrap() = Some((owner.word, owner.eos));
        owner.fence.cut(MMAP_FENCE_FLUSHING, true);
        assert!(!owner.is_current(&owner.fence, owner.play));
    }

    #[test]
    fn producer_cuts_after_observation_deny_an_unclaimed_effect() {
        for segment in [false, true] {
            let owner = mmap_owner();
            let (fence, word, eos) = (owner.fence.clone(), owner.word, owner.eos);
            let sink = Some((&fence, owner.play));
            let mut delivery = CompletionDelivery::default();
            delivery.publish(4, Some(owner));
            let receipt = delivery.receipt.as_mut().unwrap();
            assert_eq!(receipt.current_id(4, sink), 1);
            // Invoke the production pad mutation helpers from an independent
            // thread. No Engine or Python serialization is used.
            std::thread::scope(|scope| scope.spawn(|| {
                if segment {
                    fence.record_pad_segment(word);
                    fence.record_pad_eos(word, eos);
                } else {
                    fence.cut(MMAP_FENCE_FLUSHING, true);
                }
            }).join().unwrap());
            assert!(!receipt.claim(1, 4, sink, 0));
            assert_eq!(receipt.claimed_effects, 0);
        }
    }

    #[test]
    fn separately_claimed_effects_survive_a_later_cut() {
        let owner = mmap_owner();
        let (fence, play) = (owner.fence.clone(), owner.play);
        let other = mmap_owner();
        let sink = Some((&fence, play));
        let mut delivery = CompletionDelivery::default();
        delivery.publish(4, Some(owner));
        let receipt = delivery.receipt.as_mut().unwrap();
        assert!(!receipt.claim(0, 4, sink, 0));
        assert!(!receipt.claim(1, 5, sink, 0));
        assert!(!receipt.claim(1, 4, Some((&other.fence, play)), 0));
        assert!(!receipt.claim(1, 4, Some((&fence, play + 4)), 0));
        assert!(receipt.claim(1, 4, sink, 0));
        assert!(!receipt.claim(1, 4, sink, 0));
        assert!(receipt.claim(1, 4, sink, 7));
        assert!(!receipt.claim(1, 4, sink, 8));
        fence.cut(MMAP_FENCE_CLOSED, false);
        assert!(!receipt.claim(1, 4, sink, 1));
        assert_eq!(receipt.claimed_effects, 0b1000_0001);
    }

    #[test]
    fn non_mmap_effect_slots_are_receipt_scoped() {
        let mut delivery = CompletionDelivery::default();
        delivery.publish(4, None);
        assert!(delivery.receipt.as_mut().unwrap().claim(1, 4, None, 0));
        delivery.invalidate();
        assert!(delivery.receipt.is_none());
        delivery.publish(4, None);
        let receipt = delivery.receipt.as_mut().unwrap();
        assert!(!receipt.claim(1, 4, None, 0));
        assert!(receipt.claim(2, 4, None, 0));
    }

    #[test]
    fn exhausted_receipt_sequence_never_wraps() {
        let mut delivery = CompletionDelivery { last_id: u64::MAX, receipt: None };
        delivery.publish(4, None);
        assert!(delivery.receipt.is_none());
    }
}


#[cfg(test)]
mod e5_pipewire_metadata_tests {
    use super::*;

    #[test]
    fn zero_requires_an_observed_nonnegative_integer() {
        assert_eq!(observed_pipewire_force_rate(Some(" 0 ")), Some(0));
        assert_eq!(observed_pipewire_force_rate(Some("48000")), Some(48000));
        for value in [None, Some(""), Some("-1"), Some("invalid")] {
            assert_eq!(observed_pipewire_force_rate(value), None);
        }
    }

    #[test]
    fn deadline_denies_even_an_already_reported_done() {
        let done = Cell::new(true);
        let error = Cell::new(None);
        assert!(wait_pipewire_sync(Instant::now(), &done, &error, |_| {
            panic!("expired sync entered the loop")
        }).is_err());
    }

    #[test]
    fn sync_uses_remaining_budget_and_reports_core_errors() {
        let done = Cell::new(false);
        let error = Cell::new(None);
        let deadline = Instant::now() + PIPEWIRE_METADATA_TIMEOUT;
        assert!(wait_pipewire_sync(deadline, &done, &error, |remaining| {
            assert!(remaining <= PIPEWIRE_METADATA_TIMEOUT);
            done.set(true);
            1
        }).is_ok());
        done.set(false);
        assert!(wait_pipewire_sync(Instant::now() + PIPEWIRE_METADATA_TIMEOUT, &done, &error, |_| {
            error.set(Some(-libc::EPIPE));
            1
        }).is_err());
    }
}
