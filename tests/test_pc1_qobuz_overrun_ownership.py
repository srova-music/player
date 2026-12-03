"""PLAYBACK-CORE-1 queue-overrun inputs under authenticated-completion policy.

Run the actual observer with synthetic state and exercise its provider gates.
"""

import ast
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "main_headless.py"


class Origin(Enum):
    NORMAL = "normal"
    DIRECT = "direct"
    RADIO = "radio"
    TIME_MACHINE = "time_machine"


@dataclass(frozen=True)
class PlaybackTicket:
    origin: Origin
    recording_id: str
    generation: int


class FakeLogger:
    def __init__(self):
        self.observations = []

    def info(self, message, *args):
        if message.startswith("SROVA queue timing observation"):
            self.observations.append(message % args)

    def debug(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


class FakeGLib:
    def __init__(self):
        self.pending = []

    def idle_add(self, callback):
        self.pending.append(callback)
        return len(self.pending)


class FakeCoordinator:
    def __init__(self, ticket):
        self.ticket = ticket

    def current_ticket(self):
        return self.ticket

    def is_current(self, ticket):
        return ticket is self.ticket


def load_actual_observer(namespace):
    tree = ast.parse(
        SOURCE.read_text(encoding="utf-8"),
        filename=str(SOURCE),
    )

    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_observe_queue_overrun"
    ]

    assert len(matches) == 1

    module = ast.Module(
        body=[matches[0]],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)

    exec(
        compile(module, str(SOURCE), "exec"),
        namespace,
    )

    return namespace["_observe_queue_overrun"]


def observe_overrun(
    *,
    source,
    active_queue_id,
    binding_owner,
    selected_committed=False,
):
    recording_id = (
        "qobuz:2001"
        if source == "qobuz"
        else "local:synthetic-2001"
    )

    current = PlaybackTicket(
        Origin.NORMAL,
        recording_id,
        22,
    )
    previous = PlaybackTicket(
        Origin.NORMAL,
        recording_id,
        21,
    )

    coordinator = FakeCoordinator(current)
    glib = FakeGLib()
    advanced = []
    logger = FakeLogger()

    player = SimpleNamespace(
        is_playing=lambda: True,
        _rust=SimpleNamespace(
            get_media_epoch=lambda: 42,
        ),
    )

    if binding_owner == "current":
        owner = current
    elif binding_owner == "previous":
        owner = previous
    else:
        owner = None

    binding = (
        SimpleNamespace(
            ticket=owner,
            player=player,
            native_epoch=42,
        )
        if owner is not None
        else None
    )

    title = "Synthetic recording"
    index = 12

    def key(src, rid, idx, name):
        return f"{src}|{rid}|{idx}|{name}"

    armed_key = (
        key(source, recording_id, index, title)
        if selected_committed
        else ""
    )

    snapshot = {
        "source": source,
        "current_id": recording_id,
        "queue_index": index,
        "title": title,
        "key": key(source, recording_id, index, title),
        "has_next": True,
        "meta": {
            "title": title,
            "source": source,
        },
    }

    namespace = {
        "APP_INSTANCE": SimpleNamespace(player=player),
        "Origin": Origin,
        "PlaybackTicket": PlaybackTicket,
        "_TM_COORDINATOR": coordinator,
        "_TM_EOS_GATE": SimpleNamespace(
            snapshot=lambda: binding,
        ),
        "_radio_eos_should_ignore": lambda context: False,
        "_active_queue_auto_advance_snapshot": lambda: snapshot,
        "_queue_auto_advance_key": key,
        "_qobuz_active_queue_id": lambda: active_queue_id,
        "_qobuz_playback_is_active": lambda: bool(active_queue_id),
        "_qobuz_hardware_clock_is_pending": lambda: False,
        "_qobuz_hardware_clock_snapshot": lambda: None,
        "_qobuz_hardware_playback_committed": lambda: True,
        "QUEUE_AUTO_ADVANCE_ARMED_KEY": armed_key,
        "QUEUE_AUTO_ADVANCE_DISARMED_BY_USER": False,
        "QUEUE_OVERRUN_OBSERVATION_GUARD": "",
        "QUEUE_OVERRUN_DIAGNOSTIC_GUARD": None,
        "PLAYBACK_START_TIME": (
            time.time() - 310
            if selected_committed
            else None
        ),
        "REPEAT_MODE": "off",
        "LOCAL_PLAYBACK_CONTEXT": {},
        "CURRENT_CONTEXT": {},
        "GLib": glib,
        "logger": logger,
        "time": time,
        "play_next_track": lambda _tm_ticket=None: advanced.append(_tm_ticket),
    }

    observe = load_actual_observer(namespace)

    # A previous native stream still reports PLAYING and 304 seconds,
    # while the newly selected recording has a 90-second duration.
    observe(
        {
            "source": source,
            "current_track_id": recording_id,
            "context": {
                "duration": 90,
                "title": title,
            },
        },
        304.0,
        90,
    )

    assert glib.pending == [] and advanced == []
    return logger.observations


def test_pc1_pending_qobuz_cannot_advance_from_previous_native_clock():
    observations = observe_overrun(
        source="qobuz",
        active_queue_id="",
        binding_owner=None,
        selected_committed=False,
    )

    assert observations == []


def test_pc1_committed_qobuz_overrun_remains_observable():
    observations = observe_overrun(
        source="qobuz",
        active_queue_id="qobuz:2001",
        binding_owner="current",
        selected_committed=True,
    )
    assert len(observations) == 1
    assert "reason=playing-overrun source=qobuz" in observations[0]


def test_pc1_repeated_qobuz_id_cannot_inherit_old_generation():
    observations = observe_overrun(
        source="qobuz",
        active_queue_id="qobuz:2001",
        binding_owner="previous",
        selected_committed=True,
    )

    assert observations == []


def test_pc1_local_playback_overrun_remains_observable():
    observations = observe_overrun(
        source="local",
        active_queue_id="",
        binding_owner=None,
        selected_committed=True,
    )
    assert len(observations) == 1
    assert "reason=playing-overrun source=local" in observations[0]


def test_pc1_qobuz_without_committed_clock_cannot_overrun():
    observations = observe_overrun(
        source="qobuz",
        active_queue_id="qobuz:2001",
        binding_owner="current",
        selected_committed=False,
    )

    assert observations == []


def test_pc1_qobuz_overrun_does_not_queue_a_ticket_callback():
    observations = observe_overrun(
        source="qobuz",
        active_queue_id="qobuz:2001",
        binding_owner="current",
        selected_committed=True,
    )
    assert len(observations) == 1
