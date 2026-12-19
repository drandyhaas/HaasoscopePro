import socket
import struct
import threading
import time
import traceback
import numpy as np
from PyQt5 import QtCore


class GuiThreadCaller(QtCore.QObject):
    """
    Delivers functions from the socket thread to the GUI thread, through the GUI thread's event queue.
    Qt widgets and timers may only be used from the GUI thread (a QTimer started from another thread is refused, with
    just a warning), and the boards' USB devices are used by the acquisition loop on the GUI thread, so commands that
    change the acquisition have to run there.
    """
    requested = QtCore.pyqtSignal(object)

    def __init__(self):
        super().__init__()
        app = QtCore.QCoreApplication.instance()
        if app is not None: self.moveToThread(app.thread())
        # (emitted from another thread, the signal is queued and the slot runs on this object's thread)
        self.requested.connect(self.run)

    @QtCore.pyqtSlot(object)
    def run(self, job):
        job()


class DataSocket:
    """
    Implements a TCP socket server for remote control of the Haasoscope.

    This class runs in a separate thread and listens for SCPI-like commands
    to query the oscilloscope's state and retrieve waveform data.
    It must be created on the GUI thread.
    """
    hspro = None  # This will be a reference to the main MainWindow instance
    HOST = '0.0.0.0'  # Listen on all available network interfaces
    PORT = 32001  # Port to listen on
    POLL_TIME = 0.5  # s; how often a wait (for a client or a command) checks whether the server should stop
    SEND_TIMEOUT = 10.0  # s; a client that doesn't take any of a reply for this long is dropped
    GUI_CALL_TIMEOUT = 5.0  # s; longest wait for the GUI thread to carry out a command

    def __init__(self):
        self.runthethread = None
        self.issending = False  # a K reply is being copied out of the waveform data
        self.lock = threading.Lock()  # makes checking and setting issending / state.isdrawing one step
        self.conn = None  # the connection to the current client
        self.gui_caller = GuiThreadCaller()

    def data_seqnum(self):
        return self.hspro.state.nevents.to_bytes(4, "little")

    def data_numchan(self):
        s = self.hspro.state
        numchan = s.num_board * s.num_chan_per_board
        return numchan.to_bytes(2, "little")

    def data_fspersample(self):
        fspersample = int(312500 * self.hspro.state.downsamplefactor)
        if self.hspro.state.dotwochannel[0]: fspersample*=2 # NOTE: taking timescale from the first board only - seems to need to be the same for all channels :(
        return fspersample.to_bytes(8, "little")

    def data_triggerpos(self):
        # Trigger position in femtoseconds (the vertical line's position is in the time axis' units, ns * nsunits)
        triggerpos_fs = int(self.hspro.plot_manager.current_vline_pos * self.hspro.state.nsunits * 1e6)
        return triggerpos_fs.to_bytes(8, "little")

    def data_wfms_per_s(self):
        return struct.pack('d', self.hspro.state.lastrate)

    def data_channel(self, chan_index):
        s = self.hspro.state
        hspro_chan_index = chan_index
        board = hspro_chan_index // s.num_chan_per_board
        memdepth = self.hspro.xydata[hspro_chan_index][1].size
        scale = s.max_y / pow(2, 15)
        offset = 0.0
        # Where the trigger stabilizers put the samples, as drawn: the board stabilizer's shift in time (twice the shift
        # on a two-channel board's axis, which is drawn doubled), and the extra stabilizer's, which shifts every board
        # (see PlotManager.update_plots)
        shift = s.totdistcorr[board] * (2 if s.dotwochannel[board] else 1) + s.extra_trig_correction
        trigphase = -shift * 1e6 * s.nsunits  # convert to fs

        res = bytearray([chan_index])
        res += memdepth.to_bytes(8, "little")
        res += struct.pack('f', scale)
        res += struct.pack('f', offset)
        res += struct.pack('f', trigphase)
        res += bytearray([0])  # Clipping

        # Package the waveform samples as 16-bit signed integers
        waveform_data = self.hspro.xydata[hspro_chan_index][1] / scale
        if self.hspro.state.dotwochannel[board]: # set second half to 0 since it's stale old data from single channel mode
            midpoint = len(waveform_data) // 2
            waveform_data[midpoint:] = 0
        waveform_data = np.clip(waveform_data, -32767, 32767).astype(np.int16)
        res += waveform_data.tobytes()
        return res

    def begin_drawing(self):
        """
        Called on the GUI thread before it takes and draws an event. Returns False (skip this round) while a K reply
        is being copied out of the waveform data; otherwise marks the data busy (state.isdrawing) until the GUI clears
        the flag again.
        """
        with self.lock:
            if self.issending: return False
            self.hspro.state.isdrawing = True
            return True

    def waveform_payload(self):
        """
        Returns the reply to K: the latest event, copied out of the waveform data while the GUI thread is not changing
        it. The GUI is held off (issending) only while copying, not while the reply goes over the network, so a slow
        or vanished client can't stop the acquisition. Returns None if the server is stopping.
        """
        s = self.hspro.state
        while True:
            with self.lock:
                if not s.isdrawing:
                    self.issending = True
                    break
            if not self.runthethread: return None  # e.g. the application is exiting from inside an event
            time.sleep(0.001)
        try:
            num_channels_val = s.num_board * s.num_chan_per_board
            payload = bytearray()
            payload += self.data_seqnum()
            payload += num_channels_val.to_bytes(2, "little")
            payload += self.data_fspersample()
            payload += self.data_triggerpos()
            payload += self.data_wfms_per_s()
            for c in range(num_channels_val):
                payload += self.data_channel(c)
            return payload
        finally:
            self.issending = False

    def run_on_gui_thread(self, func):
        """
        Runs func on the GUI thread, and waits until it has, so that the commands after it see its effect. Doesn't wait
        longer than GUI_CALL_TIMEOUT (the GUI may be busy), or once the server is stopping (the GUI thread may be
        waiting for this thread to end).
        """
        done = threading.Event()

        def job():
            try:
                if self.runthethread: func()  # (not once the server is stopping: the application is closing)
            except Exception:
                traceback.print_exc()
            finally:
                done.set()

        self.gui_caller.requested.emit(job)
        deadline = time.time() + self.GUI_CALL_TIMEOUT
        while not done.wait(0.05):
            if not self.runthethread: return
            if time.time() > deadline:
                print("SCPI: the GUI did not carry out the command in time; going on")
                return

    def stop(self):
        """Makes the server thread end soon: it leaves any wait, and the current client's connection is closed."""
        self.runthethread = False
        conn = self.conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)  # (also ends a recv or sendall that is blocked on it)
            except OSError:
                pass

    def sleep_unless_stopping(self, seconds):
        """Sleeps, but returns early if the server is stopping."""
        deadline = time.time() + seconds
        while self.runthethread and time.time() < deadline: time.sleep(0.1)

    def open_socket(self, arg1): # need arg1 here or an error is thrown by threading
        """The main server loop that listens for connections and commands."""
        self.runthethread = True
        while self.runthethread:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind((self.HOST, self.PORT))
                    s.listen()
                    s.settimeout(1.0)  # Timeout to check runthethread flag
                    #print(f"SCPI socket listening on {self.HOST}:{self.PORT}")

                    # One client at a time; the next waits in the listen queue. The listening socket stays open from
                    # one client to the next: closing it would reset a client that connected meanwhile (e.g. right
                    # after the previous one disconnected).
                    while self.runthethread:
                        try:
                            conn, addr = s.accept()
                        except socket.timeout:
                            continue
                        self.serve_client(conn, addr)
            except OSError as e:
                print(f"SCPI socket error: {e}. Retrying in 5 seconds.")
                self.sleep_unless_stopping(5)
            except Exception as e:
                print(f"An unexpected SCPI error occurred: {e}")
                traceback.print_exc()
                self.sleep_unless_stopping(5)
        print("SCPI socket thread has terminated.")

    def serve_client(self, conn, addr):
        """Handles the commands from one client until it disconnects or the server stops."""
        with conn:
            self.conn = conn
            # A socket from accept() doesn't get the listener's timeout. Without one, recv waits for the client forever
            # and the server can't stop while a client is connected.
            conn.settimeout(self.POLL_TIME)
            print(f"SCPI: Connected by {addr}")
            try:
                while self.runthethread:
                    try:
                        data = conn.recv(1024)
                    except socket.timeout:
                        continue
                    if not data:
                        break  # Client disconnected
                    self.handle_commands(conn, data)
            except OSError as e:  # e.g. the client went away (reset / aborted), or didn't take a reply in time
                if self.runthethread: print(f"SCPI: Connection to {addr} closed: {e}")
            finally:
                self.conn = None

    def send(self, conn, data):
        """
        Like conn.sendall, but gives up (raising socket.timeout) once the server is stopping or the client hasn't taken
        any of it for SEND_TIMEOUT. (Shutting the socket down from another thread doesn't end a blocked sendall on
        Windows.)
        """
        data = memoryview(data)
        last_progress = time.time()
        while data:
            try:
                sent = conn.send(data)  # waits at most POLL_TIME for the client to take some
            except socket.timeout:
                if not self.runthethread or time.time() - last_progress > self.SEND_TIMEOUT: raise
                continue
            data = data[sent:]
            last_progress = time.time()

    # Acquisition-control commands. These run on the GUI thread (see run_on_gui_thread).
    def acquisition_allowed(self):
        """False while the boards' flash is being written or read (the firmware progress dialog lets queued commands
        run in between the flash commands: starting acquisition there, or sending the boards anything, would garble
        the upload), and while the Run button is off (outdated firmware, after a firmware update, no boards)."""
        if self.hspro.firmware_operation_in_progress or not self.hspro.ui.runButton.isEnabled():
            print("SCPI: acquisition can't be started now (a firmware operation, or Run is disabled)")
            return False
        return True

    def do_start(self):
        if not self.acquisition_allowed(): return
        s = self.hspro.state
        if s.getone: self.hspro.single_clicked()
        if s.paused: self.hspro.dostartstop()

    def do_stop(self):
        if not self.hspro.state.paused: self.hspro.dostartstop()

    def do_single(self):
        if not self.acquisition_allowed(): return
        s = self.hspro.state
        if not s.getone: self.hspro.single_clicked()
        if s.paused: self.hspro.dostartstop()

    def do_force(self):
        if not self.acquisition_allowed(): return
        s = self.hspro.state
        if not s.isrolling: self.hspro.rolling_clicked()
        if not s.getone: self.hspro.single_clicked()
        if s.paused: self.hspro.dostartstop()

    def handle_commands(self, conn, data):
        """Parses and executes commands received from the client."""
        commands = data.strip().split(b'\n')
        for com in commands:
            com_str = com.decode('utf-8', errors='ignore').strip().upper()
            if not com_str: continue
            s = self.hspro.state
            #print(f"SCPI Command: {com_str}")
            if com_str == 'K':
                payload = self.waveform_payload()
                if payload is None: return
                self.send(conn, payload)

            elif com_str == '*IDN?':
                self.send(conn, b"DrAndyHaas,HaasoscopePro,v1.0,2025\n")

            elif com_str == 'RATES?':
                # CORRECTED: Added the trailing comma before the newline
                rate = f"{3.2e9 / s.downsamplefactor},{1.0e9},\n"
                self.send(conn, rate.encode('utf-8'))

            elif com_str == 'DEPTHS?':
                # This format was already correct
                depth = f"{s.expect_samples * 40},\n"
                self.send(conn, depth.encode('utf-8'))

            elif com_str == 'START':
                self.run_on_gui_thread(self.do_start)

            elif com_str == 'STOP':
                self.run_on_gui_thread(self.do_stop)

            elif com_str == 'SINGLE':
                self.run_on_gui_thread(self.do_single)

            elif com_str == 'FORCE':
                self.run_on_gui_thread(self.do_force)
