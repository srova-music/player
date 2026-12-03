from pathlib import Path

import pytest

from _rust import audio


CASES = [
    (
        "explicit_nonseekable",
        True,
        "Server does not support seeking. (source diagnostic)",
        True,
    ),
    (
        "explicit_range_refusal",
        True,
        "Server does not accept Range HTTP header. (source diagnostic)",
        True,
    ),
    (
        "genuine_http_503",
        True,
        "HTTP 503 Service Unavailable (gstsouphttpsrc.c)",
        False,
    ),
    (
        "genuine_connection_reset",
        True,
        "Connection reset by peer (souphttpsrc)",
        False,
    ),
    (
        "genuine_http_416",
        True,
        "HTTP 416 Range Not Satisfiable (Range HTTP header rejected)",
        False,
    ),
    (
        "misleading_seek_debug",
        True,
        "Network timeout (Server does not support seeking)",
        False,
    ),
    (
        "misleading_range_debug",
        True,
        "Network failure (server does not accept Range HTTP header)",
        False,
    ),
    (
        "nonradio_seek_error",
        False,
        "Server does not support seeking. (source diagnostic)",
        False,
    ),
]


@pytest.mark.parametrize(
    "name,live_radio,message,ignore",
    CASES,
    ids=[case[0] for case in CASES],
)
def test_radio_error_policy(
    name, live_radio, message, ignore
):
    assert Path(audio.__file__).resolve() == (
        Path(__file__).resolve().parents[1]
        / "src/_rust/audio.py"
    )

    adapter = object.__new__(
        audio.RustAudioPlayerAdapter
    )

    adapter.is_live_radio_mode = lambda: live_radio
    adapter._cached_is_playing = True
    adapter.output_state = "active"
    adapter.output_error = None

    adapter._apply_rust_error_policy(
        "network", message
    )

    if ignore:
        assert adapter.output_state == "active"
        assert adapter.output_error is None
    else:
        assert adapter.output_state == "error"
        assert adapter.output_error == "Network stream error"
