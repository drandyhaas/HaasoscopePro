#!/bin/sh
# Checks that downsampler.v gives exactly the same output as another version of it, clock by clock, for random data and
# settings (see downsampler_equiv_tb.v): for a change that should only make it smaller or faster. Needs Icarus Verilog 12
# (iverilog, vvp) on the PATH, and git.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_downsampler_equiv_tb.sh" [git revision] [+clocks=200000] [+seed=1]
#   git revision: the version to compare with (default: the one before the last commit that changed downsampler.v)
cd "$(dirname "$0")" || exit 1
rev=$1
case "$rev" in ""|+*) rev=$(git log -2 --format=%h -- ../downsampler.v | tail -1) ;; *) shift ;; esac
echo "comparing downsampler.v with its version in $rev"
git show "$rev:./../downsampler.v" | sed 's/^module downsampler\b/module downsampler_ref/' > downsampler_ref.v || exit 1
grep -q "^module downsampler_ref" downsampler_ref.v || { echo "no downsampler in $rev"; exit 1; }
rm -f downsampler_equiv_tb.vvp
iverilog -g2012 -o downsampler_equiv_tb.vvp downsampler_equiv_tb.v ../downsampler.v downsampler_ref.v 2>&1 | grep -iv "timescale"
[ -f downsampler_equiv_tb.vvp ] || { echo "compile failed"; exit 1; }
vvp -n downsampler_equiv_tb.vvp "$@" | grep -v "finish called" | tee downsampler_equiv_tb.log
grep -q "^PASS" downsampler_equiv_tb.log
