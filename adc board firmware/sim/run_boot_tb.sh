#!/bin/sh
# Simulates the two-image boot of command_processor.v (see "Two firmware images" there) with Icarus Verilog, one run per
# scenario (see boot_tb.v): whether the factory image starts the application image, for each way it was started, with
# and without the application image's marker, with a remote update block or flash that doesn't answer, or a block that
# takes no write; command 2,19 in both images, command 2,24, and the protection of the factory image (writes, sector
# erases). Needs Icarus Verilog 12 (iverilog, vvp) on the PATH, and python.
# Usage, e.g. in Git Bash:  sh "adc board firmware/sim/run_boot_tb.sh"
cd "$(dirname "$0")" || exit 1
python make_sim_copy.py ../command_processor.v command_processor_sim.v || exit 1
rm -f boot_tb.vvp
iverilog -g2012 -o boot_tb.vvp boot_tb.v ru_model.v command_processor_sim.v ../bus_sync.v ../pwm_generator.v 2>&1 |
  grep -iv "timescale\|inherit"
[ -f boot_tb.vvp ] || { echo "compile failed"; exit 1; }
: > boot_tb.log
for scenario in \
  "+mode=0 +reason=0 +marker" \
  "+mode=0 +reason=0" \
  "+mode=0 +reason=0 +reload" \
  "+mode=0 +reason=1 +marker" \
  "+mode=0 +reason=1 +marker +stay" \
  "+mode=0 +reason=1" \
  "+mode=0 +reason=2 +marker" \
  "+mode=0 +reason=4 +marker" \
  "+mode=0 +reason=8 +marker +reload" \
  "+mode=0 +reason=16 +marker" \
  "+mode=0 +reason=24 +marker" \
  "+mode=1 +marker +reload" \
  "+mode=1 +reason=0" \
  "+mode=0 +reason=0 +marker +rudead +reload" \
  "+mode=0 +reason=0 +marker +rustuck" \
  "+mode=0 +reason=0 +marker +flashdead" \
  "+mode=0 +reason=0 +marker +ruignore +reload" \
  "+mode=0 +reason=0 +ruignore +reload" \
  "+mode=0 +reason=16 +cmds"
do
  # shellcheck disable=SC2086
  vvp -n boot_tb.vvp $scenario | grep -v "finish called" >> boot_tb.log
done
grep -E "^(scenario|FAIL|SUMMARY)" boot_tb.log
fails=$(grep -c "^FAIL" boot_tb.log); passes=$(grep -c "^PASS" boot_tb.log)
echo "ALL: $passes passed, $fails failed"
[ "$fails" -eq 0 ]
