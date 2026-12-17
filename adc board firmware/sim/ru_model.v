// A model of the remote update block (remoteupdate.qsys: altera_remote_update_core, Cyclone IV E, remote mode) as the
// firmware sees it, for the simulations. It behaves as the hardware was found to (billauer.se, "Remote update from EPCQ
// flash on Altera Cyclone IV"): read_param or write_param, sampled when idle on a rising clock edge, raise busy on that
// edge; busy stays high for 62 clocks (a read) or 47 (a write); data_out changes on the edge where busy falls. A read
// gives (read_source 0, param 0) the current mode, 0 factory or 1 application; (read_source 1, param 7) the reason the
// factory image was started (bit 0 the application reloaded, 1 its watchdog, 2 nSTATUS, 3 CRC error, 4 nCONFIG pin or
// JTAG); (read_source 3, param 3 or 4) the watchdog enable or boot address that the next reconfiguration uses (the
// boot address in data_out[23:2], as the core gives param 4); anything else a pattern that the firmware mustn't use.
// Writes are taken only with read_source 0: the core decodes {read_param, write_param, read_source, param}, and has
// no write with any other read_source (it writes the register back unchanged). Before any write, the next
// reconfiguration would load address 0 with its watchdog on (as a board did, 2026-12-17). reconfig, when idle, is the
// reconfiguration (the FPGA would load the boot address's image now: here it's counted, with what was written before).
// The block's busy is high for a while after reset (its power-up state). dead: never answers (busy stays low);
// stuck: busy stays high; ignore_writes: takes no write.
`timescale 1ns/1ps
module ru_model (
  input clock, input reset,
  input [2:0] param, input read_param, input [1:0] read_source, input write_param, input [23:0] data_in,
  input reconfig,
  output reg busy = 1, output reg [28:0] data_out = 0
);
  reg [1:0] mode = 0;          // 0: the factory image runs, 1: the application image
  reg [4:0] reason = 0;
  reg dead = 0, stuck = 0, ignore_writes = 0;
  // what was written, and when the reconfiguration came
  reg [23:0] boot_address = 24'h000000; reg boot_address_written = 0;
  reg wd_enable = 1; reg wd_written = 0;   // (the watchdog is on unless it's written off)
  integer writes = 0, ignored_writes = 0, reads = 0, bad_reads = 0, reconfigs = 0;
  reg [23:0] reconfig_address; reg reconfig_wd, reconfig_address_written;
  integer left = 8; reg op_read = 0, op = 0; reg [2:0] p; reg [1:0] src; reg [23:0] d; // (left: busy at the start)
  always @(posedge clock or posedge reset) begin
    if (reset) begin busy <= 1; left <= 8; op <= 0; end
    else if (dead) busy <= 0;
    else if (stuck) busy <= 1;
    else if (left > 0) begin
      left <= left - 1;
      if (left == 1) begin
        busy <= 0; op <= 0;
        if (op && op_read) begin
          reads = reads + 1;
          if (src == 2'b00 && p == 3'b000) data_out <= {27'd0, mode};
          else if (src == 2'b01 && p == 3'b111 && mode == 0) data_out <= {24'd0, reason};
          else if (src == 2'b11 && p == 3'b011) data_out <= {28'd0, wd_enable};
          else if (src == 2'b11 && p == 3'b100) data_out <= {5'd0, boot_address[23:2], 2'b00};
          else begin bad_reads = bad_reads + 1; data_out <= 29'h0ABCDEF; end
        end
        else if (op) begin
          if (src != 2'b00 || ignore_writes) ignored_writes = ignored_writes + 1;
          else begin
            writes = writes + 1;
            if (p == 3'b100) begin boot_address <= {d[23:2], 2'b00}; boot_address_written <= 1; end
            else if (p == 3'b011) begin wd_enable <= d[0]; wd_written <= 1; end
          end
        end
      end
    end
    else if (read_param || write_param) begin
      busy <= 1; op <= 1; op_read <= read_param; p <= param; src <= read_source; d <= data_in;
      left <= read_param ? 62 : 47;
    end
    else if (reconfig && reconfigs == 0) begin // (the FPGA reconfigures at the first)
      reconfigs = reconfigs + 1;
      reconfig_address = boot_address; reconfig_wd = wd_enable; reconfig_address_written = boot_address_written;
    end
  end
endmodule
