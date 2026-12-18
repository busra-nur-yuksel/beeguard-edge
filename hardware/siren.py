"""12 V active siren on relay channel ``siren`` (single tone, ON/OFF only)."""

from __future__ import annotations

from hardware.relay import RelayActuator, RelayBoard


class Siren(RelayActuator):
    def __init__(self, board: RelayBoard, channel: str = "siren") -> None:
        super().__init__(board, channel)
