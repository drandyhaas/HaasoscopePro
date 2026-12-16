# calibration.py

import time, math
import numpy as np
from data_processor import find_crossing_distance


class AutocalibrationCollector:
    """Collects data over multiple events for autocalibration."""

    def __init__(self, main_window, num_events, board):
        self.main_window = main_window
        self.num_events = num_events
        self.timeshifts = []
        self.s = main_window.state
        # The even board of the oversampling pair being calibrated. (Not the active board, which the user can change
        # while the events are collected.)
        self.board = board
        self.c1 = board * self.s.num_chan_per_board
        self.c2 = (board + 1) * self.s.num_chan_per_board
        self.events_collected = -1
        self.bad_events = 0
        self.sample_spacing = 1.0
        self.TAD_PER_HALF_SAMPLE = 1.0 # to change unit from TAD to time (ns)
        self.was_drawing = None
        self.pending = []  # even boards of the pairs to calibrate next (asked for while this one runs)
        self.failure = None  # why it stopped, when it did (else MainWindow says no edges were found)

    def collect_event_data(self):
        """Called by update_plot_loop to collect data from the current event."""

        if self.s.downsamplefactor != 1:  # (see autocalibration)
            self.failure = "Autocalibration stopped: the time base was changed to one that downsamples"
            return None

        #calibrate mean and RMS, which could affect edges slightly
        do_meanrms_calibration(self.main_window)

        # Get data from the current event
        c1data = self.main_window.xydata[self.c1]
        c2data = self.main_window.xydata[self.c2]
        y1 = c1data[1]
        y2 = c2data[1]
        sample_spacing = c1data[0][1] - c1data[0][0]
        if not sample_spacing > 0:  # (no time axis yet)
            self.bad_events += 1
            return None if self.bad_events > 50 else False
        self.sample_spacing = sample_spacing
        self.TAD_PER_HALF_SAMPLE = 138.4 / (self.sample_spacing / 2.0)

        vline = self.main_window.plot_manager.otherlines['vline'].value()
        hline = self.main_window.plot_manager.otherlines['hline'].value()
        edge1 = find_crossing_distance(y1, hline, vline, 0, self.sample_spacing)
        edge2 = find_crossing_distance(y2, hline, vline, 0, self.sample_spacing)

        if edge1 is not None and edge2 is not None:

            self.events_collected += 1
            if self.events_collected <5:
                return False # skip the first N events since calibrations and relays might be changing
            if self.events_collected == 10:
                print("  Applying rough calibration on event 10") # helps with mean RMS calibration
                self.apply_calibration(dotad=False)
                return False

            # Calculate offsets for this event
            timeshift = edge1 - edge2 - (self.sample_spacing/2.0) + self.s.tad[self.board]/self.TAD_PER_HALF_SAMPLE
            self.timeshifts.append(timeshift)

            if self.events_collected % 20 == 0:
                print(f"  Processed {self.events_collected}/{self.num_events} events for oversampling calibration...")

            # Return True if we've collected enough events
            return self.events_collected >= self.num_events

        else:
            self.bad_events += 1
            if self.bad_events > 50: return None # give up!
            else: return False

    def apply_calibration(self, dotad=True):
        """Apply the averaged calibration after collecting all events."""
        if not self.timeshifts or not np.all(np.isfinite(self.timeshifts)):
            print("Error: No valid events collected for calibration?!")
            self.timeshifts = []
            return

        # Calculate average time offset
        time_offset = np.mean(self.timeshifts)

        # find sample offset
        sample_offset = math.floor(time_offset / self.sample_spacing)

        # Calculate TAD shift for this event
        remaining_time_offset = time_offset - sample_offset * self.sample_spacing
        tadshift = remaining_time_offset * self.TAD_PER_HALF_SAMPLE
        tadshiftround = round(tadshift)

        print(f"  Averaging complete:")
        #print(f"  Got {self.events_collected} events")
        print(f"  Samples delay: {sample_offset}")
        print(f"  TAD shift: {tadshift:.2f} +- {self.TAD_PER_HALF_SAMPLE*np.std(self.timeshifts)/math.sqrt(self.events_collected):.2f}")
        print(f"  Old TAD was: {self.s.tad[self.board]}")
        #print(f"  Fine delay: {tadshiftround}")

        # Apply the averaged corrections
        board = self.board  # (even, and not the last board: checked by autocalibration)
        self.s.toff[board+1] += sample_offset # apply to other board of pair
        #self.main_window.ui.ToffBox.setValue(self.s.toff[self.s.activeboard])
        if dotad:
            if tadshiftround > 255:
                print("Required TAD shift is too large. Adjusting PLL a step down on other board.")
                self.main_window.controller.do_phase(board + 1, plloutnum=0, updown=0, pllnum=0)
                self.main_window.controller.do_phase(board + 1, plloutnum=1, updown=0, pllnum=0)
                self.main_window.controller.do_phase(board + 1, plloutnum=2, updown=0, pllnum=0)
                self.s.extraphasefortad[board + 1] = 1
                print("Asking for re-run of calibration.")
                self.s.triggerautocalibration[board] = True
            else:
                print("Setting final fine delay:", tadshiftround)
                # Step the TAD one unit at a time, on this board directly (the TAD box acts on the active board)
                target = min(max(tadshiftround, 0), 255)  # (the TAD register's range, as the TAD box's)
                while self.s.tad[board] != target:
                    self.s.tad[board] += 1 if self.s.tad[board] < target else -1
                    self.main_window.controller.set_tad(board, self.s.tad[board])
                    time.sleep(.01)
                if self.s.activeboard == board:  # show it
                    self.main_window.ui.tadBox.blockSignals(True)
                    self.main_window.ui.tadBox.setValue(self.s.tad[board])
                    self.main_window.ui.tadBox.blockSignals(False)
                print("Autocalibration finished.")
        self.timeshifts = [] # clear calibrations


def autocalibration(main_window, num_events=100, board=None):
    """
    Initiates automated calibration to align the timing of two boards.
    Averages over multiple events to reduce event-to-event fluctuations.

    Args:
        main_window: The main window object
        num_events: Number of events to average over (default: 100)
        board: The even board of the oversampling pair (default: the active board)
    """
    s = main_window.state
    if board is None: board = s.activeboard
    if board % 2 == 1 or board + 1 >= s.num_board or not s.dooversample[board]:
        print("Error: Please select the even-numbered board of an oversampling pair (e.g., 0, 2) to calibrate.")
        s.triggerautocalibration[board] = False  # (don't retry every event)
        return
    if s.downsamplefactor != 1:
        # It measures the second board's delay in samples as stored, taking them for samples at the full rate: when
        # downsampling it would set a wrong fine delay (TAD) and trigger offset
        print("Autocalibration needs the full sample rate: choose a time base without downsampling, and run the "
              "oversample alignment again.")
        s.triggerautocalibration[board] = False
        return

    running = getattr(main_window, 'autocalib_collector', None)
    if running is not None:
        # One at a time: they share the event loop and the drawing setting (which the second would remember as off).
        # Start this one when the running one is done (MainWindow.end_autocalibration).
        if board != running.board and board not in running.pending:
            print(f"Autocalibration of boards {board} and {board + 1} will start when that of boards {running.board} "
                  f"and {running.board + 1} is done")
            running.pending.append(board)
        return

    print(f"Starting autocalibration: averaging over {num_events} events...")
    # Create a collector and register it with the main window
    main_window.autocalib_collector = AutocalibrationCollector(main_window, num_events, board)


def shares_signal(y1, y2, half_sample_apart, min_correlation=0.8):
    """
    Whether the two boards of an oversampling pair hold the same signal, well above their noise: their samples move
    together (correlation coefficient at least min_correlation, 0.8: a signal at least about twice the noise). With
    noise alone (no input) the two boards' samples are not correlated. At the full rate the second board samples half
    a sample after the first (half_sample_apart): there each sample of the first board is compared with the mean of
    the second board's samples on either side of it, which are at the same time also for fast signals.
    """
    y1 = np.asarray(y1, dtype=float)
    y2 = np.asarray(y2, dtype=float)
    if half_sample_apart:
        y1, y2 = y1[1:], 0.5 * (y2[:-1] + y2[1:])
    if len(y1) < 3 or not (np.std(y1) > 0 and np.std(y2) > 0):
        return False
    return bool(np.corrcoef(y1, y2)[0, 1] >= min_correlation)


def do_meanrms_calibration(main_window, doprint=False):
    """
    Calculates and applies DC offset and amplitude (RMS) corrections between the two boards of each oversampling pair.
    They are kept in the slot of the pair's even board, which DataProcessor applies to the pair's odd board.
    """
    s = main_window.state

    for board_idx in range(s.num_board):
        if s.dooversample[board_idx] and board_idx % 2 == 0:

            # c1 is the primary board (e.g. board 0), c2 is the secondary (e.g. board 1)
            c1_idx = board_idx * s.num_chan_per_board
            c2_idx = (board_idx + 1) * s.num_chan_per_board

            # Get y-data for both channels within the fit window
            xf1 = main_window.xydata[c1_idx][0]
            xf2 = main_window.xydata[c2_idx][0]
            yf1 = main_window.xydata[c1_idx][1]
            yf2 = main_window.xydata[c2_idx][1]

            fitwidth = (s.max_x - s.min_x) * s.downsamplezoom * 0.4
            vline = main_window.plot_manager.otherlines['vline'].value()
            #hline = self.main_window.plot_manager.otherlines['hline'].value()
            #xc1 = xf1[(xf1 > vline - fitwidth) & (xf1 < vline + fitwidth)]
            #xc2 = xf2[(xf2> vline - fitwidth) & (xf2 < vline + fitwidth)]
            # (the same samples of both boards: the pair's two time axes are the same, see
            # DataProcessor._apply_board_stabilizer, and so a sample of the first board is paired with the second
            # board's sample taken with it)
            in_window = (xf1 > vline - fitwidth) & (xf1 < vline + fitwidth)
            yc1 = yf1[in_window]
            yc2 = yf2[in_window]

            if len(yc1) < 10 or len(yc2) < 10:
                #print("Mean/RMS calibration failed: not enough data in window.")
                continue  # (the other pairs may still have data in it)

            # Calculate mean and standard deviation for each channel
            mean_primary = np.mean(yc1)
            #print(mean_primary)
            std_primary = np.std(yc1)
            #print(std_primary)
            mean_secondary = np.mean(yc2)
            #print(mean_secondary)
            std_secondary = np.std(yc2)
            #print(std_secondary)

            # The correction to ADD to the secondary data is (primary - secondary)
            mean_cor = mean_primary - mean_secondary
            #print("mean_primary, mean_secondary:",mean_primary,mean_secondary)
            # Apply damping (only 10% of correction) to prevent oscillation with high-frequency signals
            damping_factor = 0.1
            s.extrigboardmeancorrection[board_idx] += damping_factor * max(min(mean_cor,1),-1) # cap the correction just in case

            # The correction to MULTIPLY the secondary data by is (primary / secondary). Only on a signal the two
            # boards share: with noise alone it would follow the ratio of the boards' noise, and be wrong when a signal
            # comes (until it settled again).
            #print("std_primary, std_secondary:",std_primary,std_secondary)
            if std_primary > 0 and std_secondary > 0 and shares_signal(yc1, yc2, s.downsamplefactor == 1):
                std_corr = std_primary / std_secondary
                # Apply geometric damping for multiplicative correction
                std_corr_damped = std_corr ** damping_factor  # Interpolate between 1.0 and std_corr
                s.extrigboardstdcorrection[board_idx] *= max(min(std_corr_damped,1.2),0.83) #  cap the correction just in case

            if doprint:
                print(f"Updated corrections to be applied to board {board_idx + 1}: "
                      f"Mean+={s.extrigboardmeancorrection[board_idx]:.4f}, "
                      f"Std*={s.extrigboardstdcorrection[board_idx]:.4f}")
