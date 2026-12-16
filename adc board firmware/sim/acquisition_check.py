"""Plans the events for acquisition_tb.v, and checks its output with the software's own DataProcessor.

  python acquisition_check.py plan <number of plan files> [quick]
      writes acquisition_plan_<n>.txt: rising edges at many times within a downsample merging group, for every
      downsample setting in single- and two-channel mode, with and without highres ("normal"); and fewer of them
        "tot":    with a time over threshold of 1 RAM word
        "glitch": the same, with a pulse too short for it shortly before the edge (which must not be taken as the trigger)
        "delay":  with a trigger delay of 3 RAM words (the edge then comes 3 RAM words before the trigger line)
  python acquisition_check.py check <software directory> <dump files...>
      runs each event's readout through DataProcessor.process_board_data, finds where the edge crosses the trigger
      threshold in the processed trace, relative to the trigger position (the vertical line), and prints per setting
      how much that varies from event to event, in samples as stored (after downsampling)

The trigger stabilizer is off, so this sees the placement from the firmware's trigger information alone.
"""
import json
import os
import random
import struct
import sys

import numpy as np

# (two-channel, merging, downsample): what hardware_controller.tell_downsample sends for each downsample setting
MODES = ([(0, 1, 0), (0, 2, 0), (0, 4, 0), (0, 8, 0), (0, 20, 0), (0, 40, 0), (0, 40, 1), (0, 40, 2)] +
         [(1, 1, 0), (1, 2, 0), (1, 4, 0), (1, 10, 0), (1, 20, 0), (1, 20, 1)])


GLITCH_LEN = 4  # as in acquisition_tb.v
DELAY = 3
SCENARIOS = ["normal", "tot", "glitch", "delay"]


def plan(nfiles, quick=False):
    rng = random.Random(1)
    events = []  # (two, merging, ds, highres, offset, ramp, tot, delay, glitch)
    for two, merging, ds in MODES:
        per_clock = 20 if two else 40  # samples of the channel per clock
        span = per_clock * merging * 2 ** ds  # samples of the channel in a merging group
        n = 12 if quick else 40
        offsets = list(range(span)) if span <= n else sorted(rng.sample(range(span), n))
        ramp = 6 * merging * 2 ** ds  # the edge rises over 6 stored samples
        for highres in ((0,) if quick else (0, 1)):
            for offset in offsets:
                events.append((two, merging, ds, highres, offset, ramp, 0, 0, -1))
        n = 6 if quick else 16
        offsets = list(range(span)) if span <= n else sorted(rng.sample(range(span), n))
        for offset in offsets:
            events.append((two, merging, ds, 1, offset, ramp, 1, 0, -1))
        for offset in offsets:
            events.append((two, merging, ds, 1, offset, ramp, 0, DELAY, -1))
        for offset in offsets:
            # a glitch within one clock (so that it passes the threshold in one clock only), then the edge at least a
            # clock after the glitch's clock, anywhere in a merging group
            glitch = rng.choice([g for g in range(span) if g % per_clock <= per_clock - GLITCH_LEN])
            edge = (glitch // per_clock + 2) * per_clock + offset
            events.append((two, merging, ds, 1, edge, ramp, 1, 0, glitch))
    # keep each mode's events together (a mode change takes extra commands), and spread the modes over the files
    files = [[] for _ in range(nfiles)]
    for i, ev in enumerate(events):
        files[(i * nfiles) // len(events)].append(ev)
    for i, evs in enumerate(files):
        with open(f"acquisition_plan_{i}.txt", "w") as f:
            for ev in evs:
                f.write(" ".join(str(x) for x in ev) + "\n")
    print(f"{len(events)} events in {nfiles} plan files")


def read_dumps(paths):
    settings, events, errors = None, [], 0
    for path in paths:
        with open(path) as f:
            lines = f.read().split("\n")
        i = 0
        while i < len(lines):
            parts = lines[i].split()
            i += 1
            if not parts: continue
            if parts[0] == "SETTINGS":
                settings = [int(x) for x in parts[1:]]
            elif parts[0] == "END":
                errors += int(parts[2])
            elif parts[0] == "EVENT":
                two, merging, ds, highres, offset, ramp, edge_t, st, tp, dsmc, nwords = [int(x) for x in parts[1:12]]
                tot, delay, glitch = [int(x) for x in parts[12:15]] if len(parts) >= 15 else (0, 0, -1)
                words = [int(x, 16) for x in lines[i:i + nwords] if x.strip()]
                i += nwords
                if len(words) < nwords: break  # (a dump still being written)
                events.append(dict(two=two, merging=merging, ds=ds, highres=highres, offset=offset, ramp=ramp,
                                   edge_t=edge_t, st=st, tp=tp, dsmc=dsmc, tot=tot, delay=delay, glitch=glitch,
                                   data=struct.pack(f"<{len(words)}I", *words)))
    return settings, events, errors


def check(software, paths):
    sys.path.insert(0, os.path.abspath(software))
    from scope_state import ScopeState
    from data_processor import DataProcessor

    (expect_samples, extra, triggerpos, triggerlevel, triggerdelta), events, errors = read_dumps(paths)
    thresh = 16 * (triggerlevel + 1 + triggerdelta - 128) + 8  # the firmware's upper threshold (thresh_from_setting)
    results = {}
    for ev in events:
        state = ScopeState(1, 2)
        state.expect_samples, state.expect_samples_extra, state.triggerpos = expect_samples, extra, triggerpos
        state.dotwochannel[0] = bool(ev["two"])
        state.downsamplemerging = state.downsamplemerging_board[0] = ev["merging"]
        state.downsamplefactor = ev["merging"] * 2 ** ev["ds"]
        state.trig_stabilizer_enabled = False
        # as HardwareController._get_channels and _get_predata store them
        state.sample_triggered[0] = ev["st"]
        if ev["merging"] > 1: state.downsamplemergingcounter[0] = ev["dsmc"]
        if state.downsamplemergingcounter[0] == ev["merging"]: state.downsamplemergingcounter[0] = 0
        state.triggerphase[0] = ev["tp"]

        xy = np.zeros((2, 2, 4 * 10 * expect_samples))
        for c in range(2): xy[c][0] = np.arange(xy.shape[2])
        DataProcessor(state).process_board_data(ev["data"], 0, xy)
        per_clock = 20 if ev["two"] else 40
        nfilled = per_clock * expect_samples
        y = xy[0][1][:nfilled] / state.yscale / 16  # back to ADC counts (the 12-bit samples are sent as value*16)
        # where the edge should be: at the trigger line (where the software draws it, in array indices), or with a
        # trigger delay, that many RAM words before it
        vline = per_clock * (triggerpos + 1 - ev["delay"])
        ks = [k for k in range(1, nfilled) if y[k - 1] <= thresh < y[k]]
        scenario = "glitch" if ev["glitch"] >= 0 else "delay" if ev["delay"] else "tot" if ev["tot"] else "normal"
        key = (SCENARIOS.index(scenario), ev["two"], ev["merging"], ev["ds"], ev["highres"])
        if not ks:
            results.setdefault(key, []).append(None)
            continue
        k = ks[-1]  # the edge: the last upward crossing (the signal stays high after it; a glitch comes before it)
        pos = k - 1 + (thresh - y[k - 1]) / (y[k] - y[k - 1])
        results.setdefault(key, []).append(pos - vline)

    print(f"{len(events)} events, {errors} testbench errors; software from {os.path.abspath(software)}")
    print("Where the edge crosses the trigger threshold, relative to the trigger line, in stored samples:")
    print("  scenario channels merging downsample highres | events  missing |    min     max  spread    mean")
    summary = {}
    for key in sorted(results):
        scenario, two, merging, ds, highres = key
        scenario = SCENARIOS[scenario]
        vals = [v for v in results[key] if v is not None]
        missing = len(results[key]) - len(vals)
        lo, hi = (min(vals), max(vals)) if vals else (float("nan"),) * 2
        print(f"  {scenario:>8} {'two' if two else 'one':>8} {merging:7d} {ds:10d} {highres:7d} | {len(results[key]):6d}"
              f" {missing:8d} | {lo:7.2f} {hi:7.2f} {hi - lo:7.2f} {np.mean(vals) if vals else float('nan'):7.2f}")
        summary[f"{scenario} {two} {merging} {ds} {highres}"] = dict(min=lo, max=hi, missing=missing,
                                                                    mean=float(np.mean(vals)) if vals else None)
    for scenario in SCENARIOS:
        spreads = [v["max"] - v["min"] for k, v in summary.items() if k.split()[0] == scenario and v["min"] == v["min"]]
        if spreads: print(f"  {scenario}: largest spread {max(spreads):.2f}")
    with open("acquisition_check.json", "w") as f:
        json.dump(summary, f, indent=1)
    return errors == 0 and all(v["missing"] == 0 for v in summary.values())


if __name__ == "__main__":
    if sys.argv[1] == "plan":
        plan(int(sys.argv[2]), quick=len(sys.argv) > 3 and sys.argv[3] == "quick")
    elif sys.argv[1] == "check":
        sys.exit(0 if check(sys.argv[2], sys.argv[3:]) else 1)
