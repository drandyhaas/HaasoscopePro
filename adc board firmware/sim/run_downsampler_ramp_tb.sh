#!/bin/sh
# Checks that the downsampler's samples are evenly spaced in time at merging 40 (single channel) and 20 (two channel),
# with and without highres, for downsample stages 0 to 4 (see downsampler_ramp_tb.v). Needs Icarus Verilog 12 (iverilog,
# vvp) on the PATH. Under a minute.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_downsampler_ramp_tb.sh"
cd "$(dirname "$0")" || exit 1
rm -f downsampler_ramp_tb.vvp
iverilog -g2012 -o downsampler_ramp_tb.vvp downsampler_ramp_tb.v ../downsampler.v 2>&1 | grep -iv "timescale"
[ -f downsampler_ramp_tb.vvp ] || { echo "compile failed"; exit 1; }
vvp -n downsampler_ramp_tb.vvp | grep -v "finish called" | tee downsampler_ramp_tb.log
grep -q "^PASS" downsampler_ramp_tb.log
