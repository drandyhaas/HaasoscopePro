# hardware_controller.py

import os
from concurrent.futures import ThreadPoolExecutor
from usbs import *
from board import *
from pyqtgraph.Qt import QtCore
from utils import find_longest_zero_stretch, oldbytes, get_pwd
from usbs import version
from spi import spicommand, set_spi_mode
from data_processor import lvds_coarse_words

class HardwareControllerSignals(QtCore.QObject):
    critical_error_occurred = QtCore.pyqtSignal(str, str) # title, message

class HardwareController:
    """Handles all direct communication with the Haasoscope hardware."""

    ACQSTATES = {0, 1, 2, 5, 6, 7, 200, 242, 250, 251}  # the triggerer's acqstate values (firmware 28 and later)

    def __init__(self, usbs, state):
        self.usbs = usbs
        self.state = state
        self.num_board = len(usbs)
        self.signals = HardwareControllerSignals()
        self.use_external_clock = [False] * self.num_board
        # Boards set up completely (see setup_connection): only those may have their firmware replaced at startup
        self.setup_complete = [False] * self.num_board
        # Thread pool for parallel board operations - use enough threads for all boards
        self.executor = ThreadPoolExecutor(max_workers=max(4, self.num_board * 2))
        self.got_exception = False
        self.ext_board_wait = 0.2  # seconds to wait for ext trig boards to finish an event a self-triggering board has
        self.missed_trigger_count = 0  # events an ext trig board didn't get
        # LVDS phase calibration (start_phase_sweep / adjustclocks)
        self.adc_pattern_on = [False] * self.num_board  # ADC sending its test pattern instead of samples
        self.phasenbad_data = [[0] * 12 for _ in range(self.num_board)]  # data words with bit errors, per sweep step
        self.sweep_after_reset = [True] * self.num_board  # the current sweep follows a PLL reset
        self.sweep_skip_event = [False] * self.num_board  # don't use the next event for the sweep
        self.drawing_before_sweep = True  # whether drawing was on before the sweeps (restored when all are done)
        self.board_temps = [None] * self.num_board  # latest temperature read by update_fan
        self.cal_temps = [None] * self.num_board  # temperature at the last calibration
        self.recenter_temp_step = 3.0  # re-center the LVDS phase when the temperature has changed this much (C)
        self.lvds_measured_boards = []  # boards whose trigger delay the current LVDS delay calibration has measured

    def setup_all_boards(self):
        success = True
        for i, usb in enumerate(self.usbs):
            if not self.setup_connection(i, usb):
                print(f"FATAL: Failed to set up board {i}!")
                success = False
            if i==0 and clockused(usb,i,False): # make sure board 0 is on its internal clock
                self.force_switch_clocks(i)
        if success:
            if not self.use_ext_trigs():
                success = False
            self.tell_downsample_all(self.state.downsample)
        return success

    def setup_connection(self, board_idx, usb):
        print(f"Setting up board {board_idx}")
        self.setup_complete[board_idx] = False
        ver = version(usb, False)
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
        adf_ok = self.adfreset(board_idx)
        if not adf_ok:
            if not self.state.using_usb3: return False
        board_ok = setupboard(usb, self.state.dopattern, self.state.dotwochannel[board_idx], self.state.dooverrange, self.state.basevoltage == 200)
        if not board_ok:
            if not self.state.using_usb3: return False
        for c in range(self.state.num_chan_per_board):
            setchanacdc(usb, c, False, self.state.dooversample[board_idx])
            setchanimpedance(usb, c, False, self.state.dooversample[board_idx])
            setchanatt(usb, c, False, self.state.dooversample[board_idx])
        setsplit(usb, False)
        self.pllreset(board_idx)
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

    def ensure_boards_locked(self):
        """
        Ensure all boards except 0 are locked to external clock.
        Called after PLL reset to verify clock synchronization.
        Checks boards sequentially from 1 to N.
        """
        state = self.state
        for board in range(1, self.num_board):
            usb = self.usbs[board]
            if isinstance(usb, UsbSocketAdapter): continue # Skip dummy boards

            # Check if already locked to external clock
            if not clockused(usb, board, quiet=True):
                # Not locked - force switch to external
                print(f"Board {board} not locked to external clock after PLL reset....")
                self.use_external_clock[board] = False # update to the truth first
                if not self.force_switch_clocks(board):
                    print(f"  WARNING: Failed to lock board {board} to external clock!")
                #else: print(f"  Board {board} successfully locked to external clock")

    def pllreset(self, board_idx):
        """Resets the board's PLLs, then starts the LVDS phase calibration (see start_phase_sweep)."""
        usb = self.usbs[board_idx]
        usb.send(bytes([5, 99, 99, 99, 100, 100, 100, 100]))
        usb.recv(4)
        print(f"Pll reset sent to board {board_idx}")
        self.state.phasecs[board_idx] = [[0] * 5 for _ in range(4)]
        self.start_phase_sweep(board_idx, after_reset=True)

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
        """
        s = self.state
        if s.paused or any(x > -10 for x in s.plljustreset) or s.lvds_calibration_active: return
        for board in range(self.num_board):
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
            self.set_adc_test_pattern(board, False)  # back to real data for the rest
            s.plljustreset[board] -= 1

        elif s.plljustreset[board] == -2:  # Second to last step
            s.expect_samples = s.depth_before_pllreset  # Restore the original sample depth
            s.plljustreset[board] -= 1

        elif s.plljustreset[board] == -3:  # Final step for the current board
            # Mark this board as finished
            s.plljustreset[board] = -10
            self.cal_temps[board] = self.board_temps[board]  # re-center when the temperature has moved away from this
            #print(f"PLL calibration for board {board} is complete.")

            # After PLL reset completes, ensure all ext-trig boards are locked to external clock
            # Only do this check once, when all boards have completed PLL calibration
            if all(x == -10 for x in s.plljustreset):
                self.ensure_boards_locked()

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

    def send_trigger_info(self, board_idx):
        state = self.state
        triggerpos = state.triggerpos + state.triggershift
        if state.doexttrig[board_idx]:
            # (whole words of 40 samples at the full rate in either channel mode; the software makes up the rest)
            triggerpos += lvds_coarse_words(state, board_idx)

        delta2 = state.triggerdelta2[board_idx]
        if state.triggerdelta[board_idx] + delta2 >=128: delta2=128 # disable runt trigger if the runt threshold would be too high
        self.usbs[board_idx].send(bytes([8, min(255,state.triggerlevel+1), state.triggerdelta[board_idx],
                                         int(triggerpos / 256), triggerpos % 256,
                                         state.triggertimethresh[board_idx], state.triggerchan[board_idx],
                                         delta2]))
        self.usbs[board_idx].recv(4)
        prelengthtotake = state.triggerpos + 5
        self.usbs[board_idx].send(bytes([2, 7] + inttobytes(prelengthtotake) + [0, 0]))
        self.usbs[board_idx].recv(4)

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

        is_two_channel = state.dotwochannel[board_idx]

        self.usbs[board_idx].send(bytes([1, tt, is_two_channel + 2 * state.dooversample[board_idx], 99] +
                                       inttobytes(state.expect_samples + state.expect_samples_extra - state.triggerpos + 1)))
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

        # Handle external trigger echo delay calculation
        if not state.doexttrig[board_idx] and any(state.doexttrigecho):
            assert state.doexttrigecho.count(True) == 1, "Should only have one echoing board"

            # Find the board we're echoing from
            echoboard = -1
            for theb in range(self.num_board):
                if state.doexttrigecho[theb]:
                    assert echoboard == -1, "Should only have one echoing board"
                    echoboard = theb

            assert echoboard != board_idx, "Echo board should not be current board"

            # Track calibration cycles and handle timeout
            if state.lvds_calibration_active:
                state.lvds_calibration_cycles += 1
                if state.lvds_calibration_cycles >= state.lvds_calibration_max_cycles:
                    # Timeout - record error and move to next board or finish
                    error_msg = f"Board {echoboard}: Calibration timed out after {state.lvds_calibration_max_cycles} cycles"
                    print(f"  FAILED: {error_msg}")
                    state.lvds_calibration_results.append(error_msg)
                    state.doexttrigecho[echoboard] = False  # (it keeps its delay from before)
                    self._next_lvds_calibration_board()
                    return True  # Skip normal echo processing after timeout (the event itself is fine)

            # Get the trigger delay measurement from firmware
            if echoboard > board_idx:
                # Forward echo: use Command 2, Subcommand 12 (phase_diff)
                self.usbs[board_idx].send(bytes([2, 12, 100, 100, 100, 100, 100, 100]))
                res = self.usbs[board_idx].recv(4)
            else:
                # Backward echo: use Command 2, Subcommand 13 (phase_diff_b)
                self.usbs[board_idx].send(bytes([2, 13, 100, 100, 100, 100, 100, 100]))
                res = self.usbs[board_idx].recv(4)
            if len(res) < 4:
                print(f"Board {board_idx}: short reply to the trigger delay request")
                self.resync(board_idx)
                return False

            # Check if phase measurements are consistent
            dont_demand_matching_lvdsphase = True
            if res[0] == res[1] or dont_demand_matching_lvdsphase:
                # Calculate delay in LVDS clock cycles
                lvdstrigdelay = (res[0] + res[1]) / 4

                # Check if delay is consistent with last measurement
                if lvdstrigdelay == state.lastlvdstrigdelay[echoboard]:
                    state.lvdstrigdelay[echoboard] = lvdstrigdelay
                    # Delay is stable, turn off echo mode
                    #print(f"lvdstrigdelay from board {board_idx} to echoboard {echoboard} is {lvdstrigdelay}")
                    state.doexttrigecho[echoboard] = False

                    # If calibration is active, record result and move to next board
                    if state.lvds_calibration_active:
                        direction = "backward" if echoboard < board_idx else "forward"
                        result_str = f"Board {echoboard}: {lvdstrigdelay:.2f} cycles ({direction})"
                        state.lvds_calibration_results.append(result_str)
                        print(f"  OK: Board {echoboard} calibrated: {lvdstrigdelay:.2f} LVDS cycles ({direction})")
                        self.lvds_measured_boards.append(echoboard)
                        self._next_lvds_calibration_board()

                state.lastlvdstrigdelay[echoboard] = lvdstrigdelay
            else:
                # Phase measurements don't match - need to adjust phase alignment
                # Only adjust phases after PLL calibration is complete to avoid interfering with ADC sampling phase calibration
                if all(item <= -10 for item in state.plljustreset):
                    # Adjust both clklvds (0) and clklvdsout (1) to align trigger signals
                    self.do_phase(board_idx, plloutnum=0, updown=1, pllnum=0, quiet=True)
                    self.do_phase(board_idx, plloutnum=1, updown=1, pllnum=0, quiet=True)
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
        self.usbs[board].send(bytes([6, pllnum, int(plloutnum + 2), updown, 100, 100, 100, 100]))
        if updown:
            self.state.phasecs[board][pllnum][plloutnum] += 1
        else:
            self.state.phasecs[board][pllnum][plloutnum] -= 1
        if not quiet: print(
            f"phase for pllnum {pllnum} plloutnum {plloutnum} on board {board} now {self.state.phasecs[board][pllnum][plloutnum]}")

    def calibrate_lvds_delays(self):
        """
        Systematically calibrate LVDS trigger propagation delays for all boards.

        This function sets up the calibration state and returns immediately. The actual
        calibration runs asynchronously in the main event loop via _get_predata().

        Results are printed to console as each board completes.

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

        # Get list of boards to calibrate
        ext_trig_boards = [i for i in range(self.num_board) if state.doexttrig[i]]
        if not ext_trig_boards:
            return (False, "Error: No boards in external trigger mode.\nAt least one board must use external trigger for calibration.")

        #print(f"Other boards to calibrate: {ext_trig_boards}")

        # Clear all previous echo modes and reset state
        state.doexttrigecho = [False] * self.num_board
        state.lastlvdstrigdelay = [0] * self.num_board

        # Set up calibration state for event-driven progression
        state.lvds_calibration_active = True
        state.lvds_calibration_boards = ext_trig_boards.copy()
        state.lvds_calibration_current_idx = 0
        state.lvds_calibration_cycles = 0
        state.lvds_calibration_results = []
        self.lvds_measured_boards = []

        # Enable echo mode for the first board
        first_board = state.lvds_calibration_boards[0]
        state.doexttrigecho[first_board] = True
        state.lastlvdstrigdelay[first_board] = -999  # Invalid value to force measurement
        #print(f"Calibrating Board {first_board}...")

        return (True, "Calibration started...")

    def _next_lvds_calibration_board(self):
        """Moves the LVDS delay calibration on to its next board (after one was measured or timed out), or finishes."""
        state = self.state
        state.lvds_calibration_current_idx += 1
        if state.lvds_calibration_current_idx < len(state.lvds_calibration_boards):
            # Start calibrating next board
            next_board = state.lvds_calibration_boards[state.lvds_calibration_current_idx]
            state.doexttrigecho[next_board] = True
            state.lastlvdstrigdelay[next_board] = -999
            state.lvds_calibration_cycles = 0
            #print(f"Calibrating Board {next_board}...")
        else:
            # All boards done - finish up
            self._finish_lvds_calibration()

    def _finish_lvds_calibration(self):
        """
        Finalize LVDS calibration and print results.
        Called from _get_predata() when all boards have been calibrated (or timed out).
        """
        state = self.state
        state.lvds_calibration_active = False

        print("=== Calibration Complete ===")
        # print("Measured delays:")
        # for result in state.lvds_calibration_results:
        #     print(f"  {result}")

        # Apply the board offset correction to the delays just measured. (Only to those: a board that timed out keeps
        # its delay from before, which already has it.)
        for board in self.lvds_measured_boards:
            state.lvdstrigdelay[board] -= 16 / 2.5
            #print(f"  Board {board}: adjusted delay = {state.lvdstrigdelay[board]:.2f} cycles")
        if not self.lvds_measured_boards:
            return  # nothing new: keep any saved calibration as it was

        # Save this calibration set for the current trigger source board
        trigger_board = [i for i in range(self.num_board) if not state.doexttrig[i]][0]
        state.lvds_calibration_sets[trigger_board] = {}
        for board in range(self.num_board):
            if state.doexttrig[board]:
                state.lvds_calibration_sets[trigger_board][board] = state.lvdstrigdelay[board]
        #print(f"Saved LVDS calibration for trigger source board {trigger_board}")

        # Update trigger info for all ext-trig boards since lvdstrigdelay values changed
        #print("Updating firmware trigger positions...")
        for board in range(self.num_board):
            if state.doexttrig[board]:
                self.send_trigger_info(board)

    def restore_lvds_calibration(self, trigger_board):
        """
        Restore previously saved LVDS calibration for a specific trigger source board.

        Args:
            trigger_board: The board index that will be the trigger source

        Returns:
            bool: True if calibration was restored, False if no saved calibration exists
        """
        state = self.state

        if trigger_board not in state.lvds_calibration_sets:
            return False

        saved_calibration = state.lvds_calibration_sets[trigger_board]

        # Restore the saved delays
        for board, delay in saved_calibration.items():
            state.lvdstrigdelay[board] = delay

        # Update trigger info for all boards with restored delays
        for board in saved_calibration.keys():
            self.send_trigger_info(board)

        # print(f"Restored LVDS calibration for trigger source board {trigger_board}")
        # for board, delay in saved_calibration.items():
        #     print(f"  Board {board}: {delay:.2f} cycles")

        return True

    def update_firmware(self, board_idx, verify_only=False, progress_callback=None):
        print(f"Starting firmware update on board {board_idx}...")
        # Next to the software directory (in the repository, and in the release zips next to (OS)_HaasoscopeProQt), found
        # from the application's directory, so it doesn't matter where it was started from; then the old guesses relative
        # to the current directory.
        firmware = os.path.join("adc board firmware", "output_files", "coincidence_auto.rpd")
        candidates = [os.path.join(get_pwd(), "..", firmware), os.path.join("..", firmware),
                      os.path.join("..", "..", "..", firmware)]
        firmwarepath = next((path for path in candidates if os.path.exists(path)), None)
        if firmwarepath is None:
            print(f"coincidence_auto.rpd was not found! Looked in: {', '.join(os.path.abspath(p) for p in candidates)}")
            return False, "Firmware file not found."

        starttime = time.time()
        usb = self.usbs[board_idx]

        # disable clkout on all boards
        for i in reversed(range(self.num_board)): clkout_ena(self.usbs[i], i, False)
        time.sleep(.1)
        try:
            return self._write_and_verify_firmware(usb, firmwarepath, verify_only, starttime, progress_callback)
        except FlashError as e:
            print(f"Firmware {'verification' if verify_only else 'update'} failed: {e}")
            answering = flash_resync(usb)
            if progress_callback:
                progress_callback("Failed!", 100, 100)
            if verify_only:
                return False, f"Verification failed: {e}."
            if not answering:
                return False, (f"Firmware update failed: {e}, and the board no longer answers. Its flash memory is "
                               f"only partly written, so the board can't start after it is powered off.")
            return False, (f"Firmware update failed: {e}. The board still runs its old firmware, but its flash memory "
                           f"is only partly written: try the update again now, before powering the board off.")
        finally:
            # reenable clkout for all but the last board
            for i in range(self.num_board): clkout_ena(self.usbs[i], i, i<(self.num_board-1) )

    FLASH_ERASE_TIMEOUT = 60  # seconds (a bulk erase takes about 5 s)

    def _write_and_verify_firmware(self, usb, firmwarepath, verify_only, starttime, progress_callback):
        """Erases and writes the firmware (unless verify_only), then reads it back. Returns (success, message); raises
        FlashError if the board doesn't confirm a step."""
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

        # Writing firmware with progress
        if not verify_only:
            if progress_callback:
                progress_callback("Writing firmware...", 0, 100)
            print("Writing firmware...")

            def write_progress(current, total):
                if progress_callback:
                    percent = int(100 * current / total)
                    progress_callback(f"Writing firmware... ({current}/{total} bytes)", percent, 100)

            writtenbytes = flash_writeall_from_file(usb, firmwarepath, do_write=True, progress_callback=write_progress)
            print(f"Write took {time.time() - starttime:.3f} seconds total.")
        else:
            # For verify-only, just read the file
            writtenbytes = flash_writeall_from_file(usb, firmwarepath, do_write=False)

        # Verifying with progress
        if progress_callback:
            progress_callback("Verifying...", 0, 100)
        print("Verifying write...")

        def verify_progress(current, total):
            if progress_callback:
                percent = int(100 * current / total)
                progress_callback(f"Verifying... (block {current}/{total})", percent, 100)

        readbytes = flash_readall(usb, progress_callback=verify_progress)

        if writtenbytes == readbytes:
            print("Verified!")
            if progress_callback:
                progress_callback("Verified!", 100, 100)
            if verify_only:
                return True, f"Verified! Update took {time.time() - starttime:.3f}s."
            else:
                reload_firmware(usb)
                return True, f"Verified! Update took {time.time() - starttime:.3f}s. Restart software."
        else:
            first = next((i for i, (w, r) in enumerate(zip(writtenbytes, readbytes)) if w != r),
                         min(len(writtenbytes), len(readbytes)))
            raise FlashError(f"the flash differs from the firmware file from byte {first} on"
                             + (f" (read {len(readbytes)} of {len(writtenbytes)} bytes)" if len(readbytes) != len(writtenbytes) else ""))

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
