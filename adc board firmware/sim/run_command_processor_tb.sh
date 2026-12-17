#!/bin/sh
# Simulates command_processor.v with Icarus Verilog and checks its flash commands and the safeguards that keep a board
# answering over USB (see command_processor_tb.v), after testing the synchronizer it takes the triggerer's state through
# (bus_sync_tb.v). Needs Icarus Verilog 12 (iverilog, vvp) on the PATH, and python.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_command_processor_tb.sh" [+onlylost] [+skiphang]
cd "$(dirname "$0")" || exit 1
iverilog -g2012 -o bus_sync_tb.vvp bus_sync_tb.v ../bus_sync.v || exit 1
vvp -n bus_sync_tb.vvp | grep -v "finish called" | tee command_processor_tb.log
grep -q "^PASS" command_processor_tb.log || { echo "the synchronizer test failed"; exit 1; }
python make_sim_copy.py ../command_processor.v command_processor_sim.v || exit 1
rm -f command_processor_tb.vvp
iverilog -g2012 -o command_processor_tb.vvp command_processor_tb.v ru_model.v command_processor_sim.v ../bus_sync.v ../pwm_generator.v 2>&1 |
  grep -iv "timescale\|inherit"
[ -f command_processor_tb.vvp ] || { echo "compile failed"; exit 1; }
vvp -n command_processor_tb.vvp "$@" | tee -a command_processor_tb.log
grep -q "^SUMMARY .* 0 failed" command_processor_tb.log
