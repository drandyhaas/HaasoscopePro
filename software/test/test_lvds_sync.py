#!/usr/bin/env python3
"""
Tests of the multi-board LVDS sync handling (lvds_sync, HardwareController) with fake boards: no hardware needed.

  decode       the phase detector replies of firmware 33 (and before) decode to their ticks and counts
  compensate   a step of a board's c1 is undone on all clocks of the next board (and only there)
  chainreset   a PLL reset resets the boards after it too, switches each back to the clock of the board before, in
               order, undoes the steps of the board before it, and drops the LVDS trigger delay calibrations
  clockcheck   a board that lost the clock of the board before is left alone until the clock is there, then reset
               with the boards after it
  calibrate    the per-hop calibration: readings must be new (counts one up), two in a row agree, a trigger arriving
               close to the clock edge is caught on the other edge and measured again, and the boards' delays are the
               sums of the hops' (also for another trigger board, from the hops already measured)
  dither       each hop is measured with the phase detectors' clock (c3) at each of its positions: the average is
               within an eighth of a tick of the truth, a position where a phase detector caught its start at another
               edge is left out, and c3 goes back to where it belongs (also when a PLL reset stops the calibration)
  phase steps  a board's delay follows where its samples are and the trigger board's, once no sweep is going on: a
               whole bit of c1's steps or a step of c2 moves them, a step of c1 doesn't
  eye sweeps   where a board's samples are follows its eye: in the half bit where the sweep after a PLL reset finds it
               (a step either way the same); re-centering after the eye drifted leaves them where they were, also after
               a whole bit of steps by hand
  tot          the externally triggered boards get the trigger board's time over threshold

Usage (from the software directory):
    python test/test_lvds_sync.py
"""

import math
import os
import sys

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTDIR)
import lvds_sync  # noqa: E402
from scope_state import ScopeState  # noqa: E402
from hardware_controller import HardwareController  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))


C3_STEP_TICKS = lvds_sync.PLL_STEP_NS / lvds_sync.PD_TICK_NS  # a phase step of c3, in phase detector ticks


class FakeBoard:
    """Replies to the commands the way a board does, as far as the clocks and the phase detectors go."""

    def __init__(self, idx):
        self.idx = idx
        self.external = idx > 0  # running off the clock of the board before
        self.clkbad1 = idx == 0  # (board 0 gets no clock from before)
        self.sw = 0  # the PLL's clkswitch input: each switch command toggles it, and only its rising edge switches
        self.sent, self.pending = [], b""
        # per phase detector: the time it measures (ticks), its count, and which way a move of c3 later moves its
        # measurement: -1 for a round trip, +1 for a time to catch and echo; measured to the nearest half tick
        self.pd = {12: [0, 0, 0], 13: [0, 0, 0]}
        self.c3_moved = 0  # the steps of c3 (counter 5) less those of c1 (counter 3), which do_phase steps it with
        self.slip = {}  # {c3_moved: ticks}: where its phase detectors catch their start at another edge of c3

    def send(self, b):
        b = bytes(b)
        self.sent.append(b)
        if b[0] == 6:  # (a phase step: no reply)
            if b[1] == 0 and b[2] in (3, 5): self.c3_moved += (1 if b[3] else -1) * (1 if b[2] == 5 else -1)
            return
        reply = bytes(4)
        if b[0] == 2 and b[1] == 5:
            reply = bytes([1 - self.sw, 1 | 2 * self.external | 8 * self.clkbad1, 0, 0])  # (it starts with ~clkswitch)
        elif b[0] == 2 and b[1] in (12, 13):
            t, c, sign = self.pd[b[1]]
            t = math.floor(2 * (t + sign * self.c3_moved * C3_STEP_TICKS + self.slip.get(self.c3_moved, 0)) + 0.5) / 2
            v = int(t) | (int(t) & 3) << 12 | (c & 3) << 14
            if t != int(t): v = int(t + 0.5) | (int(t - 0.5) & 3) << 12 | (c & 3) << 14  # (the edges' counts differ)
            reply = bytes([v & 255, v >> 8, 0, 0])
        elif b[0] == 7:
            self.sw ^= 1
            if self.sw: self.external = not self.external
        elif b[0] == 5:
            self.external = False  # (a reset starts the PLL on the board's own oscillator)
            self.c3_moved = 0
        self.pending += reply

    def recv(self, n):
        r, self.pending = self.pending[:n], self.pending[n:]
        return r

    def steps(self, counter):
        """The net phase steps sent for a counter (0: all, 3: c1, 5: c3) since the list was cleared."""
        return sum(1 if b[3] else -1 for b in self.sent if b[0] == 6 and b[1] == 0 and b[2] == counter)


def make(n):
    state = ScopeState(n, 2)
    state.firmwareversion = [33] * n
    boards = [FakeBoard(i) for i in range(n)]
    hc = HardwareController(boards, state)
    hc.use_external_clock = [b > 0 for b in range(n)]
    return hc, state, boards


def test_decode():
    def enc(rising, falling, count): return bytes([rising & 255, (rising >> 8) | (falling & 3) << 4 | (count & 3) << 6, 0, 0])
    ok = all(lvds_sync.decode_phase_diff(enc(r, r + d, c), 33) == (r + d / 2, c)
             for r in (0, 1, 7, 255, 300, 4094) for d in (-1, 0, 1) for c in range(4) if r + d >= 0)
    ok &= lvds_sync.decode_phase_diff(enc(10, 12, 1), 33) is None  # (counts two apart: not a measurement)
    ok &= lvds_sync.decode_phase_diff(bytes([20, 21, 0, 0]), 32) == (20.5, None)
    check("decode", ok)


def test_compensate():
    hc, state, boards = make(3)
    for _ in range(3): hc.do_phase(0, 1, 1, 0, quiet=True)
    hc.do_phase(0, 0, 1, 0, quiet=True)  # (c0: no effect on the next board)
    hc.do_phase(1, 1, 0, 0, quiet=True)
    ok = boards[0].steps(3) == 3 and boards[1].steps(0) == -3 and boards[1].steps(3) == -1 and boards[2].steps(0) == 1
    ok &= state.clock_compensation == [0, -3, 1]
    check("compensate", ok, f"compensation {state.clock_compensation}")


def test_chainreset():
    hc, state, boards = make(3)
    for _ in range(2): hc.do_phase(0, 1, 1, 0, quiet=True)  # board 0's c1 two steps on, board 1 compensating
    state.lvds_calibration_sets = {0: {1: 3.0, 2: 6.0}}
    state.lvds_hops = {(0, 1): 3.0}
    for b in boards: b.sent = []
    hc.pllreset(1)
    order = [(b.idx, i) for b in boards for i, c in enumerate(b.sent) if c[0] == 5]
    ok = [b for b, _ in order] == [1, 2] and not any(c[0] == 5 for c in boards[0].sent)
    ok &= boards[1].external and boards[2].external and hc.use_external_clock[1:] == [True, True]
    ok &= state.clock_compensation[1] == -2 and boards[1].steps(0) == -2  # (undoing board 0's 2 steps again)
    ok &= state.clock_compensation[2] == 0 and state.plljustreset[1] == 0 and state.plljustreset[2] == 0
    ok &= state.lvds_calibration_sets == {} and state.lvds_hops == {}
    # board 2 switched only after board 1 was reset and switched
    t1 = next(i for i, c in enumerate(boards[1].sent) if c[0] == 7)
    ok &= t1 > 0
    check("chainreset", ok, f"resets {order}, compensation {state.clock_compensation}")


def test_clockcheck():
    hc, state, boards = make(3)
    ok = hc.check_clock_chain()
    boards[2].external, boards[2].clkbad1 = False, True  # its cable unplugged
    ok &= not hc.check_clock_chain() and hc.clock_lost[2] and not any(c[0] == 5 for c in boards[2].sent)
    ok &= not hc.check_clock_chain()  # (still waiting, no reset)
    boards[2].clkbad1 = False  # plugged in again
    ok &= not hc.check_clock_chain()
    ok &= any(c[0] == 5 for c in boards[2].sent) and boards[2].external and not any(c[0] == 5 for c in boards[1].sent)
    state.plljustreset = [-10] * 3
    ok &= hc.check_clock_chain()
    check("clockcheck", ok)


def run_calibration(hc, state, boards, B, pd_values, max_events=60):
    """Runs the calibration with trigger board B; pd_values(P, E, falling) gives (round trip, catch) ticks (with c3
    where it belongs)."""
    n = len(boards)
    state.doexttrig = [b != B for b in range(n)]
    ok, _ = hc.calibrate_lvds_delays()
    events = 0
    while state.lvds_calibration_active and events < max_events:
        E = state.doexttrigecho.index(True)
        P = lvds_sync.echo_partner(B, E)
        fwd = E > B
        rt, catch = pd_values(P, E, state.lvds_falling[E][0 if fwd else 1])
        sp, se = (12, 13) if fwd else (13, 12)
        boards[P].pd[sp] = [rt, boards[P].pd[sp][1] + 1, -1]
        boards[E].pd[se] = [catch, boards[E].pd[se][1] + 1, 1]
        hc._lvds_calibration_step([True] * n)
        events += 1
    return events


def test_calibrate():
    hc, state, boards = make(3)
    lvds_sync.CATCH_CONSTANT_NS = {True: 12.0, False: 12.0}
    # hop 0->1: arrives 5 ns after the edge (wait 7.5, catch (7.5+12)/2.5 = 7.8 ticks); hop 1->2 arrives 1 ns after it
    # (wait 11.5 on the rising edge; on the falling edge 5.25 + 6.25)
    waits = {(0, 1): (7.5, 7.5), (1, 2): (11.5, 5.25 + 6.25), (2, 1): (6.0, 6.0), (1, 0): (6.5, 6.5)}

    def pd(P, E, falling):
        w = waits[(P, E)][1 if falling else 0]
        return 20.0 + (1 if falling else 0), round((w + 12.0) / 2.5 * 2) / 2
    events = run_calibration(hc, state, boards, 0, pd)
    ok = not state.lvds_calibration_active and set(state.lvds_hops) == {(0, 1), (1, 2)}
    ok &= state.lvds_falling[1] == [False, False] and state.lvds_falling[2] == [True, False]
    h01, h12 = state.lvds_hops[(0, 1)], state.lvds_hops[(1, 2)]
    ok &= abs(state.lvdstrigdelay[1] - lvds_sync.board_delay([h01])) < 1e-9
    ok &= abs(state.lvdstrigdelay[2] - lvds_sync.board_delay([h01, h12])) < 1e-9
    # each hop: the first reading has no count to compare with, then two agreeing ones, and one with c3 at each of its
    # other positions; hop 1->2 again on the falling edge
    others = len(lvds_sync.PD_DITHER_STEPS) - 1
    ok &= events == (3 + others) + 3 + (3 + others)
    ok &= state.lvds_calibration_sets[0] == {1: state.lvdstrigdelay[1], 2: state.lvdstrigdelay[2]}
    ok &= hc.pd_clock_moves == {} and all(b.c3_moved == 0 for b in boards)
    check("calibrate", ok, f"{events} events, hops {state.lvds_hops}, delays {state.lvdstrigdelay}")

    # stale readings (count not moving on) don't count
    hc2, state2, boards2 = make(2)
    state2.doexttrig = [False, True]
    hc2.calibrate_lvds_delays()
    for _ in range(10):
        boards2[0].pd[12] = [20, 1, -1]
        boards2[1].pd[13] = [8, 1, 1]
        hc2._lvds_calibration_step([True, True])
    check("calibrate stale", state2.lvds_calibration_active and not state2.lvds_hops)

    # another trigger board: from the hops measured if they are all known, else calibrating
    state.doexttrig = [True, False, True]
    restored = hc.restore_lvds_calibration(1)
    check("calibrate restore missing", not restored)
    run_calibration(hc, state, boards, 1, pd)
    state.lvds_calibration_sets = {}
    state.doexttrig = [False, True, True]
    restored = hc.restore_lvds_calibration(0)
    ok = restored and abs(state.lvdstrigdelay[2] - lvds_sync.board_delay([h01, h12])) < 1e-9
    state.doexttrig = [True, True, False]
    ok &= not hc.restore_lvds_calibration(2)  # (needs hop 2->1, which neither calibration measured)
    check("calibrate restore from hops", ok)


def test_dither():
    """A hop measured with c3 at each of its positions: the phase detectors' half-tick steps averaged out."""
    worst_avg = worst_one = 0
    for i in range(24):
        hc, state, boards = make(2)
        rt, catch = 20.0 + i / 48, 7.6 + (i * 7 % 24) / 48  # (all over a half tick, independently)
        run_calibration(hc, state, boards, 0, lambda P, E, falling: (rt, catch))
        true = lvds_sync.hop_delay(rt, catch, True)
        one = lvds_sync.hop_delay(math.floor(2 * rt + 0.5) / 2, math.floor(2 * catch + 0.5) / 2, True)
        worst_avg = max(worst_avg, abs(state.lvds_hops[(0, 1)] - true))
        worst_one = max(worst_one, abs(one - true))
        if hc.pd_clock_moves or any(b.c3_moved for b in boards): worst_avg = 99
    # (a reading is up to a quarter of a tick off, a hop up to half a tick, 0.25 units; averaged over the positions,
    # evenly over a phase detector step, that over their number)
    check("dither", worst_avg <= 0.25 / len(lvds_sync.PD_DITHER_STEPS) + 1e-9 and worst_one > 0.2,
          f"worst error {worst_avg:.4f} units averaged, {worst_one:.4f} from the first position alone")

    # a phase detector catching its start at another edge of c3: that position is left out
    hc, state, boards = make(2)
    boards[0].slip = {-6: -1.0}
    run_calibration(hc, state, boards, 0, lambda P, E, falling: (20.2, 7.7))
    q = lambda t: math.floor(2 * t + 0.5) / 2
    moves = [m for m in lvds_sync.PD_DITHER_STEPS if m != -6]
    rt = sum(q(20.2 - m * C3_STEP_TICKS) for m in moves) / len(moves)
    catch = sum(q(7.7 + m * C3_STEP_TICKS) for m in moves) / len(moves)
    ok = abs(state.lvds_hops[(0, 1)] - lvds_sync.hop_delay(rt, catch, True)) < 1e-9 and hc.lvds_dither_dropped
    check("dither slip", ok, f"hop {state.lvds_hops[(0, 1)]:.4f}")

    # a calibration stopped (by a PLL reset) with c3 moved: moved back on the boards not reset
    hc, state, boards = make(3)
    state.doexttrig = [False, True, True]
    hc.calibrate_lvds_delays()
    for i in range(3):
        boards[0].pd[12] = [20.0, i, -1]
        boards[1].pd[13] = [7.8, i, 1]
        hc._lvds_calibration_step([True] * 3)
    ok = hc.pd_clock_moves == {0: -6, 1: -6} and boards[0].c3_moved == -6 and boards[1].c3_moved == -6
    hc.pllreset(1)
    ok &= not state.lvds_calibration_active and hc.pd_clock_moves == {} and boards[0].c3_moved == 0
    check("dither abort", ok, f"moves {hc.pd_clock_moves}, c3 {[b.c3_moved for b in boards]}")


def test_phase_steps():
    """A board's delay follows where its samples are and the trigger board's (once no sweep is going on): a whole bit
    of c1's steps, or a step of c2 (the ADC's clock), moves them; a step of c1 doesn't."""
    hc, state, boards = make(3)
    run_calibration(hc, state, boards, 0, lambda P, E, falling: (20.0, 7.8))
    d, saved = list(state.lvdstrigdelay), dict(state.lvds_calibration_sets[0])
    step = lvds_sync.PLL_STEP_NS / lvds_sync.UNIT_NS
    def near(b, steps): return abs(state.lvdstrigdelay[b] - (d[b] + steps * step)) < 1e-9
    for b in boards: b.sent = []
    for _ in range(12): hc.do_phase(1, 1, 1, 0, quiet=True)  # board 1 a bit (4 samples) later
    ok = near(1, 12) and near(2, 0)
    ok &= any(c[0] == 8 for c in boards[1].sent) and any(c[0] == 8 for c in boards[2].sent)  # (sent to the boards)
    hc.do_phase(0, 1, 0, 0, quiet=True)  # the trigger board's c1 a step earlier: its samples stay
    ok &= near(1, 12) and near(2, 0)
    hc.do_phase(0, 2, 1, 0, quiet=True)  # its ADC's clock a step later: the others a step earlier than it
    ok &= near(1, 11) and near(2, -1)
    state.plljustreset[2] = 3  # (a sweep's steps: the delays follow when it's done)
    hc.do_phase(2, 2, 1, 0, quiet=True)
    ok &= near(2, -1)
    state.plljustreset[2] = -10
    hc.refresh_lvds_delays()
    ok &= near(2, 0)
    ok &= state.lvds_calibration_sets[0] == saved  # (kept as if no board had steps)
    state.lvdstrigdelay = [0] * 3
    ok &= hc.restore_lvds_calibration(0) and near(1, 11)
    # about the same once calibrated again with the steps as they are: the round trip and the time to catch are longer
    # by the far board's steps less the near board's (the far board catches and echoes later), as much as averaging
    # c3's positions tells (each calibration within a 48th of a tick, per hop)
    def pd(P, E, falling):
        later = (state.phasecs[E][0][1] - state.phasecs[P][0][1]) * C3_STEP_TICKS
        return 20.0 + later, 7.8 + later
    run_calibration(hc, state, boards, 0, pd)
    ok &= all(abs(state.lvds_calibration_sets[0][b] - saved[b])
              <= 2 * 0.25 / len(lvds_sync.PD_DITHER_STEPS) * len(lvds_sync.hops(0, b)) + 1e-9
              for b in (1, 2))
    check("phase steps", ok, f"delays {d} -> {state.lvdstrigdelay}")


def test_eye_sweeps():
    """Where a board's samples are follows its eye: after a PLL reset, in the half bit where the sweep finds it (a step
    either way the same); re-centering after the eye drifted leaves them where they were, also after a whole bit of
    steps by hand (which moved them)."""
    hc, state, boards = make(2)
    state.lvds_calibration_sets = {0: {1: 10.0}}  # (board 0 triggers, with a calibration: not calibrated again)

    class Window:
        plot_manager = type("PlotManager", (), {"show_trigger_lines": lambda self: None})()
        def sync_depth_ui_from_state(self): pass

    eye = [0]  # where board 1's eye is, in steps of c1: no errors within 3 steps of it (and a bit, 12 steps, on)

    def sweep(after_reset):
        if after_reset:
            hc.pllreset(1, chain=False)
            boards[1].external = hc.use_external_clock[1] = True  # (back on the clock of the board before)
        else:
            hc.start_phase_sweep(1)
        for _ in range(100):
            if state.plljustreset[1] == -10: break
            off = (state.phasecs[1][0][1] - eye[0]) % 12
            bad = 100 if min(off, 12 - off) > 3 else 0
            hc.adjustclocks(1, bad, 0, 0, 0, 0, Window(), nbaddata=bad)
        return state.phasecs[1][0][1]

    step = lvds_sync.PLL_STEP_NS / lvds_sync.UNIT_NS
    def at(c1, samples):
        return (state.phasecs[1][0][1] == c1 and hc.board_data_steps(1) == samples
                and abs(state.lvdstrigdelay[1] - (10 + samples * step)) < 1e-9)
    for e in (3, 4, 5):  # (the eye nearest where the sweep starts: the half bit after the one around -1.5)
        eye[0] = e
        sweep(True)
        ok = at(e, 6) if e == 3 else ok and at(e, 6)
    eye[0] = 7  # warmer: the eye drifted 2 steps
    sweep(False)
    ok &= at(7, 6)
    hc.do_phase(1, 0, 1, 0, quiet=True); hc.do_phase(1, 1, 1, 0, quiet=True)  # a step by hand
    ok &= at(8, 6)
    for _ in range(11): hc.do_phase(1, 0, 1, 0, quiet=True); hc.do_phase(1, 1, 1, 0, quiet=True)  # a bit by hand
    ok &= at(19, 18)
    eye[0] = 20
    sweep(False)  # (re-centering in the eye it's in now)
    ok &= at(20, 18)
    hc.do_phase(1, 2, 1, 0, quiet=True)  # the ADC's clock a step later
    ok &= hc.board_data_steps(1) == 19
    for _ in range(7):  # c0, c1 and c2 together 7 steps later (as the oversampling calibration steps them): the eye too
        for out in (0, 1, 2): hc.do_phase(1, out, 1, 0, quiet=True)
    ok &= hc.board_data_steps(1) == 26
    eye[0] = 28
    sweep(False)  # (re-centering, the eye a step on)
    ok &= at(28, 26)
    for _ in range(7):
        for out in (0, 1, 2): hc.do_phase(1, out, 0, 0, quiet=True)
    ok &= at(21, 19)
    hc.do_phase(0, 1, 1, 0, quiet=True)  # the trigger board's c1 a step later: its samples stay
    ok &= hc.board_data_steps(0) == 0 and abs(state.lvdstrigdelay[1] - (10 + 19 * step)) < 1e-9
    for e, samples in ((-2, 0), (-3, 0), (-6, -6), (1, 0), (2, 6)):  # PLL resets (c2 back too): the eye elsewhere
        eye[0] = e
        sweep(True)
        ok &= at(e, samples)
    check("eye sweeps", ok, f"c1 {state.phasecs[1][0][1]}, samples {hc.board_data_steps(1)}, "
                            f"delay {state.lvdstrigdelay[1]:.4f}")


def test_tot():
    hc, state, boards = make(3)
    state.doexttrig = [True, False, True]
    state.triggertimethresh = [1, 7, 3]
    for b in boards: b.sent = []
    hc.trigger_settings_changed(1)
    tots = [[c[5] for c in b.sent if c[0] == 8] for b in boards]
    check("tot", tots == [[7], [7], [7]], f"{tots}")


if __name__ == "__main__":
    test_decode()
    test_compensate()
    test_chainreset()
    test_clockcheck()
    test_calibrate()
    test_dither()
    test_phase_steps()
    test_eye_sweeps()
    test_tot()
    print(f"{sum(results)} of {len(results)} passed")
    sys.exit(0 if all(results) else 1)
