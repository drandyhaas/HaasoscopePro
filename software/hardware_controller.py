# hardware_controller.py

import math
import os
from concurrent.futures import ThreadPoolExecutor
from usbs import *
from board import *
from pyqtgraph.Qt import QtCore
from utils import find_longest_zero_stretch, oldbytes, get_pwd
from usbs import version
from spi import spicommand, set_spi_mode
from data_processor import lvds_coarse_words, readout_lengths, readout_fits
import lvds_sync
import input_delays

class HardwareControllerSignals(QtCore.QObject):
    critical_error_occurred = QtCore.pyqtSignal(str, str) # title, message

class HardwareController:
    """Handles all direct communication with the Haasoscope hardware."""

    ACQSTATES = {0, 1, 2, 5, 6, 7, 200, 242, 250, 251}  # the triggerer's acqstate values (firmware 28 and later)

    def __init__(self, usbs, state):
        self.usbs = usbs
        self.state = state
        self.num_board = len(usbs)
        state.front_ends = [None if isinstance(u, UsbSocketAdapter) else input_delays.front_end(board_revision(u))
                            for u in usbs]
        self.signals = HardwareControllerSignals()
        self.use_external_clock = [False] * self.num_board
        # Boards set up completely (see setup_connection): only those may have their firmware replaced at startup
        self.setup_complete = [False] * self.num_board
        # Which firmware image each board runs (board.BootStatus; None for firmware older than 33, or no answer)
        self.boot_status = [None] * self.num_board
        # Thread pool for parallel board operations - use enough threads for all boards
        self.executor = ThreadPoolExecutor(max_workers=max(4, self.num_board * 2))
        self.got_exception = False
        self.ext_board_wait = 0.2  # seconds to wait for ext trig boards to finish an event a self-triggering board has
        self.missed_trigger_count = 0  # events an ext trig board didn't get
        # LVDS phase calibration (start_phase_sweep / adjustclocks)
        self.adc_pattern_on = [False] * self.num_board  # ADC sending its test pattern instead of samples
        self.phasenbad_data = [[0] * 12 for _ in range(self.num_board)]  # data words with bit errors, per sweep step
        self.sweep_after_reset = [True] * self.num_board  # the current sweep follows a PLL reset
        # Where each board's stored samples are, in phase steps (lvds_sync.data_steps): data_steps (and c2's steps) where
        # the end of the last sweep found the eye with c1 less c2 at eye_centre (the eye's half bit after a PLL reset,
        # then moved by whole bits)
        self.data_steps = [0] * self.num_board
        self.eye_centre = [0] * self.num_board
        self.sweep_skip_event = [False] * self.num_board  # don't use the next event for the sweep
        self.drawing_before_sweep = True  # whether drawing was on before the sweeps (restored when all are done)
        self.board_temps = [None] * self.num_board  # latest temperature read by update_fan
        self.cal_temps = [None] * self.num_board  # temperature at the last calibration
        self.cal_tads = [None] * self.num_board  # TAD setting at the last calibration
        # Re-center the LVDS phase when a board's TAD has changed this much: TAD delays the ADC's LVDS outputs with its
        # sampling (ADC12DL2500 datasheet, 6.3.4.1), 1.13 ps per unit, up to 255 units, against the 104 ps phase steps.
        # 30 units (34 ps) is about what 3 C of temperature moves the eye by (one step per 10-13 C).
        self.recenter_tad_step = 30
        self.recenter_temp_step = 3.0  # re-center the LVDS phase when the temperature has changed this much (C)
        self.lvds_measured_boards = []  # boards whose trigger delay the current LVDS delay calibration has measured
        self.lvds_readings = []  # the current board's accepted phase detector readings in the LVDS delay calibration
        self.lvds_counts = None  # and the phase detectors' measurement counts at the last reading
        self.lvds_flipped = False  # whether the calibration changed the current board's capture edge already
        self.lvds_implausible = False  # whether it said the current board's reading was implausible already
        self.lvds_dither_idx = 0  # where the current hop's measurement is in lvds_sync.PD_DITHER_STEPS
        self.lvds_dither_readings = []  # and its measurements so far: (round trip, time to catch and echo) in ticks
        self.lvds_dither_dropped = False  # whether it said that one was left out already
        self.pd_clock_moves = {}  # the boards whose c3 is moved from where it belongs (with c1): {board: steps}
        self.clock_lost = [False] * self.num_board  # a board without the clock from the board before (see check_clock_chain)

    def setup_all_boards(self):
        success = True
        self.setup_failure = None  # (a message saying why, for a failure the user can fix)
        for i, usb in enumerate(self.usbs):
            if not self.setup_connection(i, usb):
                print(f"FATAL: Failed to set up board {i}!")
                success = False
            if i == 0 and clockused(usb, i, True):  # board 0 runs on its own oscillator: switch it back if it isn't
                self.use_external_clock[0] = True  # (the truth, so that force_switch_clocks switches to internal)
                self.force_switch_clocks(0)
        if success:
            if not self.use_ext_trigs():
                success = False
            self.tell_downsample_all(self.state.downsample)
        return success

    def setup_connection(self, board_idx, usb):
        print(f"Setting up board {board_idx}")
        self.setup_complete[board_idx] = False
        ver = version(usb, False)
        self.boot_status[board_idx] = None
        if 33 <= ver < 1000000:
            status, waited = self.read_boot_status(board_idx, usb)
            self.boot_status[board_idx] = status
            if waited:
                ver = version(usb, False)  # (now of the main firmware)
        self.state.firmwareversion[board_idx] = ver
        if self.state.firmware_in_software < ver < 1000000: # (dummy boards have versions from 1000000 up)
            # Set it up all the same: MainWindow then offers to install this software's firmware on it (or to get the
            # newer software), and writing a board's flash is only safe once the board is set up completely. (On a
            # board whose setup had stopped early, before its clocks were set up, the write hung partway, and the
            # board could no longer start.)
            print(f"Warning - this board has newer firmware ({ver}) than this software works with "
                  f"({self.state.firmware_in_software})!")
        if ver < max(self.state.firmwareversion):
            print("Warning - this board has older firmware than another being used:",max(self.state.firmwareversion))
        if ver > min(self.state.firmwareversion) > -1:
            print("Warning - this board has newer firmware than another being used:",min(self.state.firmwareversion))
        if 32 <= ver < 1000000:
            ver_minor = version_minor(usb, False)
            self.state.firmwareversion_minor[board_idx] = ver_minor
        if not self.state.using_usb3 and not isinstance(usb, UsbSocketAdapter):
            st = pll_status(usb)
            if waits_for_missing_clock(st):
                # (Not a PLL reset: that would leave it without a clock, and it would stop answering, see
                # release_clkswitch)
                self.setup_failure = (f"Board {board_idx} ({usb.serial.decode(errors='replace')}) waits for the clock "
                                      f"from the board before it in the sync chain, which isn't arriving: that board "
                                      f"was closed or switched off, or the sync cable was unplugged. Start that board "
                                      f"too (or plug its cable back in), or power-cycle this board to use it on its own.")
                print(self.setup_failure)
                return False
            release_clkswitch(usb)  # (left at 1 by earlier software when it switched clocks)
        adf_ok = self.adfreset(board_idx)
        if not adf_ok:
            if not self.state.using_usb3: return False
        board_ok = setupboard(usb, self.state.dopattern, self.state.dotwochannel[board_idx], self.state.dooverrange,
                              self.state.basevoltage == 200, self.state.tad[board_idx])
        if not board_ok:
            if not self.state.using_usb3: return False
        for c in range(self.state.num_chan_per_board):
            setchanacdc(usb, c, False, self.state.dooversample[board_idx])
            setchanimpedance(usb, c, False, self.state.dooversample[board_idx])
            setchanatt(usb, c, False, self.state.dooversample[board_idx])
        setsplit(usb, False)
        self.pllreset(board_idx, chain=False)  # (the boards after it are set up after it, see use_ext_trigs)
        auxoutselector(usb, 0)

        # --- RESTORED POWER SUPPLY HEALTH CHECK ---
        #print(f"  Performing power supply check for board {board_idx}...")
        # Turn everything off to get a baseline reading
        setfan(usb, False)
        send_leds(usb, 0, 0, 0, 0, 0, 0)
        time.sleep(0.9)
        oldtemp, _ = gettemps(usb)

        # Turn everything on to maximize current draw
        for c in range(self.state.num_chan_per_board):
            setchanimpedance(usb, c, True, self.state.dooversample[board_idx])
            setchanatt(usb, c, True, self.state.dooversample[board_idx])
        setsplit(usb, True)
        setfan(usb, True)
        send_leds(usb, 255, 255, 255, 255, 255, 255)
        time.sleep(0.1)
        newtemp, _ = gettemps(usb)

        # Reset all channels back to their default state
        for c in range(self.state.num_chan_per_board):
            setchanimpedance(usb, c, False, self.state.dooversample[board_idx])
            setchanatt(usb, c, False, self.state.dooversample[board_idx])
        setsplit(usb, False)

        # Check for a significant voltage drop (a large negative diff)
        difftemp = newtemp - oldtemp
        print(f"ADC Temp/Voltage Check: Start={oldtemp:.2f}, Load={newtemp:.2f}, Diff={difftemp:.2f}")
        if difftemp < -0.3:
            print(f"!! WARNING: Potential power supply issue on board {board_idx}. Voltage sag detected.")
            return False  # Indicate that this board's setup failed
        # --- END OF HEALTH CHECK ---

        self.setup_complete[board_idx] = adf_ok and board_ok  # (with --usb3 their failures don't fail the setup)
        return True

    def adfreset(self, board_idx):
        usb = self.usbs[board_idx]
        adf4350(usb, self.state.samplerate * 1000 / 2, None, themuxout=True)
        time.sleep(0.1)
        res = boardinbits(usb)
        if not getbit(res, 5):
            print(f"Adf pll for board {board_idx} not locked!")
            return False
        else:
            print(f"Adf pll locked for board {board_idx}")
            return True

    def check_clock_chain(self):
        """
        Checks that each board after the first runs off the clock of the board before (see pllreset). One that lost it
        (its PLL switched to its own oscillator when that clock stopped: when the board before had its PLL reset, or a
        sync cable was unplugged) has its PLL reset, and those of the boards after it, once the clock is there again.
        Called every few seconds, and when the boards' LVDS phase calibrations are done. Returns False if a board was
        found off the chain.
        """
        s = self.state
        if any(x > -10 for x in s.plljustreset): return True  # (a reset is under way)
        for board in range(1, self.num_board):
            usb = self.usbs[board]
            if isinstance(usb, UsbSocketAdapter): continue  # Skip dummy boards
            st = pll_status(usb)
            if st is None:
                print(f"Board {board}: no reply to the PLL status request")
                self.resync(board)
                return False
            if st["external"]:
                self.use_external_clock[board] = True
                continue
            self.use_external_clock[board] = False  # (the truth)
            if st["clkbad1"]:  # no clock from the board before: wait for it
                if not self.clock_lost[board]:
                    print(f"Board {board} gets no clock from board {board - 1}: check the sync cable between them")
                    self.clock_lost[board] = True
                return False
            print(f"Board {board} is not running off the clock from board {board - 1}: resetting its PLL, and those "
                  f"of the boards after it")
            self.clock_lost[board] = False
            self.pllreset(board)
            return False
        return True

    def pllreset(self, board_idx, chain=True):
        """
        Resets the board's PLLs, then starts the LVDS phase calibration (see start_phase_sweep).

        The boards are chained: each board after the first runs its PLL off the clock (c1) of the board before. So
        while a board's PLL resets, the boards after it lose their clock, and their PLLs switch to their own
        oscillators (and may reset themselves, losing their phase settings). With chain, those are reset too, each
        switched back to the clock of the board before once that board has its clock again, and all of them
        recalibrated. (Not at start-up, where the boards are set up in order and use_ext_trigs switches them over.)
        """
        s = self.state
        boards = list(range(board_idx, self.num_board)) if chain else [board_idx]
        if chain and len(boards) > 1: print(f"Resetting the PLLs of boards {boards}")
        for board in boards:
            usb = self.usbs[board]
            usb.send(bytes([5, 99, 99, 99, 100, 100, 100, 100]))
            usb.recv(4)
            print(f"Pll reset sent to board {board}")
            s.phasecs[board] = [[0] * 5 for _ in range(4)]
            s.clock_compensation[board] = 0
            self.data_steps[board] = self.eye_centre[board] = 0  # (set again where the sweep after it finds the eye)
            self.pd_clock_moves.pop(board, None)  # (its c3 is back with c1)
            if chain and board > 0 and not isinstance(usb, UsbSocketAdapter):
                time.sleep(0.01)  # (it locks within a ms)
                self.use_external_clock[board] = False  # (a reset starts it on its own oscillator)
                if not self.force_switch_clocks(board):
                    print(f"Board {board} could not switch to the clock from board {board - 1}: check the sync cable")
                    self.clock_lost[board] = True
                elif board == board_idx:
                    # The board before keeps its LVDS phase steps: undo them here too (see do_phase)
                    self.sync_clock_compensation(board)
            self.start_phase_sweep(board, after_reset=True)
        if chain and self.num_board > 1:
            # The boards' clocks moved relative to each other: the LVDS trigger delays need calibrating again, and the
            # oversampling pairs' alignment (which steps their clocks) too
            s.lvds_calibration_sets = {}
            s.lvds_hops = {}
            if s.lvds_calibration_active: self._abort_lvds_calibration()
            if any(s.dooversample): print("The boards' clocks were reset: redo the oversampling calibration")

    def sync_clock_compensation(self, board):
        """Steps all clocks of a board running off the clock of the board before so that they undo that board's LVDS
        phase steps (see do_phase)."""
        s = self.state
        want = -s.phasecs[board - 1][0][1]
        while s.clock_compensation[board] != want:
            self.step_all_clocks(board, s.clock_compensation[board] < want)

    def step_all_clocks(self, board, up):
        """Steps the phase of all of a board's pllmain clocks (its ADC's too) by a step (104 ps)."""
        if isinstance(self.usbs[board], UsbSocketAdapter): return
        self.usbs[board].send(bytes([6, 0, 0, int(up), 100, 100, 100, 100]))  # (counter select 0: all output counters)
        self.state.clock_compensation[board] += 1 if up else -1

    def start_phase_sweep(self, board_idx, after_reset=False):
        """
        Starts the LVDS phase calibration, which adjustclocks runs one step per event: it sweeps the capture phase over
        one bit (12 steps of 104 ps) from where it is, then moves to the middle of the range without bit errors.

        Without a PLL reset (after_reset False) this re-centers on the eye where it is now, e.g. after it moved with
        temperature. A PLL reset also interrupts the ADC's sample clock (the ADC's ADF4350 synthesizer takes its
        reference from the FPGA's PLL), so that is only done at start-up, when asked for, or if no eye is found.

        During the sweep the ADC sends its test pattern, so that the data lanes are checked as well, not only the
        clock and strobe lanes: their eyes are offset from each other by a step or two.
        """
        usb = self.usbs[board_idx]
        s = self.state
        if all(x == -10 for x in s.plljustreset):  # make sure we're the first board doing pllreset
            s.depth_before_pllreset = s.expect_samples
            # (and restore drawing as it was, not just turn it on: it can be off for the Drawing menu item, or an
            # autocalibration)
            self.drawing_before_sweep = s.dodrawing
        s.plljustresetdir[board_idx] = 1
        s.phasenbad[board_idx] = [0] * 12
        self.phasenbad_data[board_idx] = [0] * 12
        self.sweep_after_reset[board_idx] = after_reset
        s.expect_samples = 1000
        s.dodrawing = False

        # Only do real calibration for real boards. It breaks the dummy server!
        if hasattr(usb, "socket_addr"):
            s.plljustreset[board_idx] = -2
            return
        self.set_adc_test_pattern(board_idx, True)
        self.sweep_skip_event[board_idx] = True  # the next event may have been taken before the pattern was on
        s.plljustreset[board_idx] = 0 # CRITICAL: This starts the calibration

    BAD_STEP_ERRORS = 10  # a sweep step with this many errors (clock/strobe + data words) counts as bad

    @classmethod
    def best_phase(cls, errs):
        """
        Picks the capture phase from the errors measured at each of the 12 sweep steps (one bit, circular): the step
        furthest from any bad step, with ties broken by fewer errors on the steps around it (so in a 2-step window it
        leans away from the worse edge). Returns (step, distance to the nearest bad step); distance 0 if no step is
        clean. Measured eyes clean on all lanes are only 2 to 4 steps wide, so this must not demand a minimum width.
        """
        n = len(errs)
        bad = [i for i in range(n) if errs[i] >= cls.BAD_STEP_ERRORS]
        if not bad: return 0, n
        def dist(i): return min(min((i - b) % n, (b - i) % n) for b in bad)
        def around(i): return errs[(i - 1) % n] + errs[(i + 1) % n] + 0.5 * (errs[(i - 2) % n] + errs[(i + 2) % n])
        best = max(range(n), key=lambda i: (dist(i), -around(i)))
        return best, dist(best)

    def set_adc_test_pattern(self, board_idx, on):
        """
        Switches the ADC's LVDS output between its samples and its user-defined test pattern (PAT_SEL register,
        ACT_PAT=1, with the default pattern values). The pattern repeats every 4 RAM addresses, so bit errors show
        up as differences between addresses (see DataProcessor.pattern_errors).
        """
        usb = self.usbs[board_idx]
        if hasattr(usb, "socket_addr"): return
        set_spi_mode(usb, 0)
        spicommand(usb, "PAT_SEL", 0x02, 0x05, 0x12 if on else 0x02, False)
        self.adc_pattern_on[board_idx] = on

    def recenter_if_temperature_changed(self):
        """
        Re-centers the LVDS capture phase of any board whose temperature changed by recenter_temp_step or more since
        its last calibration, since the eye moves with temperature. Uses the temperatures update_fan last read.
        Also of any board whose TAD changed by recenter_tad_step or more (by the TAD box or an autocalibration), since
        TAD moves the ADC's LVDS outputs too.
        """
        s = self.state
        if s.paused or any(x > -10 for x in s.plljustreset) or s.lvds_calibration_active: return
        for board in range(self.num_board):
            tad_cal = self.cal_tads[board]
            if tad_cal is not None and abs(s.tad[board] - tad_cal) >= self.recenter_tad_step:
                print(f"Board {board}: TAD {tad_cal} -> {s.tad[board]} since its LVDS calibration, re-centering")
                self.start_phase_sweep(board)
                continue
            t, t_cal = self.board_temps[board], self.cal_temps[board]
            if t is None: continue
            if t_cal is None:  # calibrated before the first temperature reading: start from here
                self.cal_temps[board] = t
                continue
            if abs(t - t_cal) >= self.recenter_temp_step:
                print(f"Board {board}: temperature {t_cal:.1f} -> {t:.1f} C since its LVDS calibration, re-centering")
                self.start_phase_sweep(board)

    def adjustclocks(self, board, nbadclkA, nbadclkB, nbadclkC, nbadclkD, nbadstr, main_window, nbaddata=0):
        """
        The feedback loop that adjusts clock phases based on bad signal counts, one step per event, after
        start_phase_sweep (or pllreset). nbaddata is the number of data words with bit errors (from the test pattern).
        """
        s = self.state
        plloutnum, plloutnum2 = 0, 1  # clklvds and clklvdsout

        if self.sweep_skip_event[board]:
            # (a sweep started between events can find the board already armed: that data has no test pattern)
            self.sweep_skip_event[board] = False
            return

        if 0 <= s.plljustreset[board] < 12:  # Phase sweep to find good range
            nbad = nbadclkA + nbadclkB + nbadclkC + nbadclkD + nbadstr
            s.phasenbad[board][s.plljustreset[board]] += nbad
            self.phasenbad_data[board][s.plljustreset[board]] += nbaddata
            self.do_phase(board, plloutnum, (s.plljustresetdir[board] == 1), pllnum=0, quiet=True)
            self.do_phase(board, plloutnum2, (s.plljustresetdir[board] == 1), pllnum=0, quiet=True)
            s.plljustreset[board] += s.plljustresetdir[board]

        elif s.plljustreset[board] >= 12:  # Overshoot slightly to ensure we find the end of the good range
            if s.plljustreset[board] == 15: s.plljustresetdir[board] = -1
            s.plljustreset[board] += s.plljustresetdir[board]
            self.do_phase(board, plloutnum, (s.plljustresetdir[board] == 1), pllnum=0, quiet=True)
            self.do_phase(board, plloutnum2, (s.plljustresetdir[board] == 1), pllnum=0, quiet=True)

        elif s.plljustreset[board] == -1:  # End of sweep, now analyze and set the optimal phase
            clkstr, data = s.phasenbad[board], self.phasenbad_data[board]
            errs = [a + b for a, b in zip(clkstr, data)]
            if min(data) >= self.BAD_STEP_ERRORS and min(clkstr) < self.BAD_STEP_ERRORS:
                # the data lanes never matched the test pattern at any phase: the pattern check doesn't work in this
                # mode, so fall back to the clock and strobe lanes alone
                print(f"Board {board}: data lanes never matched the ADC test pattern, using the clock/strobe lanes only")
                errs = list(clkstr)
            best, margin = self.best_phase(errs)
            print(f"Board {board} LVDS phase: step {best} of the sweep, {margin} steps from the nearest step with errors "
                  f"(errors per step, clock/strobe: {clkstr}, data: {data})")

            if margin < 1:  # no step without errors
                if not self.sweep_after_reset[board]:
                    # re-centering found no eye: start over with a PLL reset
                    print(f"Board {board}: no error-free phase range found, resetting the PLL")
                    self.pllreset(board)
                    return
                self.set_adc_test_pattern(board, False)
                error_title = "PLL Calibration Failed"
                error_message = (f"Board {board} failed PLL calibration.\n\n"
                                 "This is often a hardware or power supply issue. "
                                 "Please check all connections and restart the application.")
                # Emit the signal to notify the main window
                if not self.state.using_usb3:
                    self.signals.critical_error_occurred.emit(error_title, error_message)
                    s.plljustreset[board] = -10  # End calibration
                    return

            # Go there. The eye repeats every bit (12 steps), so of the equivalent positions take the one nearest
            # where the sweep started (step 0): re-centering then only moves the sampling point by the drift, not by
            # whole bits, which would shift this board's data in time.
            center = (best + 6) % 12 - 6
            n_steps = center + 1  # the sweep ended one step below where it started
            for i in range(abs(n_steps)):
                self.do_phase(board, plloutnum, n_steps > 0, pllnum=0, quiet=True)
                self.do_phase(board, plloutnum2, n_steps > 0, pllnum=0, quiet=True)
            # Where the board's samples are (see lvds_sync): after a PLL reset, those of the half bit the eye is in;
            # re-centering follows the eye, which leaves them where they were, unless c1 was stepped whole bits since
            eye = s.phasecs[board][0][1] - s.phasecs[board][0][2]  # (c2 moves the ADC's clock, and the eye with it)
            if self.sweep_after_reset[board]:
                self.data_steps[board], unsure = lvds_sync.reset_data_steps(eye)
                if unsure:
                    print(f"Board {board}: LVDS eye found at step {eye}, away from where it's been seen after a PLL "
                          f"reset: its data may be 2 samples off the other boards'")
            else:
                self.data_steps[board] = lvds_sync.data_steps(self.data_steps[board], self.eye_centre[board], eye)
            self.eye_centre[board] = eye
            self.set_adc_test_pattern(board, False)  # back to real data for the rest
            s.plljustreset[board] -= 1

        elif s.plljustreset[board] == -2:  # Second to last step
            s.expect_samples = s.depth_before_pllreset  # Restore the original sample depth
            s.plljustreset[board] -= 1

        elif s.plljustreset[board] == -3:  # Final step for the current board
            # Mark this board as finished
            s.plljustreset[board] = -10
            self.cal_temps[board] = self.board_temps[board]  # re-center when the temperature has moved away from this
            self.cal_tads[board] = s.tad[board]  # or the TAD
            #print(f"PLL calibration for board {board} is complete.")

            # When all boards are done, check that they are all running off the clock from the board before
            if all(x == -10 for x in s.plljustreset):
                self.check_clock_chain()
                self.refresh_lvds_delays()  # (the sweeps moved the boards' LVDS phase steps)

            # Check if ALL boards have finished their calibration sequences.
            all_calibrations_finished = all(status == -10 for status in s.plljustreset)

            # Only re-enable drawing if no other board is still calibrating.
            if all_calibrations_finished:
                s.dodrawing = self.drawing_before_sweep

                # Show trigger lines and arrows now that calibration is complete
                main_window.plot_manager.show_trigger_lines()

                # Sync the Depth box UI with the state, in case it was changed by a PLL reset
                main_window.sync_depth_ui_from_state()

                # Automatically run LVDS calibration after initial PLL reset if multi-board system
                if self.num_board >= 2:
                    # Find the self-triggering board
                    trigger_board = None
                    for b in range(self.num_board):
                        if not s.doexttrig[b]:
                            trigger_board = b
                            break

                    # If we have a self-triggering board and no saved calibration exists, run calibration
                    if trigger_board is not None and trigger_board not in s.lvds_calibration_sets:
                        #print(f"Initial setup complete. Starting automatic LVDS calibration for trigger board {trigger_board}...")
                        success, message = self.calibrate_lvds_delays()
                        if not success:
                            print(f"Auto-calibration failed: {message}")

    def update_fan(self, fan_override=-1):
        """Sets the fan PWM duty cycle on all boards."""
        for board_idx in range(self.num_board):
            adc_temp, board_temp = gettemps(self.usbs[board_idx])
            #print("Got temps adc board", adc_temp, board_temp)
            if 1 < adc_temp < 125:  # (a failed read gives 0, and dummy-server boards read 489 C)
                self.board_temps[board_idx] = adc_temp  # the LVDS eye moves with this (see recenter_if_temperature_changed)
            fanpwm = 0 # off
            if adc_temp>30: fanpwm = 185 # low
            if adc_temp>40: fanpwm = 195 # medium
            if adc_temp>50: fanpwm = 255 # high
            if 0 <= fan_override < 256: fanpwm = fan_override
            setfanpwm(self.usbs[board_idx],fanpwm,True)

    def send_trigger_info_all(self):
        """Sends the current trigger info to all connected boards."""
        for i in range(self.num_board):
            self.send_trigger_info(i)
            self.send_trigger_delay(i)

    def tell_downsample_all(self, ds, highres=1):
        """Sends the current downsample setting to all connected boards."""
        for i in range(self.num_board):
            self.tell_downsample(self.usbs[i], ds, i, highres)

    def trigger_source(self):
        """The board that triggers the others (the first that isn't externally triggered over LVDS), or None."""
        return next((b for b in range(self.num_board) if not self.state.doexttrig[b]), None)

    def trigger_tot_and_coarse(self, board_idx):
        """The time over threshold the board's firmware steps back by from where it fires, and the coarse words it reads
        out earlier by (see readout_lengths)."""
        state = self.state
        tot = state.triggertimethresh[board_idx]
        coarse = 0
        if state.doexttrig[board_idx]:
            # (whole words of 40 samples at the full rate in either channel mode; the software makes up the rest)
            coarse = lvds_coarse_words(state, board_idx)
            # An externally triggered board takes its trigger to have happened the time over threshold before it got
            # it, as the board that triggered does: so it needs that board's time over threshold
            source = self.trigger_source()
            if source is not None: tot = state.triggertimethresh[source]
        return tot, coarse

    def send_trigger_info(self, board_idx):
        state = self.state
        tot, coarse = self.trigger_tot_and_coarse(board_idx)
        triggerpos, prelengthtotake, _ = readout_lengths(state, tot, coarse)
        if not readout_fits(triggerpos, tot):
            print(f"Board {board_idx}: the time over threshold ({tot}) is too long for this trigger position at this "
                  f"depth: the board's memory can't hold it all, so the start of each event is overwritten")

        delta2 = state.triggerdelta2[board_idx]
        if state.triggerdelta[board_idx] + delta2 >=128: delta2=128 # disable runt trigger if the runt threshold would be too high
        self.usbs[board_idx].send(bytes([8, min(255,state.triggerlevel+1), state.triggerdelta[board_idx],
                                         int(triggerpos / 256), triggerpos % 256,
                                         tot, state.triggerchan[board_idx],
                                         delta2]))
        self.usbs[board_idx].recv(4)
        self.usbs[board_idx].send(bytes([2, 7] + inttobytes(prelengthtotake) + [0, 0]))
        self.usbs[board_idx].recv(4)

    def send_ext_trigger_info(self):
        """Sends the trigger info to the externally triggered boards (after the trigger source or its settings
        changed)."""
        for board in range(self.num_board):
            if self.state.doexttrig[board]: self.send_trigger_info(board)

    def trigger_settings_changed(self, board_idx):
        """Sends a board's trigger info after its settings changed, and the others' too if it's the trigger source
        (they take its time over threshold)."""
        self.send_trigger_info(board_idx)
        if board_idx == self.trigger_source(): self.send_ext_trigger_info()

    def send_trigger_delay(self, board_idx):
        trigger_delay = self.state.trigger_delay[board_idx]
        trigger_holdoff = self.state.trigger_holdoff[board_idx]
        self.usbs[board_idx].send(bytes([2, 20, trigger_delay, trigger_holdoff, 0,0,0,0]))
        self.usbs[board_idx].recv(4)

    def mixed_channel_modes(self):
        """True if some boards are in single-channel mode and others in two-channel mode."""
        return len(set(bool(x) for x in self.state.dotwochannel)) > 1

    def tell_downsample(self, usb, ds, board, highres=1):
        state = self.state
        merging = 1
        if ds < 0: ds = 0
        # At downsample 3, single-channel boards merge 8 samples and two-channel boards 10, so their RAM addresses
        # cover different times and no time axis fits both. With both kinds of board in use, give every board the
        # downsample 4 setting instead (merging 20 for both), so they keep a common time base.
        if ds == 3 and self.mixed_channel_modes(): ds = 4
        if ds == 0:
            merging = 1
        elif ds == 1:
            ds, merging = 0, 2
        elif ds == 2:
            ds, merging = 0, 4
        elif ds == 3:
            ds, merging = 0, 8 if not state.dotwochannel[board] else 10
        elif ds == 4:
            ds, merging = 0, 20
        elif not state.dotwochannel[board] and ds == 5:
            ds, merging = 0, 40
        elif not state.dotwochannel[board] and ds > 5:
            ds, merging = ds - 5, 40
        elif state.dotwochannel[board] and ds > 4:
            ds, merging = ds - 4, 20

        state.downsamplemerging = merging
        state.downsamplemerging_board[board] = merging
        state.downsamplefactor = state.downsamplemerging * pow(2, ds) # the same for all boards (see above)

        usb.send(bytes([9, ds, highres, state.downsamplemerging, 100, 100, 100, 100]))
        usb.recv(4)

        # Update trigger info since downsamplefactor changed (affects triggerpos calculation for ext-trig boards)
        if state.doexttrig[board]:
            self.send_trigger_info(board)

    def set_channel_gain(self, board_idx, chan_idx, value):
        setgain(self.usbs[board_idx], chan_idx, value, self.state.dooversample[board_idx])

    def set_channel_offset(self, board_idx, chan_idx, value, scaling):
        dooffset(self.usbs[board_idx], chan_idx, value, scaling, self.state.dooversample[board_idx])

    def set_acdc(self, board_idx, chan_idx, is_ac):
        setchanacdc(self.usbs[board_idx], chan_idx, is_ac, self.state.dooversample[board_idx])

    def set_mohm(self, board_idx, chan_idx, is_mohm):
        setchanimpedance(self.usbs[board_idx], chan_idx, is_mohm, self.state.dooversample[board_idx])

    def set_att(self, board_idx, chan_idx, is_att):
        setchanatt(self.usbs[board_idx], chan_idx, is_att, self.state.dooversample[board_idx])

    def set_oversampling(self, board_idx, is_oversampling):
        setsplit(self.usbs[board_idx], is_oversampling)
        setsplit(self.usbs[board_idx + 1], False)
        for i in [board_idx, board_idx + 1]:
            swapinputs(self.usbs[i], is_oversampling)

    def set_tad(self, board_idx, value):
        spicommand(self.usbs[board_idx], "TAD", 0x02, 0xB6, abs(value), False, quiet=True)

    def set_exttrig(self, board_idx, is_ext):
        is_rolling = self.state.isrolling and not is_ext
        self.usbs[board_idx].send(bytes([2, 8, is_rolling, 0, 100, 100, 100, 100]))
        self.usbs[board_idx].recv(4)
        self.send_trigger_info(board_idx)

    def set_auxout(self, board_idx, value):
        auxoutselector(self.usbs[board_idx], value)

    def set_rolling(self, is_rolling):
        for i, usb in enumerate(self.usbs):
            r = is_rolling
            if self.state.doexttrig[i]: r = False
            usb.send(bytes([2, 8, r, 0, 100, 100, 100, 100]))
            usb.recv(4)

    def get_event(self):
        state = self.state
        if state.paused:
            time.sleep(.1)
            return None, 0

        ready_event = [False] * self.num_board

        def process_board(board):
            try:
                if self._get_channels(board):  # arms the board if it is idle, and checks for ready data
                    ready_event[board] = self._get_predata(board)  # gets downsamplemergingcounter and triggerphase
            except:
                print("Exception doing board pre-data!")
                self.got_exception = True

        def run_on_boards(func, boards):
            """Runs func(board) for the given boards in parallel, and waits for all of them."""
            for f in [self.executor.submit(func, board) for board in boards]:
                f.result()

        # Poll (and so arm) the ext trig boards first, so they are listening before a self-triggering board can fire
        ext_boards = [board for board in range(self.num_board) if state.doexttrig[board]]
        run_on_boards(process_board, ext_boards)
        run_on_boards(process_board, [board for board in range(self.num_board) if not state.doexttrig[board]])

        if not any(ready_event):
            return None, 0

        # A trigger from a self-triggering board reaches the ext trig boards a few clocks later, so when we polled them
        # just before, they may still have been finishing this same event. Poll them again until they are ready too, so
        # that all boards' data from this trigger are read together. Otherwise this board's new event would be shown
        # with the others' old ones (and theirs with its old one next time), and it would be re-armed before them, so it
        # could fire again while they are not yet listening.
        if any(ready_event[board] for board in range(self.num_board) if not state.doexttrig[board]):
            waiting = [board for board in ext_boards if not ready_event[board]]
            deadline = time.time() + self.ext_board_wait
            while waiting and time.time() < deadline and not self.got_exception:
                run_on_boards(process_board, waiting)
                waiting = [board for board in waiting if not ready_event[board]]
            if waiting:
                self.missed_trigger_count += 1
                if self.missed_trigger_count % 100 == 1:  # (don't flood the console if e.g. a sync cable is off)
                    print(f"Board(s) {waiting} did not get this trigger ({self.missed_trigger_count} times so far)")
            if state.lvds_calibration_active and any(state.doexttrigecho) and not self.got_exception:
                self._lvds_calibration_step(ready_event)  # (before the readout: the boards can't take another event)

        # Get data from all ready boards in parallel using thread pool
        thedata = [None] * self.num_board

        def get_board_data(board):
            try:
                thedata[board] = self._get_data(board)  # gets the actual event data (None if it failed)
            except:
                print("Exception getting board data!")
                self.got_exception = True

        run_on_boards(get_board_data, [board for board in range(self.num_board) if ready_event[board]])

        # Build data_map and find noextboard (sequential to maintain order)
        data_map, total_len = {}, 0
        state.noextboard = -1
        for board in range(self.num_board):
            if not ready_event[board] or thedata[board] is None: continue
            data = thedata[board]
            data_map[board] = data
            total_len += len(data)
            if not state.doexttrig[board]:
                if state.noextboard == -1:
                    state.noextboard = board  # remember the first board which is self-triggering
        return (data_map, total_len) if data_map else (None, 0)

    def _get_channels(self, board_idx):
        state = self.state
        tt = state.triggertype[board_idx]
        if state.doexttrig[board_idx] > 0:
            if state.doexttrigecho[board_idx]:
                tt = 30
            else:
                tt = 3
        elif state.doextsmatrig[board_idx] > 0:
            tt = 5
        if state.plljustreset[board_idx] > -10:
            tt = 4  # calibrating the LVDS phase: capture right away, don't wait for a trigger (the data is a test pattern)

        channeltype = state.dotwochannel[board_idx] + 2 * state.dooversample[board_idx]
        if state.firmwareversion[board_idx] >= 33:
            # catch the trigger from the board before (bit 3) or after (bit 2) on the falling edge of the clock
            channeltype += 8 * state.lvds_falling[board_idx][0] + 4 * state.lvds_falling[board_idx][1]

        postlength = readout_lengths(state, *self.trigger_tot_and_coarse(board_idx))[2]
        self.usbs[board_idx].send(bytes([1, tt, channeltype, 99] + inttobytes(postlength)))
        triggercounter = self.usbs[board_idx].recv(4)
        # The reply is {sample_triggered (0-19), acqstate}, so bytes 2 and 3 are 0 and byte 0 is a triggerer state.
        # Anything else means the command/reply stream is out of step (e.g. part of a command got lost), which
        # otherwise can go on forever without a short reply: the board can even be parsing our polls as readouts.
        if len(triggercounter) < 4 or triggercounter[0] not in self.ACQSTATES or triggercounter[2] or triggercounter[3]:
            print(f"Board {board_idx}: bad reply to the trigger status request: {bytes(triggercounter).hex()}")
            self.resync(board_idx)
            return False

        if triggercounter[0] == 251: # Event ready
            state.sample_triggered[board_idx] = triggercounter[1]
            return True
        return False

    def _get_predata(self, board_idx):
        state = self.state
        self.usbs[board_idx].send(bytes([2, 4, 100, 100, 100, 100, 100, 100]))
        res = self.usbs[board_idx].recv(4)
        if len(res) < 4 or res[2] or res[3]:  # the reply is {triggerphase, downsamplemergingcounter}, so bytes 2 and 3 are 0
            print(f"Board {board_idx}: bad reply to the trigger phase request: {bytes(res).hex()}")
            self.resync(board_idx)
            return False
        merging = state.downsamplemerging_board[board_idx]
        if merging > 1:
            state.downsamplemergingcounter[board_idx] = res[0]
        if state.downsamplemergingcounter[board_idx] == merging and not state.doexttrig[board_idx]:
            state.downsamplemergingcounter[board_idx] = 0
        state.triggerphase[board_idx] = res[1]

        return True

    def _get_data(self, board_idx):
        """Reads out the event of a board. Returns None (after resyncing) if not all of it arrived."""
        usb = self.usbs[board_idx]
        expect_len = (self.state.expect_samples + self.state.expect_samples_extra) * 2 * 50
        usb.send(bytes([0, 99, 99, 99] + inttobytes(expect_len)))
        data = usb.recv(expect_len)
        if len(data) != expect_len:
            print(f'*** Board {board_idx}: expect_len ({expect_len}) and rx_len ({len(data)}) mismatch')
            self.resync(board_idx)  # the rest may still arrive, and would be taken as the replies to later commands
            return None
        return data

    def resync(self, board_idx):
        """
        Recovers the command/reply stream of a board after a short or garbled reply: waits until the board has sent
        whatever it still had, discards it, and checks that the board answers a command correctly again.
        If it does not, sets got_exception, which stops acquisition with an error message.
        """
        usb = self.usbs[board_idx]
        discarded = oldbytes(usb)  # reads until nothing arrives for the receive timeout (1 s)
        # (firmware 32.3 and later also drop a partly received command after 0.5 s, so the next command is read whole)
        ver = version(usb)
        if ver != self.state.firmwareversion[board_idx]:
            print(f"Board {board_idx}: no valid reply after resync (version {ver})")
            self.got_exception = True
            return False
        print(f"Board {board_idx}: resynchronized the USB stream, discarded {discarded} bytes")
        return True

    def use_ext_trigs(self):
        for board in range(1, self.num_board):
            self.state.doexttrig[board] = True
            usb = self.usbs[board]

            # Skip dummy boards
            if isinstance(usb, UsbSocketAdapter): continue

            # Try to set the clock to external
            if not clockused(usb,board,quiet=True): # returns True if on external clock
                if not self.force_switch_clocks(board): # ask to switch to external
                    print(f"FATAL: Failed to set board {board} to external clock!")
                    return False
            else:
                print(f"Board {board} already locked to external clock")
                self.use_external_clock[board] = True

            # Actually turn on ext trigs
            usb.send(bytes([2, 8, False, 0, 100, 100, 100, 100]))
            usb.recv(4)
            self.send_trigger_info(board)
        return True

    def set_channel_gain_offset(self, board_idx, chan_idx, gain, offset):
        state = self.state
        setgain(self.usbs[board_idx], chan_idx, gain, state.dooversample[board_idx])
        scaling = 1000 * state.VperD[state.activexychannel] / 160
        if state.acdc[state.activexychannel]: scaling *= 245 / 160
        dooffset(self.usbs[board_idx], chan_idx, offset, scaling / state.tenx[state.activexychannel],
                 state.dooversample[board_idx])

    def do_phase(self, board, plloutnum, updown, pllnum, quiet=False):
        """
        Steps the phase of a clock of a PLL of the board by a step (104 ps for pllmain, pllnum 0) later (updown) or
        earlier. The next board's PLL runs off this board's c1 (pllmain's output 1, also the clock of the triggerer),
        so a step of c1 would move all of the next board's clocks, its ADC's included, and so its samples in time: do
        the opposite step on all of the next board's clocks, so that only this board's clock moves.
        c1 also starts the phase detectors' measurements, which run on c3 (400 MHz): step c3 with it, so that they
        always catch the start at the same edge of c3 (see phase_detector.v).
        A whole bit of steps of c1 (12), or a step of c2 (the ADC's clock), moves the samples the board stores at the
        clock edge that catches a trigger, so its LVDS trigger delay follows it (see lvds_sync.data_steps), or all the
        other boards' if it's the trigger board.
        """
        outs = [plloutnum, 3] if pllnum == 0 and plloutnum == 1 else [plloutnum]
        for out in outs:
            self.usbs[board].send(bytes([6, pllnum, int(out + 2), updown, 100, 100, 100, 100]))
            self.state.phasecs[board][pllnum][out] += 1 if updown else -1
        if not quiet: print(
            f"phase for pllnum {pllnum} plloutnum {plloutnum} on board {board} now {self.state.phasecs[board][pllnum][plloutnum]}")
        nxt = board + 1
        if pllnum == 0 and plloutnum == 1 and nxt < self.num_board and self.use_external_clock[nxt]:
            self.step_all_clocks(nxt, not updown)
        if pllnum == 0 and plloutnum in (1, 2) and all(x == -10 for x in self.state.plljustreset):
            self.refresh_lvds_delays()  # (a step by hand, or the oversampling calibration's: a sweep does it at its end)

    def calibrate_lvds_delays(self):
        """
        Calibrates the LVDS trigger delays of the other boards from the trigger board (see lvds_sync): each board in
        turn echoes the trigger back, and the phase detectors measure the hop to it from its neighbour towards the
        trigger board. Sets up the calibration and returns at once; it runs over the next events, in get_event
        (_lvds_calibration_step).

        Returns:
            (success: bool, message: str) - immediate validation result
        """
        state = self.state

        # Validate configuration: exactly one board should be self-triggering
        self_trig_boards = [i for i in range(self.num_board) if not state.doexttrig[i]]

        if len(self_trig_boards) == 0:
            return (False, "Error: All boards are in external trigger mode.\nOne board must be self-triggering.")
        elif len(self_trig_boards) > 1:
            board_list = ", ".join(str(b) for b in self_trig_boards)
            return (False, f"Error: Multiple boards are self-triggering: {board_list}\nOnly one board should generate triggers.")

        trigger_board = self_trig_boards[0]
        print(f"=== LVDS Delay Calibration ===")
        print(f"Trigger source board: {trigger_board}")

        ext_trig_boards = [i for i in range(self.num_board) if state.doexttrig[i]]
        if not ext_trig_boards:
            return (False, "Error: No boards in external trigger mode.\nAt least one board must use external trigger for calibration.")

        # Set up calibration state for event-driven progression, nearest boards first
        state.lvds_calibration_active = True
        state.lvds_calibration_trigger_board = trigger_board
        state.lvds_calibration_boards = sorted(ext_trig_boards, key=lambda b: abs(b - trigger_board))
        state.lvds_calibration_current_idx = 0
        state.lvds_calibration_results = []
        self.lvds_measured_boards = []
        self._start_lvds_echo(state.lvds_calibration_boards[0])
        return (True, "Calibration started...")

    def _start_lvds_echo(self, board):
        """Has board echo the trigger back (from the next event on), for the LVDS delay calibration."""
        state = self.state
        state.doexttrigecho = [False] * self.num_board
        state.doexttrigecho[board] = True
        state.lvds_calibration_cycles = 0
        self.lvds_readings = []
        self.lvds_counts = None
        self.lvds_flipped = False
        self.lvds_implausible = False
        self.lvds_dither_idx = 0
        self.lvds_dither_readings = []
        self.lvds_dither_dropped = False

    def _abort_lvds_calibration(self):
        """Stops the LVDS delay calibration (the boards keep the delays they had)."""
        state = self.state
        state.lvds_calibration_active = False
        state.doexttrigecho = [False] * self.num_board
        self._end_pd_clock_moves()
        print("LVDS delay calibration stopped")

    def _move_pd_clocks(self, boards, move):
        """Moves c3, the clock of the phase detectors only, of the boards to move phase steps from where it belongs
        (with c1), for the LVDS delay calibration (see lvds_sync.PD_DITHER_STEPS); 0 moves it back."""
        for board in boards:
            if isinstance(self.usbs[board], UsbSocketAdapter): continue  # (dummy boards' measurements don't move)
            now = self.pd_clock_moves.get(board, 0)
            for _ in range(abs(move - now)):
                self.do_phase(board, 3, move > now, pllnum=0, quiet=True)
            if move: self.pd_clock_moves[board] = move
            else: self.pd_clock_moves.pop(board, None)

    def _end_pd_clock_moves(self):
        """Moves c3 of all boards back to where it belongs."""
        for board in list(self.pd_clock_moves):
            self._move_pd_clocks((board,), 0)

    def _read_phase_detector(self, board, sub):
        """A phase detector measurement of a board (command 2, 12 or 13): (ticks of 2.5 ns, count mod 4 or None), or
        None."""
        self.usbs[board].send(bytes([2, sub, 100, 100, 100, 100, 100, 100]))
        res = self.usbs[board].recv(4)
        if len(res) < 4:
            print(f"Board {board}: short reply to the trigger delay request")
            self.resync(board)
            return None
        return lvds_sync.decode_phase_diff(res, self.state.firmwareversion[board])

    def _lvds_calibration_step(self, ready_event):
        """
        A step of the LVDS delay calibration, after an event (from get_event, before the boards are read out, so they
        can't take another event in between): reads the phase detectors if both the trigger board and the echoing
        board got the event.
        """
        state = self.state
        E = state.doexttrigecho.index(True)
        B = state.lvds_calibration_trigger_board
        state.lvds_calibration_cycles += 1
        if ready_event[B] and ready_event[E]:
            if min(state.firmwareversion[b] for b in (B, E, lvds_sync.echo_partner(B, E))) >= 33:
                if self._lvds_echo_reading(B, E): return
            elif self._lvds_echo_reading_old(B, E): return
        if state.lvds_calibration_cycles >= state.lvds_calibration_max_cycles:
            if self.lvds_dither_readings:  # (measured with c3 in some of its positions: take those)
                print(f"  Board {E}: measured with the phase detectors' clock in {len(self.lvds_dither_readings)} of "
                      f"its {len(lvds_sync.PD_DITHER_STEPS)} positions only")
                self._lvds_hop_done(B, E)
                return
            error_msg = f"Board {E}: Calibration timed out after {state.lvds_calibration_max_cycles} cycles"
            link = min(E, lvds_sync.echo_partner(B, E))
            if link in unterminated_links(self.usbs):
                error_msg += (f" (board {link + 1}'s revision can't send triggers back to board {link}: chain the boards "
                              f"of revision v1.23 and later first)")
            print(f"  FAILED: {error_msg}")
            state.lvds_calibration_results.append(error_msg)
            self._next_lvds_calibration_board()  # (it keeps its delay from before)

    def _lvds_echo_reading(self, B, E):
        """
        Takes the hop to the echoing board E from its neighbour P towards the trigger board B: P's round trip and E's
        time to catch and echo (see lvds_sync). Each must be a new measurement (their counts one up from the last
        reading's), and two readings in a row must agree. If the trigger arrives at E close to its clock edge, E
        catches it on the other edge from then on, and the hop is measured again. Then one reading with c3 of P and E
        moved to each of the other positions of lvds_sync.PD_DITHER_STEPS (the average over them all takes care of one
        that's off by a phase detector step). Returns True when the hop is done.
        """
        state = self.state
        P = lvds_sync.echo_partner(B, E)
        forward = E > B
        side = 0 if forward else 1
        rt = self._read_phase_detector(P, 12 if forward else 13)
        catch = self._read_phase_detector(E, 13 if forward else 12)
        if rt is None or catch is None:
            self.lvds_readings, self.lvds_counts = [], None
            return False
        counts, last = (rt[1], catch[1]), self.lvds_counts
        self.lvds_counts = counts
        if last is None or any((c - l) % 4 != 1 for c, l in zip(counts, last)):
            self.lvds_readings = []  # (not both measured this event's trigger: e.g. the first reading)
            return False
        if not lvds_sync.plausible_catch(catch[0], forward, state.lvds_falling[E][side]):
            if not self.lvds_implausible:  # (once per board)
                print(f"  Board {E}: implausible time to catch and echo the trigger ({catch[0]} ticks)")
                self.lvds_implausible = True
            self.lvds_readings = []
            return False
        reading = (rt[0], catch[0])
        if self.lvds_readings and any(abs(a - b) > 0.5 for a, b in zip(reading, self.lvds_readings[-1])):
            self.lvds_readings = []
        self.lvds_readings.append(reading)
        use = self.lvds_readings[-2:] if self.lvds_dither_idx == 0 else self.lvds_readings[-1:]
        if len(use) < (2 if self.lvds_dither_idx == 0 else 1): return False
        rt_ticks = sum(r[0] for r in use) / len(use)
        catch_ticks = sum(r[1] for r in use) / len(use)

        if self.lvds_dither_idx == 0:  # (c3 where it belongs)
            falling = lvds_sync.wants_falling_edge(catch_ticks, forward)
            if falling != state.lvds_falling[E][side] and not self.lvds_flipped:
                phase = lvds_sync.arrival_phase_ns(catch_ticks, forward)
                print(f"  Board {E}: the trigger from board {P} arrives {phase:.1f} ns after its clock edge: catching it "
                      f"on the {'falling' if falling else 'rising'} edge")
                state.lvds_falling[E][side] = falling
                self.lvds_flipped = True  # (just once: the new edge can't be close to it too)
                self.lvds_readings, self.lvds_counts = [], None
                return False

        measured, move = (rt_ticks, catch_ticks), lvds_sync.PD_DITHER_STEPS[self.lvds_dither_idx]
        if not self.lvds_dither_readings or lvds_sync.dither_reading_ok(move, self.lvds_dither_readings[0], measured):
            self.lvds_dither_readings.append(measured)
        elif not self.lvds_dither_dropped:  # (once per board)
            print(f"  Board {E}: with the phase detectors' clock moved {move} steps, one caught its start at another "
                  f"edge (round trip {rt_ticks}, catch {catch_ticks} ticks): left that out")
            self.lvds_dither_dropped = True
        self.lvds_dither_idx += 1
        if self.lvds_dither_idx < len(lvds_sync.PD_DITHER_STEPS):
            self._move_pd_clocks((P, E), lvds_sync.PD_DITHER_STEPS[self.lvds_dither_idx])
            self.lvds_readings = []  # (the counts go on: the next event's measurements are new ones)
            state.lvds_calibration_cycles = 0  # (each position gets its cycles)
            return False
        self._lvds_hop_done(B, E)
        return True

    def _lvds_hop_done(self, B, E):
        """Takes the hop to the echoing board E as its measurements give it (averaged over the positions of c3 they were
        taken at), moves c3 back, and goes on to the next board."""
        state = self.state
        P = lvds_sync.echo_partner(B, E)
        forward = E > B
        self._end_pd_clock_moves()
        n = len(self.lvds_dither_readings)
        rt_ticks = sum(r[0] for r in self.lvds_dither_readings) / n
        catch_ticks = sum(r[1] for r in self.lvds_dither_readings) / n
        hop = lvds_sync.hop_delay(rt_ticks, catch_ticks, forward, state.phasecs[P][0][1], state.phasecs[E][0][1])
        state.lvds_hops[(P, E)] = hop
        direction = "forward" if forward else "backward"
        result_str = f"Board {E}: hop from board {P} {hop:.2f} units ({direction})"
        state.lvds_calibration_results.append(result_str)
        print(f"  OK: {result_str} (round trip {rt_ticks:g}, catch {catch_ticks:g} ticks; averaged over {n} positions "
              f"of the phase detectors' clock)")
        self.lvds_measured_boards.append(E)
        self._next_lvds_calibration_board()

    def _lvds_echo_reading_old(self, B, E):
        """As _lvds_echo_reading, for firmware before 33: the trigger board's round trip to E (two readings in a row
        the same)."""
        state = self.state
        rt = self._read_phase_detector(B, 12 if E > B else 13)
        if rt is None: return False
        delay = lvds_sync.old_delay(rt[0])
        if self.lvds_readings and self.lvds_readings[-1] == delay:
            state.lvdstrigdelay[E] = delay
            result_str = f"Board {E}: {delay:.2f} units ({'backward' if E < B else 'forward'})"
            state.lvds_calibration_results.append(result_str)
            print(f"  OK: {result_str}")
            self.lvds_measured_boards.append(E)
            self._next_lvds_calibration_board()
            return True
        self.lvds_readings = [delay]
        return False

    def _next_lvds_calibration_board(self):
        """Moves the LVDS delay calibration on to its next board (after one was measured or timed out), or finishes."""
        state = self.state
        state.lvds_calibration_current_idx += 1
        if state.lvds_calibration_current_idx < len(state.lvds_calibration_boards):
            self._start_lvds_echo(state.lvds_calibration_boards[state.lvds_calibration_current_idx])
        else:
            state.doexttrigecho = [False] * self.num_board
            self._finish_lvds_calibration()

    def _lvds_delays_from_hops(self, trigger_board):
        """The LVDS trigger delays of the other boards from the hops measured, {board: delay}, for the boards whose
        hops from trigger_board are all known, as if every board's samples were at step 0 (see _apply_lvds_delays)."""
        state = self.state
        out = {}
        for board in range(self.num_board):
            if board == trigger_board: continue
            hs = lvds_sync.hops(trigger_board, board)
            if all(h in state.lvds_hops for h in hs):
                out[board] = lvds_sync.board_delay([state.lvds_hops[h] for h in hs])
        return out

    def _finish_lvds_calibration(self):
        """
        Finalize LVDS calibration and print results.
        Called from _lvds_calibration_step when all boards have been calibrated (or timed out).
        """
        state = self.state
        state.lvds_calibration_active = False
        self._end_pd_clock_moves()
        print("=== Calibration Complete ===")
        if not self.lvds_measured_boards:
            return  # nothing new: keep any saved calibration as it was
        trigger_board = state.lvds_calibration_trigger_board
        measured = self._lvds_delays_from_hops(trigger_board)
        # Save this calibration set for the current trigger source board, as if every board's samples were at step 0:
        # the boards it didn't measure (all before firmware 33) with their delays as they are, less what that adds
        state.lvds_calibration_sets[trigger_board] = {
            board: measured[board] if board in measured
            else state.lvdstrigdelay[board] - self._phase_delay(trigger_board, board)
            for board in range(self.num_board) if state.doexttrig[board]}
        self._apply_lvds_delays(trigger_board)
        for board in measured:
            if state.doexttrig[board]:
                print(f"  Board {board}: LVDS trigger delay {state.lvdstrigdelay[board]:.2f} units of 2.5 ns")

    def board_data_steps(self, board):
        """Where a board's stored samples are now, in phase steps (lvds_sync.data_steps)."""
        s = self.state
        return lvds_sync.data_steps(self.data_steps[board], self.eye_centre[board], s.phasecs[board][0][1],
                                    s.phasecs[board][0][2])

    def _phase_delay(self, trigger_board, board):
        """What where the boards' samples are now adds to board's LVDS trigger delay (lvds_sync.phase_delay)."""
        return lvds_sync.phase_delay(self.board_data_steps(trigger_board), self.board_data_steps(board))

    def _apply_lvds_delays(self, trigger_board):
        """Sets the LVDS trigger delays of the boards from the calibration saved for trigger_board, with the boards'
        LVDS phase steps as they are now, and sends them."""
        s = self.state
        for board, delay in s.lvds_calibration_sets[trigger_board].items():
            s.lvdstrigdelay[board] = delay + self._phase_delay(trigger_board, board)
        self.send_ext_trigger_info()

    def refresh_lvds_delays(self):
        """Has the LVDS trigger delays follow where the boards' samples are after their phase steps moved (see
        lvds_sync.data_steps), if the trigger board has a calibration."""
        trigger_board = self.trigger_source()
        if trigger_board in self.state.lvds_calibration_sets: self._apply_lvds_delays(trigger_board)

    def restore_lvds_calibration(self, trigger_board):
        """
        Restore previously saved LVDS calibration for a specific trigger source board: the delays saved for it, or
        else ones from the hops measured before (with other trigger boards), if all are known; with the boards' LVDS
        phase steps as they are now.

        Args:
            trigger_board: The board index that will be the trigger source

        Returns:
            bool: True if calibration was restored, False if no saved calibration exists
        """
        state = self.state
        if trigger_board not in state.lvds_calibration_sets:
            from_hops = self._lvds_delays_from_hops(trigger_board)
            if len(from_hops) < self.num_board - 1: return False
            state.lvds_calibration_sets[trigger_board] = from_hops
        self._apply_lvds_delays(trigger_board)
        return True

    BOOT_WAIT = 2  # seconds: a board about to start its main firmware (after a reload) has done so after this

    def read_boot_status(self, board_idx, usb):
        """Reads which firmware image a board runs (board.BootStatus), and says so. If the board is about to start its
        main firmware (in the second after a reload), waits for that first. Returns (status or None, waited)."""
        waited = False
        try:
            status = boot_status(usb)
            if status.pending:
                print(f"Board {board_idx} {status.describe()}: waiting for that")
                time.sleep(self.BOOT_WAIT)
                flash_resync(usb)
                waited = True
                status = boot_status(usb)
        except FlashError as e:
            print(f"Board {board_idx}: {e}")
            return None, waited
        if status.watchdog_on:  # (the watchdog would restart the backup firmware in the middle of the setup or later)
            print(f"Board {board_idx} {status.describe()}: restarting it")
            waited = True
            status = self.start_main_firmware(usb, reload_now=True)
            if status is None:
                print(f"Board {board_idx} didn't answer after its restart")
                return None, waited
        if status.two_images:
            print(f"Board {board_idx} {status.describe()}")
        return status, waited

    def update_firmware(self, board_idx, verify_only=False, progress_callback=None):
        """Writes this software's firmware to a board's flash (unless verify_only), reads it back, and if that matches
        has the board load it. On a board whose firmware has two images (see board.APP_START), only the application image
        is written: the factory image, the board's backup firmware, is kept, so the board can still start after a
        failed update. On older firmware the whole flash is written: the factory image, and then the application image
        (from then on, its updates are of the application image). Returns (success, message)."""
        print(f"Starting firmware update on board {board_idx}...")
        # Next to the software directory (in the repository, and in the release zips next to (OS)_HaasoscopeProQt), found
        # from the application's directory, so it doesn't matter where it was started from; then the old guesses relative
        # to the current directory.
        folder = os.path.join("adc board firmware", "output_files")
        candidates = [os.path.join(get_pwd(), "..", folder), os.path.join("..", folder), os.path.join("..", "..", "..", folder)]
        folder = next((path for path in candidates if os.path.exists(os.path.join(path, FIRMWARE_FILE))), None)
        if folder is None or not os.path.exists(os.path.join(folder, APPLICATION_FILE)):
            print(f"{FIRMWARE_FILE} and {APPLICATION_FILE} were not found! Looked in: "
                  f"{', '.join(os.path.abspath(p) for p in candidates)}")
            return False, "Firmware file not found."
        firmwarepath, applicationpath = os.path.join(folder, FIRMWARE_FILE), os.path.join(folder, APPLICATION_FILE)

        starttime = time.time()
        usb = self.usbs[board_idx]

        # disable clkout on all boards
        for i in reversed(range(self.num_board)): clkout_ena(self.usbs[i], i, False)
        time.sleep(.1)
        try:
            ver = self.state.firmwareversion[board_idx]
            status = boot_status(usb) if 33 <= ver < 1000000 else BootStatus(0)
            if status.two_images:
                print(f"Board {board_idx} {status.describe()}: writing its main firmware")
                return self._write_and_verify_application(usb, applicationpath, verify_only, starttime, progress_callback)
            return self._write_and_verify_firmware(usb, firmwarepath, applicationpath, verify_only, starttime,
                                                   progress_callback)
        except FlashError as e:
            print(f"Firmware {'verification' if verify_only else 'update'} failed: {e}")
            answering = flash_resync(usb)
            if progress_callback:
                progress_callback("Failed!", 100, 100)
            if verify_only:
                return False, f"Verification failed: {e}."
            if getattr(e, "backup_ok", False):
                if not answering:
                    return False, (f"Firmware update failed: {e}, and the board no longer answers. Power it off and "
                                   f"on: it then starts its backup firmware, from which the update can be tried again.")
                return False, (f"Firmware update failed: {e}. The board still runs its firmware: try the update again. "
                               f"(After it is powered off and on, it starts its backup firmware, from which the update "
                               f"can be tried again too.)")
            if not answering:
                return False, (f"Firmware update failed: {e}, and the board no longer answers. Its flash memory is "
                               f"only partly written, so the board can't start after it is powered off.")
            return False, (f"Firmware update failed: {e}. The board still runs its old firmware, but its flash memory "
                           f"is only partly written: try the update again now, before powering the board off.")
        finally:
            # reenable clkout for all but the last board
            for i in range(self.num_board): clkout_ena(self.usbs[i], i, i<(self.num_board-1) )

    FLASH_ERASE_TIMEOUT = 60  # seconds (a bulk erase takes about 5 s)
    FLASH_SECTOR_ERASE_TIMEOUT = 10  # seconds (a sector erase takes up to 3 s)

    def _write_and_verify_firmware(self, usb, firmwarepath, applicationpath, verify_only, starttime, progress_callback):
        """For a board whose firmware has one image: erases the flash and writes the factory image (unless verify_only),
        then reads it back; then writes the application image and the marker after it, and has the board load the new
        firmware. (verify_only checks only the factory image.) Returns (success, message); raises FlashError if the
        board doesn't confirm a step, with backup_ok once the factory image is written and checked."""
        if not verify_only:
            if progress_callback:
                progress_callback("Erasing flash...", 0, 100)
            print("Erasing flash...")
            flash_erase(usb)
            # Poll flash_busy and update progress
            busy_count = 0
            while flash_busy(usb, doprint=False) > 0:
                if time.time() - starttime > self.FLASH_ERASE_TIMEOUT:
                    raise FlashError(f"the flash was still busy erasing after {self.FLASH_ERASE_TIMEOUT} s")
                time.sleep(.1)
                busy_count += 1
                if progress_callback and busy_count % 5 == 0:  # Update every 0.5 seconds
                    progress_callback("Erasing flash...", min(busy_count, 90), 100)
            print(f"Erase took {time.time() - starttime:.3f} seconds.")
            if progress_callback:
                progress_callback("Erase complete", 100, 100)

        self._write_and_check(usb, firmwarepath, 0, verify_only, progress_callback, "firmware (1 of 2)" if not verify_only else "firmware")
        if verify_only:
            print("Verified!")
            return True, f"Verified! Update took {time.time() - starttime:.3f}s."
        try:
            # The factory image is there now: the board can start from it, whatever happens next
            self._write_and_check(usb, applicationpath, APP_START, False, progress_callback, "firmware (2 of 2)")
            flash_write_marker(usb)
        except FlashError as e:
            e.backup_ok = True
            raise
        print("Verified!")
        reload_firmware(usb)
        return True, f"Verified! Update took {time.time() - starttime:.3f}s. Restart software." + self._start_application(usb)

    APP_START_TIMEOUT = 6  # seconds: a reload, the backup firmware's second, and loading the main firmware

    def start_main_firmware(self, usb, reload_now=False):
        """Waits until a board runs its main firmware with the FPGA's watchdog off (after a reload, the backup firmware
        starts it after a second), having the board reload (2,19) first if reload_now. If the backup firmware runs and
        doesn't start it, or the main firmware runs with the watchdog on, has the board reload once (more): both
        happen after the update from firmware with one image, which loads the new firmware without the backup firmware's
        settings (on one board the watchdog then ran out after half a second, the next time after some seconds). Returns
        the board's last boot status (BootStatus), or None if it didn't answer."""
        status, reloaded = None, reload_now
        if reload_now:
            reload_firmware(usb)
        deadline = time.time() + self.APP_START_TIMEOUT
        while time.time() < deadline:
            time.sleep(0.3)
            if not flash_resync(usb):  # (the board doesn't answer while it reconfigures)
                continue
            try:
                status = boot_status(usb)
            except FlashError:
                continue
            if not status.two_images or status.refused or status.stay or (status.application and not status.watchdog_on):
                break
            if status.pending:
                continue
            if reloaded:
                break
            print(f"The board {status.describe()}: restarting it")
            reload_firmware(usb)
            reloaded = True
        return status

    def _start_application(self, usb):
        """After the reload at the end of an update: see start_main_firmware. Returns "" if the main firmware runs (or
        the board's firmware has one image), else a sentence for the update's message."""
        status = self.start_main_firmware(usb)
        if status is None:
            print("The board didn't answer after loading its new firmware")
            return " The board didn't answer after loading it: power it off and on."
        print(f"The board {status.describe()}")
        if not status.two_images or (status.application and not status.watchdog_on):
            return ""
        return f" But the board {status.describe()}."

    def _write_and_verify_application(self, usb, applicationpath, verify_only, starttime, progress_callback):
        """For a board whose firmware has two images: erases the marker and the application image's sectors, writes the
        application image (unless verify_only) and reads it back, then writes the marker and has the board load the new
        firmware. The factory image (the board's backup firmware) is left as it is. Returns (success, message); raises
        FlashError, with backup_ok, if the board doesn't confirm a step."""
        size = os.path.getsize(applicationpath)
        if size > APP_MAX_SIZE:
            return False, f"Firmware file too big: {size} bytes, of {APP_MAX_SIZE} that fit."
        try:
            if not verify_only:
                # The marker first: until it's written again, the board starts its backup firmware
                sectors = [MARKER_SECTOR] + list(range(APP_FIRST_SECTOR, APP_FIRST_SECTOR + math.ceil(size / FLASH_SECTOR)))
                for n, sector in enumerate(sectors):
                    if progress_callback:
                        progress_callback(f"Erasing flash... (sector {n + 1}/{len(sectors)})", int(100 * n / len(sectors)), 100)
                    flash_sector_erase(usb, sector)
                    flash_wait(usb, self.FLASH_SECTOR_ERASE_TIMEOUT)
                print(f"Erase took {time.time() - starttime:.3f} seconds.")
            self._write_and_check(usb, applicationpath, APP_START, verify_only, progress_callback, "firmware")
            if verify_only:
                if not flash_marker_ok(usb):
                    raise FlashError("the firmware is there, but not the marker after it: the board starts its backup "
                                     "firmware")
                print("Verified!")
                return True, f"Verified! Update took {time.time() - starttime:.3f}s."
            flash_write_marker(usb)
        except FlashError as e:
            e.backup_ok = True
            raise
        print("Verified!")
        reload_firmware(usb)
        return True, f"Verified! Update took {time.time() - starttime:.3f}s. Restart software." + self._start_application(usb)

    def _write_and_check(self, usb, path, address, verify_only, progress_callback, name):
        """Writes the file at path to the flash from address on (unless verify_only), and reads it back. Raises
        FlashError if the board doesn't confirm a write, or the flash doesn't match the file."""
        def write_progress(current, total):
            if progress_callback:
                progress_callback(f"Writing {name}... ({current}/{total} bytes)", int(100 * current / total), 100)

        def verify_progress(current, total):
            if progress_callback:
                progress_callback(f"Verifying {name}... (block {current}/{total})", int(100 * current / total), 100)

        if not verify_only:
            write_progress(0, 1)
            print(f"Writing {name} at {address:#x}...")
            writtenbytes = flash_writeall_from_file(usb, path, do_write=True, progress_callback=write_progress,
                                                    address=address)
        else:
            writtenbytes = flash_writeall_from_file(usb, path, do_write=False)
        verify_progress(0, 1)
        print(f"Verifying {name}...")
        readbytes = flash_readall(usb, progress_callback=verify_progress, total_size=len(writtenbytes), address=address)
        if writtenbytes != readbytes:
            first = next((i for i, (w, r) in enumerate(zip(writtenbytes, readbytes)) if w != r),
                         min(len(writtenbytes), len(readbytes)))
            raise FlashError(f"the flash differs from the firmware file {os.path.basename(path)} from byte {first} on"
                             + (f" (read {len(readbytes)} of {len(writtenbytes)} bytes)" if len(readbytes) != len(writtenbytes) else ""))
        if progress_callback:
            progress_callback("Verified!", 100, 100)

    def force_split(self, board_idx, is_split):
        """Directly commands the clock splitter state."""
        setsplit(self.usbs[board_idx], is_split)

    def force_switch_clocks(self, board_idx):
        """Directly commands a clock switch."""
        clock_wanted = not self.use_external_clock[board_idx]
        #if clock_wanted: print(f"Trying to switch board {board_idx} to external clock")
        #else: print(f"Trying to switch board {board_idx} to internal clock")
        if switchclock(self.usbs[board_idx], board_idx, clock_wanted):
            self.use_external_clock[board_idx] = clock_wanted
            if self.use_external_clock[board_idx]: print(f"Board {board_idx} now locked to external clock")
            else: print(f"Board {board_idx} now locked to internal clock")
            return True # Successfully switched
        print(f"Board {board_idx} was unable to switch clocks")
        return False

    def do_leds(self, channel_colors):
        """
        Calculates and sends the correct RGB values to the LEDs on each board
        based on the current channel colors and board states.

        Args:
            channel_colors (list): A list of QColor objects for all channels.
        """
        state = self.state
        for board in range(self.num_board):
            # Get the base color for channel 0 on this board
            c1_idx = board * state.num_chan_per_board
            col1 = channel_colors[c1_idx]
            r1, g1, b1 = col1.red(), col1.green(), col1.blue()

            # Default for channel 1 LED is off
            r2, g2, b2 = 0, 0, 0

            if state.dotwochannel[board]:
                # In two-channel mode, get the color for channel 1
                c2_idx = c1_idx + 1
                col2 = channel_colors[c2_idx]
                r2, g2, b2 = col2.red(), col2.green(), col2.blue()

            if state.dooversample[board]:
                # In oversample mode, LED 1 is off, and LED 2 takes the color of LED 1
                r2, g2, b2 = r1, g1, b1
                r1, g1, b1 = 0, 0, 0

            if state.dointerleaved[board] and board % 2 == 1:
                # For the second board in an interleaved pair,
                # its LED 2 is a dimmed version of the primary board's LED 1 color.
                primary_board_c1_idx = (board - 1) * state.num_chan_per_board
                col1_primary = channel_colors[primary_board_c1_idx]
                dim_factor = 10.0
                r2 = int(col1_primary.red() / dim_factor)
                g2 = int(col1_primary.green() / dim_factor)
                b2 = int(col1_primary.blue() / dim_factor)

            # Send the final calculated RGB values to the hardware
            send_leds(self.usbs[board], r1, g1, b1, r2, g2, b2)

    def cleanup(self):
        self.executor.shutdown(wait=True)
        for usb in self.usbs:
            cleanup(usb)
