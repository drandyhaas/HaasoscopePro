#!/usr/bin/env python3
"""
USB stress test of a connected board: the FT232H link in both directions, with every byte checked. Needs a board;
writes nothing to the flash.

The board is first set up completely by the real program, run without a window. Then its timers are stopped, and
this script alone talks to the board. It alternates two kinds of block:

  commands  computer to board (the FPGA reading the FT232H, RD#): batches of 1-128 commands sent back to back.
            Each is 2,7 with two random bytes, which sets a register and replies with its previous value, so every
            reply must be the value sent one command before.
  readout   board to computer (the FPGA writing to the FT232H, WR#): with the ADC sending its test pattern, an event is
            captured at once and read out as the program does. Then the event memory is read back 10 times, 409,600
            bytes at a time, which is four times round the memory. Nothing writes to the memory between captures, so
            every copy must equal the first byte for byte, and the first must begin with the event read.

Only differences in what came over USB count as errors. Test-pattern errors in a captured event come from the ADC's
LVDS link, not USB: the program re-centers that as the board warms, which can't happen during the test. They are
reported separately. The fans are still set from the temperature every 10 s.

--inject checks the checks: it drops a byte from three command batches and flips a bit in one copy, and each must be
reported (the test then exits with 1).

Usage (from the software directory):
    python test/usb_stress.py [--minutes 30] [--block-seconds 150] [--json results.json] [--inject]
Exits with 0 if there were no USB errors.
"""

import argparse
import faulthandler
import json
import os
import random
import sys
import threading
import time
import traceback

parser = argparse.ArgumentParser(description="USB stress test of a connected board (see the docstring)")
parser.add_argument("--minutes", type=float, default=30, help="how long to run (default 30)")
parser.add_argument("--block-seconds", type=float, default=150, help="length of each block (default 150)")
parser.add_argument("--json", help="write the results to this file")
parser.add_argument("--inject", action="store_true", help="add a few errors on purpose, to check they're caught")
args = parser.parse_args()

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, SOFTDIR)
os.chdir(SOFTDIR)

import numpy as np
from PyQt5 import QtWidgets, QtCore
from usbs import connectdevices, version, tellfirstandlast
from utils import oldbytes, inttobytes
from board import gettemps
import main_window as mw
import data_processor as dp

mw.MainWindow.open_socket = lambda self: None  # (no SCPI server)

NBLOCKS = max(1, round(args.minutes * 60 / (2 * args.block_seconds)))
BIG = 4 * 1024 * 100  # bytes in one read of the event memory: 4 x its 1024 addresses of 100 bytes
REREADS = 10

app = QtWidgets.QApplication(sys.argv[:1])
usbs = connectdevices(1)
if not usbs:
    sys.exit("No board found")
usb = usbs[0]
for _ in range(3):
    version(usb, quiet=True)
oldbytes(usb)
tellfirstandlast(usbs)
win = mw.MainWindow(usbs)
s = win.state
ctl = win.controller
t0 = time.time()
R = {"board": usb.serial.decode(errors="replace") if isinstance(usb.serial, bytes) else str(usb.serial),
     "blocks": [], "errors": []}
LAST_OUT = [time.time()]


def P(*a):
    LAST_OUT[0] = time.time()
    print(f"[{time.time() - t0:7.1f} s]", *a, flush=True)


def stall_watch():
    """Prints every thread's stack if nothing has been printed for 60 s."""
    while True:
        time.sleep(5)
        if time.time() - LAST_OUT[0] > 60:
            print(f"=== nothing printed for {time.time() - LAST_OUT[0]:.0f} s: stacks", flush=True)
            faulthandler.dump_traceback(file=sys.stdout, all_threads=True)
            sys.stdout.flush()
            LAST_OUT[0] = time.time()


threading.Thread(target=stall_watch, daemon=True).start()

NEV = [0]  # events the program has processed during setup
_process_board_data = win.processor.process_board_data


def counting_process_board_data(data, board_idx, xy):
    NEV[0] += 1
    return _process_board_data(data, board_idx, xy)


win.processor.process_board_data = counting_process_board_data


def counters():
    """The firmware's counts of garbled (refused) commands, flash timeouts and idle resets (command 2,23)."""
    usb.send(bytes([2, 23, 0, 0, 100, 100, 100, 100]))
    w = int.from_bytes(usb.recv(4), "little")
    return {"garbled": w >> 16 & 255, "flash_timeouts": w >> 8 & 255, "idle_resets": w & 255}


def temps():
    try:
        return [round(float(t), 1) for t in gettemps(usb)]
    except Exception:
        return None


FAN = [0.0]


def fan_now_and_then():
    if time.time() - FAN[0] > 10:
        FAN[0] = time.time()
        ctl.update_fan()


def resync(why):
    n = oldbytes(usb)
    ver = version(usb)
    P(f"resynchronized after {why}: discarded {n} bytes, firmware version {ver}")
    if ver != s.firmwareversion[0]:
        raise RuntimeError("no valid reply after resynchronizing")


def error(kind, **info):
    info["kind"] = kind
    info["t"] = round(time.time() - t0, 1)
    R["errors"].append(info)
    P(f"ERROR {json.dumps(info)}")
    if len(R["errors"]) > 30:
        raise RuntimeError("too many errors")


rng = random.Random(20261218)


def echo(v):
    """Sends 2,7 with v, unchecked: returns the register's previous value."""
    usb.send(bytes([2, 7, v & 255, v >> 8, 100, 100, 100, 100]))
    return usb.recv(4)


def block_commands(seconds):
    st = {"commands": 0, "batches": 0, "bytes_out": 0, "bytes_in": 0, "bad_batches": 0}
    prev = rng.getrandbits(16)
    echo(prev)
    end = time.time() + seconds
    while time.time() < end:
        fan_now_and_then()
        n = rng.randint(1, 128)
        vals = [rng.getrandbits(16) for _ in range(n)]
        out = b"".join(bytes([2, 7, x & 255, x >> 8, 100, 100, 100, 100]) for x in vals)
        if args.inject and st["batches"] < 3 and n >= 2:
            cut = 8 * (n // 2) + 7
            out = out[:cut] + out[cut + 1:]  # the middle command loses its last byte
            P(f"injected: dropped byte {cut} of a batch of {n} commands")
        sent = usb.send(out)
        rep = usb.recv(4 * n)
        exp = b"".join(p.to_bytes(2, "little") + b"\0\0" for p in [prev] + vals[:-1])
        st["batches"] += 1
        st["commands"] += n
        st["bytes_out"] += sent
        st["bytes_in"] += len(rep)
        if sent != len(out) or rep != exp:
            st["bad_batches"] += 1
            k = next((i for i in range(min(len(rep), len(exp))) if rep[i] != exp[i]), min(len(rep), len(exp)))
            error("command reply", batch=n, sent=sent, expected_len=len(exp), got_len=len(rep), first_diff=k,
                  expected=exp[max(0, k - 8):k + 16].hex(), got=rep[max(0, k - 8):k + 16].hex())
            resync("a wrong command reply")
            prev = rng.getrandbits(16)
            echo(prev)
            continue
        prev = vals[-1]
    return st


def capture():
    """Captures an event and reads it out as the program does; returns its data, or None."""
    for _ in range(1000):
        if ctl._get_channels(0):
            break
    else:
        error("no event ready")
        return None
    if not ctl._get_predata(0):
        error("wrong trigger phase reply")
        return None
    return ctl._get_data(0)


def differs(kind, got, expected, **info):
    a = np.frombuffer(got, np.uint8)
    b = np.frombuffer(expected, np.uint8)
    nb = int(np.count_nonzero(a != b))
    k = int(np.argmax(a != b))
    error(kind, bad_bytes=nb, first_diff=k, expected=expected[k:k + 16].hex(), got=got[k:k + 16].hex(), **info)
    return nb


def block_readout(seconds):
    st = {"captures": 0, "capture_pattern_errors": 0, "captures_with_pattern_errors": 0, "big_reads": 0,
          "bytes_in": 0, "bad_reads": 0, "bad_bytes": 0}
    end = time.time() + seconds
    while time.time() < end:
        fan_now_and_then()
        ev = capture()
        if ev is None:
            resync("a failed capture")
            continue
        st["captures"] += 1
        st["bytes_in"] += len(ev)
        pe = dp.DataProcessor.pattern_errors(ev)
        if pe:
            st["capture_pattern_errors"] += pe
            st["captures_with_pattern_errors"] += 1
            if st["captures_with_pattern_errors"] <= 20:
                P(f"capture {st['captures']} of this block had {pe} test-pattern errors (the ADC's LVDS link, not USB)")
        ref = None
        for i in range(REREADS + 1):
            usb.send(bytes([0, 99, 99, 99] + inttobytes(BIG)))
            d = usb.recv(BIG)
            st["big_reads"] += 1
            st["bytes_in"] += len(d)
            if len(d) != BIG:
                st["bad_reads"] += 1
                error("short read", got_len=len(d), read=i)
                resync("a short read")
                break
            if args.inject and st["big_reads"] == 3:
                d = d[:1000] + bytes([d[1000] ^ 4]) + d[1001:]
                P("injected: flipped a bit in byte 1000 of a copy")
            if ref is None:
                ref = d
                if d[:len(ev)] != ev:
                    st["bad_reads"] += 1
                    st["bad_bytes"] += differs("first copy differs from the event read", d[:len(ev)], ev)
            elif d != ref:
                st["bad_reads"] += 1
                st["bad_bytes"] += differs("copy differs", d, ref, read=i)
    return st


def stress():
    for timer in (win.update_timer, win.measurement_timer, win.status_timer, win.fan_timer):
        timer.stop()
    time.sleep(0.5)
    resync("stopping the program's timers")
    R["start"] = {"counters": counters(), "temps": temps(), "firmware": s.firmwareversion[0],
                  "boot_status": ctl.boot_status[0].describe() if ctl.boot_status[0] else None}
    P(f"start: {json.dumps(R['start'])}")
    old_triggertype = s.triggertype[0]
    s.triggertype[0] = 4  # capture at once, without waiting for a trigger
    ctl.set_adc_test_pattern(0, True)
    try:
        time.sleep(0.1)
        for _ in range(3):  # (the first captures may be taken while the pattern switches on)
            if capture() is None:
                resync("a warm-up capture")
        for b in range(NBLOCKS):
            for name, fn in (("commands", block_commands), ("readout", block_readout)):
                t = time.time()
                st = fn(args.block_seconds)
                dt = time.time() - t
                st.update(block=b, name=name, seconds=round(dt, 1), temps=temps(), counters=counters(),
                          mb_per_s_in=round(st["bytes_in"] / dt / 1e6, 2),
                          mb_per_s_out=round(st.get("bytes_out", 0) / dt / 1e6, 2))
                R["blocks"].append(st)
                P(f"{name} {b + 1}/{NBLOCKS}: {json.dumps(st)}")
    finally:
        ctl.set_adc_test_pattern(0, False)
        s.triggertype[0] = old_triggertype
        ctl.send_trigger_info(0)  # (puts back the register that 2,7 sets)
    total = {}
    for st in R["blocks"]:
        for k, v in st.items():
            if isinstance(v, (int, float)) and k not in ("block", "seconds", "mb_per_s_in", "mb_per_s_out"):
                total[k] = total.get(k, 0) + v
    R["totals"] = total
    R["end"] = {"counters": counters(), "temps": temps(), "usb_errors": len(R["errors"])}
    P(f"totals: {json.dumps(total)}")
    P(f"end: {json.dumps(R['end'])}")


def driver():
    t = time.time()
    while not (NEV[0] >= 10 and not any(p > -10 for p in s.plljustreset)) and time.time() - t < 90:
        yield 0.1  # (wait for the setup, including the LVDS phase calibration, and a few events)
    P(f"set up: {NEV[0]} events, firmware {s.firmwareversion[0]}")
    try:
        stress()
    except Exception:
        P(f"stopped:\n{traceback.format_exc()}")
        R["failed"] = traceback.format_exc()


steps = driver()
EXIT = [1]


def tick():
    try:
        wait = next(steps)
    except StopIteration:
        if args.json:
            with open(args.json, "w") as f:
                json.dump(R, f, indent=1, default=str)
        ok = not R["errors"] and "failed" not in R
        P("PASS: no USB errors" if ok else f"FAIL: {len(R['errors'])} USB errors" if R["errors"] else "FAIL: stopped")
        EXIT[0] = 0 if ok else 1
        win.close()  # (this can end the event loop at once)
        QtCore.QTimer.singleShot(500, lambda: os._exit(EXIT[0]))
        return
    QtCore.QTimer.singleShot(int(wait * 1000), tick)


QtCore.QTimer.singleShot(2000, tick)
app.exec_()
os._exit(EXIT[0])
