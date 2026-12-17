#!/usr/bin/env python3
"""
Offline tests of the waveform measurements in data_processor.py, on synthetic waveforms (no hardware, no Qt).

Usage (from the software directory):  python test/test_measurements.py   (or: python -m pytest test/test_measurements.py)
"""

import os
import sys

import numpy as np
from scipy.special import ndtr

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data_processor import DataProcessor, find_fundamental_frequency_scipy
from scope_state import ScopeState

FS = 3.2e9  # samples/s
N = 4000    # a default event: 100 x 40 samples
rng = np.random.default_rng(12345)


def sine(f, amp=1.0, dc=0.0, noise=0.0, n=N, phase=None):
    t = np.arange(n) / FS
    if phase is None: phase = rng.uniform(0, 2 * np.pi)
    return dc + amp * np.sin(2 * np.pi * f * t + phase) + noise * rng.standard_normal(n)


def square(f, duty=0.5, noise=0.0, n=N):
    t = np.arange(n) / FS
    y = np.where((t * f + rng.uniform(0, 1)) % 1.0 < duty, 1.0, -1.0)
    y = np.convolve(y, np.ones(4) / 4, mode="same")  # finite edges
    return y + noise * rng.standard_normal(n)


def measure(y, **state):
    s = ScopeState(1, 2)
    for k, v in state.items(): setattr(s, k, v)
    x = np.arange(len(y)) / FS * 1e9  # ns (state.nsunits is 1)
    vline = x[len(x) // 2]
    return DataProcessor(s).calculate_measurements(x, y, vline, channel_index=0)[0]


def test_frequency_between_bins():
    # The FFT bins are 0.8 MHz apart here; these used to read 9.6, 1.6 and 24.8 MHz
    for f in (10e6, 2e6, 25e6, 123.456e6, 1.234e9):
        assert abs(find_fundamental_frequency_scipy(sine(f), FS) / f - 1) < 1e-4, f


def test_frequency_dc_noise_few_periods_and_pulses():
    assert abs(find_fundamental_frequency_scipy(sine(10e6, dc=3.0), FS) / 10e6 - 1) < 1e-4
    assert abs(find_fundamental_frequency_scipy(sine(10e6, noise=0.5), FS) / 10e6 - 1) < 3e-3
    for f in (0.8e6, 1.2e6, 1.5e6):  # 1, 1.5 and 1.9 periods in the record
        assert abs(find_fundamental_frequency_scipy(sine(f), FS) / f - 1) < 1e-3, f
    assert abs(find_fundamental_frequency_scipy(square(10e6), FS) / 10e6 - 1) < 1e-3
    assert abs(find_fundamental_frequency_scipy(square(3.3e6, duty=0.05), FS) / 3.3e6 - 1) < 1e-3


def test_frequency_degenerate_inputs():
    for y in (np.zeros(N), np.full(N, 2.0), np.array([1.0]), np.array([]), np.where(np.arange(N) == 7, np.nan, 1.0)):
        assert find_fundamental_frequency_scipy(y, FS) == 0.0


def test_trigger_crossing_period_ignores_noise():
    # A slow sine with a little noise used to read a fraction of its period (125-200 ns instead of 500 ns)
    for falling in (0, 1):
        for _ in range(5):
            m = measure(sine(2e6, amp=2.0, noise=0.02), fallingedge=[falling])
            assert abs(m["Period (trig xs)"] - 500.0) < 5.0, m["Period (trig xs)"]
            assert abs(m["Freq (trig xs)"] / 2e6 - 1) < 0.01


def test_pulse_width_ignores_noise():
    for _ in range(10):
        assert abs(measure(sine(2e6, amp=2.0, noise=0.02))["Pulse width"] - 250.0) < 5.0


def test_duty_cycle_over_whole_periods():
    # 12.5 periods in the record: counting the samples over all of it read 48.8% for a 50% square wave seen on hardware,
    # and up to 4% off here, depending on where the record ends
    for duty in (0.5, 0.3, 0.8):
        for _ in range(10):
            m = measure(square(10e6, duty=duty, noise=0.02))
            assert abs(m["Duty cycle"] - 100 * duty) < 0.3, (duty, m["Duty cycle"])
    assert measure(np.full(N, 0.5))["Duty cycle"] == 0.0  # no edges: the fraction of the samples above the mid level


def edges(width, period=100.0, noise=0.0, falling_first=False, smooth=False):
    """A square wave of 1.0 and -1.0 with edges `width` samples from 20% to 80%, period 100 ns (several edges in the
    rise time's fit window), at a random phase: straight edges, or with smooth, smooth ones (Gaussian, like a band
    limited signal's: an edge of a sample or two can't be straight, it would have to be sharper than that between)."""
    t = np.arange(N) / FS * 1e9 + rng.uniform(0, period)
    d = t % period  # rising edge at 0 (and period), falling edge at period / 2
    w = width / FS * 1e9
    if smooth:
        sigma = w / 1.6832  # (a Gaussian edge's 20%-80% time is 1.6832 sigma)
        y = -1 + 2 * (ndtr(d / sigma) - ndtr((d - period / 2) / sigma) + ndtr((d - period) / sigma))
    else:
        ramp = w / 0.6  # 0% to 100%
        y = np.clip(np.minimum(-1 + 2 * d / ramp, 1 - 2 * (d - period / 2) / ramp), -1.0, 1.0)
        y = np.where(d >= period / 2 + ramp, np.clip(-1 + 2 * (d - period) / ramp, -1.0, 1.0), y)
    if falling_first: y = -y
    return y + noise * rng.standard_normal(N)


def risetime(y, edge_fit=True, falling=False, edge_from_data=False):
    s = ScopeState(1, 2)
    s.fallingedge[0] = falling
    x = np.arange(len(y)) / FS * 1e9
    s.min_x, s.max_x = x[0], x[-1]
    m, fit = DataProcessor(s).calculate_measurements(x, y, x[len(x) // 2], do_risetime_calc=True, use_edge_fit=edge_fit,
                                                     channel_index=0, needs_freq=False, edge_from_data=edge_from_data)
    name = "Falltime" if falling else "Risetime"
    return m[name], m[name + " error"], fit


def test_risetime_of_resolved_edges():
    # With other edges in the fit window, the step fit (edge_fit False) used to fit one step to several edges: off by
    # up to 10^11 times. (The edge fit's 0% and 100% are the lowest and highest samples, which noise widens a bit: it
    # reads about 3% long here, as before.)
    dt = 1e9 / FS
    for edge_fit in (True, False):
        for falling in (False, True):
            for width in (5, 18):
                for _ in range(5):
                    rt, err, fit = risetime(edges(width, noise=0.01), edge_fit, falling)
                    assert abs(rt - width * dt) < 0.08 * width * dt and err < 0.08 * width * dt, (edge_fit, falling, width, rt, err)
                    assert fit is not None


def test_risetime_of_fast_edges():
    # Edges of 1-2 samples (as on hardware at full rate), with other edges in the fit window: the edge fit used to fit
    # a line through points of two edges 100 ns apart (thousands of ns) or find none (NaN); the step fit gave about 0
    # with an infinite error. Within its error (at least half a sample spacing when interpolated), or 20% when fitted
    # (the step fit's straight ramp reads a smooth edge about 10% long).
    dt = 1e9 / FS
    for edge_fit in (True, False):
        for falling in (False, True):
            for width in (1.0, 1.5, 2.0):
                for _ in range(10):
                    rt, err, fit = risetime(edges(width, noise=0.005, smooth=True), edge_fit, falling)
                    assert abs(rt - width * dt) <= max(err, 0.2 * width * dt), (edge_fit, falling, width, rt, err)
                    assert np.isfinite(err) and err > 0 and fit is not None


def test_risetime_of_a_math_channel_takes_its_own_edge():
    # (a math channel may be inverted: it measures the edge nearest the trigger point whichever way it goes)
    dt = 1e9 / FS
    for edge_fit in (True, False):
        for falling_first in (False, True):
            s = ScopeState(1, 2)
            x = np.arange(N) / FS * 1e9
            s.min_x, s.max_x = x[0], x[-1]
            m, _ = DataProcessor(s).calculate_measurements(x, 3.0 * edges(18, falling_first=falling_first), x[N // 2],
                                                           do_risetime_calc=True, use_edge_fit=edge_fit, channel_index=0,
                                                           needs_freq=False, edge_from_data=True)
            rt = m.get("Risetime", m.get("Falltime"))
            assert abs(rt - 18 * dt) < 0.05 * 18 * dt, (edge_fit, falling_first, m)


if __name__ == "__main__":
    tests = [(name, func) for name, func in sorted(globals().items()) if name.startswith("test_")]
    for name, func in tests:
        func()
        print("ok  ", name)
    print(f"all {len(tests)} passed")
