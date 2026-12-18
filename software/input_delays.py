"""
The delays of the boards' analog inputs, from the input connector to the samples, and what that means for where each
channel is drawn.

The inputs differ: from v1.23 on, input 0 always goes through one of two 5th-order LC filters, 1.6 GHz with "800 MHz
antialias" off and 800 MHz with it on (relay K5), and input 1 through none with it off and the 800 MHz one with it on
(relay K3); on the boards before, the relays switch in a resistor pad instead (whose path is about 23 mm longer). The
filters, and the LMH5401's new termination, went in in December 2024 (git 88bc8bf, bf1e22e, 8fc7607), before v1.23, so
the front end is told apart at the same revision as the LVDS termination (usbs.FIRST_REVISION_TERMINATED_AT_RECEIVER).

Measured on three chained boards (2026-12-18; FTA353O3, v1.24, and FT9OSK9J and FT9OPN18, v1.10), with a square wave
on cables whose delays were measured by swapping them, as the mean time of its rising edges:
- on the v1.24 board, in two-channel mode with the signal on both inputs: input 1 0.30 ns earlier than input 0 with
  "800 MHz antialias" off; the setting adds 0.44 ns on input 0 (1.6 GHz to 800 MHz filter; 0.43 in single-channel
  mode) and 1.10 ns on input 1 (no filter to 800 MHz);
- on a v1.10 board, the setting adds 0.16 ns on input 0 (input 1, of the same layout, wasn't measured);
- between the boards, from a fit of six arrangements of the chain (two swaps of the signal cables, the v1.10 boards
  swapped in the chain, each board as the trigger board): input 0 of the v1.24 board 0.84 +- 0.11 ns later than input
  0 of the v1.10 boards (which agreed to 0.02).
The final boards (v1.27) have the same filters with other capacitors, and aren't measured: they are taken as v1.24.
"""

from usbs import FIRST_REVISION_TERMINATED_AT_RECEIVER

FIRST_REVISION_WITH_FILTERS = FIRST_REVISION_TERMINATED_AT_RECEIVER  # (1, 23)

# Per front end, the delay (ns) of each physical input with "800 MHz antialias" off and on, relative to input 0 of a
# board before v1.23 with it off
INPUT_DELAY_NS = {
    "pad": {(0, False): 0.0, (0, True): 0.16, (1, False): 0.0, (1, True): 0.16},
    "filters": {(0, False): 0.84, (0, True): 0.84 + 0.44, (1, False): 0.84 - 0.30, (1, True): 0.84 - 0.30 + 1.10},
}


def front_end(revision):
    """A board's front end, from its revision (usbs.board_revision): "pad" before v1.23, else "filters" (also for
    boards whose serial doesn't say, which are newer)."""
    return "pad" if revision is not None and revision < FIRST_REVISION_WITH_FILTERS else "filters"


def input_delay_ns(front, physical_input, att):
    """The delay (ns) of a physical input of a board with that front end (front_end; None for a dummy board: 0), with
    "800 MHz antialias" on or off (att)."""
    return INPUT_DELAY_NS[front][(physical_input, bool(att))] if front else 0.0


def line_offsets_ns(state):
    """
    What to add to each channel's time axis (ns, per line: board * channels per board + channel) so that the inputs'
    delays don't put the channels apart: each later by the delay of the trigger board's triggering channel less its
    own (so that the trigger stays where it is). The physical input of a channel is the other one when the board's
    inputs are swapped (doswap, in oversampling). Both boards of an oversampling pair get the delay of the first one's,
    where the signal comes in: the oversampling calibration lines up the second's samples with the first's. All 0 when
    state.correct_input_delays is off.
    """
    s = state
    nch = s.num_chan_per_board
    n = s.num_board * nch
    if not getattr(s, "correct_input_delays", True): return [0.0] * n
    fronts = getattr(s, "front_ends", None) or [None] * s.num_board

    def delay(board, chan):
        if s.dooversample[board] and board % 2 == 1: board -= 1
        physical = chan ^ (1 if s.dooversample[board] else 0)
        return input_delay_ns(fronts[board], physical, s.att[board * nch + chan])

    trigger_board = s.noextboard if 0 <= s.noextboard < s.num_board else 0
    ref = delay(trigger_board, s.triggerchan[trigger_board] if s.dotwochannel[trigger_board] else 0)
    return [ref - delay(li // nch, li % nch) for li in range(n)]
