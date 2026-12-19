# data_processor.py

import functools
import numpy as np
import struct
import warnings
import math
from scipy.signal import butter, filtfilt, find_peaks
from scipy.optimize import curve_fit, minimize_scalar


# #############################################################################
# Data Processing Helper Functions (Moved from utils.py)
# #############################################################################

def fit_rise(x: np.ndarray, top: float, left: float, slope: float, bot: float) -> np.ndarray:
    """A clipped linear ramp function for fitting rising/falling edges."""
    val = slope * (x - left) + bot
    in_bottom = (x <= left)
    val[in_bottom] = bot
    if slope != 0:
        right = left + (top - bot) / slope
        in_top = (x >= right)
        val[in_top] = top
    return val


def level_crossings(y, level, hyst, rising=True):
    """Returns the (fractional) sample positions where y crosses `level` going up (or down, if not rising), with
    hysteresis, like a Schmitt trigger: a crossing counts only once y has gone from below level-hyst to above
    level+hyst, so noise that wanders back and forth across `level` on a slow edge makes one crossing, not many.
    Each crossing is placed midway between the first and the last time y passes `level` on its way through the band
    (interpolating linearly between samples). Non-finite samples count as inside the band."""
    y = np.asarray(y, dtype=float)
    if not rising:
        y, level = -y, -level
    hyst = abs(hyst)
    if len(y) < 2 or not np.isfinite(level) or not np.isfinite(hyst):
        return np.empty(0)
    with np.errstate(invalid='ignore'):
        state = np.zeros(len(y), dtype=np.int8)  # -1 below the band, +1 above it, 0 inside
        state[y < level - hyst] = -1
        state[y > level + hyst] = 1
        up = np.flatnonzero((y[:-1] <= level) & (y[1:] > level))  # each sample after which y passes `level` going up
    outside = np.flatnonzero(state)
    if outside.size < 2 or up.size == 0:
        return np.empty(0)
    s = state[outside]
    k = np.flatnonzero((s[:-1] == -1) & (s[1:] == 1))
    lo, hi = outside[k], outside[k + 1]  # last sample below the band, first one above it
    first = np.searchsorted(up, lo, side='left')
    last = np.searchsorted(up, hi, side='left') - 1
    ok = (first <= last) & (first < up.size) & (last >= 0)  # y can only miss `level` in between by being NaN there
    first, last = up[first[ok]], up[last[ok]]

    def interpolate(j):
        return j + (level - y[j]) / (y[j + 1] - y[j])

    return 0.5 * (interpolate(first) + interpolate(last))


def crossing_hysteresis(y, level, minimum=0.0):
    """Half-width of a hysteresis band around `level` for counting y's crossings of it (see level_crossings): at least
    `minimum`, 5% of y's swing and 4 sigma of its noise (estimated from the second differences, which a smooth signal
    hardly has), but at most half the distance from `level` to y's extremes. 0 if y doesn't go to both sides of it."""
    y = np.asarray(y, dtype=float)
    finite = y[np.isfinite(y)]
    if finite.size < 3:
        return 0.0
    y_min, y_max = np.min(finite), np.max(finite)
    noise = np.median(np.abs(np.diff(finite, 2))) / 0.6745 / np.sqrt(6)
    hyst = max(minimum, 0.05 * (y_max - y_min), 4 * noise)
    hyst = min(hyst, 0.5 * min(y_max - level, level - y_min))
    return float(hyst) if hyst > 0 else 0.0


def _crossing_period(y, samples_per_period):
    """Refines a period estimate (in samples) from the signal's own level crossings: smooths y a little, then fits a
    line to the times of the successive crossings of its mid level (with hysteresis), separately for the rising and the
    falling ones. Returns the period in samples, or None if there aren't two crossings in the same direction, or if their
    spacing is irregular (noise, or a waveform that crosses its mid level more than twice a period)."""
    # Averaging blocks of samples (64 a period: less work for long records), then a moving average over a 16th of a
    # period, lowers the noise; it delays all the crossings alike
    width = max(1, int(samples_per_period / 64))
    if width > 1:
        y = y[:len(y) // width * width].reshape(-1, width).mean(axis=1)
    smooth = int(samples_per_period / width / 16)
    if smooth > 1:
        csum = np.concatenate(([0.0], np.cumsum(y)))
        y = (csum[smooth:] - csum[:-smooth]) / smooth
    lo, hi = np.min(y), np.max(y)
    if not hi > lo:
        return None
    mid, hyst = (lo + hi) / 2, 0.15 * (hi - lo)
    slopes, weights = [], []
    for rising in (True, False):
        t = level_crossings(y, mid, hyst, rising)
        if len(t) < 2:
            continue
        gaps = np.diff(t)
        median_gap = np.median(gaps)
        if np.any(np.abs(gaps - median_gap) > 0.25 * median_gap):
            return None  # a missed or extra crossing
        n = np.arange(len(t))
        slopes.append(np.polyfit(n, t, 1)[0])
        weights.append(len(t) * (len(t) ** 2 - 1))  # the fitted slope's variance goes as 1/(n(n^2-1))
    if not slopes:
        return None
    return float(np.average(slopes, weights=weights)) * width


def _sine_fit_period(y, samples_per_period):
    """For a record of only a period or two: the period (in samples) of the sine, plus offset, that fits y best (least
    squares), searched for from half to twice samples_per_period. None if y isn't close to a sine (the fit leaves more
    than 10% of its variance), as then the fit's frequency needn't be the waveform's."""
    width = max(1, len(y) // 512)  # (averaging blocks of samples keeps this quick)
    if width > 1:
        y = y[:len(y) // width * width].reshape(-1, width).mean(axis=1)
    t = np.arange(len(y)) - (len(y) - 1) / 2
    total = np.sum((y - np.mean(y)) ** 2)
    if not total > 0:
        return None

    def residual(log_period):
        omega = 2 * np.pi / np.exp(log_period)
        basis = np.column_stack((np.cos(omega * t), np.sin(omega * t), np.ones_like(t)))
        coefficients = np.linalg.lstsq(basis, y, rcond=None)[0]
        r = y - basis @ coefficients
        return float(np.dot(r, r))

    # A coarse scan first, as the residual can have more than one minimum over that range, then refine
    guess = np.log(samples_per_period / width)
    grid = guess + np.linspace(-np.log(2), np.log(2), 25)
    best = int(np.argmin([residual(g) for g in grid]))
    step = grid[1] - grid[0]
    result = minimize_scalar(residual, bounds=(grid[best] - step, grid[best] + step), method='bounded',
                             options={'xatol': 1e-7})
    if not result.success or result.fun > 0.1 * total:
        return None
    return float(np.exp(result.x)) * width


@functools.lru_cache(maxsize=8)
def _hann_window(n):
    window = np.hanning(n)  # (slow to compute for long records, and measured ones keep their length)
    window.flags.writeable = False
    return window


def find_fundamental_frequency_scipy(signal: np.ndarray, sampling_rate: float) -> float:
    """Finds the frequency (Hz) of the fundamental of a signal sampled at sampling_rate (Hz), or 0 if it can't.

    The FFT (Hann window, after removing the DC level) finds the fundamental, as the lowest-frequency peak that is at
    least a quarter of the highest one, and interpolates between the FFT bins around it. When the signal holds at least
    one whole period, the spacing of its level crossings refines that (the FFT alone is biased when there are only
    a few periods); with too few crossings for that, a sine fitted to the signal does, if it fits. The refined value is
    used only if it agrees with the FFT's to within a bin."""
    y = np.asarray(signal, dtype=float)
    n = len(y)
    if n < 4 or not sampling_rate > 0 or not np.all(np.isfinite(y)):
        return 0.0
    if np.ptp(y) <= 1e-12 * (1.0 + np.max(np.abs(y))):
        return 0.0  # flat

    window = _hann_window(n)
    y = y - np.dot(y, window) / np.sum(window)  # remove the DC level the window sees, so none leaks into the low bins
    mags = np.abs(np.fft.rfft(y * window))
    mags[0] = 0.0
    # (a zero past the last bin lets find_peaks count a peak there; it never counts bin 0)
    peaks, _ = find_peaks(np.append(mags, 0.0), height=np.max(mags) / 4)
    if peaks.size == 0:
        return 0.0
    k = int(peaks[0])
    # Interpolate the peak position between bins: for a Hann window, the ratio a of the larger neighbour to the peak
    # bin puts a pure tone (2a - 1)/(a + 1) bins from the peak bin, towards that neighbour
    left = mags[k - 1] if k >= 1 else 0.0
    right = mags[k + 1] if k + 1 < len(mags) else 0.0
    if right >= left:
        a = right / mags[k]
        delta = (2 * a - 1) / (a + 1)
    else:
        a = left / mags[k]
        delta = -(2 * a - 1) / (a + 1)
    bin_fft = k + float(np.clip(delta, -0.5, 0.5))
    if bin_fft <= 0:
        return 0.0
    freq = bin_fft * sampling_rate / n

    samples_per_period = n / bin_fft
    if 6 <= samples_per_period <= 2 * n:  # (with fewer samples per period, the FFT has plenty of periods to go on)
        period = _crossing_period(y, samples_per_period)
        if not period and bin_fft < 4:
            period = _sine_fit_period(y, samples_per_period)  # (when there aren't two crossings the same way)
        if period and abs(n / period - bin_fft) < 1.0:
            freq = sampling_rate / period
    return float(freq)


def format_freq(freq_hz: float, suffix="Hz", dostr=True):
    """Formats a frequency in Hz to a string with appropriate units."""
    if freq_hz is None or freq_hz < 1.0:
        if dostr: return f"{freq_hz:.2f} {suffix}"
        else: return freq_hz, "Hz"
    if freq_hz < 1000:
        if dostr: return f"{freq_hz:.3f} {suffix}"
        else: return freq_hz, "Hz"
    elif freq_hz < 1_000_000:
        if dostr: return f"{freq_hz / 1000:.3f} k{suffix}"
        else: return freq_hz / 1000, "kHz"
    elif freq_hz < 1_000_000_000:
        if dostr: return f"{freq_hz / 1_000_000:.3f} M{suffix}"
        else: return freq_hz / 1_000_000, "MHz"
    else:
        if dostr: return f"{freq_hz / 1_000_000_000:.3f} G{suffix}"
        else: return freq_hz / 1_000_000_000, "GHz"


def format_period(period_ns: float, suffix="s", dostr=True):
    """Formats a period in nanoseconds to a string with appropriate units (ns, us, ms, s)."""
    if abs(period_ns) is None:
        if dostr: return f"{period_ns:.2f} n{suffix}"
        else: return period_ns, "ns"
    if abs(period_ns) < 1000:  # Less than 1 us
        if dostr: return f"{period_ns:.3f} n{suffix}"
        else: return period_ns, "ns"
    elif abs(period_ns) < 1_000_000:  # Less than 1 ms
        if dostr: return f"{period_ns / 1000:.3f} u{suffix}"
        else: return period_ns / 1000, "us"
    elif abs(period_ns) < 1_000_000_000:  # Less than 1 s
        if dostr: return f"{period_ns / 1_000_000:.3f} m{suffix}"
        else: return period_ns / 1_000_000, "ms"
    else:
        if dostr: return f"{period_ns / 1_000_000_000:.3f} {suffix}"
        else: return period_ns / 1_000_000_000, "s"


def find_crossing_distance(y_data, y_threshold, x_ref, x0=0.0, dx=1.0, rising=True):
    """Calculates the horizontal distance from a reference x-position to the closest threshold crossing.

    Args:
        y_data: Signal data
        y_threshold: Threshold value to find crossings
        x_ref: Reference x position
        x0: Starting x position (default 0.0)
        dx: Sample spacing (default 1.0)
        rising: If True, find rising edge crossings (low to high). If False, find falling edge crossings (high to low).

    Returns:
        Distance from x_ref to the closest crossing, or None if no crossing found.
    """
    # Find all indices where the data crosses the threshold
    crossings = np.where(np.diff(np.sign(y_data - y_threshold)))[0]
    if crossings.size == 0:
        return None

    # Linearly interpolate to find the exact x-intersection for all crossings
    y1 = y_data[crossings]
    y2 = y_data[crossings + 1]
    x1 = x0 + crossings * dx

    # Filter crossings by direction
    delta_y = y2 - y1
    if rising:
        # Rising edge: y2 > y1 (delta_y > 0)
        valid_crossings = delta_y > 0
    else:
        # Falling edge: y2 < y1 (delta_y < 0)
        valid_crossings = delta_y < 0

    if not np.any(valid_crossings):
        return None

    fraction = (y_threshold - y1[valid_crossings]) / delta_y[valid_crossings]
    all_x_intersects = x1[valid_crossings] + fraction * dx

    # Find the intersection point that is closest to the reference x_ref
    closest_idx = np.argmin(np.abs(all_x_intersects - x_ref))
    closest_x_intersect = all_x_intersects[closest_idx]

    return closest_x_intersect - x_ref


def pulse_stabilizer_level(y_data, trigger_idx, delta):
    """
    The level the pulse stabilizer aligns on: halfway between the bottom and the top of the (rising) edge at
    trigger_idx. From there it looks forward for the top, until the data has come down by more than delta from it, and
    back for the bottom, until the data has gone up by more than delta from it, so that noise on the edge doesn't stop
    either search early.
    """
    edge_max = y_data[trigger_idx]
    for i in range(trigger_idx, len(y_data)):
        if y_data[i] > edge_max:
            edge_max = y_data[i]
        elif edge_max - y_data[i] > delta:
            break
    edge_min = y_data[trigger_idx]
    for i in range(trigger_idx, -1, -1):
        if y_data[i] < edge_min:
            edge_min = y_data[i]
        elif y_data[i] - edge_min > delta:
            break
    return (edge_min + edge_max) / 2.0


def trigger_threshold(state, board_idx):
    """
    The level at which the firmware fires this board's edge trigger, in the units of the traces: a rising edge above
    triggerlevel + triggerdelta, a falling edge below triggerlevel - triggerdelta. The firmware's thresholds are
    16 * (setting - 128) + 8 ADC counts for the setting triggerlevel + 1 +- triggerdelta (thresh_from_setting in
    command_processor.v), and the traces hold ADC counts * 16 * yscale.
    """
    delta = state.triggerdelta[board_idx]
    setting = state.triggerlevel + 1 + (-delta if state.fallingedge[board_idx] else delta)
    return (16 * (setting - 128) + 8) * 16 * state.yscale


def lvds_coarse_words(state, board_idx):
    """
    The whole RAM words by which HardwareController.send_trigger_info moves an externally triggered board's trigger
    position, to make up for the delay of the trigger reaching it over LVDS (lvdstrigdelay, in units of 8 samples at
    the full rate, 2.5 ns). A word is a clock of samples, 40 samples at the full rate (times the downsample factor),
    in either channel mode: in two-channel mode it holds 20 samples of each channel. The software makes up the rest
    of the delay (DataProcessor._calculate_downsample_offset).
    """
    return int(8 * state.lvdstrigdelay[board_idx] / 40 / state.downsamplefactor)


def readout_lengths(state, tot, coarse):
    """
    The numbers that place a board's event in its RAM (1024 words, written in a circle), in RAM words:
    (preoffset, prelength, postlength).
    - The firmware fires a trigger tot words (the time over threshold) after the edge crossed, and takes the trigger
      to be where it crossed: tot words back. (A forced capture, and an externally triggered board, which gets the
      triggering board's tot, also step tot words back from where they fire.)
    - The readout starts preoffset words before the trigger: the trigger position, triggershift, and for an externally
      triggered board the coarse words that make up for the LVDS trigger's delay (lvds_coarse_words).
    - After it is armed, the board writes prelength words before it takes a trigger, and after it fires, postlength
      words before it stops.
    So prelength and postlength count tot and coarse too, else a trigger that comes right away (a forced capture, as
    in the LVDS phase calibration, or an external one) is read out with words left from the event before at its
    start, and at full depth the end of the event overwrites its start.
    The board writes the tot words after the trigger whatever postlength is (it only fires after them), so an event
    fits in the RAM only if preoffset + tot <= RAM_WORDS_USABLE (see readout_fits).
    """
    preoffset = state.triggerpos + state.triggershift + coarse
    prelength = max(0, state.triggerpos + 5 + tot + coarse)
    postlength = max(0, state.expect_samples + state.expect_samples_extra - state.triggerpos + 1 - tot - coarse)
    return preoffset, prelength, postlength


# The RAM's 1024 words, less the 3 the board writes after the time over threshold before it has fired
RAM_WORDS_USABLE = 1021

# How much later (in samples at the full rate, 312.5 ps) a two-channel board's samples, of either channel, are than the
# single-channel ones it would have in their place. Measured on two boards, each in two-channel mode triggered by the
# other one in single-channel mode, the other way round, and both in two-channel mode: 1.13 on a v1.24 board, 0.87 on a
# v1.10 one, the means over 600 events. (Not the medians: a two-channel board's edge is too fast for its 1.6 GS/s, so
# interpolating between the two samples around it puts its crossing near their middle wherever it was between them;
# with a single-channel trigger board, the medians differ by 0.3 ns with the trigger's bus, whose odd or even says
# which half of that gap the edge was in. The mean over events, with the edge anywhere, is not affected.)
TWO_CHANNEL_DELAY = 1.0


def readout_fits(preoffset, tot):
    """Whether an event with this readout offset and time over threshold fits in the board's RAM (see
    readout_lengths): if not, the start of the event is overwritten by its end."""
    return preoffset + tot <= RAM_WORDS_USABLE


def interleaving_doubles_rate(state, board_idx):
    """
    Whether board_idx's oversampling pair is drawn interleaved at twice the sample rate. Only at the full rate: the
    second board samples half a full-rate sample after the first, so when downsampling its samples are not half a
    stored sample after the first board's, and the pair is drawn as the average of its two boards instead, at the
    first board's rate (see PlotManager.update_plots).
    """
    return bool(state.dointerleaved[board_idx]) and state.downsamplefactor == 1


# #############################################################################
# DataProcessor Class
# #############################################################################

class DataProcessor:
    """Handles processing of raw data from the hardware."""

    def __init__(self, state):
        self.state = state
        self.nsubsamples = 50  # 10*4 (clks) + 8 (strs) + 2 (beef)
        self.lastclk = -1
        # per externally triggered board: the part of a sample by which it is drawn later than moving its samples by
        # whole places puts it (_calculate_downsample_offset), which _apply_board_stabilizer moves its time axis by
        self.place_fraction = {}
        # per self-triggering board: how much further back (in samples at the full rate) rounding its trigger position
        # to a whole sample placed it; the boards it triggers are placed back by as much, so that the shift its trigger
        # stabilizer gives them all takes it out of each
        self.trigger_rest = {}

    def process_board_data(self, data, board_idx, xy_data_array):
        """
        Processes raw byte data for a single board, unpacking, scaling,
        filtering, and stabilizing it.
        """
        state = self.state

        # Use trigger reference from non-externally triggered board if needed
        if state.doexttrig[board_idx] and state.noextboard != -1:
            board_to_use = state.noextboard
            state.sample_triggered[board_idx] = state.sample_triggered[board_to_use]
            state.triggerphase[board_idx] = state.triggerphase[board_to_use]

        sample_triggered = state.sample_triggered[board_idx]
        triggerphase = state.triggerphase[board_idx]

        # Unpack raw 16-bit integers and scale to plotting units
        unpackedsamples = struct.unpack('<' + 'h' * (len(data) // 2), data)
        npunpackedsamples = np.array(unpackedsamples, dtype='float') * state.yscale

        # If this board is the secondary in an oversampling pair (e.g., board 1, 3, etc.),
        # apply the correction factors calculated from its primary partner (e.g., board 0, 2).
        if state.dooversample[board_idx] and board_idx % 2 == 1:
            primary_board_idx = board_idx - 1
            # Additive mean correction
            npunpackedsamples += state.extrigboardmeancorrection[primary_board_idx]
            # Multiplicative RMS (standard deviation) correction
            npunpackedsamples *= state.extrigboardstdcorrection[primary_board_idx]

        # Calculate the total sample offset based on trigger position and hardware delays
        downsampleoffset = self._calculate_downsample_offset(sample_triggered, triggerphase, board_idx)

        # Map the sequential ADC samples into the correct time-ordered array slots
        datasize = xy_data_array[board_idx * 2][1].size
        nbadclkA, nbadclkB, nbadclkC, nbadclkD, nbadstr = 0, 0, 0, 0, 0
        for s in range(0, state.expect_samples + state.expect_samples_extra):

            # Check clock and strobe validity
            vals = unpackedsamples[s * self.nsubsamples + 40: s * self.nsubsamples + 50]
            if vals[9] != -16657:
                print("Error: Beef marker not found!")
                raise RuntimeError(f"Data corrupted. No BEEF.")
            if vals[8] != 0 or (self.lastclk != 341 and self.lastclk != 682):
                for n in range(0, 8):
                    val = vals[n]
                    if n < 4:
                        if val != 341 and val != 682:  # Expected clock patterns
                            if n == 0: nbadclkA += 1
                            if n == 1: nbadclkB += 1
                            if n == 2: nbadclkC += 1
                            if n == 3: nbadclkD += 1
                        self.lastclk = val
                    elif val not in {0, 1, 2, 4, 8, 16, 32, 64, 128, 256, 512}:  # Strobe should be one-hot
                        nbadstr += 1

            # CORRECTED: Use the per-board state to decide how to unpack data
            if state.dotwochannel[board_idx]:
                samp, nsamp, nstart = s * 20 - downsampleoffset, 20, 0
                if samp < 0: nsamp, nstart, samp = 20 + samp, -samp, 0
                if samp + nsamp >= datasize: nsamp = datasize - samp
                if 0 < nsamp <= 20:
                    c1_idx, c2_idx = board_idx * 2, board_idx * 2 + 1
                    xy_data_array[c1_idx][1][samp:samp + nsamp] = npunpackedsamples[s*self.nsubsamples+20+nstart: s*self.nsubsamples+20+nstart+nsamp]
                    xy_data_array[c2_idx][1][samp:samp + nsamp] = npunpackedsamples[s*self.nsubsamples+nstart: s*self.nsubsamples+nstart+nsamp]
            else:
                # Note: The data array is always allocated for 40 samples for simplicity.
                # For single-channel boards, we only fill the first channel's array.
                samp, nsamp, nstart = s * 40 - downsampleoffset, 40, 0
                if samp < 0: nsamp, nstart, samp = 40 + samp, -samp, 0
                if samp + nsamp >= datasize: nsamp = datasize - samp
                if 0 < nsamp <= 40:
                    c_idx = board_idx * 2
                    xy_data_array[c_idx][1][samp:samp + nsamp] = npunpackedsamples[s*self.nsubsamples+nstart: s*self.nsubsamples+nstart+nsamp]

        # Apply post-processing steps
        self._apply_lpf(board_idx, xy_data_array)
        self._apply_board_stabilizer(board_idx, xy_data_array)

        return nbadclkA, nbadclkB, nbadclkC, nbadclkD, nbadstr

    @staticmethod
    def pattern_errors(data):
        """
        While the ADC sends its test pattern (during the LVDS phase calibration), the data repeat every 4 RAM
        addresses, so a sample word that differs from the one 4 addresses later was received with bit errors.
        Returns the number of such words in an event's raw data (50 16-bit words per address, 40 of them samples).
        """
        words = np.frombuffer(data, dtype='<i2')
        n = len(words) // 50
        if n <= 4: return 0
        samples = words[:n * 50].reshape(n, 50)[:, :40]
        return int(np.count_nonzero(samples[:-4] != samples[4:]))

    def _calculate_downsample_offset(self, sample_triggered, triggerphase, board_idx):
        """
        Calculates how many places to shift this event's samples back by, so that the sample that triggered lands at the
        same place in every event.
        The firmware says where the trigger came: sample_triggered is the time slot (0-19) in a window of two clocks, of
        10 slots each, triggerphase the LVDS bus (0-3) within the slot, and downsamplemergingcounter which clock of a
        downsample merging group it was (with downsample > 0, which group of 2^downsample clocks). A slot holds 4
        samples, or 2 of each channel in two-channel mode (buses 0 and 2 are one channel, 1 and 3 the other).
        The trigger time is worked out in samples of the channel at the full rate, converted to samples as stored by
        dividing by the downsample factor, and only then rounded: rounding first, or adding the bus in samples as
        stored, made the trace jump by up to 5 samples from event to event when downsampling.
        A board triggered by another one has the trigger board's sample_triggered and triggerphase (see
        process_board_data), which are in the trigger board's channel mode; and a two-channel board's samples, of either
        channel, are TWO_CHANNEL_DELAY later than the single-channel ones it would have in their place. It is placed
        where the trigger board was, in time, the trigger board's own rounding included (the trigger stabilizer takes
        it out of both), less its trigger time offset (toff, in samples at the full rate) and the part of its LVDS
        trigger delay (8 samples at the full rate per unit) that the firmware's whole words leave (lvds_coarse_words;
        the firmware moves whole words in both channel modes). Its samples move by whole places, and its time axis by
        the rest, a part of a sample (place_fraction, see _apply_board_stabilizer): so it is in place to a part of a
        sample, also when it is in the other channel mode (with a single-channel trigger board, the trigger can be half
        way between two of a two-channel board's samples: it was a sample off in every other event) and when its LVDS
        delay moves a little. The second board of an oversampling pair takes its LVDS delay to whole samples at the
        full rate, as the oversampling calibration measured it: at the full rate it then has no part of a sample left,
        and its samples interleave with the first board's as they are. When downsampling it has one, as any other
        board (it was placed to whole samples as stored, so up to half of one off: the pair's average, drawn then, was
        smeared).
        """
        state = self.state
        two = state.dotwochannel[board_idx]
        per_slot = 2 if two else 4  # samples of the channel in a time slot
        per_clock = 10 * per_slot
        merging = state.downsamplemerging_board[board_idx]  # this board's (single- and two-channel boards can differ)
        clock = (state.downsamplemergingcounter[board_idx] - 1) % merging
        # the trigger's time in the window, in samples at the full rate (of a single-channel board), from the trigger
        # board's channel mode; and in samples of this board's channel(s), at the full rate
        source = state.noextboard if state.doexttrig[board_idx] and state.noextboard != -1 else board_idx
        if state.dotwochannel[source]:
            at = 4 * sample_triggered + 2 * (triggerphase // 2) + TWO_CHANNEL_DELAY
        else:
            at = 4 * sample_triggered + triggerphase
        in_window = (at - TWO_CHANNEL_DELAY) / 2 if two else at
        stored = per_clock * clock / merging + in_window / state.downsamplefactor
        scale = (2 if two else 1) * state.downsamplefactor  # samples at the full rate per sample as stored
        self.place_fraction[board_idx] = 0.0
        if not state.doexttrig[board_idx]:
            whole = math.floor(stored + 0.5)
            self.trigger_rest[board_idx] = (whole - stored) * scale  # (how much further back, at the full rate)
            return int(whole + per_clock * state.triggershift)

        lvds_rest = (8 * state.lvdstrigdelay[board_idx]
                     - 40 * state.downsamplefactor * lvds_coarse_words(state, board_idx))
        if state.dooversample[board_idx]: lvds_rest = int(lvds_rest)  # (as the oversampling calibration has it)
        ext = (state.toff[board_idx] + lvds_rest) / scale  # (in samples as stored)
        target = stored - ext
        trigger_board = state.noextboard
        if trigger_board != -1 and trigger_board != board_idx:
            target += self.trigger_rest.get(trigger_board, 0.0) / scale
        whole = math.floor(target + 0.5)
        self.place_fraction[board_idx] = whole - target  # (drawn later by this, in samples as stored)
        return int(whole + per_clock * state.triggershift)

    def _apply_lpf(self, board_idx, xy_data_array):
        """Applies a digital low-pass filter if configured."""
        state = self.state
        sr = state.samplerate / (2 if state.dotwochannel[board_idx] else 1) / state.downsamplefactor
        nyquist = 0.5 * sr * 1e9

        c1_idx = board_idx * 2
        if state.lpf[c1_idx]:
            normal_cutoff = min(state.lpf[c1_idx] * 1e6 / nyquist, 0.99)
            fb, fa = butter(5, normal_cutoff, btype='low', analog=False)
            xy_data_array[c1_idx][1] = filtfilt(fb, fa, xy_data_array[c1_idx][1])

        if state.dotwochannel[board_idx]:
            c2_idx = c1_idx + 1
            if state.lpf[c2_idx]:
                normal_cutoff = min(state.lpf[c2_idx] * 1e6 / nyquist, 0.99)
                fb, fa = butter(5, normal_cutoff, btype='low', analog=False)
                xy_data_array[c2_idx][1] = filtfilt(fb, fa, xy_data_array[c2_idx][1])

    def _apply_board_stabilizer(self, board_idx, xy_data_array):
        """
        Board-level trigger stabilizer: shifts this board's time axis so that the trigger edge crosses the trigger
        threshold at the trigger line, where the firmware's trigger position alone puts it only to within a sample. A
        self-triggering board finds the crossing nearest the line in its trigger channel; a board triggered by another
        board takes that board's shift for this event (boards are processed self-triggering board first).
        The shift is worked out afresh for every event, from the plain time axis: an event without a crossing near the
        line, e.g. one the Auto mode forced, is drawn unshifted, not with the last event's shift.
        An externally triggered board's axis also moves by the part of a sample that moving its samples by whole places
        leaves (see _calculate_downsample_offset), stabilizer or not.
          s.totdistcorr[b]: the shift on board b's time axis now, in the axis' units (a two-channel board's axis is
                            drawn doubled, so there it is half the shift in time)
          s.distcorr[b]:    the stabilizer's shift in time this event (in the display's time units), or None
        """
        s = self.state
        nchan = s.num_chan_per_board

        # Undo the last event's shift
        if s.totdistcorr[board_idx]:
            for i in range(nchan):
                xy_data_array[board_idx * nchan + i][0] += s.totdistcorr[board_idx]
            s.totdistcorr[board_idx] = 0
        s.distcorr[board_idx] = None
        # (later by the part of a sample: back by minus that, in the axis' units, a sample's place per sample)
        lvds_shift = -self.place_fraction.get(board_idx, 0.0) * s.downsamplefactor / s.nsunits / s.samplerate
        if not s.trig_stabilizer_enabled:
            self._shift_board_axis(board_idx, xy_data_array, lvds_shift)
            return
        axis_scale = 2 if s.dotwochannel[board_idx] else 1  # time per unit of this board's axis, in display units

        # Calculate vline_time - the position in the raw data where we expect the trigger crossing.
        # In two-channel mode, each hardware sample produces 20 array elements (not 40).
        samples_per_trigger = 2 * 10 if s.dotwochannel[board_idx] else 4 * 10
        vline_time = samples_per_trigger * (s.triggerpos + 1.0) * (s.downsamplefactor / s.nsunits / s.samplerate)

        shift = None  # in time (display units)
        if s.doexttrig[board_idx]:
            if s.noextboard != -1 and s.noextboard != board_idx: shift = s.distcorr[s.noextboard]
        else:
            triggering_chan_idx = board_idx * s.num_chan_per_board + s.triggerchan[board_idx]
            thed = xy_data_array[triggering_chan_idx]

            fitwidth = (s.max_x - s.min_x)
            xc = thed[0][(thed[0] > vline_time - fitwidth) & (thed[0] < vline_time + fitwidth)]
            if xc.size > 2:
                fitwidth *= s.distcorrsamp / xc.size
                if s.dotwochannel[board_idx]: fitwidth /= 2 # the samples are spaced out twice as much, so to use the same time interval we use half the samples
                xc = thed[0][(thed[0] > vline_time - fitwidth) & (thed[0] < vline_time + fitwidth)]
                yc = thed[1][(thed[0] > vline_time - fitwidth) & (thed[0] < vline_time + fitwidth)]

                # For falling edges, invert both the signal and the threshold
                threshold_to_use = trigger_threshold(s, board_idx)
                if s.fallingedge[board_idx]:
                    yc = -yc
                    threshold_to_use = -threshold_to_use

                if xc.size > 1:
                    distcorrtemp = find_crossing_distance(yc, threshold_to_use, vline_time, xc[0], xc[1] - xc[0])
                    # at most distcorrtol * downsamplefactor ns (in this board's axis units)
                    if distcorrtemp is not None and abs(distcorrtemp) < s.distcorrtol * s.downsamplefactor / s.nsunits:
                        shift = distcorrtemp * axis_scale

        if shift is not None:
            s.distcorr[board_idx] = shift
        self._shift_board_axis(board_idx, xy_data_array, (shift / axis_scale if shift is not None else 0) + lvds_shift)

    def _shift_board_axis(self, board_idx, xy_data_array, shift):
        """Moves a board's time axis back by shift (in the axis' units) from the plain one, as s.totdistcorr says."""
        s = self.state
        s.totdistcorr[board_idx] = shift
        if shift:
            for i in range(s.num_chan_per_board):
                xy_data_array[board_idx * s.num_chan_per_board + i][0] -= shift

    @staticmethod
    def _calculate_duty_cycle(y_data, threshold):
        """The percentage of the time y_data is above threshold, over its whole periods: from its first crossing of
        threshold going up to its last one (or, with fewer than two of those, going down), the crossings counted with
        hysteresis (see level_crossings). (Counting the samples above threshold in the whole record would also count
        the part of a period at its end, which may be mostly high or mostly low.) With no whole period, the fraction of
        the samples above threshold."""
        y = np.asarray(y_data, dtype=float)
        if y.size == 0:
            return 0.0
        hyst = crossing_hysteresis(y, threshold)
        if hyst > 0:
            up = level_crossings(y, threshold, hyst, rising=True)
            down = level_crossings(y, threshold, hyst, rising=False)
            for ends in (up, down):
                if len(ends) < 2:
                    continue
                first, last = ends[0], ends[-1]
                high = 0.0  # from each crossing going up to the next one going down, between the first and last ends
                for r in up[(up >= first) & (up < last)]:
                    later = down[down > r]
                    high += min(later[0] if later.size else last, last) - r
                return float(100 * high / (last - first))
        return float(100 * np.sum(y > threshold) / y.size)

    def _calculate_pulse_width(self, x_data, y_data, vline, threshold):
        """Calculate the width of the pulse nearest to the trigger point (vline): the time from the threshold crossing
        nearest it to the next one (or the previous one, if there is no next one). The crossings are counted with
        hysteresis (see level_crossings), so noise on an edge doesn't make a short pulse.

        Args:
            x_data: Time data
            y_data: Signal data
            vline: Trigger position (time)
            threshold: Signal threshold (typically 50% between min and max)

        Returns:
            Pulse width in x units, or 0 if no pulse found
        """
        y_data = np.asarray(y_data, dtype=float)
        x_data = np.asarray(x_data, dtype=float)
        if len(y_data) < 2 or len(x_data) != len(y_data):
            return 0.0

        hyst = crossing_hysteresis(y_data, threshold)
        if not hyst > 0:
            return 0.0
        # (with hysteresis, rising and falling crossings alternate)
        crossings = np.sort(np.concatenate((level_crossings(y_data, threshold, hyst, rising=True),
                                            level_crossings(y_data, threshold, hyst, rising=False))))
        if len(crossings) < 2:
            # Need at least 2 crossings for a pulse
            return 0.0
        times = np.interp(crossings, np.arange(len(x_data)), x_data)

        # The crossing closest to vline, and the next (else the previous) one, which goes the other way
        nearest = int(np.argmin(np.abs(times - vline)))
        other = nearest + 1 if nearest + 1 < len(times) else nearest - 1
        return float(abs(times[other] - times[nearest]))

    def _calculate_period_trig_crossings(self, x_data, y_data, channel_index):
        """Calculate the period (in x units) as the average time between the crossings of the trigger threshold in the
        trigger's direction. Like the trigger, a crossing counts only after the signal has been back past a hysteresis
        band around the threshold, so noise on a slow edge doesn't add crossings."""
        y_data = np.asarray(y_data, dtype=float)
        x_data = np.asarray(x_data, dtype=float)
        if len(y_data) < 2 or len(x_data) != len(y_data):
            return 0.0

        state = self.state
        board_idx = channel_index // state.num_chan_per_board

        # Get trigger threshold in y_data units (same formula as _apply_board_stabilizer)
        level_step = state.yscale * 256  # one step of the trigger level, in divisions
        hline_pos = (state.triggerlevel - 127) * level_step
        hline_threshold = hline_pos + state.triggerdelta[board_idx] * level_step

        # Hysteresis: at least the trigger's own (it arms delta steps on the other side of the level)
        hyst = crossing_hysteresis(y_data, hline_threshold, state.triggerdelta[board_idx] * level_step)
        if not hyst > 0:
            return 0.0  # the signal doesn't cross the threshold

        crossings = level_crossings(y_data, hline_threshold, hyst, rising=not state.fallingedge[board_idx])
        if len(crossings) < 2:
            return 0.0

        # Average time between consecutive same-direction crossings = period
        crossing_x = np.interp(crossings, np.arange(len(x_data)), x_data)
        return float((crossing_x[-1] - crossing_x[0]) / (len(crossing_x) - 1))

    def calculate_fft(self, y_data, board_idx):
        """Calculates the FFT for a given channel's y-data."""
        n = len(y_data)
        if n < 2: return np.array([]), np.array([])
        k = np.arange(n)

        uspersample = self.state.downsamplefactor / self.state.samplerate / 1000.
        if interleaving_doubles_rate(self.state, board_idx):
            uspersample /= 2
        elif self.state.dotwochannel[board_idx]:
            uspersample *= 2

        # Apply Hann window to reduce spectral leakage from edge discontinuities
        window = np.hanning(n)
        windowed_data = y_data * window

        # Scale to the peak amplitude of each sine component, in the units of y_data (divisions): x2 to make up for the
        # Hann window's average of 0.5, and x2 because only the positive frequencies are kept (a sine's amplitude is
        # split equally between +f and -f)
        window_correction = 2.0
        one_sided = 2.0

        freq = (k / uspersample)[list(range(n // 2))] / n
        Y = np.fft.fft(windowed_data)[list(range(n // 2))] / n * window_correction * one_sided
        Y[0] = 1e-3  # Suppress DC for plotting

        return freq, abs(Y)

    def calculate_measurements(self, x_data, y_data, vline, do_risetime_calc=False, use_edge_fit=True, channel_index=None,
                               needs_freq=True, edge_from_data=False, voltage_scale=None):
        """Calculates all requested measurements and returns fit results if requested.

        Args:
            x_data: Time data
            y_data: Signal data
            vline: Trigger position
            do_risetime_calc: Whether to calculate rise time
            use_edge_fit: If True, use edge-based fitting (works for any signal).
                         If False, use piecewise fitting (works for square waves).
            channel_index: Index of the channel being measured (if None, uses activexychannel); for a math channel, the
                         channel it is calculated from. Its board's trigger edge and threshold are used (those of
                         the board that triggers it, if it's triggered by another board).
            needs_freq: Whether to calculate frequency (expensive FFT operation). Defaults to True for backward compatibility.
            edge_from_data: For a math channel: find the rise/fall time's edge where the signal crosses its own mid level
                         nearest the trigger point, rather than the trigger threshold, in whichever direction it goes.
                         The result is called "Risetime" or "Falltime" after the direction of the edge measured.
            voltage_scale: What to multiply y_data by for Mean, RMS, Max, Min and Vpp; by default 1000 times the
                         channel's V/div, for mV. (A math channel's scale depends on its inputs and operation.)
        """
        if len(y_data) < 2: return {}, None
        state = self.state

        # Use the specified channel_index, or fall back to activexychannel if not provided
        if channel_index is None:
            channel_index = state.activexychannel

        if voltage_scale is None:
            voltage_scale = 1000 * state.VperD[channel_index]
        board_index = channel_index // state.num_chan_per_board

        # Calculate min/max once to avoid redundant computation
        y_min = np.min(y_data)
        y_max = np.max(y_data)

        measurements = {
            "Mean": voltage_scale * np.mean(y_data),
            "RMS": voltage_scale * np.std(y_data),
            "Max": voltage_scale * y_max,
            "Min": voltage_scale * y_min,
            "Vpp": voltage_scale * (y_max - y_min)
        }

        # Only calculate frequency if needed (expensive FFT operation)
        if needs_freq:
            # The sample rate of the data as it is plotted, from its time axis: that takes in the board's mode, the
            # resampling, and for a math channel those of the channel it comes from
            sampling_rate = 0.0
            if len(x_data) == len(y_data):
                dx = (x_data[-1] - x_data[0]) / (len(x_data) - 1)
                if np.isfinite(dx) and dx > 0:
                    sampling_rate = 1e9 / (dx * state.nsunits)
            if not sampling_rate > 0:
                sampling_rate = (state.samplerate * 1e9) / state.downsamplefactor
                if state.dotwochannel[board_index]: sampling_rate /= 2
                # Account for interleaved mode - doubles the sample rate
                if interleaving_doubles_rate(state, board_index): sampling_rate *= 2
                # Account for resampling - if resampling is applied, it increases sample density and effective sampling rate
                if state.doresamp[channel_index] > 1: sampling_rate *= state.doresamp[channel_index]
            found_freq = find_fundamental_frequency_scipy(y_data, sampling_rate)
            measurements["Freq"] = found_freq
        else:
            measurements["Freq"] = 0.0

        # Calculate duty cycle (percentage of time signal is above 50% threshold)
        threshold = (y_min + y_max) / 2
        measurements["Duty cycle"] = self._calculate_duty_cycle(y_data, threshold)

        # Calculate pulse width (width of pulse nearest to trigger point)
        pulse_width = self._calculate_pulse_width(x_data, y_data, vline, threshold)
        measurements["Pulse width"] = pulse_width * state.nsunits  # Convert from display units to ns

        # Calculate period and frequency from trigger threshold crossings
        period_trig_xs = self._calculate_period_trig_crossings(x_data, y_data, channel_index)
        period_trig_xs_ns = period_trig_xs * state.nsunits  # Convert from display units to ns
        measurements["Period (trig xs)"] = period_trig_xs_ns
        measurements["Freq (trig xs)"] = 1e9 / period_trig_xs_ns if period_trig_xs_ns > 0 else 0.0

        # Initialize fit results to None
        fit_results = None

        if do_risetime_calc:
            if use_edge_fit:
                # New edge-based approach: find steep slope near trigger
                measurements, fit_results = self._calculate_risetime_edge(
                    x_data, y_data, vline, measurements, self.trigger_edge_board(board_index), edge_from_data
                )
            else:
                # Original piecewise approach for square waves
                measurements, fit_results = self._calculate_risetime_piecewise(
                    x_data, y_data, vline, measurements, self.trigger_edge_board(board_index), edge_from_data
                )

        return measurements, fit_results

    def trigger_edge_board(self, board_idx):
        """The board whose trigger edge (and threshold) timed board board_idx's events: the board itself, or the board
        that triggered it if it is triggered by another board."""
        s = self.state
        if s.doexttrig[board_idx] and 0 <= s.noextboard < s.num_board:
            return s.noextboard
        return board_idx

    @staticmethod
    def _set_risetime_nan(measurements, rising):
        time_label = "Risetime" if rising else "Falltime"
        measurements[time_label] = math.nan
        measurements[f"{time_label} error"] = math.nan
        return measurements, None

    @staticmethod
    def _find_steepest_edge(xc, yc, search_start, search_end, y_20_threshold, y_80_threshold, rising):
        """Returns the 20%-80% part (x, y) of the steepest rising (or falling) edge that overlaps the search region,
        or None if there is none."""
        # Find the steepest section that extends from at least 20% to at least 80%
        # Use variable window sizes to handle both fast and slow signals
        max_slope = 0
        best_x_fit = None
        best_y_fit = None

        # Try multiple window sizes from small to large
        # For very fast signals, allow smaller minimum windows
        min_window = max(3, xc.size // 40)  # At least 3 points, or 2.5% of data (was 5%)
        max_window = xc.size  # Can use full width for very slow signals

        # Try window sizes: very small, small, medium, large, and full
        # Add more granularity at the small end for fast signals
        window_sizes_to_try = [
            min_window,
            max(3, xc.size // 30),  # ~3.3% for fast signals
            max(4, xc.size // 20),  # 5%
            max(5, xc.size // 15),  # ~6.7%
            max(7, xc.size // 10),  # 10%
            max(10, xc.size // 5),  # 20%
            max(20, xc.size // 3),  # 33%
            max_window
        ]
        # Remove duplicates and sort
        window_sizes_to_try = sorted(set(window_sizes_to_try))

        for window_size in window_sizes_to_try:
            if window_size > xc.size:
                continue

            # Only check windows that overlap with the search region
            window_start = max(0, search_start - window_size + 1)
            window_end = min(len(xc) - window_size + 1, search_end + 1)

            # Use adaptive step size: finer for small windows (fast signals)
            # For very small windows (< 10 points), check every position
            # For larger windows, skip positions to speed up search
            if window_size < 10:
                step = 1  # Check every position for very fast signals
            else:
                step = max(1, window_size // 20)  # Check every ~5% of window size

            for i in range(window_start, window_end, step):
                # Get this window
                x_window = xc[i:i+window_size]
                y_window = yc[i:i+window_size]

                # Check if this window extends from at least 20% to at least 80%
                y_window_min = np.min(y_window)
                y_window_max = np.max(y_window)

                if y_window_min <= y_20_threshold and y_window_max >= y_80_threshold:
                    # Extract only the points between 20% and 80% thresholds for fitting
                    # For the range check, use the actual min/max of the two thresholds
                    threshold_min = min(y_20_threshold, y_80_threshold)
                    threshold_max = max(y_20_threshold, y_80_threshold)
                    in_range = (y_window >= threshold_min) & (y_window <= threshold_max)
                    x_fit_candidate = x_window[in_range]
                    y_fit_candidate = y_window[in_range]

                    # Need at least 3 points for a good fit
                    if len(x_fit_candidate) >= 3:
                        # Simple linear regression on the 20%-80% portion
                        coeffs = np.polyfit(x_fit_candidate, y_fit_candidate, 1)
                        slope = coeffs[0]

                        # For a rising edge, find the largest positive slope;
                        # for a falling edge, the most negative one
                        if (slope > max_slope) if rising else (slope < max_slope):
                            max_slope = slope
                            best_x_fit = x_fit_candidate
                            best_y_fit = y_fit_candidate

        if best_x_fit is None:
            return None
        return best_x_fit, best_y_fit

    @staticmethod
    def _edge_span(xc, yc, vline, level, rising):
        """Finds the edge nearest vline where yc crosses `level` going up (or down if not rising, or either way if rising
        is None), the crossings counted with hysteresis (see level_crossings) so noise on an edge makes one crossing.
        Returns (start, end, crossing, rising): the samples [start:end] from halfway to the crossing before it to
        halfway to the one after it (going either way), which take in no other edge, the crossing's (fractional)
        sample position, and its direction; or None if yc doesn't cross `level`."""
        hyst = crossing_hysteresis(yc, level)
        if not hyst > 0:
            return None
        up = level_crossings(yc, level, hyst, rising=True)
        down = level_crossings(yc, level, hyst, rising=False)
        found = ([(c, True) for c in up] if rising is None or rising else []) + \
                ([(c, False) for c in down] if rising is None or not rising else [])
        if not found:
            return None
        times = np.interp([c for c, _ in found], np.arange(len(xc)), xc)
        crossing, rising = found[int(np.argmin(np.abs(times - vline)))]
        others = np.concatenate((up, down))
        before, after = others[others < crossing], others[others > crossing]
        start = int(np.ceil((before.max() + crossing) / 2)) if before.size else 0
        end = int(np.floor((crossing + after.min()) / 2)) + 1 if after.size else len(xc)
        return start, end, crossing, rising

    @staticmethod
    def _fast_edge(xs, ys, crossing, rising, y_20_threshold, y_80_threshold):
        """For an edge with fewer than 3 samples between 20% and 80%, too few to fit a line to: the line through where
        it passes 20% and 80%, each interpolated between the samples on either side of it, from the last sample at or
        below 20% before the edge's crossing at sample position `crossing` to the first one at or above 80% after it
        (for a falling edge, the other way round). Returns (slope, intercept, slope_err), or None if the edge doesn't
        go from 20% to 80% in ys. The error comes from the noise and from the edge's shape between so few samples being
        unknown: half a sample spacing in its time (where the samples fall on the edge moves the result that much)."""
        sign = 1.0 if rising else -1.0
        u = sign * np.asarray(ys, dtype=float)  # (a falling edge is a rising one of -ys)
        lo, hi = (y_20_threshold, y_80_threshold) if rising else (-y_80_threshold, -y_20_threshold)
        n = len(u)
        if n < 2:
            return None
        i = min(max(int(np.floor(crossing)), 0), n - 2)
        a = i
        while a >= 0 and not u[a] <= lo:
            a -= 1
        b = i + 1
        while b < n and not u[b] >= hi:
            b += 1
        if a < 0 or b >= n:
            return None

        def passes(j, level):  # where u passes `level` between samples j and j+1, and its slope there
            step = u[j + 1] - u[j]
            frac = min(max((level - u[j]) / step, 0.0), 1.0) if step > 0 else 0.5
            return xs[j] + frac * (xs[j + 1] - xs[j]), step / (xs[j + 1] - xs[j])
        t_lo, slope_lo = passes(a, lo)
        t_hi, slope_hi = passes(b - 1, hi)
        if not (t_hi > t_lo and slope_lo > 0 and slope_hi > 0):
            return None
        slope = (hi - lo) / (t_hi - t_lo)
        intercept = lo - slope * t_lo
        finite = u[np.isfinite(u)]
        noise = np.median(np.abs(np.diff(finite, 2))) / 0.6745 / np.sqrt(6) if finite.size >= 3 else 0.0
        time_err = np.hypot(noise / slope_lo, noise / slope_hi)  # (the noise moves each time by noise/slope there)
        time_err = np.hypot(time_err, (xs[-1] - xs[0]) / (n - 1) / 2)
        return sign * slope, sign * intercept, slope * time_err / (t_hi - t_lo)

    def _calculate_risetime_edge(self, x_data, y_data, vline, measurements, board_idx, edge_from_data=False):
        """Calculate rise time by fitting a line to the steepest edge near the trigger point, in the direction board
        board_idx triggers on (the measured channel's board, or the board that triggers it): the edge nearest the
        trigger point, not taking in any other. An edge with fewer than 3 samples between 20% and 80% is measured from
        where it passes 20% and 80% (see _fast_edge)."""
        state = self.state
        fitwidth = (state.max_x - state.min_x) * state.fitwidthfraction
        trigger_rising = not state.fallingedge[board_idx]

        # Get data around trigger point
        xc = x_data[(x_data > vline - fitwidth) & (x_data < vline + fitwidth)]
        yc = y_data[(x_data > vline - fitwidth) & (x_data < vline + fitwidth)]

        if xc.size < 5:
            return self._set_risetime_nan(measurements, trigger_rising)

        # Calculate signal min and max for edge validation using the FULL selected data
        y_min = np.min(yc)
        y_max = np.max(yc)
        y_20_threshold = y_min + 0.2 * (y_max - y_min)
        y_80_threshold = y_min + 0.8 * (y_max - y_min)

        if edge_from_data:
            # A math channel: the trigger threshold isn't in its units, so look for the edge at its own mid level
            hline_threshold = (y_min + y_max) / 2
        else:
            # Get the trigger threshold for filtering (use that board's triggerdelta)
            hline_pos = (state.triggerlevel - 127) * state.yscale * 256
            hline_threshold = hline_pos + state.triggerdelta[board_idx] * state.yscale * 256

        # The edge where the signal crosses the trigger threshold nearest the trigger point, in the trigger's direction
        # (a math channel may be inverted: in either direction), and the samples around it up to halfway to the
        # crossings before and after it, so that the search for the steepest part takes in no other edge
        span = self._edge_span(xc, yc, vline, hline_threshold, None if edge_from_data else trigger_rising)
        if span is None:
            # No crossing found, return NaN
            return self._set_risetime_nan(measurements, trigger_rising)
        start, end, crossing, rising = span
        xs, ys = xc[start:end], yc[start:end]
        edge = self._find_steepest_edge(xs, ys, 0, len(xs), y_20_threshold, y_80_threshold, rising)

        # Use "Falltime" for falling edges, "Risetime" for rising edges
        time_label = "Risetime" if rising else "Falltime"
        error_label = f"{time_label} error"

        try:
            if edge is not None:
                # Linear fit to the best fit data found: y = mx + b
                x_fit, y_fit = edge
                coeffs, cov = np.polyfit(x_fit, y_fit, 1, cov=True)
                slope, intercept = coeffs
                slope_err = np.sqrt(cov[0, 0])
            else:
                # Fewer than 3 samples between 20% and 80%: an edge about as fast as the sampling, or faster
                fast = self._fast_edge(xs, ys, crossing - start, rising, y_20_threshold, y_80_threshold)
                if fast is None:
                    return self._set_risetime_nan(measurements, rising)
                slope, intercept, slope_err = fast

            # Calculate the signal amplitude (max - min in entire region)
            y_amp = np.max(yc) - np.min(yc)

            # Rise time is the time to traverse 60% of the amplitude at this slope
            # (10% to 90% is often 0.8, 20% to 80% is 0.6)
            if abs(slope) > 0:
                risetime = state.nsunits * 0.6 * abs(y_amp) / abs(slope)
                risetimeerr = state.nsunits * 0.6 * abs(y_amp) * slope_err / (slope * slope)

                measurements[time_label] = risetime
                measurements[error_label] = risetimeerr

                # Extend the fit line to cover 0% to 100% of the signal range
                # Using the slope from 20%-80% fit, but drawing from y_min to y_max
                y_0_percent = y_min
                y_100_percent = y_max

                # Calculate x values where the fit line crosses 0% and 100%
                # y = slope * x + intercept, so x = (y - intercept) / slope
                x_at_0_percent = (y_0_percent - intercept) / slope
                x_at_100_percent = (y_100_percent - intercept) / slope

                # Create extended fit line from 0% to 100%
                x_fit_extended = np.array([x_at_0_percent, x_at_100_percent])
                y_fit_extended = np.array([y_0_percent, y_100_percent])

                # Package results for plotting
                fit_results = {
                    'slope': slope,
                    'intercept': intercept,
                    'slope_err': slope_err,
                    'x_fit': x_fit_extended,  # Use extended line for plotting
                    'y_fit': y_fit_extended,  # Use extended line for plotting
                    'xc': xc,
                    'yc': yc,
                    'risetime_err': risetimeerr,
                    'fit_type': 'edge'
                }
            else:
                measurements[time_label] = math.nan
                measurements[error_label] = math.nan
                fit_results = None

        except (RuntimeError, ValueError, np.linalg.LinAlgError):
            measurements[time_label] = math.nan
            measurements[error_label] = math.nan
            fit_results = None

        return measurements, fit_results

    def _calculate_risetime_piecewise(self, x_data, y_data, vline, measurements, board_idx, edge_from_data=False):
        """Calculate rise time using the original piecewise function approach (for square waves), for an edge in the
        direction board board_idx triggers on (the measured channel's board, or the board that triggers it): the step is
        fitted to the edge nearest the trigger point, from halfway to the edge before it to halfway to the one after
        it. An edge with fewer than 3 samples between 20% and 80% doesn't pin down the ramp's slope: it is measured as
        by the edge method."""
        state = self.state
        falling = bool(state.fallingedge[board_idx])

        fitwidth = (state.max_x - state.min_x) * state.fitwidthfraction
        xc = x_data[(x_data > vline - fitwidth) & (x_data < vline + fitwidth)]
        yc = y_data[(x_data > vline - fitwidth) & (x_data < vline + fitwidth)]

        if xc.size < 10:
            return self._set_risetime_nan(measurements, not falling)

        if edge_from_data:
            # A math channel: the trigger threshold isn't in its units, and it may be inverted, so take the edge where
            # it crosses its own mid level, in either direction
            level = (np.min(yc) + np.max(yc)) / 2
        else:
            level = (state.triggerlevel - 127) * state.yscale * 256 + state.triggerdelta[board_idx] * state.yscale * 256
        span = self._edge_span(xc, yc, vline, level, None if edge_from_data else not falling)
        if span is None:
            return self._set_risetime_nan(measurements, not falling)
        start, end, _, rising = span
        falling = not rising
        xc, yc = xc[start:end], yc[start:end]
        if xc.size < 10:
            return self._set_risetime_nan(measurements, not falling)
        y_20, y_80 = np.min(yc) + 0.2 * np.ptp(yc), np.min(yc) + 0.8 * np.ptp(yc)
        if np.count_nonzero((yc > y_20) & (yc < y_80)) < 3:
            return self._calculate_risetime_edge(x_data, y_data, vline, measurements, board_idx, edge_from_data)

        # Use "Falltime" for falling edges, "Risetime" for rising edges
        time_label = "Falltime" if falling else "Risetime"
        error_label = f"{time_label} error"

        # initial guess
        p0 = [np.max(yc), xc[xc.size // 2], 2 * state.nsunits, np.min(yc)]
        if falling: p0[2] *= -1

        with warnings.catch_warnings():
            try:
                warnings.simplefilter("ignore")
                p0[1] -= (p0[0] - p0[3]) / p0[2] / 2
                popt, pcov = curve_fit(fit_rise, xc, yc, p0=p0)
                perr = np.sqrt(np.diag(pcov))

                top, slope, bot = popt[0], popt[2], popt[3]
                risetime = state.nsunits * 0.6 * abs(top - bot) / slope
                if falling: risetime *= -1 # since we call it "Falltime" now in the label
                risetimeerr = state.nsunits * 0.6 * 4 * abs(top - bot) * perr[2] / (slope * slope)

                measurements[time_label] = risetime
                measurements[error_label] = risetimeerr
                # Package the raw results to be returned
                fit_results = {'popt': popt, 'pcov': pcov, 'xc': xc, 'risetime_err': risetimeerr, 'fit_type': 'piecewise'}

            except (RuntimeError, ValueError):
                measurements[time_label] = math.nan
                measurements[error_label] = math.nan
                fit_results = None

        return measurements, fit_results