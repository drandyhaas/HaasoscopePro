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

The phase steps of the LVDS calibration (HardwareController.adjustclocks) move a board's c0 and c1 together, so they
move when it sends and catches triggers, but not when its ADC samples. (They would also move the next board's whole
PLL, ADC included, since it runs off this c1; the software undoes that by stepping all of the next board's clocks back,
see HardwareController.do_phase.) But they move which samples the board stores at a clock edge just as much: a word is
the last 10 bits c0 caught before the edge of c1 (the deserializer has no word clock of its own), and the calibration
puts c0 in the middle of the ADC's bits, wherever they are (from one start to the next they can be half a bit apart),
so the samples a board stores at an edge of c1 are always from the same time before it: 12 steps on, it stores the
samples of a bit (4 samples, 1.25 ns) later. So a board's event is where its clock edge that caught the trigger is,
steps and all. A hop's delay is measured with the steps taken out (hop_delay), and a board's delay has the difference
of its steps and the trigger board's as they are when it's used (phase_delay), so that it follows when re-centering
moves them.

The phase detectors count on both edges of a 400 MHz clock (c3), so their measurements come in steps of 1.25 ns, and a
hop's delay in steps of 0.625 ns: how far it is off depends on where the boards' clocks are, which changes from one
start to the next. So each hop is measured with c3 of both boards moved by each of PD_DITHER_STEPS in turn, and the
measurements are averaged. c3 clocks the phase detectors only: moved later, the near board's round trip measures that
much less and the far board's time to catch and echo that much more, so the delay stays where it was, but the steps of
the measurements fall elsewhere. Over all 12 phase steps of a phase detector step, the average is within 1/24 of it
of the truth (0.05 ns), where a single measurement can be 0.3 ns off.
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
# And what the real boards add to them, per direction, as measured on three boards (two v1.10 and a v1.24, 30 cm
# cables): the offsets of their traces of one signal, over six arrangements of the boards, their signal cables and the
# trigger board, fit with a hop's error per direction, the trigger board's, each board's own and each cable's, to 0.08
# ns. Something the simulation leaves out makes a backward hop's path about 0.5 ns slower against a forward hop's (the
# round trip is shared out evenly between them): forward hops came out 0.28 ns too long, backward ones 0.21 ns too
# short, give or take about 0.1 ns.
HOP_BOARD_NS = {True: -0.28, False: 0.21}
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
# Where c3 (of both boards of a hop) is moved to for the hop's measurements, in phase steps from where it belongs (with
# c1): each of the 12 steps (1.25 ns) of a phase detector step once, which leaves the average up to about 0.05 ns off,
# the first with no move (where the capture edge is chosen, from two measurements in a row; one in each of the others).
# The phase detectors catch their start (from c1) at the same edge of c3 when it moves by up to about 0.8 ns either way
# (the timing of that path in firmware 33: see phase_detector.v and coincidence.sdc); measured, up to 7 steps either
# way on three boards.
PD_DITHER_STEPS = (0, -6, -5, -4, -3, -2, -1, 1, 2, 3, 4, 5)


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
    (both in ticks of 2.5 ns), whether the hop is forward (to the next board), and the boards' LVDS phase steps (of c1)
    when they were measured, which this takes out: as if neither board had any (phase_delay puts them back).
    """
    ns = (round_trip_ticks * PD_TICK_NS / 2 + catch_ticks * PD_TICK_NS / 2 + HOP_CONSTANT_NS[forward]
          + HOP_BOARD_NS[forward] + (steps_near - steps_far) * PLL_STEP_NS)
    return ns / UNIT_NS


def plausible_catch(catch_ticks, forward, falling):
    """Whether the far board's measurement of its time to catch and echo can be one: it waits up to a clock period
    for a clock edge (from half a period on with the falling edge), give or take the phase detector's resolution."""
    wait = catch_wait_ns(catch_ticks, forward) - (CLOCK_NS / 2 if falling else 0)
    return -2 * PD_TICK_NS <= wait <= CLOCK_NS + 2 * PD_TICK_NS


def dither_reading_ok(move, first, reading):
    """
    Whether a hop's measurement with c3 moved by move steps, (round trip, time to catch and echo) in ticks, fits the
    first one (with c3 not moved): c3 later by up to 6 steps (a quarter of a tick) takes up to a phase detector step
    (half a tick) off the round trip and puts up to one on the time to catch and echo, and earlier the other way. If a
    phase detector caught its start at another edge of c3, its measurement is a whole tick off the other way.
    """
    sign = 1 if move > 0 else -1
    rt, catch = (reading[0] - first[0]) * sign, (reading[1] - first[1]) * sign
    return -0.75 <= rt <= 0.25 and -0.25 <= catch <= 0.75


def board_delay(hop_delays):
    """A board's LVDS trigger delay (units of 2.5 ns) from those of the hops from the trigger board to it, as if neither
    board had LVDS phase steps (add phase_delay)."""
    return sum(hop_delays) + TRIGGER_BOARD_OFFSET_NS / UNIT_NS


def phase_delay(steps_trigger_board, steps_board):
    """What a board's LVDS phase steps (of c1) and the trigger board's add to its LVDS trigger delay (units of 2.5 ns):
    each step later puts its stored samples and the clock edge that catches the trigger 104 ps later (see the module's
    docstring)."""
    return (steps_board - steps_trigger_board) * PLL_STEP_NS / UNIT_NS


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
