"""
The timing of the trigger between boards over the LVDS sync cables, and its calibration from the phase detectors.

Boards are chained: each board's clock (c1, 80 MHz, which runs its triggerer) goes out on its lvdsout_clk to the next
board's PLL, so all boards run at board 0's frequency, and each follows the board before in phase. A trigger goes from
the board that fires it to the others board by board, in both directions (lvdsout_trig to the next board,
lvdsout_trig_b to the one before), each board catching it with its own clock and passing it on. A board stores its
event's trigger at the clock edge where it catches the trigger, so the boards' events are offset by the times the
trigger takes to get from board to board: the LVDS trigger delays (ScopeState.lvdstrigdelay, in units of 2.5 ns, 8
samples at 3.2 GS/s), which the software makes up (HardwareController.send_trigger_info, DataProcessor).

The delay from the triggering board to another is the sum of the delays of the hops between them, each from one board
to the next. A hop's delay is measured with an echo: the far board, set to echo (trigger type 30), sends a trigger back
as soon as it catches one, and the near board's phase detector measures the round trip, from when it sent the trigger
on until the echo came back. Half of that is the hop's delay, up to constants, but only if catching the trigger took
the same time each way. It doesn't: the far board catches the trigger at its next clock edge, so the time it waits for
that depends on where in its clock period the trigger arrived; and the near board's phase detector measures the echo's
arrival without waiting for a clock edge. So the far board's other phase detector measures that too (from when the
trigger arrived to when it sent the echo, firmware 33 and later), and the delay is

    delay = round trip / 2 + (far board's time to catch and echo) / 2 + constant

That also tells whether the trigger arrives close to the far board's clock edge, where it would be caught a clock
early or late at random: then the far board catches it on the falling edge of its clock instead (channeltype bits 2
and 3, see triggerer.v), and the hop is measured again. Where a trigger arrives depends on the cable (a trigger from the
next board arrives at a time set by twice the cable delay; one from the board before comes with that board's clock,
but a long Ethernet cable can delay its pairs differently, by several ns).

The phase steps of the LVDS calibration (HardwareController.adjustclocks) move a board's c1, so they move when it sends
and catches triggers, but not when its ADC samples. (They would also move the next board's whole PLL, ADC included,
since it runs off this c1; the software undoes that by stepping all of the next board's clocks back, see
HardwareController.step_lvds_clocks.) So a hop's delay also has the difference of the two boards' steps.
"""

PD_TICK_NS = 2.5  # the phase detectors count on both edges of 400 MHz (c3)
UNIT_NS = 2.5  # the unit of lvdstrigdelay: 8 samples at 3.2 GS/s
CLOCK_NS = 12.5  # the triggerer's clock (c1, 80 MHz)
PLL_STEP_NS = 1 / 1.2 / 8  # a phase step of pllmain (an eighth of a period of its 1.2 GHz VCO), 104 ps

# The constants of the delay formula above (in ns), from the simulation of chained boards with the path delays of
# firmware 33's timing analysis (adc board firmware/sim/multiboard_check.py fit: the averages of its slow and fast
# timing models, which differ from them by up to 0.16 ns), per direction of the hop: forward is from a board to the
# next one (lvdsout_trig to lvdsin_trig), backward from a board to the one before.
HOP_CONSTANT_NS = {True: 8.81, False: 8.78}
# What the boards' data take as the time of the trigger differs between the board that triggers and the others, by
# this (in ns, two and a half clocks): added once to each other board's delay
TRIGGER_BOARD_OFFSET_NS = -31.25
# The time the far board's phase detector measures, less the time from the trigger's arrival at the far board's
# capture flip-flop to the clock edge that catches it (in ns), per direction
CATCH_CONSTANT_NS = {True: 11.78, False: 11.96}
# Before firmware 33 the far board didn't measure its time to catch and echo: the delay was the round trip from the
# trigger board to the far board and back, halved, less this (in ns), as measured with two boards
OLD_OFFSET_NS = 16.0
# Catch on the falling edge when the trigger arrives within this of the rising edge (and on the rising edge otherwise,
# when it is at least this far from the falling edge)
EDGE_MARGIN_NS = CLOCK_NS / 4


def decode_phase_diff(reply, firmware_version):
    """
    The measurement of a phase detector (the reply to command 2, 12 or 13): (ticks, count), the average of its counts
    on the rising and falling edges of its clock, in ticks of 2.5 ns, and the number of measurements it has made,
    modulo 4 (None before firmware 33). None if the reply is not a valid one.
    """
    if reply is None or len(reply) < 4: return None
    if firmware_version < 33: return (reply[0] + reply[1]) / 2, None
    v = reply[0] | reply[1] << 8
    rising = v & 0xfff
    d = (((v >> 12) & 3) - rising + 1) & 3  # the falling-edge count is rising - 1, rising or rising + 1 (d = 0, 1, 2)
    if d == 3: return None
    return rising + (d - 1) / 2, v >> 14


def catch_wait_ns(catch_ticks, forward):
    """From the far board's measurement of the time to catch and echo a trigger (in ticks), the time from the
    trigger's arrival at its capture flip-flop to the clock edge that caught it (ns)."""
    return catch_ticks * PD_TICK_NS - CATCH_CONSTANT_NS[forward]


def arrival_phase_ns(catch_ticks, forward):
    """Where in the far board's clock period the trigger arrives (ns after its rising clock edge, 0 to 12.5)."""
    return (-catch_wait_ns(catch_ticks, forward)) % CLOCK_NS


def wants_falling_edge(catch_ticks, forward):
    """Whether the far board should catch triggers from this direction on the falling edge of its clock: when they
    arrive close to its rising edge."""
    phase = arrival_phase_ns(catch_ticks, forward)
    return phase < EDGE_MARGIN_NS or phase > CLOCK_NS - EDGE_MARGIN_NS


def hop_delay(round_trip_ticks, catch_ticks, forward, steps_near=0, steps_far=0):
    """
    The LVDS trigger delay of a hop, from the near board to the far one, in units of 2.5 ns (see the module's
    docstring): from the round trip the near board measured and the time to catch and echo the far board measured
    (both in ticks of 2.5 ns), whether the hop is forward (to the next board), and the boards' LVDS phase steps (of c1).
    """
    ns = (round_trip_ticks * PD_TICK_NS / 2 + catch_ticks * PD_TICK_NS / 2 + HOP_CONSTANT_NS[forward]
          + (steps_near - steps_far) * PLL_STEP_NS)
    return ns / UNIT_NS


def plausible_catch(catch_ticks, forward, falling):
    """Whether the far board's measurement of its time to catch and echo can be one: it waits up to a clock period
    for a clock edge (from half a period on with the falling edge), give or take the phase detector's resolution."""
    wait = catch_wait_ns(catch_ticks, forward) - (CLOCK_NS / 2 if falling else 0)
    return -2 * PD_TICK_NS <= wait <= CLOCK_NS + 2 * PD_TICK_NS


def board_delay(hop_delays):
    """A board's LVDS trigger delay (units of 2.5 ns) from those of the hops from the trigger board to it."""
    return sum(hop_delays) + TRIGGER_BOARD_OFFSET_NS / UNIT_NS


def old_delay(round_trip_ticks):
    """The LVDS trigger delay (units) from the trigger board's round trip to the far board, before firmware 33."""
    return (round_trip_ticks * PD_TICK_NS / 2 - OLD_OFFSET_NS) / UNIT_NS


def hops(trigger_board, board):
    """The hops a trigger takes from trigger_board to board: (near, far) pairs of neighbouring boards."""
    if board > trigger_board: return [(b, b + 1) for b in range(trigger_board, board)]
    return [(b, b - 1) for b in range(trigger_board, board, -1)]


def echo_partner(trigger_board, echo_board):
    """The board that measures the round trip of the last hop to echo_board: its neighbour towards trigger_board."""
    return echo_board - 1 if echo_board > trigger_board else echo_board + 1
