# scope_state.py

class ScopeState:
    """A class to hold the configuration and state of the oscilloscope application."""

    def __init__(self, num_boards, num_chan_per_board):
        # General and Hardware Configuration
        # The software version, as text (a number would turn 33.10 into 33.1). Its major version is the firmware version
        # it works with: software 33.x works with firmware 33, which is the firmware in adc board firmware/output_files/
        # coincidence_auto.rpd that it installs on boards (`version` in command_processor.v; test/test_firmware_version.py
        # checks that they agree). Boards with older firmware are offered an update at startup, and boards with newer
        # firmware a downgrade.
        self.softwareversion = "33.0"
        self.firmware_in_software = int(self.softwareversion.split(".")[0])
        self.num_board = num_boards
        self.num_chan_per_board = num_chan_per_board
        self.samplerate = 3.2  # GHz
        self.expect_samples = 100
        self.expect_samples_extra = 5
        self.depth_before_pllreset = 100
        self.firmwareversion = [-1] * num_boards  # Per-board firmware version
        self.firmwareversion_minor = [-1] * num_boards  # Per-board firmware version minor
        self.basevoltage = 200

        # Application State
        self.paused = True
        self.isrolling = 1  # Start in Auto (rolling) mode
        self.getone = False
        self.dodrawing = True
        self.dopattern = 0
        self.pll_reset_grace_period = 0
        self.dooverrange = False
        self.isdrawing = False
        self.dorecordtofile = False
        self.outf = None
        self.numrecordeventsperfile = 1000
        self.testing_mode = False
        self.using_usb3 = False

        # Board/Channel Specific States
        self.activeboard = 0
        self.selectedchannel = 0
        self.dotwochannel = [False] * self.num_board # Now a per-board list
        self.dointerleaved = [False] * self.num_board
        self.dooversample = [False] * self.num_board
        self.doexttrig = [0] * self.num_board
        self.doextsmatrig = [0] * self.num_board
        self.doexttrigecho = [False] * self.num_board
        self.fallingedge = [0] * self.num_board
        self.triggerchan = [0] * self.num_board
        self.triggertype = [1] * self.num_board
        self.acdc = [False] * (self.num_board * self.num_chan_per_board)
        self.mohm = [False] * (self.num_board * self.num_chan_per_board)
        self.att = [False] * (self.num_board * self.num_chan_per_board)
        self.tenx = [1] * (self.num_board * self.num_chan_per_board)
        self.offset = [0] * (self.num_board * self.num_chan_per_board)
        self.gain = [0] * (self.num_board * self.num_chan_per_board)
        self.VperD = [(self.basevoltage / 1000.)] * (self.num_board * self.num_chan_per_board)
        self.auxoutval = [0] * self.num_board
        self.tad = [0] * self.num_board
        self.lpf = [0] * (num_boards * num_chan_per_board)
        self.time_skew = [0] * (num_boards * num_chan_per_board)  # Time offset in nanoseconds per channel
        # Draw the channels corrected for the delays of their inputs (input_delays), as each board's front end has them
        # (input_delays.front_end; None for a dummy board)
        self.correct_input_delays = True
        self.front_ends = [None] * num_boards
        self.channel_names = [''] * (num_boards * num_chan_per_board)  # Custom names for each channel
        self.channel_enabled = [True] * (num_boards * num_chan_per_board)  # Whether channel is enabled (chanonCheck)

        # Per-channel persistence settings
        self.persist_time = [0] * (num_boards * num_chan_per_board)  # Persistence time in ms for each channel
        self.persist_lines_enabled = [False] * (num_boards * num_chan_per_board)  # Show faint persist lines
        self.persist_avg_enabled = [True] * (num_boards * num_chan_per_board)  # Show persist average
        self.persist_heatmap_enabled = [True] * (num_boards * num_chan_per_board)  # Show heatmap instead of lines

        # Triggering Parameters
        self.triggerlevel = 127
        self.triggerdelta = [2] * self.num_board  # Per-board trigger delta
        self.triggerdelta2 = [128] * self.num_board  # Per-board runt pulse second threshold delta (max ~127 to avoid overflow)
        self.triggerpos = 50
        self.triggershift = 2
        self.triggertimethresh = [0] * self.num_board  # Per-board time over threshold
        self.toff = [100] * self.num_board  # Per-board trigger time offset
        self.trigger_delay = [0] * self.num_board
        self.trigger_holdoff = [0] * self.num_board

        # Data Processing and Display Parameters
        self.downsample = 0
        self.downsamplefactor = 1
        self.downsamplezoom = 1
        self.downsamplemerging = 1  # of the last board told (all boards agree unless single- and two-channel boards are mixed)
        self.downsamplemerging_board = [1] * num_boards  # per board: single- and two-channel boards merge differently at some downsample settings
        self.doresamp = [0] * (num_boards * num_chan_per_board)  # Per-channel resamp
        self.saved_doresamp = [4] * (num_boards * num_chan_per_board)  # Per-channel saved resamp value
        self.resamp_overridden = [False] * (num_boards * num_chan_per_board)  # Per-channel flag: has user manually set resamp?
        self.xy_mode = False
        self.skip_next_event = False
        self.fitwidthfraction = 0.2
        self.line_width = 2  # Default line width for plots
        self.yscale = 3.3 / 2.03 * 10 * 5 / 8 / pow(2, 12) / 16
        self.nsunits = 1
        self.units = "ns"
        self.min_y, self.max_y = -5, 5
        self.min_x, self.max_x = 0, 4 * 10 * self.expect_samples / self.samplerate

        # Internal processing variables
        self.sample_triggered = [0] * self.num_board
        self.triggerphase = [0] * self.num_board
        self.downsamplemergingcounter = [0] * self.num_board
        self.distcorr = [None] * self.num_board  # trigger stabilizer: each board's shift in time this event (or None)
        self.totdistcorr = [0] * self.num_board  # and the shift on its time axis (see DataProcessor._apply_board_stabilizer)
        self.extra_trig_correction = 0.0  # the extra trigger stabilizer's shift of the drawn traces (see PlotManager.update_plots)
        self.distcorrtol = 3.0
        self.distcorrsamp = 30
        self.noextboard = -1
        self.lvdstrigdelay = [0] * self.num_board

        # LVDS calibration state tracking
        self.lvds_calibration_active = False  # Whether calibration is currently running
        self.lvds_calibration_boards = []  # List of board indices to calibrate
        self.lvds_calibration_current_idx = 0  # Index into lvds_calibration_boards list
        self.lvds_calibration_cycles = 0  # Number of acquisition cycles for current board
        self.lvds_calibration_max_cycles = 50  # Maximum cycles to wait for stable measurement
        self.lvds_calibration_results = []  # Accumulated results for completed boards
        # Saved calibrations per trigger-source board: {trigger_board: {board: delay, ...}}, the delays as if every
        # board's samples were at step 0 (HardwareController._apply_lvds_delays adds where they are, see lvds_sync)
        self.lvds_calibration_sets = {}
        self.lvds_calibration_trigger_board = None  # the trigger board of the calibration running
        # the LVDS trigger delay of each hop, from a board to its neighbour, in units of 2.5 ns: {(near, far): delay}
        # (see lvds_sync; a board's delay is the sum over the hops from the trigger board to it)
        self.lvds_hops = {}
        # whether each board catches the trigger from the board before (index 0) and from the board after (index 1) on
        # the falling edge of its clock, as the LVDS delay calibration decided (firmware 33 and later, see lvds_sync)
        self.lvds_falling = [[False, False] for _ in range(self.num_board)]
        # the net phase steps on all of a board's clocks (pllmain), that undo the steps of the board before's c1, which
        # its PLL runs off (see HardwareController.do_phase)
        self.clock_compensation = [0] * self.num_board

        # PLL reset and phase variables
        self.plljustreset = [-10] * self.num_board
        self.plljustresetdir = [0] * self.num_board
        self.phasenbad = [[0] * 12] * self.num_board
        self.phasecs = [[([0] * 5) for _ in range(4)] for _ in range(self.num_board)]
        self.extraphasefortad = [0] * self.num_board

        # Calibration variables
        self.triggerautocalibration = [False] * self.num_board
        self.extrigboardstdcorrection = [1] * self.num_board
        self.extrigboardmeancorrection = [0] * self.num_board
        self.trig_stabilizer_enabled = True
        self.extra_trig_stabilizer_enabled = True
        self.pulse_stabilizer_enabled = [False] * self.num_board  # Per-board pulse stabilizer

        # Frequency response correction (FIR filter)
        self.fir_correction_enabled = False  # Whether to apply FIR correction
        self.fir_coefficients = None  # 64-tap FIR filter coefficients for non-oversampling (numpy array)
        self.fir_calibration_samplerate = None  # Sample rate at which calibration was performed
        self.fir_freq_response = None  # Measured H(f) for display (dict: {'freqs': array, 'magnitude': array, 'phase': array})

        # FIR coefficients for oversampling mode (board-specific)
        # When oversampling, boards N and N+1 form a pair and need separate calibrations
        self.fir_coefficients_oversample = [None, None]  # [board_N, board_N+1]
        self.fir_calibration_samplerate_oversample = [None, None]
        self.fir_freq_response_oversample = [None, None]

        # FIR coefficients for interleaved oversampling mode
        # When both oversampling and interleaving are enabled, the interleaved data at 6.4 GHz needs its own calibration
        self.fir_coefficients_interleaved = None  # Interleaved waveform at 2x sample rate
        self.fir_calibration_samplerate_interleaved = None
        self.fir_freq_response_interleaved = None

        # FIR coefficients for two-channel mode
        # When two-channel mode is enabled, sample rate is halved (1.6 GHz instead of 3.2 GHz)
        self.fir_coefficients_twochannel = None  # Two-channel mode at 1.6 GHz per channel
        self.fir_calibration_samplerate_twochannel = None
        self.fir_freq_response_twochannel = None

        # Savitzky-Golay polynomial filtering
        self.polynomial_filtering_enabled = False  # Whether to apply Savitzky-Golay filter
        self.savgol_window_length = 15  # Window length (must be odd, >= 3)
        self.savgol_polyorder = 3  # Polynomial order (must be < window_length)
        self.polynomial_filtering_saved_doresamp = None  # Saved doresamp values before enabling filter
        self.polynomial_filtering_saved_resamp_overridden = None  # Saved resamp_overridden flags before enabling filter

        # Resampling method
        self.polyphase_upsampling_enabled = True  # Use polyphase (less ringing) vs FFT-based resampling

        # Performance metrics
        self.nevents = 0
        self.oldnevents = 0
        self.tinterval = 100.
        self.oldtime = 0
        self.lastrate = 0
        self.lastsize = 0

        # FFT display state dictionary, mapping channel name to boolean
        self.fft_enabled = {} # e.g., {"CH1": False, "CH2": True, ...}

    @property
    def activexychannel(self):
        return self.activeboard * self.num_chan_per_board + self.selectedchannel

    @activexychannel.setter
    def activexychannel(self, value):
        """Set the active channel by decomposing into board and channel."""
        self.activeboard = value // self.num_chan_per_board
        self.selectedchannel = value % self.num_chan_per_board
