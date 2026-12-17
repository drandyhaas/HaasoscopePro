#!/usr/bin/env python3
"""
Smoke test of a packaged release: the zip that windowspyinstaller.bat, macpyinstaller.sh or linuxpyinstaller.sh makes.
The build workflow (.github/workflows/build.yml) runs it on each build. It needs no board, FTDI driver or display:

- the zip unpacks into one HaasoscopePro_<OS> folder (no absolute or ../ paths in it), which holds the program, the
  dummy board server, the files the program loads at run time and the firmware it installs on boards;
- the packaged program, started from another directory with the Qt "offscreen" platform, connects to the packaged dummy
  board, acquires events and serves them on its SCPI port, without printing a Python traceback.

Usage (from the software directory):  python test/smoke_test_package.py path/to/HaasoscopePro_<OS>.zip [--seconds N]

The program's SCPI port (32001) must be free: don't run this while the Haasoscope Pro software is running.
"""

import argparse
import glob
import hashlib
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(SOFTDIR)
SCPI_PORT = 32001
BOARD_PORT = 29998

failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failures.append(what)
    return ok


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def unpack(zip_path, dest, os_name):
    """Checks the zip's layout and unpacks it; returns the HaasoscopePro_<OS> folder."""
    top = f"HaasoscopePro_{os_name}/"
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        bad = [n for n in names if not n.startswith((top, "__MACOSX/")) or n.startswith("/") or ".." in n.split("/")]
        check(not bad, f"every path in the zip is inside {top} ({len(names)} entries)"
              + (f": not {bad[:5]}" if bad else ""))
        if os.name == "nt":
            z.extractall(dest)
    if os.name != "nt":  # unzip keeps the executable bits and the symbolic links (of macOS frameworks)
        subprocess.run(["unzip", "-q", zip_path, "-d", dest], check=True)
    return os.path.join(dest, top)


def wait_for_port(port, timeout, proc=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            socket.create_connection(("localhost", port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.5)
    return False


def recv_all(sock, nbytes):
    data = bytearray()
    while len(data) < nbytes:
        chunk = sock.recv(nbytes - len(data))
        if not chunk:
            raise ConnectionError("connection closed while receiving data")
        data += chunk
    return bytes(data)


def read_waveform(sock):
    """Requests one event (the SCPI "K" command) and returns (sequence number, [(channel, samples as int16 bytes)])."""
    sock.sendall(b"K\n")
    seqnum, numchan, fspersample, triggerpos, wfms = struct.unpack("<IHqqd", recv_all(sock, 30))
    chans = []
    for _ in range(numchan):
        index, memdepth, scale, offset, trigphase, clip = struct.unpack("<BQfffB", recv_all(sock, 22))
        chans.append((index, recv_all(sock, 2 * memdepth)))
    return seqnum, chans


def tail(path, lines=40):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError as e:
        return f"({e})"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("zip", help="HaasoscopePro_<OS>.zip")
    parser.add_argument("--seconds", type=float, default=120, help="how long to wait for the program to start")
    args = parser.parse_args()

    match = re.search(r"HaasoscopePro_(\w+)\.zip$", os.path.basename(args.zip))
    os_name = match.group(1) if match else {"win32": "Windows", "darwin": "Mac"}.get(sys.platform, "Linux")
    exe_suffix = ".exe" if os_name == "Windows" else ""
    work = tempfile.mkdtemp(prefix="haasoscope_smoke_")
    procs = []
    try:
        # --- the package's contents
        root = unpack(args.zip, os.path.join(work, "unpacked"), os_name)
        app_dir = os.path.join(root, f"{os_name}_HaasoscopeProQt")
        program = os.path.join(app_dir, "HaasoscopeProQt" + exe_suffix)
        dummy = os.path.join(app_dir, "dummy_server" + exe_suffix)
        for path in (program, dummy):
            check(os.path.isfile(path) and os.access(path, os.X_OK), f"{os.path.relpath(path, root)} is executable")

        needed = [os.path.basename(p) for p in glob.glob(os.path.join(SOFTDIR, "*.ui"))] + ["icon.png", "haasoscope.fir"]
        needed += {"Windows": ["ftdi_setup.exe"], "Mac": ["libftd2xx.dylib"],
                   "Linux": ["libftd2xx.so", "ft245.rules"]}.get(os_name, [])
        missing = [n for n in needed if not os.path.isfile(os.path.join(app_dir, n))]
        check(not missing, f"{os_name}_HaasoscopeProQt has {', '.join(needed)}" + (f": missing {missing}" if missing else ""))

        for name in ("coincidence_auto.rpd", "coincidence_compressed_auto.rpd"):  # (the factory and application images)
            rpd = os.path.join("adc board firmware", "output_files", name)
            packaged_rpd = os.path.join(root, rpd)
            check(os.path.isfile(packaged_rpd) and sha256(packaged_rpd) == sha256(os.path.join(REPO, rpd)),
                  f"{rpd} is the repository's firmware")
        if os_name == "Linux":
            check(os.path.isfile(os.path.join(root, "adc board firmware", "blaster.rules")), "blaster.rules is there")
        if failures:
            return 1

        # --- the program, on a dummy board
        logs = {name: os.path.join(work, name + ".log") for name in ("dummy", "program", "program_err")}
        procs.append(subprocess.Popen([dummy, "--port", str(BOARD_PORT)], cwd=work,
                                      stdout=open(logs["dummy"], "w"), stderr=subprocess.STDOUT))
        if not check(wait_for_port(BOARD_PORT, 60, procs[0]), f"the packaged dummy board listens on port {BOARD_PORT}"):
            print(tail(logs["dummy"]))
            return 1

        elsewhere = os.path.join(work, "elsewhere")  # (it must find its files wherever it is started from)
        os.makedirs(elsewhere)
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        start = time.time()
        program_proc = subprocess.Popen([program, "--socket", f"localhost:{BOARD_PORT}", "--max-devices", "0"],
                                        cwd=elsewhere, env=env, stdout=open(logs["program"], "w"),
                                        stderr=open(logs["program_err"], "w"))
        procs.append(program_proc)
        listening = wait_for_port(SCPI_PORT, args.seconds, program_proc)
        check(listening, f"the program starts and serves SCPI on port {SCPI_PORT} "
                         f"({time.time() - start:.0f} s{'' if program_proc.poll() is None else f', exit code {program_proc.poll()}'})")
        if listening:
            try:
                with socket.create_connection(("localhost", SCPI_PORT), timeout=30) as sock:
                    sock.sendall(b"*IDN?\n")
                    idn = sock.recv(4096).decode(errors="replace").strip()
                    check(idn.startswith("DrAndyHaas"), f"*IDN? -> {idn!r}")
                    events = []
                    for _ in range(5):  # (K returns the latest event right away, so space them out)
                        events.append(read_waveform(sock))
                        time.sleep(0.5)
                seqnums = [e[0] for e in events]
                check(seqnums[-1] > seqnums[0], f"it keeps acquiring events (sequence numbers {seqnums})")
                chans = events[-1][1]
                check(len(chans) > 0 and all(len(data) > 0 for _, data in chans),
                      f"events have samples ({[(i, len(d) // 2) for i, d in chans]} channel: samples)")
                check(any(data.strip(b"\0") for _, data in chans), "the samples aren't all zero")
            except (OSError, ConnectionError, struct.error) as e:
                check(False, f"SCPI conversation: {type(e).__name__}: {e}")
            check(program_proc.poll() is None, "the program is still running")

        for p in procs:
            p.kill()
            p.wait(30)
        printed = open(logs["program"], encoding="utf-8", errors="replace").read() + \
            open(logs["program_err"], encoding="utf-8", errors="replace").read()
        check("Traceback" not in printed, "the program printed no Python traceback")
        if failures:
            for name in ("program_err", "program", "dummy"):
                print(f"----- end of the {name} output\n{tail(logs[name])}")
        return 1 if failures else 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        time.sleep(1)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all passed" if code == 0 else f"{len(failures)} failed: {failures}")
    sys.exit(code)
