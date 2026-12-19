#!/usr/bin/env python3
"""
Tests of the correction for the inputs' delays (input_delays): no hardware needed.

  front ends     a board's front end from its revision: the resistor pad before v1.23, the filters from v1.23 on and
                 on boards whose serial doesn't say; a dummy board has no delays
  two-channel    on one board: the channels drawn apart by the difference of their inputs' delays (with "800 MHz
                 antialias" off, on, mixed), and the triggering channel left where it is
  chain          boards of both front ends: each channel later by the trigger board's triggering channel's delay less
                 its own, whichever board triggers
  oversampling   both boards of a pair get the first board's delay, of the input it has swapped in
  off            nothing moves when the correction is off, or for dummy boards
  controller     HardwareController takes each board's front end from its serial number

Usage (from the software directory):
    python test/test_input_delays.py
"""

import os
import sys

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTDIR)
import input_delays  # noqa: E402
from input_delays import line_offsets_ns, INPUT_DELAY_NS  # noqa: E402
from scope_state import ScopeState  # noqa: E402

results = []
D = INPUT_DELAY_NS


def check(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))


def near(a, b): return all(abs(x - y) < 1e-9 for x, y in zip(a, b)) and len(a) == len(b)


def make(fronts):
    s = ScopeState(len(fronts), 2)
    s.front_ends = list(fronts)
    s.noextboard = 0
    return s


def test_front_ends():
    f = input_delays.front_end
    ok = f((1, 10)) == "pad" and f((1, 22)) == "pad" and f((1, 23)) == "filters" and f((1, 24)) == "filters"
    ok &= f((1, 27)) == "filters" and f(None) == "filters" and f((2, 0)) == "filters"
    ok &= input_delays.input_delay_ns(None, 1, True) == 0.0
    ok &= abs(D["filters"][(1, False)] - D["filters"][(0, False)] + 0.30) < 1e-9  # (input 1 earlier, as measured)
    check("front ends", ok)


def test_two_channel():
    s = make(["filters"])
    s.dotwochannel[0] = True
    ok = near(line_offsets_ns(s), [0.0, 0.30])  # (input 1 0.30 ns earlier: drawn that much later)
    s.att = [True, True]
    ok &= near(line_offsets_ns(s), [0.0, 0.44 - 1.10 + 0.30])
    s.att = [False, True]
    ok &= near(line_offsets_ns(s), [0.0, -1.10 + 0.30])
    s.triggerchan[0] = 1  # (triggering on channel 1: that one stays)
    ok &= near(line_offsets_ns(s), [1.10 - 0.30, 0.0])
    s.dotwochannel[0] = False  # (single-channel: channel 0 triggers, whatever triggerchan says)
    ok &= near(line_offsets_ns(s)[:1], [0.0])
    check("two-channel", ok, f"{line_offsets_ns(s)}")


def test_chain():
    s = make(["filters", "pad", "pad"])  # (as the chain this was measured on: a v1.24 board, then two v1.10 boards)
    ok = near(line_offsets_ns(s)[::2], [0.0, 0.84, 0.84])
    s.att[2] = True  # (board 1, channel 0)
    ok &= near(line_offsets_ns(s)[::2], [0.0, 0.84 - 0.16, 0.84])
    s.noextboard = 1  # (board 1 triggers: its channel stays, the v1.24 board is drawn earlier)
    ok &= near(line_offsets_ns(s)[::2], [0.16 - 0.84, 0.0, 0.16])
    s.noextboard = -1  # (none self-triggering: board 0's channel 0 is the reference)
    ok &= near(line_offsets_ns(s)[::2], [0.0, 0.84 - 0.16, 0.84])
    check("chain", ok, f"{line_offsets_ns(s)}")


def test_oversampling():
    s = make(["filters", "pad"])
    s.dooversample = [True, True]  # (inputs swapped: channel 0 is input 1)
    off = line_offsets_ns(s)
    ok = near([off[0], off[2]], [0.0, 0.0])  # (the pair together, not the second board 0.54 ns later)
    s = make(["filters", "pad", "pad", "filters"])
    s.dooversample = [False, False, True, True]  # (a pair after a board of the other front end)
    ref, pair = D["filters"][(0, False)], D["pad"][(1, False)]
    off = line_offsets_ns(s)
    ok &= near(off[::2], [0.0, ref - D["pad"][(0, False)], ref - pair, ref - pair])
    check("oversampling", ok, f"{off}")


def test_off():
    s = make(["filters", "pad"])
    s.dotwochannel = [True, True]
    s.correct_input_delays = False
    ok = near(line_offsets_ns(s), [0.0] * 4)
    s.correct_input_delays = True
    s.front_ends = [None, None]
    ok &= near(line_offsets_ns(s), [0.0] * 4)
    check("off", ok)


def test_controller():
    from hardware_controller import HardwareController
    from usbs import UsbSocketAdapter

    class Board:
        def __init__(self, serial): self.serial = serial
    dummy = UsbSocketAdapter.__new__(UsbSocketAdapter)  # (a dummy board, without connecting)
    boards = [Board(b"FTA353O3_v1.24"), Board(b"FT9OSK9J_v1.10"), Board(b"FT1234AB"), dummy]
    s = ScopeState(len(boards), 2)
    HardwareController(boards, s)
    check("controller", s.front_ends == ["filters", "pad", "filters", None], f"{s.front_ends}")


if __name__ == "__main__":
    test_front_ends()
    test_two_channel()
    test_chain()
    test_oversampling()
    test_off()
    test_controller()
    print(f"{sum(results)} of {len(results)} passed")
    sys.exit(0 if all(results) else 1)
