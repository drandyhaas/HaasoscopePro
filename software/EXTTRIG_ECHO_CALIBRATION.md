# Multi-board sync: clocks, and the LVDS trigger delay calibration

Haasoscope Pro boards are chained with sync cables (board 0 → board 1 → board 2 …). Over each cable go a clock and
a trigger in each direction. This explains how the software keeps the boards' clocks in step, and how it measures and
makes up for the time a trigger takes from the board that fires it to the others, so that all boards draw a signal at
the same time.

## Quick start

All of it is automatic:

1. At start-up the boards' clocks are set up in chain order, each board calibrates the capture phase of its ADC's
   data (the LVDS phase calibration), and then the LVDS trigger delays are calibrated for the trigger board.
2. Choosing another trigger board (a channel trigger, Rising/Falling, on another board) sets all others to be
   triggered by it, and uses the delays found before for it, or those it can work out from the hops measured before,
   or else calibrates them. Calibrating needs acquisition running.
3. **Calibration → Board LVDS delays** calibrates them again.

Only one board triggers the others (enforced when you choose a trigger board).

## Clocks

Board 0 runs off its own oscillator. Each board after it runs its main PLL off the clock of the board before
(pllmain's output c1, 80 MHz, the clock of its triggerer, which goes out on the sync cable). So all boards run at
board 0's frequency, each following the board before in phase. The PLL switches over by itself to the board's own
oscillator if the clock from the board before stops, and doesn't switch back by itself.

**Phase steps.** The LVDS phase calibration (`start_phase_sweep`, `adjustclocks`) steps a board's c0 (which captures
the ADC's data) and c1 to put the capture in the middle of the data eye, also later when the temperature has changed
(re-centering). Since the next board's PLL runs off c1, each step would move all of the next board's clocks, its ADC's
included, and so its samples in time relative to the other boards. So `do_phase` steps all of the next board's clocks
the opposite way for every step of a board's c1 (command 6 with counter select 0; the net steps are in
`state.clock_compensation`). Then only the board's own c1 moves, and every board's ADC samples stay put. `do_phase`
also steps c3 (400 MHz, the phase detectors' clock, see below) with c1, so that the phase detectors catch the triggers
the board sends at the same edge of c3 however far its c1 has been stepped. The oversampling calibration and the
manual phase buttons go through `do_phase` as well. A step of c1 within the eye doesn't move the samples the board
stores at an edge of c1 either (they are the bits c0 caught before it); a whole bit (12 steps) does, by 4 samples, and
so does where the eye comes up after a PLL reset, in one of two half bits, and a step of c2 (the ADC's clock). The
LVDS trigger delays follow those (`lvds_sync.data_steps`).

**PLL reset.** `pllreset(board)` resets the board's PLLs, and those of all boards after it, since they lose their clock
while it resets: in chain order, each switched back to the clock of the board before as soon as that has its clock
again, then the first one's steps undone as above, and all of them calibrate their LVDS phase again. The LVDS trigger
delays are then calibrated again (when the phase calibrations are done), and if boards are oversampling, their
calibration needs redoing (it steps their clocks). At start-up the boards are reset one by one as they are set up,
and `use_ext_trigs` switches them over in order.

**Clock check.** Every few seconds, and when all phase calibrations are done, `check_clock_chain` reads each board's
PLL status (command 2, 5). A board found running off its own oscillator (a sync cable was unplugged, or the board
before was reset, e.g. by hand) has its PLL reset, with those after it, once the clock from the board before is there
again; until then the console says to check the cable.

## Triggers

A board that triggers sends the trigger to the next board (`lvdsout_trig` → `lvdsin_trig`) and to the one before
(`lvdsout_trig_b` → `lvdsin_trig_b`). Each other board catches it at an edge of its clock, passes it on at that edge,
and takes its event's trigger to be there, less the trigger board's time over threshold (the software sends the other
boards the trigger board's value, `send_trigger_info`), and with the trigger board's trigger delay already in it. So
each board's event is late by the time the trigger took to reach it: its LVDS trigger delay,
`state.lvdstrigdelay[board]`, in units of 2.5 ns (8 samples at 3.2 GS/s). The firmware makes up the whole RAM words of
it (`send_trigger_info`, `lvds_coarse_words`), and the software the rest (`DataProcessor._calculate_downsample_offset`).

## The calibration (firmware 33 and later)

See `lvds_sync.py`. A board's delay is the sum of the delays of the hops from the trigger board to it, each from a
board to its neighbour, plus an offset between what the trigger board and the others take as the trigger's time.
The calibration (`calibrate_lvds_delays`) measures each hop in turn, nearest boards first, over a few events:

- The far board E echoes the trigger back as soon as it catches it (trigger type 30).
- The near board P (E's neighbour towards the trigger board) measures the round trip with its phase detector: from
  sending the trigger on until the echo comes back (command 2, 12 for a forward hop, 13 for a backward one).
- E's other phase detector measures the time from the trigger's arrival until it sent the echo (command 2, 13 for a
  forward hop, 12 for a backward one): that is how long E waited for its clock edge, which depends on where in E's
  clock period the trigger arrived, plus constant delays.

The hop's delay is then half of the sum of the two, plus a constant for the direction, plus the difference of the two
boards' c1 phase steps (`lvds_sync.hop_delay`). The constants come from simulating the chained boards with the delays
of the firmware's timing analysis (see Simulation below). The firmware keeps the delays in them the same from build to
build: the trigger outputs are registered in the I/O cells (`FAST_OUTPUT_REGISTER`), and the path from those registers
to the phase detectors is timed (`coincidence.sdc`), so they catch it at the same edge of c3. (The paths from the
trigger inputs to the flip-flops that catch the trigger and to the phase detectors' are placed freely; they have moved
by up to 0.2 ns between builds.)

The phase detectors count on both edges of a 400 MHz clock, so they measure to 1.25 ns, and they say how many
measurements they have made (modulo 4). A reading counts only if both counts went up by exactly one since the last
reading, i.e. both measured this event's trigger, and the hop is done when two readings in a row agree (within half a
tick). The readings are taken in `get_event` once all boards have the event, before they are read out (so none can
take another one in between). A board that gives no good readings within 50 events keeps its delay from before.

**Capture edge.** E's measurement also tells where in its clock period the trigger arrives. If that is within a
quarter period of its clock's rising edge, it would be caught a clock early or late at random. Then E catches triggers
from that direction on the falling edge instead (channeltype bits 3 and 2 of command 1, for the triggers from the
board before and after; `state.lvds_falling`), and the hop is measured again. Where a trigger from the next board
arrives depends on the cable's length (it comes back against the clock), and so can one from the board before, with
skew between the cable's pairs.

**Kept hops.** The hops are kept (`state.lvds_hops`), so the delays for another trigger board can be worked out
without calibrating if all its hops are known: calibrating with board 0 as the trigger board gives all forward hops,
with the last board all backward ones. The delays are also saved per trigger board (`state.lvds_calibration_sets`).
Both are dropped when PLLs are reset in a chain.

**Accuracy.** Per hop, the phase detectors' resolution gives up to about ±0.6 ns, and the constants (from the timing
models: the FPGA's delays vary from chip to chip and with temperature) a few tenths of a ns. Skew between the cable's two trigger pairs gives an error of half
of it, since the echo can't tell them apart: Ethernet cables are specified for up to 45 ns per 100 m between pairs,
but are mostly much better. What remains can be taken out with a board's time offset (toff).

**Before firmware 33** the phase detector only measured the round trip, and the far board's time to catch the trigger
wasn't known: the delay was the round trip from the trigger board to the far board, halved, less 16 ns (measured with
two boards and short cables). That is what the software still does if a board has older firmware.

## Simulation

`adc board firmware/sim/run_multiboard_tb.sh` tests the phase detector (`phase_detector_tb.v`: random measurements of
both kinds, at random phases of its clock), then simulates two and three chained boards (`multiboard_tb.v`: each board's
downsampler, triggerer, RAM, command processor and phase detectors, with the trigger and clock paths' delays from the
timing analysis in its slow and its fast model, `multiboard_delays.json`), runs the calibration as the software does,
and checks with the software's `DataProcessor` that the boards then draw an edge they all see at the same place: for
each trigger board, short and long cables, skew between a cable's pairs, phase steps, a time over threshold, the SMA
trigger, a trigger delay and downsampling. `python multiboard_check.py fit` fits `lvds_sync`'s constants. After a
firmware build, update the delays: in `adc board firmware`, `quartus_sta -t sim/lvds_delays.tcl > lvds.log`, then
`python sim/multiboard_check.py delays lvds.log`; and run the check again (refitting the constants if they moved).

## Troubleshooting

- **"Board N gets no clock from board N-1"**: the sync cable between them is unplugged or broken.
- **"Calibration timed out"**: board N didn't echo, or its readings didn't settle: check the sync cables, and that all
  boards get the trigger (the console says so if one doesn't).
- **"Implausible time to catch and echo"**: the far board's reading can't be one (e.g. a glitch on the cable): the
  calibration skips it and waits for good ones.
- **Boards still off by a few samples**: skew between the trigger pairs (see Accuracy); use the board's time offset.
