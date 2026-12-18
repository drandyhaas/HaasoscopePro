"""Runs multiboard_tb.v (chained boards with the LVDS trigger paths' delays from the timing analysis), does there what
the software does, and checks the result with the software's own code.

  python multiboard_check.py delays <lvds_delays log>
      makes multiboard_delays.json, the delays for the simulation, from the output of
      quartus_sta -t "adc board firmware/sim/lvds_delays.tcl" (run in "adc board firmware" after a build)
  python multiboard_check.py run [software directory] [scenario name...]
      runs the scenarios (all, or those named), and prints per scenario and board
        - the LVDS trigger delay calibration: per hop, the round trip and the far board's time to catch and echo (in
          ticks of 2.5 ns), and whether the far board catches on the falling edge
        - the delay the software works out from those (lvds_sync), and the one the boards really have: where the
          boards' data put an edge they all see at the same time, run through the software's DataProcessor with no
          LVDS delay (in samples at 3.2 GS/s); and the difference, which should be within what the calibration can
          do (see run_scenario)
      and checks the time over threshold and SMA trigger placement of the other boards
  python multiboard_check.py fit [software directory]
      runs random cables, and fits lvds_sync's constants to the delays the boards need
"""
import json
import os
import random
import re
import struct
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DELAYS_FILE = os.path.join(HERE, "multiboard_delays.json")
EXTRA, TRIGGERSHIFT = 5, 2  # as in multiboard_tb.v (whose window, expect and triggerpos, each scenario gives)
TRIGGERLEVEL, TRIGGERDELTA = 127, 2


# --- the delays from the timing analysis
def parse_sta(path):
    """The simulation's delays (ns) per timing model, from the output of lvds_delays.tcl. Each is the average of the
    path's longest and shortest delay in that model, and times are relative to c1 at the triggerer's registers (or c3
    at the phase detectors' for their inputs), with the board on the clock from the board before."""
    paths, rp = {}, {}
    for line in open(path, encoding="utf-8", errors="replace"):
        m = re.match(r"RESULT (\w+) (\w+) kind=-(\w+) data_delay=([-\d.]+) clock_skew=([-\d.]+) arrival=([-\d.]+) "
                     r".*from_clock=(\S+) to_clock=(\S+)", line)
        if m:
            model, name, kind, dd, skew, arr, fc, tc = m.groups()
            if "~1" in fc or "~1" in tc:  # (the clock from lvdsin_clk)
                paths.setdefault((model, name), []).append(dict(kind=kind, data=float(dd), skew=float(skew),
                                                                 arrival=float(arr)))
        m = re.search(r"RPATH (\w+) (\w+) (max|min) 1 ([-\d.]+)", line)
        if m: rp.setdefault((m.group(1), m.group(2)), []).append(float(m.group(4)))
    out = {}
    for model in ("slow", "fast"):
        def avg(name, field):
            vals = [p[field] for p in paths[(model, name)]]
            return (max(vals) + min(vals)) / 2
        def clock_at(name, launch):  # the clock's arrival at the path's register, from the lvdsin_clk pin
            vals = [(-p["skew"] if launch else p["skew"]) for p in paths[(model, name)]]
            return (max(vals) + min(vals)) / 2
        c1 = clock_at("in_sync_trig", False)  # the reference: c1 at the triggerer's registers
        c1_out = clock_at("out_trig", True)
        c3 = clock_at("in_pd_trig", False)
        utco = max(p["data"] for p in paths[(model, "out_trig")]) - max(rp[(model, "out_trig_rp")])
        d = dict(d_clkin_c1=c1, d_out_clk=avg("out_clk", "arrival") - c1, c3_ofs=c3 - c1,
                 d_out_trig=avg("out_trig", "data") + c1_out - c1,
                 d_out_trigb=avg("out_trigb", "data") + clock_at("out_trigb", True) - c1,
                 d_in_trig=avg("in_sync_trig", "data") - (clock_at("in_sync_trig", False) - c1),
                 d_in_trigb=avg("in_sync_trigb", "data") - (clock_at("in_sync_trigb", False) - c1))
        for name, pd in (("trig", "in_pd_trig"), ("trigb", "in_pd_trigb")):
            d["d_pd_" + name] = avg(pd, "data") - (clock_at(pd, False) - c3)
            pdn = pd.replace("in_pd", "in_pdn")
            d["d_pdn_" + name] = avg(pdn, "data") - (clock_at(pdn, False) - c3)
        for name, reg in (("trig", "out_trig"), ("trigb", "out_trigb")):  # (report_path's delays are without utco)
            vals = rp[(model, f"start_pd_{name}")]  # (the falling-edge half takes start from start_s1)
            d[f"d_start_{name}"] = (max(vals) + min(vals)) / 2 + utco + clock_at(reg, True) - c1 - (c3 - c1)
        # the falling-edge capture flip-flops' inputs, which the simulation takes to be those of the others
        d["fall_vs_sync_trig"] = avg("in_fall_trig", "data") - avg("in_sync_trig", "data")
        d["fall_vs_sync_trigb"] = avg("in_fall_trigb", "data") - avg("in_sync_trigb", "data")
        out[model] = {k: round(v, 4) for k, v in d.items()}
    return out


# --- scenarios
def scenario(name, nboards=2, trigger_board=0, cable=1.0, cables=None, steps=None, data=None, model="slow", comp=1, tot=0,
             sma=False, delay=0, ndata=6, ncal=3, falling=None, edges=None, merging=1, window=(20, 8)):
    """cable: the delay (ns) of every cable, for the clock and both trigger directions; or cables: per cable
    (clk, fwd, bwd). steps: each board's LVDS phase steps; data: where its samples are, in steps (as
    HardwareController.board_data_steps; None: as the sweep after a PLL reset would have them, with the eye found where
    the steps are, see data_steps). falling: each board's falling-edge capture bits (None: as
    the calibration decides). edges: the edges' times after board 0's clock edge (ns). window: the words taken and
    the trigger's position in them (as the software's expect_samples and triggerpos), enough for long cables."""
    if cables is None: cables = [(cable, cable, cable)] * (nboards - 1)
    return dict(name=name, nboards=nboards, B=trigger_board, cables=cables, steps=steps or [0] * nboards, data=data,
                model=model,
                comp=comp, tot=tot, sma=sma, delay=delay, ndata=ndata, ncal=ncal, falling=falling, edges=edges,
                merging=merging, expect=window[0], triggerpos=window[1])


SCENARIOS = [
    scenario("2 boards, board 0 triggers, short cable"),
    scenario("2 boards, board 1 triggers, short cable", trigger_board=1),
    scenario("2 boards, board 1 triggers, 2.1 ns cable", trigger_board=1, cable=2.1),
    scenario("2 boards, board 1 triggers, 4.3 ns cable", trigger_board=1, cable=4.3),
    scenario("2 boards, board 0 triggers, 150 ns cable", cable=150.0, window=(30, 20)),
    scenario("2 boards, board 1 triggers, 150 ns cable", trigger_board=1, cable=150.0, window=(30, 20)),
    scenario("2 boards, board 0 triggers, pair skew 6 ns", cables=[(20.0, 26.0, 20.0)]),
    scenario("2 boards, fast model, board 1 triggers", trigger_board=1, model="fast", cable=1.6),
    scenario("2 boards, phase steps", steps=[4, -3]),
    scenario("2 boards, board 1 triggers, phase steps", trigger_board=1, steps=[4, -3]),
    # (board 0's eye found at -1, then 3 steps by hand; board 1's at 4, then 9 back: a whole bit back, 2 samples less)
    scenario("2 boards, phase steps by hand", steps=[2, -5], data=[0, -6]),
    scenario("3 boards, board 0 triggers", nboards=3, cable=1.3),
    scenario("3 boards, board 1 triggers", nboards=3, trigger_board=1, cables=[(1.3,) * 3, (3.1,) * 3]),
    scenario("3 boards, board 2 triggers", nboards=3, trigger_board=2, cables=[(2.2,) * 3, (0.9,) * 3]),
    scenario("3 boards, board 1 triggers, phase steps", nboards=3, trigger_board=1, cables=[(2.4,) * 3, (1.7,) * 3],
             steps=[5, -6, 4]),
    scenario("3 boards, board 0 triggers, long cables", nboards=3, cables=[(150.0,) * 3, (73.0,) * 3],
             window=(40, 30)),
    scenario("2 boards, time over threshold 2", tot=2),
    scenario("2 boards, SMA trigger", sma=True),
    scenario("2 boards, trigger delay 3", delay=3),
    scenario("2 boards, board 1 triggers, trigger delay 2", trigger_board=1, delay=2),
    scenario("2 boards, downsample merging 2", merging=2, cable=2.7),
    scenario("2 boards, board 1 triggers, downsample merging 4", trigger_board=1, merging=4, cable=5.2),
]

# For fitting the constants: 2 boards, with random cable delays (and for the forward direction, where the clock and the
# trigger come over the same cable, random skew between the clock's pair and the trigger's, which are alike: skew
# between them can't be told from the delay, see lvds_sync), so that the trigger arrives anywhere in the clock
# period and anywhere relative to the phase detectors' clock, in both directions and both timing models
def _fit_scenarios(n_each=12):
    rng, out = random.Random(7), []
    for model in ("slow", "fast"):
        for B in (0, 1):
            for k in range(n_each):
                clk = rng.uniform(0.5, 40.0)
                trig = clk + (rng.uniform(0, 12.5) if B == 0 else rng.uniform(-0.5, 0.5))  # (both trigger pairs alike)
                steps = [rng.randint(-6, 6), rng.randint(-6, 6)]  # (where the LVDS phase calibration can leave them)
                out.append(scenario(f"fit {model} B{B} #{k}", trigger_board=B, cables=[(round(clk, 3), round(trig, 3), round(trig, 3))],
                                    model=model, ncal=3, ndata=3, falling=[[0, 0], [0, 0]], steps=steps))
    return out


FIT_SCENARIOS = _fit_scenarios()


def firstlast(b, n): return 1 if b == 0 else 2 if b == n - 1 else 0


def settings(sc, board, coarse=0):
    """The commands that set a board up (as the software sends them)."""
    tp = sc["triggerpos"] + TRIGGERSHIFT + coarse
    tot = sc["tot"]  # (the trigger board's, on every board: what the software sends now)
    return [[2, 8, 0, 0, 100, 100, 100, 100], [2, 14, firstlast(board, sc["nboards"]), 0, 99, 99, 99, 99],
            [2, 10, 0, 0, 100, 100, 100, 100], [9, 0, 1, sc["merging"], 100, 100, 100, 100],
            [8, TRIGGERLEVEL + 1, TRIGGERDELTA, tp >> 8, tp & 255, tot, 0, 128],
            [2, 7, sc["triggerpos"] + 5, 0, 0, 0, 0, 0], [2, 20, sc["delay"] if board == sc["B"] else 0, 0, 0, 0, 0, 0]]


def channeltype(falling, board):
    return 4 * falling[board][1] + 8 * falling[board][0]  # bit 2: lvdsin_trig_b, bit 3: lvdsin_trig


def plan_calibration(sc, falling, rng):
    """Echo events for each other board in turn, reading the phase detectors of the far (echoing) board, of its
    neighbour towards the trigger board, and of the trigger board."""
    B, n = sc["B"], sc["nboards"]
    lines = []
    for b in range(n):
        lines += [f"CMD {b} " + " ".join(map(str, c)) for c in settings(sc, b)]
    for E in sorted((b for b in range(n) if b != B), key=lambda b: abs(b - B)):
        for b in range(n):
            tt = (5 if sc["sma"] else 1) if b == B else 30 if b == E else 3
            lines.append(f"POLL {b} {tt} {channeltype(falling, b)}")
        P = E - 1 if E > B else E + 1
        for _ in range(sc["ncal"]):
            lines.append(event_line(sc, rng, readout=0))
            lines.append(f"CMD {P} 2 {12 if E > B else 13} 100 100 100 100 100 100")
            lines.append(f"CMD {E} 2 {13 if E > B else 12} 100 100 100 100 100 100")
            lines.append(f"CMD {B} 2 {12 if E > B else 13} 100 100 100 100 100 100")
    return lines


def event_line(sc, rng, readout, k=0):
    edge = sc["edges"][k % len(sc["edges"])] if sc["edges"] else 40 + rng.uniform(0, 12.5)
    return f"EVENT {edge:.3f} 2.5 {0.0 if sc['sma'] else -1} {readout}"


def plan_data(sc, falling, rng, L):
    """Events with readout, the boards set up as the software does with the LVDS delays L (units, per board)."""
    B, n = sc["B"], sc["nboards"]
    lines = []
    for b in range(n):
        coarse = int(8 * L.get(b, 0) / 40 / sc["merging"]) if b != B else 0  # (lvds_coarse_words)
        lines += [f"CMD {b} " + " ".join(map(str, c)) for c in settings(sc, b, coarse)]
        tt = (5 if sc["sma"] else 1) if b == B else 3
        lines.append(f"POLL {b} {tt} {channeltype(falling, b)}")
    for k in range(sc["ndata"]):
        lines.append(event_line(sc, rng, readout=1, k=k))
    return lines


def plusargs(sc, delays):
    args = [f"+nboards={sc['nboards']}", f"+comp={sc['comp']}", f"+expect={sc['expect']}", f"+triggerpos={sc['triggerpos']}"]
    args += [f"+{k}={v}" for k, v in delays[sc["model"]].items() if not k.startswith("fall_vs")]
    for i, (c, f, b) in enumerate(sc["cables"]):
        args += [f"+cab_clk{i}={c}", f"+cab_fwd{i}={f}", f"+cab_bwd{i}={b}"]
    import lvds_sync
    for i, s in enumerate(sc["steps"]):
        args.append(f"+step{i}={s * lvds_sync.PLL_STEP_NS}")
    for i, d in enumerate(data_steps(sc)):
        args.append(f"+data{i}={d * lvds_sync.PLL_STEP_NS}")
    return args


def data_steps(sc):
    """Where each board's samples are, in steps (see scenario)."""
    import lvds_sync
    return sc["data"] if sc["data"] is not None else [lvds_sync.reset_data_steps(s)[0] for s in sc["steps"]]


def run_sim(sc, delays, lines, tag):
    plan, dump = f"multiboard_plan_{tag}.txt", f"multiboard_dump_{tag}.txt"
    with open(os.path.join(HERE, plan), "w") as f: f.write("\n".join(lines + ["END"]) + "\n")
    cmd = ["vvp", "-n", "multiboard_tb.vvp", f"+plan={plan}", f"+dump={dump}"] + plusargs(sc, delays)
    res = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)
    m = re.search(r"SUMMARY (\d+) events, (\d+) errors", res.stdout)
    if not m or int(m.group(2)): print(f"[{tag}] simulation trouble:", res.stdout[-1500:], res.stderr[-1500:])
    items = read_dump(os.path.join(HERE, dump))
    for f in (plan, dump): os.remove(os.path.join(HERE, f))
    return items


def read_dump(path):
    """The dump as a list of items: ("REPLY", board, value), ("EVENT", board, acqstate, sample_triggered),
    ("PREDATA", board, value), ("DATA", board, bytes), ("EDGE", t, ramp), ("RGRID", board, rgrid, step),
    ("END", nev, errors)."""
    items, lines, i = [], open(path).read().split("\n"), 0
    while i < len(lines):
        p = lines[i].split(); i += 1
        if not p: continue
        if p[0] in ("REPLY", "PREDATA"): items.append((p[0], int(p[1]), int(p[2]) if p[2].isdigit() else -1))
        elif p[0] == "EVENT": items.append(("EVENT", int(p[1]), int(p[2]), int(p[3])))
        elif p[0] == "EDGE": items.append(("EDGE", float(p[1]), float(p[2])))
        elif p[0] == "RGRID": items.append(("RGRID", int(p[1]), float(p[2]), float(p[3])))
        elif p[0] == "END": items.append(("END", int(p[1]), int(p[2])))
        elif p[0] == "DATA":
            n = int(p[2]); words = [int(x, 16) for x in lines[i:i + n]]; i += n
            items.append(("DATA", int(p[1]), struct.pack(f"<{len(words)}I", *words)))
    return items


def true_arrival_phase(sc, delays, items, P, E):
    """Where in E's clock period (ns after its rising edge at the capture flip-flop) the trigger from P arrives, from
    the simulation's clocks and delays."""
    d = delays[sc["model"]]
    grid = {it[1]: it[2] + it[3] for it in items if it[0] == "RGRID"}  # each board's c1 at its registers
    if E > P: t = grid[P] + d["d_out_trig"] + sc["cables"][P][1] + d["d_in_trig"]
    else: t = grid[P] + d["d_out_trigb"] + sc["cables"][E][2] + d["d_in_trigb"]
    return (t - grid[E]) % 12.5


def calibrate(sc, delays, falling, rng, tag):
    """Runs the echo events, and returns per echo board the readings of each event (decoded: (ticks, count)) of P's
    round trip, E's time to catch and echo, and B's round trip; and the dump."""
    import lvds_sync
    items = run_sim(sc, delays, plan_calibration(sc, falling, rng), tag)
    B, n = sc["B"], sc["nboards"]
    reads = [it for it in items if it[0] == "REPLY"][7 * n:]
    out = {}
    order = sorted((b for b in range(n) if b != B), key=lambda b: abs(b - B))
    for j, E in enumerate(order):
        vals = []
        for k in range(sc["ncal"]):
            trip = reads[(j * sc["ncal"] + k) * 3: (j * sc["ncal"] + k) * 3 + 3]
            vals.append([lvds_sync.decode_phase_diff(struct.pack("<I", max(v, 0)), 33) for _, _, v in trip])
        out[E] = vals
    return out, items


def edge_positions(sc, items, lvdstrigdelay):
    """Where each event's edge crosses the trigger threshold in each board's trace as the software draws it (in
    samples), with the given LVDS delays (as the firmware had them too, see plan_data), through its DataProcessor: its
    place in the trace, and the part of a sample a board's time axis is moved by (place_fraction)."""
    from scope_state import ScopeState
    from data_processor import DataProcessor
    B, n = sc["B"], sc["nboards"]
    thresh = 16 * (TRIGGERLEVEL + 1 + TRIGGERDELTA - 128) + 8
    events, cur = [], None
    for it in items:
        if it[0] == "EVENT":
            if cur is None or it[1] in cur["st"]: cur = dict(st={}, pre={}, data={}); events.append(cur)
            cur["st"][it[1]] = it[3]
        elif it[0] == "PREDATA" and cur is not None: cur["pre"][it[1]] = it[2]
        elif it[0] == "DATA" and cur is not None: cur["data"][it[1]] = it[2]
    results = []
    for ev in events:
        if len(ev["data"]) < n: results.append(None); continue
        state = ScopeState(n, 2)
        state.expect_samples, state.expect_samples_extra, state.triggerpos = sc["expect"], EXTRA, sc["triggerpos"]
        m = sc["merging"]
        state.downsamplemerging = m; state.downsamplefactor = m
        state.trig_stabilizer_enabled = False
        for b in range(n):
            state.dotwochannel[b] = False; state.downsamplemerging_board[b] = m
            if m > 1:  # (as HardwareController._get_predata)
                state.downsamplemergingcounter[b] = ev["pre"][b] & 255
                if state.downsamplemergingcounter[b] == m and b == B: state.downsamplemergingcounter[b] = 0
            state.doexttrig[b] = (b != B)
            state.lvdstrigdelay[b] = lvdstrigdelay.get(b, 0)
            state.sample_triggered[b] = ev["st"][b]
            state.triggerphase[b] = (ev["pre"][b] >> 8) & 255
        state.noextboard = B
        xy = np.zeros((2 * n, 2, 4 * 10 * sc["expect"]))
        for c in range(2 * n): xy[c][0] = np.arange(xy.shape[2])
        dp = DataProcessor(state)
        pos = {}
        for b in [B] + [b for b in range(n) if b != B]:
            dp.process_board_data(ev["data"][b], b, xy)
            y = xy[2 * b][1][:40 * sc["expect"]] / state.yscale / 16
            ks = [k for k in range(1, len(y)) if y[k - 1] <= thresh < y[k]]
            if not ks: pos[b] = None; continue
            k = ks[-1]
            pos[b] = (k - 1 + (thresh - y[k - 1]) / (y[k] - y[k - 1])
                      + dp.place_fraction.get(b, 0.0)) * m  # (in samples at the full rate)
        results.append(pos)
    return results


def hop_truths(sc, pos0):
    """The delay (samples) each board needs, from the data taken without delays, and each hop's."""
    B, n = sc["B"], sc["nboards"]
    need, spread = {B: 0.0}, {}
    for E in range(n):
        if E == B: continue
        truth = [p[B] - p[E] for p in pos0 if p and p[B] is not None and p[E] is not None]
        if truth: need[E] = float(np.mean(truth)); spread[E] = max(truth) - min(truth)
    return need, spread


def run_scenario(idx, sc, delays, quiet=False):
    """Calibrates as the software does (choosing the capture edges), then takes data without LVDS delays (to see the
    delays needed) and with the calibrated ones (to see the result). Returns (log lines, ok, fit rows)."""
    import lvds_sync
    rng = random.Random(idx + 1)
    log, fit, ok = [f"=== {sc['name']}: model {sc['model']}, cables {sc['cables']}, steps {sc['steps']}, "
                    f"samples at {data_steps(sc)}"], [], True
    n, B = sc["nboards"], sc["B"]
    falling = [list(x) for x in sc["falling"]] if sc["falling"] else [[0, 0] for _ in range(n)]
    for attempt in range(3):  # (again, with the capture edges the calibration chose)
        cal, items = calibrate(sc, delays, falling, rng, f"{idx}_c{attempt}")
        changed, hops = False, {}
        for E, vals in cal.items():
            P = lvds_sync.echo_partner(B, E)
            forward = E > B
            last = vals[-1]
            if any(v is None for v in last[:2]) or len(vals) < 2 or \
                    [v[0] for v in vals[-1][:2]] != [v[0] for v in vals[-2][:2]]:
                log.append(f"  board {E}: phase detector readings not repeating or bad: {vals}"); ok = False; continue
            counts = [[v[i][1] if v[i] else None for v in vals] for i in range(3)]
            for c in counts[:2]:
                if any(a is None or b is None or (b - a) % 4 != 1 for a, b in zip(c[1:], c[2:])):
                    log.append(f"  board {E}: counts {counts}"); ok = False
            rt, catch = last[0][0], last[1][0]
            side = 0 if forward else 1
            want = lvds_sync.wants_falling_edge(catch, forward)
            truephase = true_arrival_phase(sc, delays, items, P, E)
            log.append(f"  hop {P}->{E} ({'forward' if forward else 'backward'}): round trip {rt} ticks, catch {catch} "
                       f"ticks: arrival phase {lvds_sync.arrival_phase_ns(catch, forward):.2f} ns (truly {truephase:.2f}), "
                       f"falling edge {falling[E][side]}{' -> ' + str(int(want)) if want != falling[E][side] else ''}")
            if sc["falling"] is None and want != falling[E][side]:
                falling[E][side] = int(want); changed = True
            hops[(P, E)] = (rt, catch, forward, truephase, falling[E][side])
        if not changed: break
    L = {}
    for E in range(n):
        if E == B: continue
        hs = lvds_sync.hops(B, E)
        if all(h in hops for h in hs):
            L[E] = (lvds_sync.board_delay([lvds_sync.hop_delay(hops[h][0], hops[h][1], hops[h][2], sc["steps"][h[0]],
                                                               sc["steps"][h[1]]) for h in hs])
                    + lvds_sync.phase_delay(data_steps(sc)[B], data_steps(sc)[E]))
    # the delays needed (data without delays), per board and per hop
    need, spread = hop_truths(sc, edge_positions(sc, run_sim(sc, delays, plan_data(sc, falling, rng, {}), f"{idx}_d0"), {}))
    # (as if the samples were where the steps are: the hop is what the phase detectors see, phase_delay the rest)
    s, d = sc["steps"], data_steps(sc)
    for (P, E), (rt, catch, forward, truephase, fall) in hops.items():
        if P in need and E in need:
            fit.append(dict(model=sc["model"], forward=forward, rt=rt, catch=catch, phase=truephase, falling=fall,
                            need_ns=(need[E] - need[P]) * 0.3125 - (d[E] - d[P] - s[E] + s[P]) * lvds_sync.PLL_STEP_NS,
                            sP=s[P], sE=s[E]))
    # and the result
    pos = edge_positions(sc, run_sim(sc, delays, plan_data(sc, falling, rng, L), f"{idx}_d1"), L)
    for E in range(n):
        if E == B: continue
        offs = [p[E] - p[B] for p in pos if p and p[B] is not None and p[E] is not None]
        if not offs or E not in need:
            log.append(f"  board {E}: no edges"); ok = False; continue
        # What the calibration can do: per hop, the phase detectors' resolution (half a tick at the end of each of
        # the two measurements that isn't in step with the board's clock: up to 0.625 ns; the software averages it
        # out over positions of the phase detectors' clock, which this calibration doesn't) and lvds_sync's constants
        # (the slow and fast timing models differ from them by up to 0.2 ns, and a little more for the FPGA's paths
        # placed freely); and a sample as stored. Skew between a cable's trigger pairs puts it off by half of it
        # (expect), which the echo can't see.
        hs = lvds_sync.hops(B, E)
        tol = len(hs) * (0.625 + 0.35) / 0.3125 + sc["merging"] - 1
        expect = 0.0
        for a, b in hs:
            clk, fwd, bwd = sc["cables"][min(a, b)]
            expect += (-(fwd - bwd) if b > a else -(bwd - fwd)) / 2 / 0.3125
        good = max(abs(o - expect) for o in offs) <= tol and spread[E] <= 1.01 * sc["merging"]
        ok &= good
        log.append(f"  board {E}: needs {need[E]:7.2f} samples (spread {spread[E]:.2f}), calibrated {8 * L.get(E, float('nan')):7.2f}; "
                   f"with it the edge is {min(offs):+.2f} to {max(offs):+.2f} samples off "
                   f"({'expected ' + format(expect, '+.2f') + ' ' if expect else ''}within {tol:.1f})"
                   f"{'' if good else '   <-- BAD'}")
    return log, ok, fit


def run(software, names, workers=6, fitonly=False):
    sys.path.insert(0, os.path.abspath(software))
    import lvds_sync
    # (the simulated boards are the model the constants are fit to: they have none of what the real boards add)
    lvds_sync.HOP_BOARD_NS = {True: 0.0, False: 0.0}
    from concurrent.futures import ThreadPoolExecutor
    delays = json.load(open(DELAYS_FILE))
    scs = [(i, sc) for i, sc in enumerate(SCENARIOS if not fitonly else FIT_SCENARIOS)
           if not names or any(nm in sc["name"] for nm in names)]
    allok, fits = True, []
    with ThreadPoolExecutor(workers) as ex:
        for log, ok, fit in ex.map(lambda a: run_scenario(a[0], a[1], delays), scs):
            print("\n".join(log), flush=True)
            allok &= ok; fits += fit
    if fits: fit_constants(fits)
    print("ALL OK" if allok else "SOME BAD")
    return allok


def fit_constants(fits):
    """The constants of lvds_sync's formulas that fit the simulation best, per model and direction."""
    import lvds_sync
    print("--- fit: per hop, the delay needed (ns) less round trip/2 + catch/2, and catch - wait")
    for model in ("slow", "fast"):
        for forward in (True, False):
            rows = [f for f in fits if f["model"] == model and f["forward"] == forward]
            if not rows: continue
            ks = [f["need_ns"] - (f["rt"] + f["catch"]) * lvds_sync.PD_TICK_NS / 2 for f in rows]
            # the wait from the arrival to the capturing clock edge, and to the edge the echo goes out on (the next)
            cw = []
            for f in rows:
                wait = (12.5 - f["phase"]) % 12.5 if not f["falling"] else (6.25 - f["phase"]) % 12.5 + 6.25
                cw.append(f["catch"] * lvds_sync.PD_TICK_NS - wait)
            # (and, as a check that the delay needed moves with the boards' phase steps just as the measurements do,
            # its slope against the difference of the steps: it should be about 0)
            x = np.array([(f["sE"] - f["sP"]) * lvds_sync.PLL_STEP_NS for f in rows])
            slope = np.polyfit(x, np.array(ks), 1)[0] if np.ptp(x) > 0 else float("nan")
            print(f"  {model} {'forward ' if forward else 'backward'}: hop constant {np.mean(ks):7.3f} ns "
                  f"(from {min(ks):.3f} to {max(ks):.3f}, {len(ks)} hops); catch constant {np.mean(cw):7.3f} ns "
                  f"(from {min(cw):.3f} to {max(cw):.3f}); slope against the steps {slope:.2f}")


if __name__ == "__main__":
    if sys.argv[1] == "delays":
        d = parse_sta(sys.argv[2])
        json.dump(d, open(DELAYS_FILE, "w"), indent=1)
        print(json.dumps(d, indent=1))
    elif sys.argv[1] in ("run", "fit"):
        software = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "..", "..", "software")
        sys.exit(0 if run(software, sys.argv[3:], fitonly=sys.argv[1] == "fit") else 1)
