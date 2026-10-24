"""W14 corrective backend identity-contract regression.

Production frontend JavaScript functions create Qobuz queue metadata.
Extracted backend Python functions exercise playback-source selection.
Actual AST expressions from the status and session serializers are
evaluated with that resulting playback context.

No HTTP server, audio hardware, provider authentication or service
is started. This is source-level contract verification.
"""

import ast
import json
from pathlib import Path
import re
import subprocess
import time

import pytest


ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "src/ui_web/ui.js").read_text(encoding="utf-8")
BACKEND_PATH = ROOT / "src/main_headless.py"
BACKEND = BACKEND_PATH.read_text(encoding="utf-8")
BACKEND_AST = ast.parse(BACKEND, filename=str(BACKEND_PATH))


def js_function(name):
    match = re.search(
        r"\bfunction\s+" + re.escape(name) +
        r"\s*\([^)]*\)\s*\{",
        UI,
    )
    assert match, name

    start = match.start()
    cursor = match.end() - 1
    depth = 0
    quote = None
    escaped = False

    while cursor < len(UI):
        char = UI[cursor]

        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        else:
            if char in ("'", '"', "`"):
                quote = char
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return UI[start:cursor + 1]

        cursor += 1

    raise AssertionError(name)


@pytest.fixture(scope="module")
def frontend_queues():
    functions = "\n\n".join(
        js_function(name)
        for name in (
            "qobuzAlbumTrackPayload",
            "buildTrackPayload",
            "_playArtistTopTrack",
            "qobuzPlayAlbumTracks",
        )
    )

    setup = r"""
const SROVA_STANDBY_ART = "standby";
const queues = [];
const trackMap = {};

var currentContext = {
    id: "7777",
    source: "qobuz",
    artist: "Artist Page",
    cover: "artist-cover"
};

var currentViewEndpoint = "qobuz:artist:7777";

function streamingTrackArtworkUrl(t, fallback) {
    return t.cover || t.artwork_url || fallback || "";
}

function requireOnlineSource() {
    return true;
}

function clearRadioIdleStandbyTimer() {}

function resetTidalInfinitePlayGuard() {}

function _setPlaybackSource() {}

function postTidalQueueReplace(payload) {
    queues.push(payload);
    return {
        then: function(callback) {
            if (typeof callback === "function") {
                callback();
            }
            return this;
        },
        catch: function() {
            return this;
        }
    };
}
"""

    scenarios = r"""
const track = {
    id: "qobuz:202",
    provider_track_id: "202",
    source: "qobuz",
    title: "Example Recording",
    artist: "Track Performer",
    artist_id: "8801",
    artwork_url: "track-cover",
    duration: 180
};

const album = {
    album_id: "album-22",
    artist: "Different Album Artist",
    artist_id: "9900",
    artwork_url: "album-cover"
};

const normalized =
    qobuzAlbumTrackPayload(track, album);

_playArtistTopTrack(
    normalized,
    0,
    [normalized],
    "Artist Page",
    "artist-cover"
);

qobuzPlayAlbumTracks(
    [track],
    0,
    album
);

const missing = qobuzAlbumTrackPayload({
    id: "qobuz:303",
    provider_track_id: "303",
    source: "qobuz",
    title: "Missing Artist ID",
    artist: "Unknown Performer",
    artist_id: "",
    duration: 180
}, album);

_playArtistTopTrack(
    missing,
    0,
    [missing],
    "Artist Page",
    "artist-cover"
);

const output = {
    artist: queues[0].tracks[0],
    album: queues[1].tracks[0],
    missing: queues[2].tracks[0]
};

process.stdout.write(JSON.stringify(output));
"""

    result = subprocess.run(
        ["node", "-e", setup + functions + scenarios],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def backend_functions(names, namespace):
    hits = [
        node
        for node in BACKEND_AST.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]

    assert {node.name for node in hits} == set(names)

    module = ast.Module(body=hits, type_ignores=[])
    ast.fix_missing_locations(module)

    scope = dict(namespace)
    exec(compile(module, str(BACKEND_PATH), "exec"), scope)
    return scope


def queue_context(track_id, meta, *, local=False):
    class Player:
        @staticmethod
        def is_playing():
            return False

    context = {
        "track_id": track_id,
        "title": meta.get("title", ""),
        "artist": meta.get("artist", ""),
        "artist_id": meta.get("artist_id", ""),
        "cover": meta.get("cover", ""),
        "duration": meta.get("duration", 0),
        "context_type": "artist",
        "context_id": "7777",
        "context_title": "Artist Page",
    }

    ns = backend_functions(
        ("_queue_item_source", "_status_playback_context"),
        {
            "_queue_current_snapshot": lambda: (track_id, meta),
            "RADIO_MODE": False,
            "CURRENT_RADIO": None,
            "_qobuz_playback_is_active": lambda: False,
            "_qobuz_active_queue_id": lambda: "",
            "_is_local_playback_context": lambda: local,
            "LOCAL_PLAYBACK_CONTEXT": context if local else {},
            "CURRENT_CONTEXT": context,
            "PLAYBACK_START_TIME": 0,
            "time": time,
        },
    )

    return ns["_status_playback_context"](Player())


def route_if(path):
    matches = []

    for node in ast.walk(BACKEND_AST):
        if not isinstance(node, ast.If):
            continue

        test = node.test
        if not isinstance(test, ast.Compare):
            continue

        if (
            isinstance(test.left, ast.Name)
            and test.left.id == "static_path"
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == path
        ):
            matches.append(node)

    assert len(matches) == 1, path
    return matches[0]


def route_payload_dict(path):
    branch = route_if(path)

    if path == "/status":
        matches = [
            node.value
            for node in ast.walk(branch)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "status_payload"
                for target in node.targets
            )
            and isinstance(node.value, ast.Dict)
        ]
    else:
        matches = [
            node.args[0]
            for node in ast.walk(branch)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_send_json"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Dict)
        ]

    assert len(matches) == 1, path
    return matches[0]


def serialized_fields(path, playback):
    dictionary = route_payload_dict(path)

    wanted = (
        ("source", "artist", "artist_id", "current_track_id")
        if path == "/status"
        else ("source", "artist", "artist_id", "track_id")
    )

    expressions = {}

    for key_node, value_node in zip(
        dictionary.keys, dictionary.values
    ):
        if (
            isinstance(key_node, ast.Constant)
            and key_node.value in wanted
        ):
            assert key_node.value not in expressions
            expressions[key_node.value] = value_node

    assert set(expressions) == set(wanted)

    expr = ast.Dict(
        keys=[ast.Constant(value=key) for key in wanted],
        values=[expressions[key] for key in wanted],
    )

    expression = ast.Expression(body=expr)
    ast.fix_missing_locations(expression)

    environment = {
        "playback_context": playback,
        "playback_source": playback.get("source"),
        "current_track_id": playback.get("current_track_id"),
        "context_for_status": playback.get("context") or {},
        "context_for_session": playback.get("context") or {},
    }

    return eval(
        compile(expression, str(BACKEND_PATH), "eval"),
        environment,
    )


def qobuz_context_artist_expression(meta):
    candidates = []

    for node in ast.walk(BACKEND_AST):
        if not isinstance(node, ast.Call):
            continue

        method = node.func
        if not (
            isinstance(method, ast.Attribute)
            and method.attr == "update"
            and isinstance(method.value, ast.Name)
            and method.value.id == "CURRENT_CONTEXT"
        ):
            continue

        if len(node.args) != 1:
            continue

        dictionary = node.args[0]
        if not isinstance(dictionary, ast.Dict):
            continue

        for key, value in zip(
            dictionary.keys, dictionary.values
        ):
            if not (
                isinstance(key, ast.Constant)
                and key.value == "artist_id"
            ):
                continue

            names = {
                part.id
                for part in ast.walk(value)
                if isinstance(part, ast.Name)
            }

            if {"queue_meta", "queue_id"} <= names:
                candidates.append(value)

    assert len(candidates) == 1

    expression = ast.Expression(body=candidates[0])
    ast.fix_missing_locations(expression)

    return eval(
        compile(expression, str(BACKEND_PATH), "eval"),
        {
            "queue_meta": meta,
            "queue_id": meta["id"],
            "str": str,
        },
    )


@pytest.mark.parametrize(
    "case,expected",
    [
        ("artist", "8801"),
        ("album", "8801"),
        ("missing", ""),
    ],
)
def test_qobuz_frontend_queue_to_status_and_session(
    case, expected, frontend_queues
):
    meta = frontend_queues[case]

    assert meta["source"] == "qobuz"
    assert meta["artist_id"] == expected

    playback = queue_context(meta["id"], meta)

    assert playback["source"] == "qobuz"
    assert playback["current_track_id"] == meta["id"]
    assert playback["context"]["artist_id"] == expected

    status = serialized_fields("/status", playback)
    session = serialized_fields("/session", playback)

    assert status["source"] == "qobuz"
    assert session["source"] == "qobuz"

    assert status["artist_id"] == expected
    assert session["artist_id"] == expected

    assert status["artist"] == meta["artist"]
    assert session["artist"] == meta["artist"]

    assert status["current_track_id"] == meta["id"]
    assert session["track_id"] == meta["id"]


@pytest.mark.parametrize(
    "case,expected",
    [
        ("artist", "8801"),
        ("missing", ""),
    ],
)
def test_existing_qobuz_context_update_retains_artist_identity(
    case, expected, frontend_queues
):
    meta = frontend_queues[case]

    assert qobuz_context_artist_expression(meta) == expected


@pytest.mark.parametrize(
    "source,track_id,artist_id,local",
    [
        ("tidal", "101", "tidal-101", False),
        ("local", "local:example", "", True),
    ],
)
def test_other_provider_status_session_isolation(
    source, track_id, artist_id, local
):
    meta = {
        "id": track_id,
        "source": source,
        "title": "Other Provider Track",
        "artist": "Other Provider Artist",
        "artist_id": artist_id,
    }

    playback = queue_context(track_id, meta, local=local)

    assert playback["source"] == source

    status = serialized_fields("/status", playback)
    session = serialized_fields("/session", playback)

    assert status["source"] == source
    assert session["source"] == source

    assert status["artist_id"] == artist_id
    assert session["artist_id"] == artist_id

    assert status["current_track_id"] == track_id
    assert session["track_id"] == track_id
