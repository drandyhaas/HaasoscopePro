"""Writes a copy of command_processor.v that Icarus Verilog compiles: ports that the module drives from always blocks
become reg, and those it drives with assign become wire (Quartus accepts either).
Usage: python make_sim_copy.py <command_processor.v> <copy.v>"""
import re
import sys

source = open(sys.argv[1], encoding="utf-8").read().replace("\r\n", "\n")
source = source.replace("output wire        o_tvalid", "output reg         o_tvalid")
source = source.replace("output wire [31:0] o_tdata", "output reg  [31:0] o_tdata")
source = source.replace("output wire [7:0] boardout=0", "output reg  [7:0] boardout=0")
source = re.sub(r"output reg \[11:0\] debugout", "output wire [11:0] debugout", source)
source = re.sub(r"reg\s+fanon\s*=\s*0;", "wire        fanon;", source)
open(sys.argv[2], "w", encoding="utf-8").write(source)
