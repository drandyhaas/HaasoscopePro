#!/usr/bin/env python3
"""
Tests of the SCPI server (SCPIsocket.py) inside a MainWindow running on dummy boards: no hardware and no display needed.

Starts dummy boards (dummy_scope/dummy_server.py) and runs each scenario in its own process with the Qt "offscreen"
platform, since a scenario may end the application and a hang must not stop the others:
  control     STOP/START/SINGLE/FORCE take effect (acquisition really stops and resumes), run on the GUI thread, and
              don't do USB I/O on the socket thread; K replies don't count as events; the trigger position is in fs
  disconnect  a client that goes away in the middle of K replies, or stops reading them, doesn't freeze acquisition
  exception   an exception in the acquisition loop doesn't leave a pending K request waiting for ever
  close       closing the window with an idle client connected returns promptly
  critical    a critical error with a K request pending doesn't hang, shows its message and powers the boards down
  datafail    the same for the "Data Processing Failed" exit path
  usbgone     a critical error whose board power-down fails (dead USB) still shows its message and exits

Usage (from the software directory):
    python test/test_scpi_server.py [--boards N] [--board-port P] [--scpi-port P] [scenario ...]

The SCPI server is moved off its default port, so that this can't talk to (or clash with) a Haasoscope in use.
"""

import argparse
import os
import socket
import struct
import subprocess
import sys
import threading
import time

SOFTDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCENARIOS = ["control", "disconnect", "exception", "close", "critical", "datafail", "usbgone"]


# ----------------------------------------------------------------------------------------------------------------------
# SCPI client

def recv_all(sock, nbytes):
    data = bytearray()
    while len(data) < nbytes:
        chunk = sock.recv(nbytes - len(data))
        if not chunk: raise ConnectionError("connection closed while receiving data")
        data += chunk
    return bytes(data)


class Client:
    def __init__(self, port, timeout=10):
        self.sock = socket.create_connection(("localhost", port), timeout=timeout)

    def cmd(self, command):
        self.sock.sendall((command + "\n").encode())

    def query(self, command):
        self.cmd(command)
        return self.sock.recv(4096).decode(errors="ignore")

    def sync(self):
        """Returns once the server has handled all commands sent before (it handles them in order)."""
        return self.query("*IDN?").startswith("DrAndyHaas")

    def waveform(self):
        self.cmd("K")
        return self.read_waveform()

    def read_waveform(self):
        seqnum, numchan, fspersample, triggerpos, wfms = struct.unpack("<IHqqd", recv_all(self.sock, 30))
        chans = []
        for _ in range(numchan):
            index, memdepth, scale, offset, trigphase, clip = struct.unpack("<BQfffB", recv_all(self.sock, 22))
            recv_all(self.sock, 2 * memdepth)
            chans.append((index, memdepth))
        return dict(seqnum=seqnum, numchan=numchan, fspersample=fspersample, triggerpos=triggerpos, chans=chans)

    def close(self, reset=False):
        if reset:  # go away abruptly, as a client that crashed or lost its network
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        self.sock.close()


# ----------------------------------------------------------------------------------------------------------------------
# One scenario, in a child process

class Checks:
    def __init__(self):
        self.failed = []

    def __call__(self, ok, what):
        print(("  ok    " if ok else "  FAIL  ") + what, flush=True)
        if not ok: self.failed.append(what)
        return ok


def wait_until(cond, timeout, step=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond(): return True
        time.sleep(step)
    return cond()


def child(args):
    sys.path.insert(0, SOFTDIR)
    os.chdir(SOFTDIR)
    from PyQt5 import QtCore, QtWidgets
    import SCPIsocket
    SCPIsocket.DataSocket.PORT = args.scpi_port
    import main_window as mw
    from usbs import connect_socket_devices

    app = QtWidgets.QApplication(sys.argv[:1])
    qt_warnings = []
    def qt_message(mode, context, message):
        if "font" in message.lower(): return  # (offscreen Qt without fonts)
        qt_warnings.append(message)
        print("Qt:", message, flush=True)
    QtCore.qInstallMessageHandler(qt_message)

    dialogs = []
    class StubMessageBox(QtWidgets.QMessageBox):  # a modal dialog would wait forever for a click
        @staticmethod
        def critical(parent, title, message, *a):
            dialogs.append(title)
            print(f"(dialog: {title})", flush=True)
    mw.QMessageBox = StubMessageBox

    usbs = connect_socket_devices([f"localhost:{args.board_port + i}" for i in range(args.boards)])
    win = mw.MainWindow(usbs)
    win.show()
    s, controller = win.state, win.controller
    main_thread = threading.current_thread()
    socket_thread = win.socket_thread
    check = Checks()

    class GuiCall(QtCore.QObject):
        """Runs a function on the GUI thread for the test thread, and returns its result."""
        request = QtCore.pyqtSignal(object)
        def __init__(self):
            super().__init__()
            self.request.connect(self.run)
        @QtCore.pyqtSlot(object)
        def run(self, job): job()
        def __call__(self, func, timeout=15):
            box, done = {}, threading.Event()
            def job():
                try: box["value"] = func()
                except BaseException as e: box["error"] = e
                done.set()
            self.request.emit(job)
            if not done.wait(timeout): raise TimeoutError("the GUI thread did not run the call (hung?)")
            if "error" in box: raise box["error"]
            return box.get("value")
    gui = GuiCall()

    # Count acquired events, independent of state.nevents (which the old SCPI server also bumped)
    acquired = [0]
    orig_process_event = win.update_plot_process_event
    def counting_process_event(raw_data_map):
        acquired[0] += 1
        return orig_process_event(raw_data_map)
    win.update_plot_process_event = counting_process_event

    # Record which threads run the acquisition controls and the USB I/O
    calls = []
    def record(obj, name, label):
        orig = getattr(obj, name)
        def wrapper(*a, **k):
            calls.append((label, threading.current_thread()))
            return orig(*a, **k)
        setattr(obj, name, wrapper)
    for name in ("dostartstop", "single_clicked", "rolling_clicked"): record(win, name, name)
    record(controller, "set_rolling", "set_rolling")
    for i, usb in enumerate(win.usbs): record(usb, "send", f"usb{i}.send")

    def gui_state():
        return gui(lambda: dict(paused=s.paused, timer=win.update_timer.isActive(), run=win.ui.runButton.isChecked(),
                                getone=s.getone, rolling=s.isrolling))

    def consistent(what):
        st = gui_state()
        check(st["timer"] == (not st["paused"]) and st["run"] == (not st["paused"]),
              f"{what}: acquisition timer and Run button match the paused state {st}")
        return st

    def acquiring(what, timeout=5):
        n = acquired[0]
        check(wait_until(lambda: acquired[0] >= n + 3, timeout), f"{what}: acquisition runs ({acquired[0] - n} events)")

    def stopped(what):
        time.sleep(0.3)
        n = acquired[0]
        time.sleep(0.7)
        check(acquired[0] == n, f"{what}: acquisition stopped ({acquired[0] - n} events)")

    def timed_close():
        t0 = time.time()
        win.close()
        return time.time() - t0

    def scenario_control():
        c = Client(args.scpi_port)
        check(c.sync(), "*IDN? answered")
        nchan = s.num_board * s.num_chan_per_board

        c.cmd("STOP"); c.sync()
        stopped("STOP")
        consistent("STOP")

        nevents = s.nevents
        wfs = [c.waveform() for _ in range(5)]
        check(all(w["numchan"] == nchan and len(w["chans"]) == nchan for w in wfs), f"K replies have {nchan} channels")
        check(s.nevents == nevents and wfs[-1]["seqnum"] == nevents,
              f"K replies are not counted as events (nevents {nevents} -> {s.nevents}, seqnum {wfs[-1]['seqnum']})")

        c.cmd("START"); c.sync()
        acquiring("START")
        consistent("START")

        # Polling K while acquiring: replies keep coming, events keep being taken
        n = acquired[0]
        t0 = time.time()
        wfs = [c.waveform() for _ in range(50)]
        check(all(w["numchan"] == nchan for w in wfs) and acquired[0] > n,
              f"50 K replies while acquiring took {time.time() - t0:.1f} s, {acquired[0] - n} events taken meanwhile")

        # A remote single-shot loop, as ngscopeclient does it
        c.cmd("STOP"); c.sync()
        stopped("STOP before SINGLE")
        for i in range(3):
            n = acquired[0]
            c.cmd("SINGLE"); c.sync()
            check(wait_until(lambda: acquired[0] > n and s.paused, 5),
                  f"SINGLE #{i + 1}: one event taken, then paused ({acquired[0] - n} events, paused={s.paused})")
            c.waveform()
            consistent(f"SINGLE #{i + 1}")
        c.cmd("START"); c.sync()
        acquiring("START after SINGLE")
        consistent("START after SINGLE")

        # FORCE from Normal mode switches to Auto, which is sent to every board
        if s.isrolling: gui(win.rolling_clicked)
        c.cmd("STOP"); c.sync()
        stopped("STOP before FORCE")
        n = acquired[0]
        ncalls = len(calls)
        c.cmd("FORCE"); c.sync()
        check(wait_until(lambda: acquired[0] > n and s.paused, 5), "FORCE: one event taken, then paused")
        check(s.isrolling and any(label == "set_rolling" for label, _ in calls[ncalls:]), "FORCE: switched to Auto mode")
        consistent("FORCE")

        # The trigger position is in fs, also when the time axis is in us
        for _ in range(12):
            if s.nsunits >= 1e3: break
            gui(win.time_slow)
        w = c.waveform()
        expect = win.plot_manager.current_vline_pos * s.nsunits * 1e6
        check(s.nsunits >= 1e3 and abs(w["triggerpos"] - expect) <= max(2, 1e-6 * expect),
              f"trigger position {w['triggerpos']} fs, expected {expect:.0f} fs (time axis in {s.units})")

        controls = [(label, t) for label, t in calls if not label.startswith("usb")]
        check(controls and all(t is main_thread for label, t in controls),
              "acquisition controls ran on the GUI thread: "
              + ", ".join(sorted({f"{label} on {t.name}" for label, t in controls})))
        on_socket_thread = sorted({label for label, t in calls if t is socket_thread})
        check(not on_socket_thread, f"no USB I/O or controls on the SCPI thread {on_socket_thread}")
        cross = [m for m in qt_warnings if "thread" in m.lower()]
        check(not cross, f"no Qt cross-thread warnings {cross}")
        c.close()

    def scenario_disconnect():
        c = Client(args.scpi_port)
        check(c.sync(), "*IDN? answered")
        c.sock.sendall(b"K\n" * 300)  # far more reply data than the socket buffers hold
        recv_all(c.sock, 100)
        time.sleep(0.3)
        c.close(reset=True)
        time.sleep(0.5)
        acquiring("after a client went away in the middle of K replies")
        check(not win.socket.issending, "not left sending")

        c2 = Client(args.scpi_port)
        t0 = time.time()
        check(c2.sync(), f"a new client is served ({time.time() - t0:.1f} s)")
        check(c2.waveform()["numchan"] == s.num_board * s.num_chan_per_board, "and gets K replies")
        c2.close()

        c3 = Client(args.scpi_port)
        check(c3.sync(), "another client is served")
        c3.sock.sendall(b"K\n" * 300)  # ... and then never reads them
        time.sleep(1.0)
        acquiring("while a client doesn't read its K replies")

        dt = gui(timed_close, timeout=30)
        check(dt < 1.5, f"closing the window with that client connected took {dt:.1f} s")
        check(wait_until(lambda: not socket_thread.is_alive(), 3), "the SCPI thread ended")

    def scenario_exception():
        c = Client(args.scpi_port)
        check(c.sync(), "*IDN? answered")
        raised = threading.Event()
        def raising_process_event(raw_data_map):
            if raised.is_set(): return counting_process_event(raw_data_map)
            raised.set()
            c.cmd("K")
            time.sleep(0.3)  # (the K request now waits for this event to be done)
            win.dostartstop()  # (stopped, so no later event clears state.isdrawing either)
            raise ValueError("simulated bug in the event processing")
        win.update_plot_process_event = raising_process_event
        if not check(raised.wait(10), "the acquisition loop raised"): return
        t0 = time.time()
        w = c.read_waveform()
        check(w["numchan"] == s.num_board * s.num_chan_per_board, f"the pending K was answered ({time.time() - t0:.1f} s)")
        c.cmd("START"); c.sync()
        acquiring("after the exception")

    def scenario_close():
        c = Client(args.scpi_port)
        check(c.sync(), "*IDN? answered")
        acquiring("with an idle client connected")
        dt = gui(timed_close, timeout=30)
        check(dt < 1.5, f"closing the window with an idle client connected took {dt:.1f} s")
        check(wait_until(lambda: not socket_thread.is_alive(), 3), "the SCPI thread ended")
        c.sock.settimeout(3)
        try: closed = c.sock.recv(10) == b""
        except OSError: closed = True
        check(closed, "the client's connection was closed")

    def scenario_critical(kind):
        cleanups = []
        orig_cleanup = controller.cleanup
        def recording_cleanup():
            cleanups.append(threading.current_thread())
            return orig_cleanup()
        controller.cleanup = recording_cleanup
        import board
        orig_board_cleanup = board.cleanup
        def recording_board_cleanup(usb):
            cleanups.append(threading.current_thread())
            return orig_board_cleanup(usb)
        board.cleanup = recording_board_cleanup

        c = Client(args.scpi_port)
        check(c.sync(), "*IDN? answered")
        acquiring("before the error")
        result = {}
        done = threading.Event()

        def pending_k():
            """While the GUI is in the middle of an event (state.isdrawing), get a K request waiting for it."""
            c.cmd("K")
            time.sleep(0.3)
            result["t0"] = time.time()

        if kind in ("critical", "usbgone"):
            def failing_process_event(raw_data_map):
                if result: return orig_process_event(raw_data_map)
                pending_k()
                if kind == "usbgone":
                    def dead(*a): raise OSError("simulated: device gone")
                    for usb in win.usbs: usb.send = dead
                try:
                    win.handle_critical_error("Simulated Critical Error", "test")
                except SystemExit as e:
                    result["exit"] = e.code
                result["dt"] = time.time() - result["t0"]
                done.set()
                return False
            win.update_plot_process_event = failing_process_event
            expect_title, expect_exit = "Simulated Critical Error", -1
        else:
            def garbled(raw_data, board_idx, xydata):
                if result: raise RuntimeError("simulated garbled data, again")
                pending_k()
                win.data_error_count[board_idx] = 3  # resync already tried (and it didn't help)
                raise RuntimeError("simulated garbled data")
            win.processor.process_board_data = garbled
            def catching_process_event(raw_data_map):
                try:
                    return orig_process_event(raw_data_map)
                except SystemExit as e:
                    result["exit"] = e.code
                    result["dt"] = time.time() - result["t0"]
                    done.set()
                    return False
            win.update_plot_process_event = catching_process_event
            expect_title, expect_exit = "Data Processing Failed", -7

        if not check(done.wait(20), "the error path finished (no hang)"): return
        check(result["dt"] < 5, f"it took {result['dt']:.1f} s")
        check(dialogs == [expect_title], f"its message was shown {dialogs}")
        check(result.get("exit") == expect_exit, f"it exits with {result.get('exit')}")
        check(not socket_thread.is_alive(), "the SCPI thread ended")
        if kind == "usbgone":
            check(bool(cleanups), "a board power-down was tried")
        else:
            check(bool(cleanups) and all(t is main_thread for t in cleanups), "the boards were powered down")

    def run():
        try:
            if not check(wait_until(lambda: acquired[0] >= 3, 60), "acquisition started"): return
            if args.scenario in ("critical", "datafail", "usbgone"): scenario_critical(args.scenario)
            else: {"control": scenario_control, "disconnect": scenario_disconnect, "exception": scenario_exception,
                   "close": scenario_close}[args.scenario]()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(False, f"exception {e!r}")
        finally:
            print(f"RESULT {args.scenario}: {'FAIL' if check.failed else 'PASS'}", flush=True)
            os._exit(1 if check.failed else 0)

    threading.Thread(target=run, daemon=True).start()
    app.exec_()
    time.sleep(60)  # (the test thread ends the process)
    os._exit(3)


# ----------------------------------------------------------------------------------------------------------------------
# Driver: start the dummy boards, run each scenario in a child process

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--boards", type=int, default=2, help="number of dummy boards (default 2)")
    parser.add_argument("--board-port", type=int, default=19990, help="port of the first dummy board (default 19990)")
    parser.add_argument("--scpi-port", type=int, default=19994, help="port for the SCPI server (default 19994)")
    parser.add_argument("--timeout", type=float, default=120, help="seconds before a scenario counts as hung")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("scenario", nargs="*", default=SCENARIOS, help=f"scenarios to run (default: all of {SCENARIOS})")
    args = parser.parse_args()
    if args.child:
        args.scenario = args.scenario[0]
        child(args)
        return

    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
    servers = [subprocess.Popen([sys.executable, "-u", os.path.join("dummy_scope", "dummy_server.py"),
                                 "--port", str(args.board_port + i)], cwd=SOFTDIR, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for i in range(args.boards)]
    results = {}
    try:
        for i in range(args.boards):
            if not wait_until(lambda: _listening(args.board_port + i), 15, 0.2):
                sys.exit(f"dummy board on port {args.board_port + i} did not start")
        for name in args.scenario:
            print(f"=== {name} ({args.boards} board(s))", flush=True)
            cmd = [sys.executable, "-u", os.path.abspath(__file__), "--child", "--boards", str(args.boards),
                   "--board-port", str(args.board_port), "--scpi-port", str(args.scpi_port), name]
            proc = subprocess.Popen(cmd, cwd=SOFTDIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace")
            lines, finished = [], threading.Event()
            def read():
                for line in proc.stdout:
                    lines.append(line)
                    if line.startswith("RESULT"): finished.set()
                finished.set()
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            if not finished.wait(args.timeout):
                lines.append(f"  FAIL  hung: killed after {args.timeout:.0f} s\n")
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                # (os._exit with Qt still running can occasionally hang on Windows, after the result is in)
                proc.kill()
                proc.wait()
            reader.join(5)
            ok = any(line.startswith(f"RESULT {name}: PASS") for line in lines)
            for line in lines:
                if ok and not line.startswith(("  ok", "  FAIL", "RESULT")): continue
                print(line, end="")
            results[name] = ok
    finally:
        for p in servers:
            p.kill()
            p.wait()
    print("\n".join(f"{'PASS' if ok else 'FAIL'}  {name}" for name, ok in results.items()))
    sys.exit(0 if all(results.values()) else 1)


def _listening(port):
    try:
        with socket.create_connection(("localhost", port), timeout=0.5):
            return True
    except OSError:
        return False


if __name__ == "__main__":
    main()
