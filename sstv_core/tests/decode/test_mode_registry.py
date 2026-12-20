"""The production mode registry is the one answer every receive caller uses."""

from sstv_core.decode.modes import BY_PUBLIC_NAME, DECODABLE_MODE_NAMES, RECEIVE_MODES
from sstv_core.decode.rx_manager import RXManager


def test_registry_matches_the_live_receiver() -> None:
    assert RXManager.DECODABLE_MODES == DECODABLE_MODE_NAMES
    assert tuple(BY_PUBLIC_NAME) == DECODABLE_MODE_NAMES


def test_every_registered_decoder_builds_at_the_live_rate() -> None:
    for mode in RECEIVE_MODES:
        decoder = mode.build(48_000)
        assert decoder is not None
        assert mode.line_duration_ms > 0
