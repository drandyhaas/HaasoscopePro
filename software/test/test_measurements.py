#!/usr/bin/env python3
"""
Offline tests of the waveform measurements in data_processor.py, on synthetic waveforms (no hardware, no Qt).

Usage (from the software directory):  python test/test_measurements.py   (or: python -m pytest test/test_measurements.py)
"""

import os
import sys

import numpy as np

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


if __name__ == "__main__":
    tests = [(name, func) for name, func in sorted(globals().items()) if name.startswith("test_")]
    for name, func in tests:
        func()
        print("ok  ", name)
    print(f"all {len(tests)} passed")
