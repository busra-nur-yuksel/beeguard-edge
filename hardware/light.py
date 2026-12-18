"""Projector (Helios Opto HS 3827) on relay channel ``light``.

ON/OFF only: no dimming, PWM or strobe through the relay. Timing limits are
enforced by :class:`hardware.relay.RelayBoard`.
"""

from __future__ import annotations

from hardware.relay import RelayActuator, RelayBoard


class Projector(RelayActuator):
    def __init__(self, board: RelayBoard, channel: str = "light") -> None:
        super().__init__(board, channel)
