"""Direct supervisor for SROVA's isolated Spotify PipeWire graph.

This module intentionally does not know about Spotify credentials, Soloist,
the Spotify ownership coordinator, native SROVA playback, or HTTP APIs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from typing import Dict, Optional, Sequence


class SpotifyRuntimeError(RuntimeError):
    """The isolated Spotify audio runtime could not be managed safely."""


class SpotifyRuntimeSupervisor:
    """Own an isolated PipeWire + WirePlumber process graph.

    Construction is side-effect free. The graph is created only by
    start_private_graph() and can remain alive while no PCM is owned.
    """

    DEFAULT_RUNTIME_PARENT = "/run/srova"
    PRIVATE_RUNTIME_NAME = "spotify"
    PIPEWIRE_SOCKET_NAME = "pipewire-0"

    PIPEWIRE_BINARY = "/usr/bin/pipewire"
    WIREPLUMBER_BINARY = "/usr/bin/wireplumber"
    WIREPLUMBER_PROFILE = "main-systemwide"

    PW_DUMP_BINARY = "/usr/bin/pw-dump"
    PW_CLI_BINARY = "/usr/bin/pw-cli"
    WPCTL_BINARY = "/usr/bin/wpctl"
    LEGACY_WIREPLUMBER_CONFIG_DIR = os.path.normpath(
        os.path.join(
            os.path.dirname(
                os.path.dirname(
                    os.path.realpath(__file__)
                )
            ),
            "assets",
            "spotify-wireplumber-0.4",
            "wireplumber",
        )
    )
    LEGACY_WIREPLUMBER_ASSET_SHA256 = {
        "main.conf": (
            "7fa7fa53740ca7b2a3389b7879e545ec"
            "7533c6956af9c6cf282ced904a1cb8af"
        ),
        "main.lua.d/00-functions.lua": (
            "887403a1443ae33c22b7c6a1d9fc35e"
            "7104576c4f592cb7040b45f9ac998bf48"
        ),
        "main.lua.d/30-alsa-monitor.lua": (
            "5bd8793ebdd98aaddd86613a5cdb7c0c"
            "66ee9a6f0c708899f29e213922f1fa3e"
        ),
        "main.lua.d/50-srova-alsa-config.lua": (
            "80d2f60e87c00cbac75a23fbb8072e5a"
            "f0251f7d2c91d797c4d0fffe0ada0ce3"
        ),
        "main.lua.d/90-srova-enable.lua": (
            "0ef48f9c73aa2766c4c42ba41ab4acb7"
            "62012dd871c0e0f3970fb4060ea5a518"
        ),
        "policy.conf": (
            "9dbfad40df6659d5c6cc88e04b58ce9a"
            "fa46bed8368b7782f8a976da9852ff26"
        ),
        "policy.lua.d/00-functions.lua": (
            "887403a1443ae33c22b7c6a1d9fc35e"
            "7104576c4f592cb7040b45f9ac998bf48"
        ),
        "policy.lua.d/10-default-policy.lua": (
            "e2ed20b7791671f5e516f7195dc68e70"
            "6230ce99ad375751e8a3ad20693b07e4"
        ),
        "policy.lua.d/50-endpoints-config.lua": (
            "f06d5c83042aca119a973f6962300adc2"
            "7cdecbfe1483715899484f220f01437"
        ),
        "policy.lua.d/90-enable-all.lua": (
            "8cfbbeca2965606607eaff573bdf5cf6a"
            "98006ff4b2ad4559d387184407750db"
        ),
    }
    WIREPLUMBER_CAPABILITY_TIMEOUT_SECONDS = 2.0
    LEGACY_COMMAND_TIMEOUT_SECONDS = 3.0
    LEGACY_BINDING_READY_TIMEOUT_SECONDS = 2.0

    PIPEWIRE_READY_TIMEOUT_SECONDS = 5.0
    WIREPLUMBER_STABILITY_SECONDS = 0.25
    PROCESS_STOP_TIMEOUT_SECONDS = 3.0
    READY_POLL_SECONDS = 0.05
    CHILD_ENVIRONMENT_KEYS = (
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "XDG_DATA_DIRS",
    )

    RUNTIME_ENDPOINT_NAMES = (
        "pipewire-0",
        "pipewire-0.lock",
        "pipewire-0-manager",
        "pipewire-0-manager.lock",
    )

    def __init__(
        self,
        *,
        runtime_dir: Optional[str] = None,
        pipewire_binary: Optional[str] = None,
        wireplumber_binary: Optional[str] = None,
    ) -> None:
        self._lock = threading.RLock()

        self._runtime_dir = self._resolve_runtime_dir(
            runtime_dir
        )
        self._pipewire_binary = os.path.abspath(
            pipewire_binary or self.PIPEWIRE_BINARY
        )
        self._wireplumber_binary = os.path.abspath(
            wireplumber_binary or self.WIREPLUMBER_BINARY
        )

        self._pipewire_process = None
        self._wireplumber_process = None
        self._wireplumber_policy_process = None

    @classmethod
    def _resolve_runtime_dir(
        cls,
        explicit: Optional[str],
    ) -> str:
        if explicit is not None:
            value = str(explicit).strip()
        else:
            override = str(
                os.environ.get(
                    "SROVA_SPOTIFY_RUNTIME_DIR",
                    "",
                )
                or ""
            ).strip()

            if override:
                value = override
            else:
                systemd_runtime = str(
                    os.environ.get(
                        "RUNTIME_DIRECTORY",
                        "",
                    )
                    or ""
                ).strip()

                # systemd represents multiple RuntimeDirectory entries
                # as a colon-separated path list in this environment.
                if systemd_runtime:
                    parent = systemd_runtime.split(":", 1)[0]
                else:
                    parent = cls.DEFAULT_RUNTIME_PARENT

                value = os.path.join(
                    parent,
                    cls.PRIVATE_RUNTIME_NAME,
                )

        if not value or not os.path.isabs(value):
            raise SpotifyRuntimeError(
                "Spotify runtime directory must be absolute"
            )

        return os.path.normpath(value)

    @property
    def runtime_dir(self) -> str:
        return self._runtime_dir

    @property
    def pipewire_socket(self) -> str:
        return os.path.join(
            self._runtime_dir,
            self.PIPEWIRE_SOCKET_NAME,
        )

    def status_snapshot(self) -> Dict[str, bool]:
        """Report presence of any managed private audio process."""
        with self._lock:
            main_running = self._process_alive(
                self._wireplumber_process
            )
            policy_running = self._process_alive(
                self._wireplumber_policy_process
            )
            return {
                "pipewire_running": self._process_alive(
                    self._pipewire_process
                ),
                "wireplumber_running": bool(
                    main_running or policy_running
                ),
            }

    def private_environment(self) -> Dict[str, str]:
        """Return the environment used only for the private audio graph."""
        env = {
            name: os.environ[name]
            for name in self.CHILD_ENVIRONMENT_KEYS
            if name in os.environ
        }

        env["XDG_RUNTIME_DIR"] = self._runtime_dir
        env["PIPEWIRE_RUNTIME_DIR"] = self._runtime_dir

        return env

    def pipewire_command(self) -> Sequence[str]:
        return (
            self._pipewire_binary,
        )

    def wireplumber_command(self) -> Sequence[str]:
        return (
            self._wireplumber_binary,
            "--profile",
            self.WIREPLUMBER_PROFILE,
        )

    def start_private_graph(
        self,
        *,
        card_number: Optional[int] = None,
        device_number: Optional[int] = None,
    ) -> bool:
        """Start the isolated PipeWire + WirePlumber graph.

        WirePlumber 0.5+ keeps the locked main-systemwide profile path.
        WirePlumber 0.4 uses the R12R1-proven SROVA-owned main/policy
        configuration and therefore requires the selected numeric ALSA
        card/device binding.

        Returns True when this call started the graph, False when an already
        healthy graph owned by this supervisor was left running.
        """
        with self._lock:
            if self._graph_healthy_locked():
                return False

            # A partial/crashed graph must not be stacked with new children.
            self._stop_private_graph_locked()

            modern_profile = (
                self.wireplumber_profile_supported()
            )

            if modern_profile:
                card = None
                device = None
            else:
                card = self._alsa_binding_number(
                    card_number
                )
                device = self._alsa_binding_number(
                    device_number
                )
                self._verify_legacy_wireplumber_assets()

            self._prepare_runtime_dir()
            self._clear_stale_runtime_endpoints()
            env = self.private_environment()

            try:
                self._pipewire_process = self._spawn(
                    self.pipewire_command(),
                    env,
                )

                self._wait_for_pipewire_ready()

                if modern_profile:
                    self._wireplumber_process = self._spawn(
                        self.wireplumber_command(),
                        env,
                    )

                    self._wait_for_wireplumber_ready()
                else:
                    main_env = (
                        self._legacy_wireplumber_environment(
                            env,
                            card_number=card,
                            device_number=device,
                        )
                    )

                    self._wireplumber_process = self._spawn(
                        self.legacy_wireplumber_main_command(),
                        main_env,
                    )

                    self._wait_for_wireplumber_ready()

                    self._activate_legacy_pro_audio_profile(
                        card_number=card,
                        env=main_env,
                    )

                    self._verify_legacy_exact_binding(
                        card_number=card,
                        device_number=device,
                        env=main_env,
                    )

                    policy_env = (
                        self._legacy_wireplumber_environment(
                            env
                        )
                    )

                    self._wireplumber_policy_process = self._spawn(
                        self.legacy_wireplumber_policy_command(),
                        policy_env,
                    )

                    self._wait_for_wireplumber_policy_ready()

                    self._verify_legacy_exact_binding(
                        card_number=card,
                        device_number=device,
                        env=main_env,
                    )

            except Exception as exc:
                self._stop_private_graph_locked()

                if isinstance(exc, SpotifyRuntimeError):
                    raise

                raise SpotifyRuntimeError(
                    "Spotify private audio graph failed to start"
                ) from exc

            return True

    def stop_private_graph(self) -> None:
        with self._lock:
            self._stop_private_graph_locked()

    def _prepare_runtime_dir(self) -> None:
        try:
            os.makedirs(
                self._runtime_dir,
                mode=0o700,
                exist_ok=True,
            )
            info = os.lstat(self._runtime_dir)
        except OSError as exc:
            raise SpotifyRuntimeError(
                "Spotify runtime directory is unavailable"
            ) from exc

        if not stat.S_ISDIR(info.st_mode):
            raise SpotifyRuntimeError(
                "Spotify runtime directory is invalid"
            )

        try:
            os.chmod(
                self._runtime_dir,
                0o700,
            )
        except OSError as exc:
            raise SpotifyRuntimeError(
                "Spotify runtime directory permissions could not be secured"
            ) from exc

    def _clear_stale_runtime_endpoints(self) -> None:
        """Remove only known stale PipeWire endpoint artifacts."""

        for name in self.RUNTIME_ENDPOINT_NAMES:
            path = os.path.join(
                self._runtime_dir,
                name,
            )

            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise SpotifyRuntimeError(
                    "Spotify runtime endpoint could not be inspected"
                ) from exc

            if not (
                stat.S_ISSOCK(info.st_mode)
                or stat.S_ISREG(info.st_mode)
            ):
                raise SpotifyRuntimeError(
                    "Spotify runtime endpoint artifact is invalid"
                )

            try:
                os.unlink(path)
            except OSError as exc:
                raise SpotifyRuntimeError(
                    "Spotify stale runtime endpoint could not be removed"
                ) from exc

    def _spawn(
        self,
        command: Sequence[str],
        env: Dict[str, str],
    ):
        for executable in (
            self._pipewire_binary,
            self._wireplumber_binary,
        ):
            if not os.path.isabs(executable):
                raise SpotifyRuntimeError(
                    "Spotify runtime executable path is invalid"
                )

        try:
            return subprocess.Popen(
                list(command),
                env=env,
                stdin=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise SpotifyRuntimeError(
                "Spotify runtime process could not be started"
            ) from exc

    def _wait_for_pipewire_ready(self) -> None:
        deadline = (
            time.monotonic()
            + self.PIPEWIRE_READY_TIMEOUT_SECONDS
        )

        while time.monotonic() < deadline:
            if not self._process_alive(
                self._pipewire_process
            ):
                raise SpotifyRuntimeError(
                    "PipeWire exited during startup"
                )

            try:
                info = os.stat(
                    self.pipewire_socket,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                info = None
            except OSError as exc:
                raise SpotifyRuntimeError(
                    "PipeWire runtime socket could not be inspected"
                ) from exc

            if (
                info is not None
                and stat.S_ISSOCK(info.st_mode)
            ):
                return

            time.sleep(
                self.READY_POLL_SECONDS
            )

        raise SpotifyRuntimeError(
            "PipeWire did not become ready"
        )

    def _wait_for_wireplumber_ready(self) -> None:
        """Require WirePlumber to remain alive for a bounded interval."""

        deadline = (
            time.monotonic()
            + self.WIREPLUMBER_STABILITY_SECONDS
        )

        while time.monotonic() < deadline:
            if not self._process_alive(
                self._wireplumber_process
            ):
                raise SpotifyRuntimeError(
                    "WirePlumber exited during startup"
                )

            remaining = max(
                0.0,
                deadline - time.monotonic(),
            )
            if remaining <= 0:
                break

            time.sleep(
                min(
                    self.READY_POLL_SECONDS,
                    remaining,
                )
            )

        if not self._process_alive(
            self._wireplumber_process
        ):
            raise SpotifyRuntimeError(
                "WirePlumber exited during startup"
            )

    def _stop_private_graph_locked(self) -> None:
        # Legacy policy process first, then main session manager,
        # then the private audio server.
        self._terminate_process(
            self._wireplumber_policy_process
        )
        self._wireplumber_policy_process = None

        self._terminate_process(
            self._wireplumber_process
        )
        self._wireplumber_process = None

        self._terminate_process(
            self._pipewire_process
        )
        self._pipewire_process = None

    def _terminate_process(self, process) -> None:
        if not self._process_alive(process):
            return

        try:
            process.terminate()
            process.wait(
                timeout=self.PROCESS_STOP_TIMEOUT_SECONDS
            )
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                return

            try:
                process.wait(
                    timeout=self.PROCESS_STOP_TIMEOUT_SECONDS
                )
            except subprocess.TimeoutExpired as exc:
                raise SpotifyRuntimeError(
                    "Spotify runtime process did not terminate"
                ) from exc
        except ProcessLookupError:
            return
        except OSError as exc:
            raise SpotifyRuntimeError(
                "Spotify runtime process could not be terminated"
            ) from exc

    def _graph_healthy_locked(self) -> bool:
        policy_healthy = (
            self._wireplumber_policy_process is None
            or self._process_alive(
                self._wireplumber_policy_process
            )
        )

        return (
            self._process_alive(
                self._pipewire_process
            )
            and self._process_alive(
                self._wireplumber_process
            )
            and policy_healthy
        )

    @staticmethod
    def _process_alive(process) -> bool:
        if process is None:
            return False

        try:
            return process.poll() is None
        except Exception:
            return False

    def _activate_legacy_pro_audio_profile(
        self,
        *,
        card_number: int,
        env: Dict[str, str],
    ) -> None:
        dump = self._run_private_command(
            (self.PW_DUMP_BINARY,),
            env,
        )

        device_id = self._legacy_audio_device_id_from_dump(
            dump,
            card_number,
        )

        enum_payload = self._run_private_command(
            (
                self.PW_CLI_BINARY,
                "enum-params",
                str(device_id),
                "EnumProfile",
            ),
            env,
        )

        profile_index = (
            self._legacy_pro_audio_index_from_enum(
                enum_payload
            )
        )

        self._run_private_command(
            (
                self.WPCTL_BINARY,
                "set-profile",
                str(device_id),
                str(profile_index),
            ),
            env,
        )

    @staticmethod
    def _alsa_binding_number(value: object) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise SpotifyRuntimeError(
                "Spotify private audio graph requires selected ALSA output"
            )

        return value

    @classmethod
    def _legacy_audio_device_id_from_dump(
        cls,
        payload: str,
        card_number: int,
    ) -> int:
        try:
            graph = json.loads(payload)
        except Exception as exc:
            raise SpotifyRuntimeError(
                "Spotify private audio graph could not be inspected"
            ) from exc

        if not isinstance(graph, list):
            raise SpotifyRuntimeError(
                "Spotify private audio graph could not be inspected"
            )

        matches = []

        for obj in graph:
            if not isinstance(obj, dict):
                continue

            info = obj.get("info")
            if not isinstance(info, dict):
                continue

            properties = info.get("props")
            if not isinstance(properties, dict):
                continue

            if properties.get("media.class") != "Audio/Device":
                continue

            if (
                cls._numeric_property(
                    properties.get("api.alsa.card")
                )
                != card_number
            ):
                continue

            object_id = obj.get("id")

            if (
                isinstance(object_id, int)
                and not isinstance(object_id, bool)
            ):
                matches.append(object_id)

        if len(matches) != 1:
            raise SpotifyRuntimeError(
                "Spotify selected ALSA device could not be resolved in private graph"
            )

        return matches[0]

    @staticmethod
    def _legacy_pro_audio_index_from_enum(
        payload: str,
    ) -> int:
        matches = []

        for block in re.split(
            r"(?=Object:\s+size\b)",
            payload,
        ):
            if '"pro-audio"' not in block:
                continue

            found = re.search(
                (
                    r"Param:Profile:index.*?\n"
                    r"\s+Int\s+([0-9]+)"
                ),
                block,
                re.S,
            )

            if found is not None:
                matches.append(
                    int(found.group(1))
                )

        if len(matches) != 1:
            raise SpotifyRuntimeError(
                "Spotify pro-audio profile could not be resolved"
            )

        return matches[0]

    def _legacy_wireplumber_environment(
        self,
        base: Dict[str, str],
        *,
        card_number: Optional[int] = None,
        device_number: Optional[int] = None,
    ) -> Dict[str, str]:
        env = dict(base)
        env.setdefault(
            "XDG_DATA_DIRS",
            "/usr/local/share:/usr/share",
        )
        env["WIREPLUMBER_CONFIG_DIR"] = (
            self.LEGACY_WIREPLUMBER_CONFIG_DIR
        )

        if (
            card_number is None
            and device_number is None
        ):
            return env

        if (
            card_number is None
            or device_number is None
        ):
            raise SpotifyRuntimeError(
                "Spotify private audio graph requires selected ALSA output"
            )

        env["SROVA_SPOTIFY_ALSA_CARD"] = str(
            self._alsa_binding_number(card_number)
        )
        env["SROVA_SPOTIFY_ALSA_DEVICE"] = str(
            self._alsa_binding_number(device_number)
        )

        return env

    @staticmethod
    def _numeric_property(value: object) -> Optional[int]:
        if isinstance(value, bool):
            return None

        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _run_private_command(
        self,
        command: Sequence[str],
        env: Dict[str, str],
    ) -> str:
        if (
            not command
            or not os.path.isabs(str(command[0]))
        ):
            raise SpotifyRuntimeError(
                "Spotify private audio graph command is invalid"
            )

        try:
            completed = subprocess.run(
                list(command),
                check=False,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                close_fds=True,
                shell=False,
                timeout=self.LEGACY_COMMAND_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            raise SpotifyRuntimeError(
                "Spotify private audio graph command failed"
            ) from exc

        if completed.returncode != 0:
            raise SpotifyRuntimeError(
                "Spotify private audio graph command failed"
            )

        return str(completed.stdout or "")

    def _verify_legacy_exact_binding(
        self,
        *,
        card_number: int,
        device_number: int,
        env: Dict[str, str],
    ) -> None:
        deadline = (
            time.monotonic()
            + self.LEGACY_BINDING_READY_TIMEOUT_SECONDS
        )
        last_error = None

        while time.monotonic() < deadline:
            try:
                dump = self._run_private_command(
                    (self.PW_DUMP_BINARY,),
                    env,
                )
                self._verify_legacy_exact_binding_dump(
                    dump,
                    card_number,
                    device_number,
                )
                return
            except SpotifyRuntimeError as exc:
                last_error = exc

            time.sleep(
                self.READY_POLL_SECONDS
            )

        raise SpotifyRuntimeError(
            "Spotify private audio graph did not isolate selected ALSA output"
        ) from last_error

    @classmethod
    def _verify_legacy_exact_binding_dump(
        cls,
        payload: str,
        card_number: int,
        device_number: int,
    ) -> None:
        try:
            graph = json.loads(payload)
        except Exception as exc:
            raise SpotifyRuntimeError(
                "Spotify private audio graph could not be inspected"
            ) from exc

        if not isinstance(graph, list):
            raise SpotifyRuntimeError(
                "Spotify private audio graph could not be inspected"
            )

        alsa_devices = []
        alsa_playback_sinks = []

        for obj in graph:
            if not isinstance(obj, dict):
                continue

            info = obj.get("info")
            if not isinstance(info, dict):
                continue

            properties = info.get("props")
            if not isinstance(properties, dict):
                continue

            if (
                properties.get("media.class")
                == "Audio/Device"
                and cls._numeric_property(
                    properties.get("api.alsa.card")
                )
                is not None
            ):
                alsa_devices.append(properties)

            if (
                properties.get("media.class")
                == "Audio/Sink"
                and cls._numeric_property(
                    properties.get("alsa.card")
                )
                is not None
                and properties.get(
                    "api.alsa.pcm.stream"
                )
                == "playback"
            ):
                alsa_playback_sinks.append(properties)

        selected_devices = [
            properties
            for properties in alsa_devices
            if cls._numeric_property(
                properties.get("api.alsa.card")
            )
            == card_number
        ]

        selected_sinks = [
            properties
            for properties in alsa_playback_sinks
            if (
                cls._numeric_property(
                    properties.get("alsa.card")
                )
                == card_number
                and cls._numeric_property(
                    properties.get("alsa.device")
                )
                == device_number
            )
        ]

        if (
            len(alsa_devices) != 1
            or len(selected_devices) != 1
            or len(alsa_playback_sinks) != 1
            or len(selected_sinks) != 1
        ):
            raise SpotifyRuntimeError(
                "Spotify private audio graph did not isolate selected ALSA output"
            )

    def _verify_legacy_wireplumber_assets(self) -> None:
        root = self.LEGACY_WIREPLUMBER_CONFIG_DIR

        if not os.path.isabs(root):
            raise SpotifyRuntimeError(
                "Spotify legacy WirePlumber configuration is invalid"
            )

        for relative, expected in (
            self.LEGACY_WIREPLUMBER_ASSET_SHA256.items()
        ):
            path = os.path.join(root, relative)

            try:
                info = os.lstat(path)
            except OSError as exc:
                raise SpotifyRuntimeError(
                    "Spotify legacy WirePlumber configuration is unavailable"
                ) from exc

            if not stat.S_ISREG(info.st_mode):
                raise SpotifyRuntimeError(
                    "Spotify legacy WirePlumber configuration is invalid"
                )

            digest = hashlib.sha256()

            try:
                with open(path, "rb") as handle:
                    for chunk in iter(
                        lambda: handle.read(65536),
                        b"",
                    ):
                        digest.update(chunk)
            except OSError as exc:
                raise SpotifyRuntimeError(
                    "Spotify legacy WirePlumber configuration is unavailable"
                ) from exc

            if digest.hexdigest() != expected:
                raise SpotifyRuntimeError(
                    "Spotify legacy WirePlumber configuration failed integrity verification"
                )

    def _wait_for_process_stable(
        self,
        process,
        label: str,
    ) -> None:
        deadline = (
            time.monotonic()
            + self.WIREPLUMBER_STABILITY_SECONDS
        )

        while time.monotonic() < deadline:
            if not self._process_alive(process):
                raise SpotifyRuntimeError(
                    f"{label} exited during startup"
                )

            remaining = max(
                0.0,
                deadline - time.monotonic(),
            )
            if remaining <= 0:
                break

            time.sleep(
                min(
                    self.READY_POLL_SECONDS,
                    remaining,
                )
            )

        if not self._process_alive(process):
            raise SpotifyRuntimeError(
                f"{label} exited during startup"
            )

    def _wait_for_wireplumber_policy_ready(self) -> None:
        """Require the legacy policy WirePlumber process to remain alive."""
        self._wait_for_process_stable(
            self._wireplumber_policy_process,
            "WirePlumber policy",
        )

    def legacy_wireplumber_main_command(self) -> Sequence[str]:
        return (
            self._wireplumber_binary,
            "--config-file=main.conf",
        )

    def legacy_wireplumber_policy_command(self) -> Sequence[str]:
        return (
            self._wireplumber_binary,
            "--config-file=policy.conf",
        )

    def wireplumber_profile_supported(self) -> bool:
        """Return True only when the systemwide profile CLI is supported.

        Capability is detected from the installed executable rather than from
        a distro or version-number assumption. The probe uses the same isolated
        child environment as the private graph and never inherits the desktop
        PipeWire, PulseAudio or session-D-Bus endpoints.
        """

        command = (
            self._wireplumber_binary,
            "--profile",
            self.WIREPLUMBER_PROFILE,
            "--version",
        )

        try:
            completed = subprocess.run(
                list(command),
                check=False,
                env=self.private_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                close_fds=True,
                shell=False,
                timeout=self.WIREPLUMBER_CAPABILITY_TIMEOUT_SECONDS,
            )
        except Exception:
            return False

        return completed.returncode == 0


__all__ = [
    "SpotifyRuntimeError",
    "SpotifyRuntimeSupervisor",
]
