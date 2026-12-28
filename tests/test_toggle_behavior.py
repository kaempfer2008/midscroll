#!/usr/bin/env python3
"""Behavior checks for toggle mode's optional hold threshold."""

import importlib.util
import pathlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch


def load_midscroll():
    codes = {
        name: value
        for value, name in enumerate(
            (
                "ABS_MT_POSITION_X", "ABS_X", "BTN_JOYSTICK", "BTN_MIDDLE",
                "BTN_MOUSE", "EV_ABS", "EV_KEY", "EV_REL", "EV_SYN",
                "KEY_A", "KEY_ENTER", "KEY_SPACE", "KEY_Z", "REL_HWHEEL",
                "REL_HWHEEL_HI_RES", "REL_WHEEL", "REL_WHEEL_HI_RES",
                "REL_X", "REL_Y", "SYN_DROPPED",
            ),
            start=1,
        )
    }
    fake_evdev = types.ModuleType("evdev")
    fake_evdev.InputDevice = object
    fake_evdev.UInput = object
    fake_evdev.ecodes = SimpleNamespace(**codes)
    fake_evdev.list_devices = lambda: []
    sys.modules["evdev"] = fake_evdev

    path = pathlib.Path(__file__).parents[1] / "midscroll.py"
    spec = importlib.util.spec_from_file_location("midscroll_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeUInput:
    def __init__(self):
        self.events = []

    def write(self, event_type, code, value):
        self.events.append(("write", event_type, code, value))

    def syn(self):
        self.events.append(("syn",))


class ToggleBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.midscroll = load_midscroll()

    def event(self, value):
        return SimpleNamespace(code=self.midscroll.e.BTN_MIDDLE, value=value)

    def run_press(self, threshold, press_time, release_time):
        m = self.midscroll
        m.TOGGLE_HOLD_MS = threshold
        ui = FakeUInput()
        state = m.State(ui)
        focus = SimpleNamespace(blocked=False)
        notifier = SimpleNamespace()
        with patch.object(
            m.time, "monotonic", side_effect=(press_time, release_time)
        ), patch.object(m, "_pointer_pos", return_value=(100, 200)):
            m._toggle_key(self.event(1), state, ui, focus, notifier)
            m._toggle_key(self.event(0), state, ui, focus, notifier)
        return state, ui

    def test_quick_middle_click_is_replayed_natively(self):
        m = self.midscroll
        state, ui = self.run_press(180, 10.0, 10.1)
        self.assertFalse(state.toggled)
        self.assertEqual(
            ui.events,
            [
                ("write", m.e.EV_KEY, m.e.BTN_MIDDLE, 1),
                ("syn",),
                ("write", m.e.EV_KEY, m.e.BTN_MIDDLE, 0),
                ("syn",),
            ],
        )

    def test_long_middle_press_starts_toggle_scroll(self):
        state, ui = self.run_press(180, 20.0, 20.25)
        self.assertTrue(state.toggled)
        self.assertEqual(ui.events, [])

    def test_zero_threshold_retains_click_to_toggle(self):
        state, ui = self.run_press(0, 30.0, 30.0)
        self.assertTrue(state.toggled)
        self.assertEqual(ui.events, [])

    def test_begin_toggle_records_anchor(self):
        m = self.midscroll
        state = m.State(FakeUInput())
        with patch.object(m, "_pointer_pos", return_value=(321, 654)):
            state.begin_toggle()
        self.assertEqual(state.anchor, (321, 654))

    def test_snap_cursor_uses_recorded_anchor(self):
        m = self.midscroll
        ui = FakeUInput()
        # The recorded anchor is (100, 200); the live position read would
        # return a different (stale) value. The snap must target
        # anchor + offset, not live + offset.
        with patch.object(m, "_pointer_pos", return_value=(999, 999)):
            m._snap_cursor(ui, SimpleNamespace(), 10, 20, anchor=(100, 200))
        # First closed-loop step moves halfway from the (stale) live
        # position toward (110, 220): ex = 110-999 = -889 -> sx = -444,
        # ey = 220-999 = -779 -> sy = -389.
        self.assertIn(("write", m.e.EV_REL, m.e.REL_X, -444), ui.events)
        self.assertIn(("write", m.e.EV_REL, m.e.REL_Y, -389), ui.events)


    # DP-2 (portrait, 0,0 1080x1920) + DP-1 (landscape, 1080,720
    # 2134x1200), as (x0, y0, x1, y1) with x1/y1 exclusive.
    RECTS = [(0, 0, 1080, 1920), (1080, 720, 3214, 1920)]

    def test_accumulate_clamps_to_monitor_union(self):
        m = self.midscroll
        state = m.State(FakeUInput())
        state.anchor = (100, 200)
        m._reported_rects = self.RECTS
        try:
            # Right from the portrait monitor: y=200 is only on DP-2, so
            # the ghost stops at DP-2's right wall, not the bounding box.
            m._accumulate(state, SimpleNamespace(code=m.e.REL_X, value=10000))
            self.assertEqual(state.dx, 1080 - 1 - 100)
            # Down: stops at the bottom wall.
            m._accumulate(state, SimpleNamespace(code=m.e.REL_Y, value=10000))
            self.assertEqual(state.dy, 1920 - 1 - 200)
            # From the landscape monitor, up: stops at DP-1's top wall
            # (the notch above it is not part of any monitor).
            state.anchor = (2000, 1000)
            state.dx = state.dy = 0.0
            m._accumulate(state, SimpleNamespace(code=m.e.REL_Y, value=-10000))
            self.assertEqual(state.dy, 720 - 1000)
            # Right: stops at DP-1's right wall.
            m._accumulate(state, SimpleNamespace(code=m.e.REL_X, value=10000))
            self.assertEqual(state.dx, 3214 - 1 - 2000)
        finally:
            m._reported_rects = None

    def test_accumulate_crosses_where_monitors_touch(self):
        m = self.midscroll
        state = m.State(FakeUInput())
        state.anchor = (1000, 1000)  # on DP-2, near the shared edge
        m._reported_rects = self.RECTS
        try:
            m._accumulate(state, SimpleNamespace(code=m.e.REL_X, value=500))
        finally:
            m._reported_rects = None
        # x=1500 is on DP-1 (y=1000 is in both monitors' y ranges), so
        # the ghost crosses the shared edge freely.
        self.assertEqual(state.dx, 500)

    def test_accumulate_uses_reported_anchor_when_state_has_none(self):
        m = self.midscroll
        state = m.State(FakeUInput())
        state.anchor = None  # kdotool failed as root
        m._reported_anchor = (100, 200)
        m._reported_rects = self.RECTS
        try:
            m._accumulate(state, SimpleNamespace(code=m.e.REL_X, value=10000))
        finally:
            m._reported_anchor = None
            m._reported_rects = None
        self.assertEqual(state.dx, 1080 - 1 - 100)

    def test_accumulate_without_rects_keeps_square_cap_only(self):
        m = self.midscroll
        state = m.State(FakeUInput())
        state.anchor = (100, 200)
        m._reported_rects = None
        m._accumulate(state, SimpleNamespace(code=m.e.REL_X, value=5000))
        self.assertEqual(state.dx, 5000.0)  # no layout known: only MAX_DRAG_PX


if __name__ == "__main__":
    unittest.main()
