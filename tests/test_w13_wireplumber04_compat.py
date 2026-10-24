"""WirePlumber 0.4 compatibility safety regressions."""

import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from services import spotify_runtime_supervisor as supervisor_module
from services.spotify_runtime_supervisor import (
    SpotifyRuntimeError,
    SpotifyRuntimeSupervisor,
)


class FakeProcess:
    def __init__(
        self,
        name,
        events,
        *,
        running=True,
        timeout_on_first_wait=False,
    ):
        self.name = name
        self.events = events
        self.running = bool(running)
        self.timeout_on_first_wait = bool(
            timeout_on_first_wait
        )
        self.wait_calls = 0

    def poll(self):
        return None if self.running else 1

    def terminate(self):
        self.events.append(
            ("terminate", self.name)
        )

    def kill(self):
        self.events.append(
            ("kill", self.name)
        )
        self.running = False

    def wait(self, timeout=None):
        self.wait_calls += 1
        self.events.append(
            ("wait", self.name, timeout)
        )

        if (
            self.timeout_on_first_wait
            and self.wait_calls == 1
        ):
            raise subprocess.TimeoutExpired(
                self.name,
                timeout,
            )

        self.running = False
        return 0


def _supervisor(tmp_path):
    return SpotifyRuntimeSupervisor(
        runtime_dir=str(
            tmp_path / "runtime"
        ),
        pipewire_binary="/usr/bin/pipewire",
        wireplumber_binary="/usr/bin/wireplumber",
    )


def _install_fake_spawn(
    monkeypatch,
    supervisor,
    *,
    wireplumber_running=True,
    stub_wireplumber_ready=True,
):
    events = []
    processes = []

    monkeypatch.setattr(
        supervisor,
        "wireplumber_profile_supported",
        lambda: True,
    )

    def spawn(command, env):
        name = Path(command[0]).name
        process_name = name

        if (
            name == "wireplumber"
            and "--config-file=main.conf" in command
        ):
            process_name = "wireplumber-main"
        elif (
            name == "wireplumber"
            and "--config-file=policy.conf" in command
        ):
            process_name = "wireplumber-policy"

        events.append(
            (
                "spawn",
                tuple(command),
                env["XDG_RUNTIME_DIR"],
                env["PIPEWIRE_RUNTIME_DIR"],
                dict(env),
            )
        )

        process = FakeProcess(
            process_name,
            events,
            running=(
                wireplumber_running
                if name == "wireplumber"
                else True
            ),
        )
        processes.append(process)
        return process

    monkeypatch.setattr(
        supervisor,
        "_spawn",
        spawn,
    )
    monkeypatch.setattr(
        supervisor,
        "_wait_for_pipewire_ready",
        lambda: events.append(
            ("pipewire_ready",)
        ),
    )
    if stub_wireplumber_ready:
        monkeypatch.setattr(
            supervisor,
            "_wait_for_wireplumber_ready",
            lambda: events.append(
                ("wireplumber_ready",)
            ),
        )

    return events, processes


def _legacy_exact_dump(*, sibling=False, other_card=False):
    graph = [
        {
            "id": 33,
            "info": {
                "props": {
                    "media.class": "Audio/Device",
                    "api.alsa.card": 2,
                }
            },
        },
        {
            "id": 40,
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "alsa.card": 2,
                    "alsa.device": 7,
                    "api.alsa.pcm.stream": "playback",
                }
            },
        },
    ]

    if sibling:
        graph.append(
            {
                "id": 41,
                "info": {
                    "props": {
                        "media.class": "Audio/Sink",
                        "alsa.card": 2,
                        "alsa.device": 8,
                        "api.alsa.pcm.stream": "playback",
                    }
                },
            }
        )

    if other_card:
        graph.extend(
            [
                {
                    "id": 50,
                    "info": {
                        "props": {
                            "media.class": "Audio/Device",
                            "api.alsa.card": 3,
                        }
                    },
                },
                {
                    "id": 51,
                    "info": {
                        "props": {
                            "media.class": "Audio/Sink",
                            "alsa.card": 3,
                            "alsa.device": 0,
                            "api.alsa.pcm.stream": "playback",
                        }
                    },
                },
            ]
        )

    return json.dumps(graph)


def test_wireplumber_profile_capability_probe_accepts_supported_cli(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv(
        "DBUS_SESSION_BUS_ADDRESS",
        "unix:path=/borrowed/session/bus",
    )
    monkeypatch.setenv(
        "PIPEWIRE_REMOTE",
        "desktop-pipewire",
    )
    monkeypatch.setenv(
        "PULSE_SERVER",
        "desktop-pulse",
    )

    supervisor = _supervisor(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append((tuple(command), kwargs))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="wireplumber 0.5 synthetic\n",
            stderr="",
        )

    monkeypatch.setattr(
        supervisor_module.subprocess,
        "run",
        run,
    )

    assert supervisor.wireplumber_profile_supported() is True
    assert len(calls) == 1

    command, kwargs = calls[0]

    assert command == (
        "/usr/bin/wireplumber",
        "--profile",
        "main-systemwide",
        "--version",
    )
    assert kwargs["check"] is False
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    assert kwargs["text"] is True
    assert kwargs["close_fds"] is True
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == (
        supervisor.WIREPLUMBER_CAPABILITY_TIMEOUT_SECONDS
    )

    env = kwargs["env"]
    assert env["XDG_RUNTIME_DIR"] == supervisor.runtime_dir
    assert env["PIPEWIRE_RUNTIME_DIR"] == supervisor.runtime_dir
    assert "DBUS_SESSION_BUS_ADDRESS" not in env
    assert "PIPEWIRE_REMOTE" not in env
    assert "PULSE_SERVER" not in env


def test_wireplumber_profile_capability_probe_rejects_wp04_cli(
    tmp_path,
    monkeypatch,
):
    supervisor = _supervisor(tmp_path)

    def run(command, **kwargs):
        return subprocess.CompletedProcess(
            command,
            64,
            stdout="",
            stderr="Unknown option --profile\n",
        )

    monkeypatch.setattr(
        supervisor_module.subprocess,
        "run",
        run,
    )

    assert supervisor.wireplumber_profile_supported() is False


def test_wireplumber_profile_capability_probe_fails_closed_on_probe_error(
    tmp_path,
    monkeypatch,
):
    supervisor = _supervisor(tmp_path)

    def run(_command, **_kwargs):
        raise OSError("synthetic private capability probe failure")

    monkeypatch.setattr(
        supervisor_module.subprocess,
        "run",
        run,
    )

    assert supervisor.wireplumber_profile_supported() is False


def test_legacy_locked_assets_pass_integrity_gate(tmp_path):
    supervisor = _supervisor(tmp_path)
    supervisor._verify_legacy_wireplumber_assets()


def test_legacy_environment_is_bound_and_isolated(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv(
        "DBUS_SESSION_BUS_ADDRESS",
        "unix:path=/borrowed/session/bus",
    )
    monkeypatch.setenv(
        "PIPEWIRE_REMOTE",
        "desktop-pipewire",
    )
    monkeypatch.setenv(
        "PULSE_SERVER",
        "desktop-pulse",
    )

    supervisor = _supervisor(tmp_path)
    base = supervisor.private_environment()

    env = supervisor._legacy_wireplumber_environment(
        base,
        card_number=2,
        device_number=7,
    )

    assert env["WIREPLUMBER_CONFIG_DIR"] == (
        supervisor.LEGACY_WIREPLUMBER_CONFIG_DIR
    )
    assert env["SROVA_SPOTIFY_ALSA_CARD"] == "2"
    assert env["SROVA_SPOTIFY_ALSA_DEVICE"] == "7"
    assert "DBUS_SESSION_BUS_ADDRESS" not in env
    assert "PIPEWIRE_REMOTE" not in env
    assert "PULSE_SERVER" not in env

    policy_env = supervisor._legacy_wireplumber_environment(
        base
    )

    assert policy_env["WIREPLUMBER_CONFIG_DIR"] == (
        supervisor.LEGACY_WIREPLUMBER_CONFIG_DIR
    )
    assert "SROVA_SPOTIFY_ALSA_CARD" not in policy_env
    assert "SROVA_SPOTIFY_ALSA_DEVICE" not in policy_env


def test_legacy_commands_are_exact(tmp_path):
    supervisor = _supervisor(tmp_path)

    assert tuple(
        supervisor.legacy_wireplumber_main_command()
    ) == (
        "/usr/bin/wireplumber",
        "--config-file=main.conf",
    )

    assert tuple(
        supervisor.legacy_wireplumber_policy_command()
    ) == (
        "/usr/bin/wireplumber",
        "--config-file=policy.conf",
    )


def test_legacy_start_requires_selected_binding(
    tmp_path,
    monkeypatch,
):
    supervisor = _supervisor(tmp_path)

    monkeypatch.setattr(
        supervisor,
        "wireplumber_profile_supported",
        lambda: False,
    )

    def forbidden_spawn(_command, _env):
        raise AssertionError(
            "no child may start without selected binding"
        )

    monkeypatch.setattr(
        supervisor,
        "_spawn",
        forbidden_spawn,
    )

    with pytest.raises(
        SpotifyRuntimeError,
        match="requires selected ALSA output",
    ):
        supervisor.start_private_graph()


def test_legacy_parsers_resolve_dynamic_profile_and_exact_sink(
    tmp_path,
):
    supervisor = _supervisor(tmp_path)
    dump = _legacy_exact_dump()

    assert (
        supervisor._legacy_audio_device_id_from_dump(
            dump,
            2,
        )
        == 33
    )

    enum_payload = """
Object: size 128
  Param:Profile:index 0
    Int 17
  Param:Profile:name 0
    String "pro-audio"
"""

    assert (
        supervisor._legacy_pro_audio_index_from_enum(
            enum_payload
        )
        == 17
    )

    supervisor._verify_legacy_exact_binding_dump(
        dump,
        2,
        7,
    )


def test_legacy_exact_binding_rejects_sibling_sink(
    tmp_path,
):
    supervisor = _supervisor(tmp_path)

    with pytest.raises(
        SpotifyRuntimeError,
        match="did not isolate selected ALSA output",
    ):
        supervisor._verify_legacy_exact_binding_dump(
            _legacy_exact_dump(sibling=True),
            2,
            7,
        )


def test_legacy_exact_binding_rejects_unrelated_alsa_card(
    tmp_path,
):
    supervisor = _supervisor(tmp_path)

    with pytest.raises(
        SpotifyRuntimeError,
        match="did not isolate selected ALSA output",
    ):
        supervisor._verify_legacy_exact_binding_dump(
            _legacy_exact_dump(other_card=True),
            2,
            7,
        )


def test_legacy_start_sequence_is_r12r1_topology(
    tmp_path,
    monkeypatch,
):
    supervisor = _supervisor(tmp_path)

    events, processes = _install_fake_spawn(
        monkeypatch,
        supervisor,
    )

    monkeypatch.setattr(
        supervisor,
        "wireplumber_profile_supported",
        lambda: False,
    )
    monkeypatch.setattr(
        supervisor,
        "_verify_legacy_wireplumber_assets",
        lambda: events.append(("asset_gate",)),
    )
    monkeypatch.setattr(
        supervisor,
        "_wait_for_wireplumber_policy_ready",
        lambda: events.append(
            ("wireplumber_policy_ready",)
        ),
    )
    monkeypatch.setattr(
        supervisor,
        "_activate_legacy_pro_audio_profile",
        lambda **kwargs: events.append(
            (
                "activate_pro_audio",
                kwargs["card_number"],
            )
        ),
    )
    monkeypatch.setattr(
        supervisor,
        "_verify_legacy_exact_binding",
        lambda **kwargs: events.append(
            (
                "verify_exact_binding",
                kwargs["card_number"],
                kwargs["device_number"],
            )
        ),
    )

    assert supervisor.start_private_graph(
        card_number=2,
        device_number=7,
    ) is True

    spawn_events = [
        event
        for event in events
        if event[0] == "spawn"
    ]

    assert [event[1] for event in spawn_events] == [
        ("/usr/bin/pipewire",),
        (
            "/usr/bin/wireplumber",
            "--config-file=main.conf",
        ),
        (
            "/usr/bin/wireplumber",
            "--config-file=policy.conf",
        ),
    ]

    main_env = spawn_events[1][4]
    policy_env = spawn_events[2][4]

    assert main_env["WIREPLUMBER_CONFIG_DIR"] == (
        supervisor.LEGACY_WIREPLUMBER_CONFIG_DIR
    )
    assert main_env["SROVA_SPOTIFY_ALSA_CARD"] == "2"
    assert main_env["SROVA_SPOTIFY_ALSA_DEVICE"] == "7"

    assert policy_env["WIREPLUMBER_CONFIG_DIR"] == (
        supervisor.LEGACY_WIREPLUMBER_CONFIG_DIR
    )
    assert "SROVA_SPOTIFY_ALSA_CARD" not in policy_env
    assert "SROVA_SPOTIFY_ALSA_DEVICE" not in policy_env

    assert ("activate_pro_audio", 2) in events

    assert events.count(
        ("verify_exact_binding", 2, 7)
    ) == 2

    assert len(processes) == 3


def test_legacy_stop_order_is_policy_then_main_then_pipewire(
    tmp_path,
    monkeypatch,
):
    supervisor = _supervisor(tmp_path)

    events, _processes = _install_fake_spawn(
        monkeypatch,
        supervisor,
    )

    monkeypatch.setattr(
        supervisor,
        "wireplumber_profile_supported",
        lambda: False,
    )
    monkeypatch.setattr(
        supervisor,
        "_verify_legacy_wireplumber_assets",
        lambda: None,
    )
    monkeypatch.setattr(
        supervisor,
        "_wait_for_wireplumber_policy_ready",
        lambda: None,
    )
    monkeypatch.setattr(
        supervisor,
        "_activate_legacy_pro_audio_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        supervisor,
        "_verify_legacy_exact_binding",
        lambda **_kwargs: None,
    )

    supervisor.start_private_graph(
        card_number=2,
        device_number=7,
    )

    events.clear()
    supervisor.stop_private_graph()

    assert [
        event
        for event in events
        if event[0] == "terminate"
    ] == [
        ("terminate", "wireplumber-policy"),
        ("terminate", "wireplumber-main"),
        ("terminate", "pipewire"),
    ]


def test_legacy_policy_death_marks_graph_unhealthy(
    tmp_path,
    monkeypatch,
):
    supervisor = _supervisor(tmp_path)

    _events, processes = _install_fake_spawn(
        monkeypatch,
        supervisor,
    )

    monkeypatch.setattr(
        supervisor,
        "wireplumber_profile_supported",
        lambda: False,
    )
    monkeypatch.setattr(
        supervisor,
        "_verify_legacy_wireplumber_assets",
        lambda: None,
    )
    monkeypatch.setattr(
        supervisor,
        "_wait_for_wireplumber_policy_ready",
        lambda: None,
    )
    monkeypatch.setattr(
        supervisor,
        "_activate_legacy_pro_audio_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        supervisor,
        "_verify_legacy_exact_binding",
        lambda **_kwargs: None,
    )

    supervisor.start_private_graph(
        card_number=2,
        device_number=7,
    )

    assert len(processes) == 3

    processes[2].running = False

    # Main WirePlumber remains present after policy death.
    assert supervisor.status_snapshot() == {
        "pipewire_running": True,
        "wireplumber_running": True,
    }
    assert supervisor._graph_healthy_locked() is False


@pytest.mark.parametrize(
    "pipewire_running,main_running,policy_running",
    (
        (False, True, False),
        (False, False, True),
        (False, False, False),
        (True, True, False),
        (True, False, True),
        (True, False, False),
        (True, True, True),
    ),
)
def test_w13_legacy_process_presence_is_not_graph_health(
    tmp_path,
    pipewire_running,
    main_running,
    policy_running,
):
    supervisor = _supervisor(tmp_path)
    events = []

    supervisor._pipewire_process = FakeProcess(
        "pipewire", events, running=pipewire_running
    )
    supervisor._wireplumber_process = FakeProcess(
        "wireplumber-main", events, running=main_running
    )
    supervisor._wireplumber_policy_process = FakeProcess(
        "wireplumber-policy", events, running=policy_running
    )

    status = supervisor.status_snapshot()

    assert status["pipewire_running"] is pipewire_running
    assert status["wireplumber_running"] is (
        main_running or policy_running
    )
    assert supervisor._graph_healthy_locked() is (
        pipewire_running and main_running and policy_running
    )
