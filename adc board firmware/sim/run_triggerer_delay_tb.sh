#!/bin/sh
# Simulates triggerer.v's trigger delay with Icarus Verilog (see triggerer_delay_tb.v). Needs Icarus Verilog 12
# (iverilog, vvp) on the PATH.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_triggerer_delay_tb.sh" [triggerer.v to test]
cd "$(dirname "$0")" || exit 1
src="${1:-../triggerer.v}"
rm -f triggerer_delay_tb.vvp
iverilog -g2012 -o triggerer_delay_tb.vvp triggerer_delay_tb.v "$src" || exit 1
vvp -n triggerer_delay_tb.vvp | grep -v "finish called" | tee triggerer_delay_tb.log
grep -q "^SUMMARY .* 0 failed" triggerer_delay_tb.log
