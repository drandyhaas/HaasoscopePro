#!/bin/sh
# First tests the phase detector alone (phase_detector_tb.v). Then simulates two and three chained boards (multiboard_tb.v: each board's downsampler, triggerer, RAM, command processor
# and phase detectors, with the LVDS trigger and clock paths' delays from the timing analysis, in its slow or fast
# model, multiboard_delays.json), and with them the software's LVDS trigger delay calibration: the phase detectors'
# echo measurements, the choice of capture edge, and the delays lvds_sync works out from them. Then checks with the
# software's DataProcessor that the boards draw an edge they all see at the same time at the same place: for each
# trigger board, short and long cables, skew between a cable's pairs, the boards' LVDS phase steps, a time over
# threshold, the SMA trigger and a trigger delay (see multiboard_check.py). Needs Icarus Verilog 12 (iverilog, vvp) on
# the PATH, and python with numpy and scipy. About 10 minutes.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_multiboard_tb.sh" [software directory] [scenario name part...]
#   software directory: whose lvds_sync and DataProcessor to check with (default: this checkout's software)
# After a firmware build, update the delays first: in "adc board firmware", quartus_sta -t sim/lvds_delays.tcl > lvds.log
# and then  python sim/multiboard_check.py delays lvds.log
# ("python multiboard_check.py fit" instead fits lvds_sync's constants to the simulation.)
cd "$(dirname "$0")" || exit 1
software=${1:-../../software}
[ $# -gt 0 ] && shift
python make_sim_copy.py ../command_processor.v command_processor_sim.v || exit 1
rm -f phase_detector_tb.vvp multiboard_tb.vvp multiboard_plan_*.txt multiboard_dump_*.txt
iverilog -g2012 -o phase_detector_tb.vvp phase_detector_tb.v ../phase_detector.v || exit 1
vvp -n phase_detector_tb.vvp | grep -v finish | tee multiboard_check.log
grep -q "^PASS" multiboard_check.log || { echo "the phase detector test failed"; exit 1; }
iverilog -g2012 -o multiboard_tb.vvp multiboard_tb.v rambuffer_model.v ../downsampler.v ../triggerer.v \
  ../phase_detector.v command_processor_sim.v ../bus_sync.v ../pwm_generator.v 2>&1 | grep -iv "timescale\|inherit"
[ -f multiboard_tb.vvp ] || { echo "compile failed"; exit 1; }
python multiboard_check.py run "$software" "$@" | tee -a multiboard_check.log
