#!/bin/sh
# Simulates the acquisition path (downsampler, triggerer, RAM, command processor readout) with Icarus Verilog for rising
# edges at many times and every downsample setting, also with a time over threshold (and a pulse too short for it
# before the edge) and with a trigger delay, and checks with the software's DataProcessor where each edge lands
# relative to the trigger position (see acquisition_tb.v and acquisition_check.py). The spread per setting is how much
# that varies from event to event, in samples as stored: about 1 is the best whole-sample placement can do when
# downsampling. Needs Icarus Verilog 12 (iverilog, vvp) on the PATH, and python with numpy and scipy. About 10 minutes.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_acquisition_tb.sh" [software directory] [quick]
#   software directory: whose DataProcessor to check with (default: this checkout's software)
#   quick: fewer events, no highres
cd "$(dirname "$0")" || exit 1
software=${1:-../../software}
jobs=${JOBS:-8}
python make_sim_copy.py ../command_processor.v command_processor_sim.v || exit 1
rm -f acquisition_tb.vvp acquisition_plan_*.txt acquisition_dump_*.txt
iverilog -g2012 -o acquisition_tb.vvp acquisition_tb.v rambuffer_model.v ../downsampler.v ../triggerer.v \
  command_processor_sim.v ../bus_sync.v ../pwm_generator.v 2>&1 | grep -iv "timescale\|inherit"
[ -f acquisition_tb.vvp ] || { echo "compile failed"; exit 1; }
python acquisition_check.py plan "$jobs" $2 || exit 1
i=0
while [ $i -lt "$jobs" ]; do
  vvp -n acquisition_tb.vvp +plan=acquisition_plan_$i.txt +dump=acquisition_dump_$i.txt > acquisition_tb_$i.log 2>&1 &
  i=$((i + 1))
done
wait
cat acquisition_tb_*.log | grep -v "finish called"
python acquisition_check.py check "$software" acquisition_dump_*.txt | tee acquisition_check.log
