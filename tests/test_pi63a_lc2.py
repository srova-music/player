"""Status, authenticated EOS, and explicit Next at their application boundaries."""
import ast
from types import SimpleNamespace

import pytest

from test_pi63a_lc1 import MAIN, Scenario
from time_machine_qualification import FullListenQualifier


def application():
    tree = ast.parse(MAIN.read_bytes())
    observers = {"_maybe_schedule_queue_overrun_advance", "_observe_queue_overrun"}
    names = observers | {
        "_active_queue_auto_advance_snapshot", "_queue_auto_advance_key",
        "_arm_queue_auto_advance", "_arm_active_queue_auto_advance", "_tidal_next_payload",
        "_tm_full_listen_matches", "_tm_full_listen_complete",
    }
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    status, = (node for node in ast.walk(tree)
               if isinstance(node, ast.If) and ast.unparse(node.test) == "static_path == '/status'")
    call, = (stmt for stmt in status.body
             if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
             and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id in observers)
    invoke = ast.parse("def status_observation(playback_context, raw_position, duration_for_status):\n    pass").body[0]
    invoke.body = [call]
    nodes.append(ast.fix_missing_locations(invoke))
    return compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN), "exec")


APP = application()
SOURCES = ("local", "tidal", "qobuz")


class StatusScenario(Scenario):
    def __init__(self, source="tidal", playing=True):
        prefix = {"local": "local:", "tidal": "", "qobuz": "qobuz:"}[source]
        self.ids = tuple(f"{prefix}{index}" for index in (101, 102, 103))
        super().__init__(self.ids, qobuz=source == "qobuz")
        self.source = source
        self.receipt = self.player._tm_completion_receipt
        self.player._tm_completion_receipt = None
        self.player.is_playing = lambda: playing
        self.player._tm_seek_serial = self.player._tm_error_serial = 0
        self.alive = False
        self.proof = FullListenQualifier()
        self.submitted, self.persisted = [], []
        self.ns.update(
            LOCAL_PLAYBACK_CONTEXT={}, CURRENT_CONTEXT={},
            PLAYBACK_START_TIME=690.0, QUEUE_OVERRUN_ADVANCE_GUARD="",
            QUEUE_OVERRUN_OBSERVATION_GUARD="", QUEUE_OVERRUN_DIAGNOSTIC_GUARD="",
            QUEUE_AUTO_ADVANCE_ARMED_KEY="", QUEUE_AUTO_ADVANCE_DISARMED_BY_USER=False,
            time=SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: 100.0),
            _radio_eos_should_ignore=lambda context=None: False,
            _qobuz_hardware_clock_is_pending=lambda: False,
            _TM_FULL_LISTEN=self.proof, _TM_FULL_LISTEN_OWNER=(self.gate.snapshot(), self.core),
            _TM_FULL_LISTEN_STORE_EXECUTOR=SimpleNamespace(submit=self.submitted.append),
            _time_machine_http_bridge=lambda: SimpleNamespace(
                store=SimpleNamespace(record_verified_completion=self.persist),
            ),
        )
        exec(APP, self.ns)
        self.ns["PLAY_QUEUE_META_CACHE"][self.ids[0]]["title"] = "LC2"
        self.ns["_arm_active_queue_auto_advance"]()
        serials = dict(seek_serial=0, error_serial=0)
        assert self.proof.arm(self.ticket, native_epoch=self.epoch, source=source,
                              end=.25, metadata={"title": "LC2", "source": source}, **serials)
        for offset in (0., .1, .2):
            assert self.proof.observe(self.ticket, native_epoch=self.epoch, position=offset,
                                      duration=.25, playing=True, now=99.8 + offset, **serials)

    def status(self):
        self.ns["status_observation"](
            {"source": self.source, "current_track_id": self.ids[0], "context": {"title": "LC2"}},
            304.0 if self.player.is_playing() else 0.0,
            90,
        )

    def step(self):
        assert not self.idles.popleft()()

    def persist(self, recording, metadata, **options):
        assert not self.core._call_lock._is_owned()
        self.persisted.append((recording, options["full_natural_completion_verified"]))
        return {"outcome": "recorded"}

    def replace_owner(self):
        ticket = self.co.begin_normal(self.ids[1])
        with self.ns["_QUEUE_LOCK"]:
            self.ns["QUEUE_INDEX"] = 1
        self.epoch += 1
        assert self.gate.bind(self.player, ticket)
        return ticket

    def deliver_eos(self):
        self.player._tm_completion_receipt = self.receipt
        try:
            self.eos()
        finally:
            self.player._tm_completion_receipt = None

    def assert_status_has_no_effect(self, expected_ticket):
        assert not self.starts and not self.stops and not self.claims
        assert self.co.current_ticket() is expected_ticket
        assert self.player._tm_completion_receipt is None
        assert not self.proof.inspect()["sealed"] and not self.submitted and not self.persisted
        assert not hasattr(self.core, "_tm_certificate_attempt")


@pytest.mark.parametrize(
    "source,playing",
    [(source, playing) for source in SOURCES for playing in (True, False)],
    ids=[f"{source}-{trigger}" for source in SOURCES for trigger in ("overrun", "stopped-age")],
)
def test_status_timing_is_observation_only(source, playing):
    flow = StatusScenario(source, playing)
    assert flow.core.get_completion_receipt() == 0
    flow.status()
    flow.drain()
    flow.assert_status_has_no_effect(flow.ticket)


@pytest.mark.parametrize("source", ["local", "tidal"])
def test_status_cannot_advance_replacement_owner(source):
    flow = StatusScenario(source)
    flow.status()
    replacement = flow.replace_owner()
    flow.drain()
    flow.assert_status_has_no_effect(replacement)


@pytest.mark.parametrize("epoch_delta", [0, 1], ids=["same-epoch", "new-epoch"])
def test_qobuz_status_cannot_advance_after_native_cut(epoch_delta):
    flow = StatusScenario("qobuz")
    flow.alive = True
    epoch, cut = flow.epoch, flow.core._completion_cut
    assert flow.core.get_completion_receipt() == flow.receipt_id
    flow.status()

    # Model the native fence invalidation independently of Python transport.
    flow.alive = False
    flow.epoch += epoch_delta
    assert flow.core.get_completion_receipt() == 0
    assert flow.core._completion_cut == cut and flow.core.get_media_epoch() == epoch + epoch_delta
    flow.drain()
    flow.assert_status_has_no_effect(flow.ticket)


def test_repeated_status_cannot_use_current_receipt_or_certify():
    flow = StatusScenario()
    flow.alive = True
    flow.status()
    flow.status()
    assert flow.core.get_completion_receipt() == flow.receipt_id
    flow.drain()
    flow.assert_status_has_no_effect(flow.ticket)


@pytest.mark.parametrize("source", SOURCES)
def test_authenticated_eos_advances_and_persists_once(source):
    flow = StatusScenario(source)
    flow.alive = True
    flow.deliver_eos()
    flow.deliver_eos()
    flow.drain()
    assert flow.starts == [flow.ids[1]] and flow.co.current_ticket().recording_id == flow.ids[1]
    assert flow.proof.inspect()["sealed"] and len(flow.submitted) == 1
    assert [item for item in flow.claims if item == (7, True)] == [(7, True)]
    assert [item for item in flow.claims if item == (2, True)] == ([] if source == "qobuz" else [(2, True)])
    assert flow.stops == ([17] if source == "qobuz" else [])
    flow.submitted.pop()()
    assert flow.persisted == [(flow.ids[0], True)]


@pytest.mark.parametrize("case", ["active", "idle", "superseded"])
def test_manual_next_keeps_its_existing_ownership(case):
    flow = StatusScenario()
    if case == "idle":
        assert flow.co.stop_if_current(flow.ticket, lambda: None)
    assert flow.ns["_tidal_next_payload"]() == {"result": "next"}
    if case == "superseded":
        replacement = flow.replace_owner()
    flow.drain()
    if case == "superseded":
        assert flow.co.current_ticket() is replacement and not flow.starts
    else:
        assert flow.starts == [flow.ids[1]]
    assert not flow.claims and not flow.submitted and not flow.persisted
