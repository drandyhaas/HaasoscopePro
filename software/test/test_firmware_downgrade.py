#!/usr/bin/env python3
"""
Checks the startup with a board whose firmware is newer than this software works with (a dummy board that reports
firmware_in_software + 1). The program sets the board up completely all the same, and only then offers to install this
software's firmware on it (a downgrade). If the setup didn't complete, it offers only the newer software: writing the
flash of a board whose setup had stopped early (before its clocks were set up) hung partway, and the board could no
longer start until its firmware was written over JTAG. The flash write itself is replaced by a stand-in.

  install     complete setup: offered the newer software, the downgrade, or quit; the downgrade writes the board,
              set up completely by then
  quit        the same, and Quit writes nothing
  incomplete  the board's clock chip doesn't lock: offered only the newer software or quit, nothing written

Each scenario runs in its own process (the Qt "offscreen" platform), with its own dummy board.

Usage (from the software directory):  python test/test_firmware_downgrade.py [scenario ...]
"""

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCENARIOS = ["install", "quit", "incomplete"]


def child(scenario, port):
    home = tempfile.mkdtemp(prefix="hspro_home_")  # (nothing of the user's is read or written)
    os.environ["HOME"] = os.environ["USERPROFILE"] = home
    sys.path.insert(0, SOFTDIR)
    os.chdir(SOFTDIR)
    from PyQt5 import QtWidgets
    from PyQt5.QtWidgets import QMessageBox
    import main_window as mw
    import update_checker
    import hardware_controller
    import webbrowser
    from usbs import connect_socket_devices

    mw.MainWindow.open_socket = lambda self: None
    update_checker.UpdateChecker.check_for_updates = lambda self: None
    shown, messages, opened, written = [], [], [], []
    choice = {"install": None, "quit": "Quit", "incomplete": "Get the newer software"}[scenario]

    def fake_exec(box):
        buttons = [b.text() for b in box.buttons()]
        shown.append((box.windowTitle(), box.text(), buttons))
        click = choice or next((t for t in buttons if t.startswith("Install firmware")), None)
        for b in box.buttons():
            if b.text() == click:
                b.click()
                break
        return 0
    QMessageBox.exec_ = fake_exec
    QMessageBox.information = staticmethod(lambda *a, **k: messages.append(a[1:3]))
    QMessageBox.critical = staticmethod(lambda *a, **k: messages.append(("CRITICAL",) + tuple(a[1:3])))
    webbrowser.open = lambda url, *a, **k: opened.append(url)

    def fake_update(self, board, progress_callback=None):  # (instead of writing the flash)
        written.append((board, list(getattr(self, "setup_complete", ["not tracked"]))))
        return True, "ok"
    hardware_controller.HardwareController.update_firmware = fake_update
    if scenario == "incomplete":
        hardware_controller.HardwareController.adfreset = lambda self, board_idx: False

    app = QtWidgets.QApplication(sys.argv[:1])  # noqa: F841 (kept alive)
    oks = []

    def check(name, ok, info=""):
        oks.append(bool(ok))
        print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + (f": {info}" if info and not ok else ""), flush=True)

    usbs = connect_socket_devices([f"localhost:{port}"])
    try:
        mw.MainWindow(usbs)
        check("the program stops after the offer", False, "it went on")
    except SystemExit:
        check("the program stops after the offer", True)
    bundled = mw.ScopeState(1, 2).firmware_in_software
    offer = shown[-1] if shown else None
    # (by its text: on macOS a message box has no window title)
    check("offered once, for the board with the newer firmware",
          len(shown) == 1 and "newer firmware" in offer[1] and f"Board 0: firmware {bundled + 1}" in offer[1], shown)
    check("no 'Board Setup Failed' message", not any(m[0] == "CRITICAL" for m in messages), messages)
    if scenario in ("install", "quit"):
        check("complete setup: offered the newer software, the downgrade, or quit",
              offer and sorted(offer[2]) == sorted(["Get the newer software", f"Install firmware {bundled}", "Quit"]),
              offer)
    else:
        check("incomplete setup: offered only the newer software, or quit",
              offer and sorted(offer[2]) == sorted(["Get the newer software", "Quit"]), offer)
    if scenario == "install":
        check("the downgrade wrote board 0, set up completely by then", written == [(0, [True])], written)
    else:
        check("nothing written", written == [], written)
    if scenario == "incomplete":
        check("'Get the newer software' opens the releases page",
              [u.rsplit("/", 1)[-1] for u in opened] == ["releases"], opened)
    print(f"RESULT {scenario}: {'PASS' if all(oks) else 'FAIL'}", flush=True)
    os._exit(0)


def listening(port):
    try:
        with socket.create_connection(("localhost", port), timeout=0.5):
            return True
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=19950, help="port for the dummy board (default 19950)")
    parser.add_argument("--timeout", type=float, default=120, help="seconds before a scenario counts as hung")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("scenario", nargs="*", default=SCENARIOS, help=f"scenarios to run (default: all of {SCENARIOS})")
    args = parser.parse_args()
    if args.child:
        child(args.scenario[0], args.port)
        return

    sys.path.insert(0, SOFTDIR)
    from scope_state import ScopeState
    newer = ScopeState(1, 2).firmware_in_software + 1
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
    results = {}
    for name in args.scenario:
        print(f"=== {name}", flush=True)
        server = subprocess.Popen([sys.executable, "-u", os.path.join("dummy_scope", "dummy_server.py"),
                                   "--port", str(args.port), "--version", str(newer)], cwd=SOFTDIR, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.time() + 15
            while not listening(args.port) and time.time() < end:
                time.sleep(0.2)
            if not listening(args.port):
                sys.exit(f"dummy board on port {args.port} did not start")
            proc = subprocess.run([sys.executable, "-u", os.path.abspath(__file__), "--child", "--port",
                                   str(args.port), name], cwd=SOFTDIR, env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=args.timeout)
            out = proc.stdout
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or "") + f"\n  FAIL  hung: killed after {args.timeout:.0f} s\n"
        finally:
            server.kill()
            server.wait()
        ok = f"RESULT {name}: PASS" in out
        for line in out.splitlines():
            if line.startswith(("  ok", "  FAIL", "RESULT")) or not ok:
                print(line)
        results[name] = ok
    print("\n".join(f"{'PASS' if ok else 'FAIL'}  {name}" for name, ok in results.items()))
    sys.exit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    main()
