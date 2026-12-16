#!/bin/sh
# Simulates command_processor.v with Icarus Verilog and checks its flash commands and the safeguards that keep a board
# answering over USB (see command_processor_tb.v). Needs Icarus Verilog 12 (iverilog, vvp) on the PATH, and python.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_command_processor_tb.sh" [+onlylost] [+skiphang]
cd "$(dirname "$0")" || exit 1
python make_sim_copy.py ../command_processor.v command_processor_sim.v || exit 1
rm -f command_processor_tb.vvp
iverilog -g2012 -o command_processor_tb.vvp command_processor_tb.v command_processor_sim.v ../pwm_generator.v 2>&1 |
  grep -iv "timescale\|inherit"
[ -f command_processor_tb.vvp ] || { echo "compile failed"; exit 1; }
vvp -n command_processor_tb.vvp "$@" | tee command_processor_tb.log
grep -q "^SUMMARY .* 0 failed" command_processor_tb.log
