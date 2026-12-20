"""Authoritative registry of production receive modes.

Every caller that needs to answer "what can this build decode?" reads this
table.  Keeping the decoder class, timing configuration and public/VIS names
together prevents the API, quality harness and live receiver from drifting.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sstv_core.decode.martin_decoder import (
    MartinM1Config,
    MartinM1Decoder,
    MartinM2Config,
)
from sstv_core.decode.robot_decoder import Robot36Config, Robot36Decoder
from sstv_core.decode.scottie_decoder import (
    ScottieS1Config,
    ScottieS1Decoder,
    ScottieS2Config,
)


@dataclass(frozen=True)
class ReceiveMode:
    """One mode the production receive path can render."""

    public_name: str
    vis_name: str
    decoder: type[Any]
    config: type[Any]

    def build(self, sample_rate: int) -> Any:
        """Build the configured decoder used by the live path."""
        return self.decoder(self.config(sample_rate=sample_rate))

    @property
    def line_duration_ms(self) -> float:
        """Nominal line duration, derived from the decoder configuration."""
        config = self.config(sample_rate=48_000)
        return float(config.total_line_samples) * 1000.0 / 48_000


RECEIVE_MODES: tuple[ReceiveMode, ...] = (
    ReceiveMode("ScottieS1", "SCOTTIE_S1", ScottieS1Decoder, ScottieS1Config),
    ReceiveMode("ScottieS2", "SCOTTIE_S2", ScottieS1Decoder, ScottieS2Config),
    ReceiveMode("MartinM1", "MARTIN_M1", MartinM1Decoder, MartinM1Config),
    ReceiveMode("MartinM2", "MARTIN_M2", MartinM1Decoder, MartinM2Config),
    ReceiveMode("Robot36", "ROBOT_36", Robot36Decoder, Robot36Config),
)

BY_PUBLIC_NAME = {mode.public_name: mode for mode in RECEIVE_MODES}
BY_VIS_NAME = {mode.vis_name: mode for mode in RECEIVE_MODES}
DECODABLE_MODE_NAMES = tuple(mode.public_name for mode in RECEIVE_MODES)


def mode_for_name(name: str) -> ReceiveMode | None:
    """Resolve public, VIS-enum, spaced or underscored mode spellings."""
    compact = name.lower().replace(" ", "").replace("_", "")
    return next(
        (
            mode
            for mode in RECEIVE_MODES
            if compact
            in {
                mode.public_name.lower().replace("_", ""),
                mode.vis_name.lower().replace("_", ""),
            }
        ),
        None,
    )
