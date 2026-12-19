#!/usr/bin/env python3
"""
Tests the main PLL's clock switching (board.switchclock, release_clkswitch, waits_for_missing_clock) against a model of
the PLL as measured on a v1.10 board with firmware 33 (2026-12-19):
- each clock switch command (7) toggles the PLL's clkswitch input, and only a rising edge switches clocks (to the other
  input, if it has a clock);
- when the clock the PLL runs on stops: with clkswitch at 0 it switches to the other input by itself; at 1 it stays,
  unlocked ("stuck"), and no switch moves it until that clock is back;
- the status reply (2,5) is [~clkswitch, locked | active<<1 | clkbad0<<2 | clkbad1<<3, 0, 0].
Usage (from the software directory): python test/test_clock_switch.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from board import switchclock, release_clkswitch, pll_status, waits_for_missing_clock, clockused

failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok: failures.append(what)


class FakePll:
    """The board's command interface, as far as clock switching goes. active: 0 own oscillator, 1 the clock from the
    board before."""
    def __init__(self, active=0, sw=0, ext_present=True):
        self.active, self.sw, self.ext_present, self.reply = active, sw, ext_present, b""

    def has_clock(self, inp):
        return True if inp == 0 else self.ext_present

    def locked(self):
        return self.has_clock(self.active)

    def stop_ext(self):
        self.ext_present = False
        if self.active == 1 and self.sw == 0: self.active = 0  # (falls back by itself; at sw 1 it stays, stuck)

    def send(self, b):
        if b[0] == 7:
            self.sw ^= 1
            if self.sw == 1 and self.has_clock(1 - self.active) and self.locked():  # (stuck: the edge does nothing)
                self.active ^= 1
            self.reply = bytes([self.sw, self.status_bits(), 0, 0])
        elif b[0] == 2 and b[1] == 5:
            self.reply = bytes([1 - self.sw, self.status_bits(), 0, 0])
        else:
            raise ValueError(f"unexpected command {list(b)}")

    def status_bits(self):
        return int(self.locked()) | self.active << 1 | (not self.has_clock(0)) << 2 | (not self.has_clock(1)) << 3

    def recv(self, n):
        r, self.reply = self.reply, b""
        return r


def test_switch_leaves_clkswitch_at_0():
    for active in (0, 1):
        for sw in (0, 1):
            for want in (False, True):
                p = FakePll(active, sw)
                ok = switchclock(p, 1, want)
                check(ok and p.active == int(want) and p.sw == 0 and p.locked(),
                      f"switchclock from active {active}, clkswitch {sw} to {'external' if want else 'own'}: "
                      f"got active {p.active}, clkswitch {p.sw}")


def test_fallback_after_switch():
    # A board switched to the clock from the board before, which then stops: it must fall back to its own oscillator
    p = FakePll(0, 0)
    switchclock(p, 1, True)
    p.stop_ext()
    st = pll_status(p)
    check(st["locked"] and not st["active_external"] and not waits_for_missing_clock(st),
          "after switchclock to external, a stopped clock leaves the PLL on its own oscillator, locked")
    # (what earlier software left: clkswitch 1, so stuck)
    p = FakePll(1, 1)
    p.stop_ext()
    st = pll_status(p)
    check(waits_for_missing_clock(st), "with clkswitch left at 1, a stopped clock leaves it stuck (detected)")
    check(not switchclock(p, 1, False) and waits_for_missing_clock(pll_status(p)),
          "a stuck PLL can't be switched to its own oscillator (as measured)")


def test_release():
    for active in (0, 1):
        p = FakePll(active, 1)
        release_clkswitch(p)
        check(p.sw == 0 and p.active == active, f"release_clkswitch on active {active}: clkswitch 0, clock unchanged")
        release_clkswitch(p)
        check(p.sw == 0 and p.active == active, f"release_clkswitch again on active {active}: nothing changes")


def test_status():
    st = pll_status(FakePll(1, 1))
    check(st == dict(locked=True, external=True, clkbad0=False, clkbad1=False, active_external=True, clkswitch=1),
          f"pll_status decodes the reply: {st}")
    check(clockused(FakePll(1, 0), 1, True) and not clockused(FakePll(0, 0), 1, True), "clockused agrees")


if __name__ == "__main__":
    test_switch_leaves_clkswitch_at_0()
    test_fallback_after_switch()
    test_release()
    test_status()
    print(f"\n{'FAILED: ' + str(len(failures)) if failures else 'all passed'}")
    sys.exit(1 if failures else 0)
