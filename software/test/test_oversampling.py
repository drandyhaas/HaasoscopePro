#!/usr/bin/env python3
"""
Tests of oversampling (a pair of boards sampling the same input, the second half a sample after the first) and of the
placement of externally triggered boards, on synthetic data: no hardware and no display needed.

  autocal     the oversample alignment leaves a pair that is already aligned as it is, at the full rate; it doesn't
              start when downsampling (where it would set a wrong fine delay), and stops if the time base changes
  interleave  at the full rate the pair's samples alternate, half a full-rate sample apart, on the first board's
              time axis (with the board stabilizer's shift); when downsampling the trace is the pair's average, also
              when the second board's time axis is a part of a sample from the first's
  pairplace   the pair's second board is placed at the full rate exactly as before (the oversampling calibration
              sets it up so), and when downsampling to a part of a sample, not to whole samples as stored
  lvds        an externally triggered board is placed where its LVDS trigger delay and trigger time offset say, to
              half a sample, in both channel modes and at every downsample factor; at the full rate a single-channel
              board is placed exactly as before
  gain        the pair's gain match follows a signal the two boards share, also a fast one, but not their noise alone

Usage (from the software directory):
    python test/test_oversampling.py
"""

import inspect
import os
import sys
import types

import numpy as np

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOFTDIR)
from scope_state import ScopeState  # noqa: E402
from data_processor import DataProcessor, lvds_coarse_words  # noqa: E402
import calibration  # noqa: E402
from plot_manager import interleaved_trace  # noqa: E402

T = 1 / 3.2  # ns per sample at the full rate
NSAMP = 4000
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))


def pair_state(downsamplefactor=1):
    s = ScopeState(2, 2)
    s.dooversample = [True, True]
    s.doexttrig = [False, True]
    s.downsamplefactor = downsamplefactor
    return s


def stored(signal, D, phase, n=NSAMP):
    """A board's samples as stored (high resolution: the mean of D full-rate samples), sampling signal(t) at the
    full-rate times k*T + phase (ns)."""
    t = np.arange(n * D) * T + phase
    return signal(t).reshape(n, D).mean(axis=1)


def fake_window(s, y1, y2, step, vline, hline=0.0):
    xy = np.zeros((4, 2, len(y1)))
    for c in range(4): xy[c][0] = np.arange(len(y1)) * step
    xy[0][1], xy[2][1] = y1, y2
    lines = {'vline': types.SimpleNamespace(value=lambda: vline), 'hline': types.SimpleNamespace(value=lambda: hline)}
    return types.SimpleNamespace(state=s, xydata=xy, controller=None, ui=None,
                                 plot_manager=types.SimpleNamespace(otherlines=lines))


def test_autocal():
    # An aligned pair: the first board's fine delay (TAD, 1.13 ps a unit) is in its data, and the second board samples
    # half a full-rate sample after the first
    s = pair_state(1)
    s.tad = [100, 0]
    tad_ns = s.tad[0] * (T / 2) / 138.4
    step = T
    vline = 2000 * step
    edge = lambda t: np.clip((t - vline - 0.37 * T) / (4 * T), 0, 1) * 1000 - 500
    mw = fake_window(s, stored(edge, 1, tad_ns), stored(edge, 1, tad_ns + T / 2), step, vline)
    saved = calibration.do_meanrms_calibration
    calibration.do_meanrms_calibration = lambda *a, **k: None  # (the levels already match)
    try:
        col = calibration.AutocalibrationCollector(mw, 30, 0)
        for _ in range(40): col.collect_event_data()
        ts = np.mean(col.timeshifts)
        sample_offset = int(np.floor(ts / col.sample_spacing))
        tad = (ts - sample_offset * col.sample_spacing) * col.TAD_PER_HALF_SAMPLE
        check("autocal: an aligned pair stays as it is at the full rate", sample_offset == 0 and abs(tad - 100) < 1,
              f"trigger offset {sample_offset:+d}, fine delay {tad:.1f} (is 100)")

        # When downsampling it doesn't start (it took samples as stored for full-rate samples: on this pair it set
        # the fine delay to 16 at downsample factor 4, and to 240 with the trigger offset one off at 40)
        s4 = pair_state(4)
        mw4 = types.SimpleNamespace(state=s4)
        s4.triggerautocalibration[0] = True
        calibration.autocalibration(mw4, board=0)
        check("autocal: doesn't start when downsampling",
              getattr(mw4, 'autocalib_collector', None) is None and not s4.triggerautocalibration[0])

        # ... and stops if the time base is changed to one that downsamples while it runs
        col = calibration.AutocalibrationCollector(mw, 30, 0)
        col.collect_event_data()
        s.downsamplefactor = 2
        r = col.collect_event_data()
        check("autocal: stops when the time base changes to one that downsamples",
              r is None and bool(getattr(col, "failure", None)),
              str(getattr(col, "failure", None)))
    finally:
        calibration.do_meanrms_calibration = saved


def test_interleave():
    ok_full, ok_avg, detail = True, True, []
    for D in (1, 4, 40):
        s = pair_state(D)
        s.dointerleaved = [True, True]
        step = D / s.nsunits / s.samplerate
        f = 1 / (25 * D * T)  # 25 samples as stored a period
        sine = lambda t: np.sin(2 * np.pi * f * t)
        xy = np.zeros((4, 2, NSAMP))
        shift = 0.3 * step  # as if the board stabilizer shifted the pair's time axes this event
        for c in range(4): xy[c][0] = np.arange(NSAMP) * step - shift
        xy[0][1] = stored(sine, D, 0.0)
        xy[2][1] = stored(sine, D, T / 2)
        inter = np.zeros((4, 2, 2 * NSAMP))
        x, y = interleaved_trace(s, 0, xy, inter)
        # a stored sample stands for the middle of the D full-rate samples it averages; the time axis starts with
        # the first one's time (minus the stabilizer's shift)
        true_t = x + shift + (D - 1) / 2 * T
        amp = np.sin(np.pi * f * D * T) / (D * np.sin(np.pi * f * T)) if D > 1 else 1.0  # (the averaging)
        err = np.sqrt(np.mean((y[100:-100] - amp * sine(true_t[100:-100])) ** 2))
        if D > 1:
            # the second board placed a part of a sample (0.37 of one as stored) later: its time axis is that much
            # later, and its samples were taken that much later too
            xy[2][0] = xy[0][0] + 0.37 * step
            xy[2][1] = stored(sine, D, T / 2 + 0.37 * D * T)
            x2, y2 = interleaved_trace(s, 0, xy, inter)
            err = max(err, np.sqrt(np.mean((y2[100:-100] - amp * sine(true_t[100:-100])) ** 2)))
        if D == 1:
            good = (len(x) == 2 * NSAMP and np.allclose(x[0::2], xy[0][0]) and np.allclose(np.diff(x), T / 2)
                    and err < 1e-9)
            ok_full = ok_full and good
            detail.append(f"full rate: {len(x)} samples, {np.diff(x)[0] / T:.2f} full-rate samples apart, on the "
                          f"stabilized axis, error {err:.1e}")
        else:
            good = len(x) == NSAMP and err < 0.01
            ok_avg = ok_avg and good
            detail.append(f"downsample factor {D}: the average, error {err:.4f} of the amplitude")
    check("interleave: at the full rate the pair alternates on the first board's (stabilized) time axis", ok_full,
          detail[0])
    check("interleave: when downsampling the trace is the pair's average, at the right times (it was a staircase)",
          ok_avg, "; ".join(detail[1:]))


def old_ext_offset(s, b):
    """The external board part of DataProcessor._calculate_downsample_offset before these fixes (for comparison)."""
    factor = 2 if s.dotwochannel[b] else 1
    o = -int(s.toff[b] / s.downsamplefactor / factor)
    total = 8 * s.lvdstrigdelay[b] / s.downsamplefactor
    fw = 40 * factor * int(8 * s.lvdstrigdelay[b] / 40 / s.downsamplefactor / factor)
    return o - int((total - fw) / factor)


def placement(dp, b):
    """DataProcessor._calculate_downsample_offset for board b with the trigger in the first slot (it takes the LVDS
    bus too since #105)."""
    if len(inspect.signature(dp._calculate_downsample_offset).parameters) == 3:
        return dp._calculate_downsample_offset(0, 0, b)
    return dp._calculate_downsample_offset(0, b)


def test_lvds():
    worst, same_fullrate, detail = {}, True, []
    for two in (False, True):
        for D in (1, 2, 4, 40):
            s = pair_state(D)
            s.dotwochannel = [False, two]
            s.downsamplemerging_board = [1, 1]
            s.downsamplemergingcounter = [0, 0]
            dp = DataProcessor(s)
            per = (2 if two else 1) * D * T  # ns per sample as stored
            w = 0.0
            # measured delays come in quarter units, less the 6.4 units of the board offset (hardware_controller)
            for L in np.arange(0, 80.01, 0.25) - 6.4:
                for toff in (100, 37):
                    s.toff = [100, toff]
                    s.lvdstrigdelay = [0, 0.0]
                    s.doexttrig = [False, False]
                    base = placement(dp, 1)
                    s.doexttrig = [False, True]
                    s.lvdstrigdelay = [0, L]
                    moved = base - placement(dp, 1)  # by the software, in samples as stored
                    total = lvds_coarse_words(s, 1) * 40 * D * T + moved * per  # with the firmware's whole words
                    # what it should make up: the delay and the time offset (the measured delay is used to whole
                    # full-rate samples, as before)
                    want = (int(8 * L - 40 * D * lvds_coarse_words(s, 1)) + 40 * D * lvds_coarse_words(s, 1)
                            + toff) * T
                    w = max(w, abs(total - want) / per)
                    if not two and D == 1:
                        same_fullrate = same_fullrate and moved == -old_ext_offset(s, 1) + 0
            worst[(two, D)] = w
            detail.append(f"{'two' if two else 'one'}-channel x{D}: {w:.2f}")
    check("lvds: externally triggered boards are placed to half a sample (worst, in samples as stored)",
          all(w <= 0.5 + 1e-9 for w in worst.values()), ", ".join(detail))
    check("lvds: at the full rate a single-channel board is placed exactly as before", same_fullrate)


def test_pairplace():
    rng = np.random.default_rng(7)
    same, exact, worst_frac = True, True, 0.0
    for D, merging in ((1, 1), (2, 2), (4, 4), (8, 8), (20, 20), (40, 40), (80, 40)):
        s = pair_state(D)
        s.noextboard = 0
        s.downsamplemerging_board = [merging, merging]
        dp = DataProcessor(s)
        for _ in range(300):
            s.downsamplemergingcounter = [int(rng.integers(0, merging + 1)), int(rng.integers(0, merging + 1))]
            s.toff = [100, int(rng.integers(80, 120))]
            s.lvdstrigdelay = [0, float(rng.choice(np.arange(0, 80.01, 0.25) - 6.4))]
            st, ph = int(rng.integers(0, 20)), int(rng.integers(0, 4))
            whole0 = dp._calculate_downsample_offset(st, ph, 0)
            whole1 = dp._calculate_downsample_offset(st, ph, 1)
            frac = dp.place_fraction[1]
            # the trigger's place in each board's samples as stored, and where board 1 should go: that less its
            # trigger time offset and LVDS delay (to whole full-rate samples), with board 0's rounding taken out (and
            # all boards later by the trigger shift, in clocks of 40 samples)
            at = 4 * st + ph
            later = 40 * s.triggershift
            stored_b = [40 * ((c - 1) % merging) / merging + at / D for c in s.downsamplemergingcounter]
            lvds_rest = int(8 * s.lvdstrigdelay[1] - 40 * D * lvds_coarse_words(s, 1))
            want = stored_b[1] - (s.toff[1] + lvds_rest) / D + (np.floor(stored_b[0] + 0.5) - stored_b[0]) + later
            exact = exact and abs((whole1 - frac) - want) < 1e-9 and abs(frac) <= 0.5 + 1e-9
            worst_frac = max(worst_frac, abs(frac))
            if D == 1:  # as before: whole places, each rounded, and no part of a sample
                old = int(np.floor(stored_b[1] + 0.5) + later - np.floor((s.toff[1] + lvds_rest) / D + 0.5))
                same = same and whole1 == old and frac == 0 and whole0 == int(np.floor(stored_b[0] + 0.5)) + later
    check("pairplace: at the full rate the pair's second board is placed exactly as before", same)
    check("pairplace: when downsampling it is placed to a part of a sample (its time axis takes the rest)", exact,
          f"largest part of a sample {worst_frac:.3f}")


def test_gain():
    rng = np.random.default_rng(4)
    detail, ok = [], True
    for name, D, f_ghz, amp, gain2, noise1, noise2, want in (
            ("noise alone", 1, 0.0, 0.0, 1.0, 0.03, 0.02, 1.0),
            ("noise alone, downsampling", 8, 0.0, 0.0, 1.0, 0.03, 0.02, 1.0),
            ("100 MHz sine", 1, 0.1, 1.0, 0.9, 0.03, 0.02, 1 / 0.9),
            ("1 GHz sine", 1, 1.0, 1.0, 0.9, 0.03, 0.02, 1 / 0.9),
            ("sine, downsampling", 8, 0.005, 1.0, 0.9, 0.03, 0.02, 1 / 0.9)):
        s = pair_state(D)
        s.max_x, s.min_x, s.downsamplezoom = NSAMP * D * T, 0, 1
        step = D * T
        for _ in range(150):
            ph = rng.uniform(0, 1e3)
            sig = lambda t: amp * np.sin(2 * np.pi * f_ghz * (t + ph))
            y1 = stored(sig, D, 0.0, 1000) + rng.normal(0, noise1, 1000)
            y2 = (stored(sig, D, T / 2, 1000) * gain2 + rng.normal(0, noise2, 1000) + s.extrigboardmeancorrection[0])
            y2 *= s.extrigboardstdcorrection[0]  # (as DataProcessor applies them to the second board's samples)
            calibration.do_meanrms_calibration(fake_window(s, y1, y2, step, 500 * step))
        g = s.extrigboardstdcorrection[0]
        good = abs(g - want) < 0.03 * want
        ok = ok and good
        detail.append(f"{name}: {g:.3f} (should be {want:.3f})")
    check("gain: the gain match follows a shared signal, not the noise", ok, "; ".join(detail))


if __name__ == "__main__":
    for t in (test_autocal, test_interleave, test_lvds, test_pairplace, test_gain):
        t()
    print(f"{sum(results)}/{len(results)} checks pass")
    sys.exit(0 if all(results) else 1)
