"""Checks the readout window the software sets (software/data_processor.py readout_lengths) against triggerer.v:
for depths, trigger positions, times over threshold and LVDS coarse words (externally triggered boards), an event
triggered as early as it can be (a forced capture, as in the LVDS phase calibration, or an edge right after arming)
must be read out with no words left from the event before, and the end of the event must not overwrite its start
(the RAM holds 1024 words). Cases that can't fit in the RAM (readout_fits: a long time over threshold with a late
trigger at full depth, for which the board writes too many words before it fires) are counted, and must overwrite as
readout_fits says. Runs readout_window_tb.v in Icarus Verilog 12 (iverilog, vvp on the PATH).
Usage: python readout_window_check.py [--old]   (--old: the lengths the software used before, to see them fail)"""
import itertools
import os
import subprocess
import sys
from types import SimpleNamespace

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, "..", "..", "software"))
from data_processor import readout_lengths, readout_fits, RAM_WORDS_USABLE  # noqa: E402


def old_lengths(state, tot, coarse):
    """The lengths before readout_lengths counted tot and coarse in."""
    return (state.triggerpos + state.triggershift + coarse, state.triggerpos + 5,
            state.expect_samples + state.expect_samples_extra - state.triggerpos + 1)


def main():
    lengths = old_lengths if "--old" in sys.argv else readout_lengths
    cases = []
    for depth, pos_frac, tot, coarse, ttype in itertools.product(
            (1000, 300), (0.1, 0.5, 0.9), (0, 3, 4, 14, 60, 200), (0, 5, 24, -1), (1, 4)):
        state = SimpleNamespace(expect_samples=depth, expect_samples_extra=5, triggerpos=int(depth * pos_frac),
                                triggershift=2)
        preoffset, prelength, postlength = lengths(state, tot, coarse)
        nread = depth + state.expect_samples_extra
        cases.append(((depth, state.triggerpos, tot, coarse, ttype), (ttype, nread, preoffset, prelength, postlength, tot)))
    os.chdir(here)
    with open("readout_window_plan.txt", "w") as f:
        for _, plan in cases: f.write(" ".join(str(x) for x in plan) + "\n")
    subprocess.run(["iverilog", "-g2012", "-o", "readout_window_tb.vvp", "readout_window_tb.v", "../triggerer.v"],
                   check=True)
    out = subprocess.run(["vvp", "-n", "readout_window_tb.vvp"], capture_output=True, text=True, check=True).stdout
    results = {}
    for line in out.splitlines():
        if line.startswith("RESULT"):
            _, n, stale, disorder = line.split()
            results[int(n)] = (int(stale), int(disorder))
    bad = unfit = 0
    for n, (case, plan) in enumerate(cases):
        if n not in results:
            print("no result for", case); bad += 1; continue
        stale, disorder = results[n]
        preoffset, tot = plan[2], plan[5]
        if not readout_fits(preoffset, tot):
            unfit += 1  # (overwritten by exactly as much as it doesn't fit)
            if stale == 0 and disorder == preoffset + tot - RAM_WORDS_USABLE: continue
        if stale or disorder:
            bad += 1
            if bad <= 20:
                print("depth %d, trigger position %d, time over threshold %d, coarse words %d, trigger type %d: "
                      "%d words from the event before, %d overwritten by the end of the event" % (case + (stale, disorder)))
    print("%d of %d cases read out right (%d of them can't fit in the RAM, and overwrite as expected)"
          % (len(cases) - bad, len(cases), unfit))
    print("PASS" if not bad else "FAIL")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
