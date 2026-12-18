#!/usr/bin/env python3
"""
Tests of the trigger stabilizers on synthetic traces: no hardware and no display needed.

  single      a self-triggering board's edge is drawn exactly on the trigger line, event after event
  noedge      an event without an edge near the line (e.g. one the Auto mode forced) is drawn unshifted
  extboards   a board triggered by another one gets the trigger board's shift for the same event, also after events
              without an edge, so the two never drift apart
  mixed       the same with one board in two-channel mode and the other in single-channel mode (either way round)
  falling     a falling edge is aligned where the firmware fires it (triggerlevel - triggerdelta), also when it is slow
  units       the largest shift is distcorrtol * downsamplefactor ns whatever the display's time units
  disable     turning the stabilizer off puts the time axis back
  pulse       the pulse stabilizer aligns on the middle of a noisy edge, the same from event to event
  lvdsfraction an externally triggered board's LVDS trigger delay is drawn to a part of a sample: the samples move
              by whole places and its time axis by the rest, stabilizer or not (not for an oversampling pair)
  placement   a board triggered by another draws an edge where the trigger board does, whatever the trigger's place in
              a time slot, in any mix of single- and two-channel mode, with and without downsampling
  scpi        the trigger phase sent to SCPI clients is the shift the samples are drawn with

Usage (from the software directory):
    python test/test_trigger_stabilizer.py
"""

import os
import struct
import sys

import numpy as np

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTDIR)
from scope_state import ScopeState  # noqa: E402
from data_processor import DataProcessor, pulse_stabilizer_level, trigger_threshold  # noqa: E402

NSAMP = 4000
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))


class Scope:
    """Two boards' worth of state and traces, as the software keeps them, and the board stabilizer."""

    def __init__(self, two=(False, False), ext=(False, True), nsunits=1, downsamplefactor=1):
        s = self.s = ScopeState(2, 2)
        s.expect_samples, s.triggerpos = 100, 50
        s.downsamplefactor, s.nsunits = downsamplefactor, nsunits
        s.dotwochannel, s.doexttrig = list(two), list(ext)
        s.noextboard = 0 if not ext[0] else (1 if not ext[1] else -1)
        self.step = downsamplefactor / nsunits / s.samplerate  # time axis units per sample (as main_window sets it)
        s.min_x, s.max_x = 0, NSAMP * self.step
        self.xy = np.zeros((4, 2, NSAMP))
        for c in range(4): self.xy[c][0] = np.arange(NSAMP) * self.step  # the plain time axis
        self.dp = DataProcessor(s)

    def scale(self, b):  # time per unit of a board's axis (a two-channel board's axis is drawn doubled)
        return 2 if self.s.dotwochannel[b] else 1

    def line(self, b):  # the trigger line, in board b's axis units
        return (20 if self.s.dotwochannel[b] else 40) * (self.s.triggerpos + 1.0) * self.step

    def set_edge(self, b, t, slope=400.0, falling=False, level=None):
        """An edge on board b's trigger channel, through level (default: where the firmware fires) t after the trigger
        line (t in the display's time units, None: no edge), with slope in trace units per display time unit."""
        y = self.xy[2 * b][1]
        if t is None:
            y[:] = 0.0
            return
        thr = trigger_threshold(self.s, b) if level is None else level
        tt = np.arange(NSAMP) * self.step * self.scale(b) - self.line(b) * self.scale(b)  # sample times after the line
        y[:] = np.clip(thr + slope * self.s.yscale * (tt - t) * (-1 if falling else 1), -30000 * self.s.yscale,
                       30000 * self.s.yscale)

    def stabilize(self):
        for b in sorted(range(2), key=lambda b: b != self.s.noextboard):  # the self-triggering board first
            self.dp._apply_board_stabilizer(b, self.xy)

    def drawn(self, b, level=None):
        """Where board b's edge crosses level as drawn, after the trigger line, in the display's time units."""
        x, y = self.xy[2 * b][0], self.xy[2 * b][1]
        thr = trigger_threshold(self.s, b) if level is None else level
        k = np.where((y[:-1] - thr) * (y[1:] - thr) <= 0)[0]
        if not len(k): return None
        k = k[0]
        xc = x[k] + (thr - y[k]) / (y[k + 1] - y[k]) * (x[k + 1] - x[k])
        return (xc - self.line(b)) * self.scale(b)

    def axis_plain(self, b):
        return np.allclose(self.xy[2 * b][0], np.arange(NSAMP) * self.step, rtol=0, atol=1e-9)


def test_single():
    sc = Scope(ext=(False, False))
    rng = np.random.default_rng(1)
    worst = 0.0
    for _ in range(50):
        sc.set_edge(0, rng.uniform(-2, 2) * sc.step)
        sc.stabilize()
        worst = max(worst, abs(sc.drawn(0)))
    check("single: the edge is drawn on the line", worst < 1e-6 * sc.step, f"worst {worst / sc.step:.2g} samples")


def test_noedge():
    sc = Scope(ext=(False, False))
    sc.set_edge(0, 1.5 * sc.step); sc.stabilize()
    sc.set_edge(0, None); sc.stabilize()
    check("noedge: an event without an edge is drawn unshifted", sc.axis_plain(0) and sc.s.distcorr[0] is None)


def test_extboards(two=(False, False), name="extboards"):
    sc = Scope(two=two)
    rng = np.random.default_rng(2)
    worst = 0.0
    events = [rng.uniform(-2, 2) * sc.step for _ in range(10)] + [None, None, 1.0 * sc.step, None, -1.5 * sc.step,
                                                                  12 * sc.step]  # (the last beyond the largest shift)
    for t in events:
        for b in (0, 1): sc.set_edge(b, t)  # the same signal on both boards
        sc.stabilize()
        if t is None:
            ok = sc.axis_plain(0) and sc.axis_plain(1)
        else:
            d0, d1 = sc.drawn(0), sc.drawn(1)
            ok = d0 is not None and d1 is not None
            if ok: worst = max(worst, abs(d0 - d1))
        if not ok: break
    check(f"{name}: both boards draw the edge at the same time, event after event", ok and worst < 1e-6 * sc.step,
          f"worst difference {worst / sc.step:.2g} samples")


def test_mixed():
    test_extboards(two=(True, False), name="mixed (two-channel trigger board)")
    test_extboards(two=(False, True), name="mixed (two-channel external board)")


def test_falling():
    worst = 0.0
    for slope in (4000.0, 400.0, 40.0):
        sc = Scope(ext=(False, False))
        sc.s.fallingedge = [True, True]
        for t in (-1.0, 0.5, 2.0):
            sc.set_edge(0, t * sc.step, slope=slope, falling=True)
            sc.stabilize()
            d = sc.drawn(0)
            worst = max(worst, abs(d) if d is not None else 1e9)
    lower = ((sc.s.triggerlevel + 1 - sc.s.triggerdelta[0] - 128) * 16 + 8) * 16 * sc.s.yscale
    check("falling: the firmware's threshold is level - delta",
          abs(trigger_threshold(sc.s, 0) - lower) < 1e-9 * sc.s.yscale)
    check("falling: the edge is drawn on the line, fast or slow", worst < 1e-6 * sc.step,
          f"worst {worst / sc.step:.2g} samples")


def test_units():
    ok = True
    for nsunits in (1, 1000):
        sc = Scope(ext=(False, False), nsunits=nsunits)
        sc.set_edge(0, 2 * sc.step); sc.stabilize()
        near = abs(sc.drawn(0)) < 1e-6 * sc.step
        sc.set_edge(0, 12 * sc.step); sc.stabilize()  # 12 samples: 3.75 ns, beyond distcorrtol (3) ns
        far = sc.axis_plain(0)
        ok = ok and near and far
    check("units: a shift of 2 samples is applied and one of 12 isn't, in ns and in us", ok)


def test_disable():
    sc = Scope(ext=(False, False))
    sc.set_edge(0, 1.5 * sc.step); sc.stabilize()
    shifted = not sc.axis_plain(0)
    sc.s.trig_stabilizer_enabled = False
    sc.stabilize()
    check("disable: turning the stabilizer off puts the time axis back", shifted and sc.axis_plain(0))


def test_pulse():
    rng = np.random.default_rng(3)
    x = np.arange(600.0)
    clean = np.clip((x - 300) * 10, -500, 500)  # from -500 to 500 over 100 samples, with its middle (0) at 300
    delta = 2 * 256 * 0.25
    levels = [pulse_stabilizer_level(clean + rng.normal(0, 5, x.size), 300, delta) for _ in range(200)]
    check("pulse: the level is the middle of a noisy edge", abs(np.mean(levels)) < 15 and np.std(levels) < 10,
          f"mean {np.mean(levels):.1f}, std {np.std(levels):.1f} (edge from -500 to 500)")


def test_lvds_fraction():
    """An externally triggered board's LVDS trigger delay is made up to a part of a sample: whole places for its
    samples, and the rest on its time axis, stabilizer or not; not for an oversampling pair, interleaved as it is."""
    from data_processor import lvds_coarse_words
    ok, detail = True, ""
    for two, ds in ((False, 1), (True, 1), (False, 2)):
        for d in (0.30, 0.33, 0.36, 5.07, -0.2):
            for stab in (False, True):
                sc = Scope(two=(False, two), downsamplefactor=ds)
                s = sc.s
                s.trig_stabilizer_enabled = stab
                s.lvdstrigdelay[1], s.toff[1] = 0, 0
                base = sc.dp._calculate_downsample_offset(0, 0, 1)  # (no delay)
                base_frac = sc.dp.place_fraction[1]
                s.lvdstrigdelay[1], s.toff[1] = d, 3
                new = sc.dp._calculate_downsample_offset(0, 0, 1)
                frac = sc.dp.place_fraction[1]
                whole = (base - base_frac) - (new - frac)  # (how much less far back it is placed, all told)
                frac = frac - base_frac
                factor = 2 if two else 1
                want = (3 + 8 * d - 40 * ds * lvds_coarse_words(s, 1)) / ds / factor  # samples as stored
                for b in (0, 1): sc.set_edge(b, 0.4 * sc.step if stab else None)
                sc.stabilize()
                stabilizer = s.distcorr[0] / sc.scale(1) if s.distcorr[0] is not None else 0.0
                axis_ok = np.allclose(sc.xy[2][0], np.arange(NSAMP) * sc.step + sc.dp.place_fraction[1] * sc.step - stabilizer,
                                      rtol=0, atol=1e-9)
                good = abs(whole - want) < 1e-9 and abs(frac) <= 1 and axis_ok and (not stab or s.distcorr[0])
                if not good:
                    ok, detail = False, f"two {two} ds {ds} delay {d} stabilizer {stab}: whole {whole}, part {frac}, want {want}"
    sc = Scope()
    s = sc.s
    s.dooversample = [True, True]
    s.lvdstrigdelay[1] = 0.33
    sc.dp._calculate_downsample_offset(0, 0, 1)
    s.trig_stabilizer_enabled = False
    sc.stabilize()
    ok &= sc.dp.place_fraction[1] == 0 and sc.axis_plain(1)
    check("lvdsfraction: an external board's LVDS delay is drawn to a part of a sample", ok, detail)


def test_placement():
    """A board triggered by another one draws an edge where the trigger board does, whatever the trigger's place within
    a time slot, with either board in single- or two-channel mode (whose samples are TWO_CHANNEL_DELAY later), the
    trigger on either channel, with and without downsampling."""
    from data_processor import TWO_CHANNEL_DELAY as D
    worst, bad = 0.0, ""
    for two in ((False, True), (True, False), (False, False), (True, True)):
        for ds in (1, 2, 4):
            for chan in ((0, 1) if two[0] else (0,)):
                sc = Scope(two=two, downsamplefactor=ds)
                s = sc.s
                s.toff = [0, 0]
                s.downsamplemerging_board, s.downsamplemergingcounter = [1, 1], [0, 0]
                # where the trigger board fired: a single-channel one at any sample of the window, a two-channel one
                # at a sample of its trigger channel (buses 0 and 2, or 1 and 3), in the time slot and bus it says
                fired = ([(P // 4, P % 4, P) for P in range(80)] if not two[0] else
                         [(k // 2, 2 * (k % 2) + chan, 2 * k + D) for k in range(40)])
                for slot, bus, at in fired:
                    for u in (0.1, 0.5, 0.9):
                        scale = [(2 if t else 1) * ds for t in two]  # samples at the full rate per sample as stored
                        te = at - u * scale[0]  # (the edge crossed between the trigger board's sample before and that)
                        offs = [sc.dp._calculate_downsample_offset(slot, bus, b) for b in (0, 1)]
                        for b in (0, 1):
                            per_clock = 20 if two[b] else 40
                            K = int(s.triggerpos) + 1 + s.triggershift
                            q = np.arange(NSAMP)
                            # each place's time at the full rate
                            tau = (q + offs[b] - K * per_clock) * scale[b] + (D if two[b] else 0)
                            thr = trigger_threshold(s, b)
                            sc.xy[2 * b][1] = np.clip(thr + 300 * s.yscale * (tau - te), -30000 * s.yscale,
                                                      30000 * s.yscale)
                            sc.xy[2 * b][0] = np.arange(NSAMP) * sc.step
                        s.totdistcorr = [0, 0]
                        sc.stabilize()
                        d0, d1 = sc.drawn(0), sc.drawn(1)
                        if d0 is None or d1 is None:
                            bad = f"{two} ds {ds} at {at}: no edge"; worst = 99; continue
                        if abs(d1 - d0) > worst:
                            worst = abs(d1 - d0)
                            bad = (f"two-channel {two} ds {ds} trigger channel {chan} at {at} u {u}: "
                                   f"{(d1 - d0) / sc.step * ds:+.3f} samples at the full rate")
    check("placement: a board triggered by another draws the edge where it does, any channel modes and trigger place",
          worst < 1e-6, f"worst: {bad}" if worst >= 1e-6 else "")


def test_scpi():
    from SCPIsocket import DataSocket

    class Hspro: pass

    ok, detail = True, []
    for two in (False, True):
        sc = Scope(two=(two, False))
        for b in (0, 1): sc.set_edge(b, 1.25 * sc.step)
        sc.stabilize()
        sc.s.extra_trig_correction = 0.1 * sc.step  # as if the extra stabilizer shifted the drawn traces a bit more
        hspro = Hspro(); hspro.state, hspro.xydata = sc.s, sc.xy
        sock = DataSocket.__new__(DataSocket); sock.hspro = hspro
        for b in (0, 1):
            res = sock.data_channel(2 * b)
            trigphase = struct.unpack('f', res[1 + 8 + 4 + 4:1 + 8 + 4 + 4 + 4])[0]  # fs
            # the first sample's time as drawn, after the extra stabilizer, relative to where it would be unshifted
            expect = (sc.xy[2 * b][0][0] * sc.scale(b) - sc.s.extra_trig_correction) * 1e6 * sc.s.nsunits
            good = abs(trigphase - expect) < 1e-3 * abs(expect) + 1
            ok = ok and good
            detail.append(f"{'two' if two else 'one'}-channel trigger board, board {b}: {trigphase:.0f} fs "
                          f"(drawn {expect:.0f})")
    check("scpi: the trigger phase is the shift the samples are drawn with", ok, "; ".join(detail))


if __name__ == "__main__":
    for t in (test_single, test_noedge, test_extboards, test_mixed, test_falling, test_units, test_disable,
              test_pulse, test_lvds_fraction, test_placement, test_scpi):
        t()
    print(f"{sum(results)}/{len(results)} checks pass")
    sys.exit(0 if all(results) else 1)
