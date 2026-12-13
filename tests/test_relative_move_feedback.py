"""Tests for closed-loop RelativeMove on cameras without Set3DPos."""

import asyncio
import time

from reolink_onvif_proxy.config import load_config
from reolink_onvif_proxy.reolink_api import PtzPosition, ReolinkAPI


class SimulatedCamera(ReolinkAPI):
    """Pan/tilt motor with a start delay, coast after Stop, and a counter
    that may run either way, like the real cameras."""

    def __init__(self, right_increases: bool, rate: float = 400.0, coast: float = 6.0):
        super().__init__("sim", 80)
        self.sign = 1 if right_increases else -1
        self.rate = rate
        self.coast = coast
        self.pan = 1000.0
        self.tilt = 100.0
        self._moving: tuple[str, float, float] | None = None  # (op, started, start_value)

    def _value(self, axis: str) -> float:
        base = self.pan if axis == "pan" else self.tilt
        if self._moving is None:
            return base
        op, started, _ = self._moving
        if (op in ("Left", "Right")) != (axis == "pan"):
            return base
        dirn = self.sign if op in ("Right", "Down") else -self.sign
        return base + dirn * self.rate * (time.monotonic() - started)

    async def ptz_control(self, username, password, op, speed=25, channel=0):
        if op == "Stop" and self._moving is not None:
            op_was = self._moving[0]
            axis = "pan" if op_was in ("Left", "Right") else "tilt"
            dirn = self.sign if op_was in ("Right", "Down") else -self.sign
            value = self._value(axis) + dirn * self.coast
            if axis == "pan":
                self.pan = value
            else:
                self.tilt = value
            self._moving = None
        elif op != "Stop":
            self._moving = (op, time.monotonic(), 0.0)
        return True

    async def get_position(self, username, password, channel=0):
        return PtzPosition(pan=int(self._value("pan")), tilt=int(self._value("tilt")))


def run(coro):
    return asyncio.run(coro)


def test_pan_right_reaches_target_when_counter_decreases():
    cam = SimulatedCamera(right_increases=False)
    # 0.5 of a 400-unit view = 100 units
    run(cam.relative_move_feedback("u", "p", pan=0.5, tilt=0, pan_units=400, tilt_units=300))
    assert abs((1000 - cam.pan) - 100) <= 15
    assert cam._axis_direction["pan"] == -1


def test_pan_right_reaches_target_when_counter_increases():
    cam = SimulatedCamera(right_increases=True)
    run(cam.relative_move_feedback("u", "p", pan=0.5, tilt=0, pan_units=400, tilt_units=300))
    assert abs((cam.pan - 1000) - 100) <= 15
    assert cam._axis_direction["pan"] == 1


def test_tilt_down_and_left_combined():
    cam = SimulatedCamera(right_increases=True)
    run(cam.relative_move_feedback("u", "p", pan=-0.4, tilt=-0.4, pan_units=400, tilt_units=300))
    assert abs((1000 - cam.pan) - 80) <= 15
    assert abs((cam.tilt - 100) - 60) <= 15


def test_tiny_move_below_tolerance_is_skipped():
    cam = SimulatedCamera(right_increases=True)
    run(cam.relative_move_feedback("u", "p", pan=0.005, tilt=0, pan_units=400, tilt_units=300))
    assert cam.pan == 1000


class MinStepCamera(SimulatedCamera):
    """A camera whose every command travels at least `min_step` units, however
    short the pulse, like the RLC-823S1 (11 units) and RLC-823S2 (7 units) at
    speed 1 (issue #1)."""

    def __init__(self, min_step: float, rate: float = 60.0, coast: float = 2.0):
        super().__init__(right_increases=True, rate=rate, coast=coast)
        self.min_step = min_step
        self.commands = 0

    async def ptz_control(self, username, password, op, speed=25, channel=0):
        if op == "Stop" and self._moving is not None:
            op_was, started, _ = self._moving
            travelled = max(self.rate * (time.monotonic() - started) + self.coast, self.min_step)
            dirn = self.sign if op_was in ("Right", "Down") else -self.sign
            if op_was in ("Left", "Right"):
                self.pan += dirn * travelled
            else:
                self.tilt += dirn * travelled
            self._moving = None
            return True
        if op != "Stop":
            self.commands += 1
        return await super().ptz_control(username, password, op, speed, channel)

    def move(self, pan: float, min_step: float = 0.0) -> float:
        """Pan by `pan` of a 42-unit view (a zoomed-in 823); return the error."""
        self.pan = 1000.0
        self.commands = 0
        run(self.relative_move_feedback(
            "u", "p", pan=pan, tilt=0, pan_units=42, tilt_units=24, min_step=min_step
        ))
        return (self.pan - 1000) - pan * 42 / 2


SMALL_MOVES = (0.2, 0.3, 0.4, 0.5, 0.7)  # 4.2 to 14.7 units


def test_configured_min_step_skips_moves_within_half_a_step():
    cam = MinStepCamera(min_step=11)
    cam.move(0.2, min_step=11)  # 4.2 units: any command would land 6.8 off
    assert cam.commands == 0
    assert cam.pan == 1000


def test_configured_min_step_lands_within_half_a_step_without_oscillating():
    for step in (7, 11):
        for pan in SMALL_MOVES:
            cam = MinStepCamera(min_step=step)
            error = cam.move(pan, min_step=step)
            assert abs(error) <= step / 2 + 0.5, (step, pan, error)
            assert cam.commands <= 2, (step, pan, cam.commands)


def test_learned_min_step_stops_oscillating_across_the_target():
    for step in (7, 11):
        cam = MinStepCamera(min_step=step)
        cam.move(0.3)  # 6.3 units: the first move's corrections teach the step
        assert abs(cam._min_pulse["pan"] - step) <= 1.5
        for pan in SMALL_MOVES:
            error = cam.move(pan)
            assert abs(error) <= step / 2 + 0.5, (step, pan, error)
            assert cam.commands <= 1, (step, pan, cam.commands)


def test_unknown_min_step_still_ends_within_half_a_step():
    for step in (7, 11):
        for pan in SMALL_MOVES:
            cam = MinStepCamera(min_step=step)
            error = cam.move(pan)
            assert abs(error) <= step / 2 + 0.5, (step, pan, error)


def test_min_step_camera_still_reaches_large_targets():
    cam = MinStepCamera(min_step=11, rate=400.0, coast=6.0)
    cam.pan = 1000.0
    run(cam.relative_move_feedback("u", "p", pan=0.5, tilt=0, pan_units=400, tilt_units=300))
    assert abs((cam.pan - 1000) - 100) <= 15


def test_min_step_units_config(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text(
        "cameras:\n"
        "  - {name: a, host: h, listen_port: 8001, min_step_units: 11}\n"
        "  - {name: b, host: h, listen_port: 8002}\n"
    )
    a, b = load_config(path).cameras
    assert a.min_step_units == 11.0
    assert b.min_step_units == 0.0
