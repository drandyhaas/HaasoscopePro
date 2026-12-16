// Icarus Verilog testbench of command_processor.v: the flash commands, and the safeguards that keep a board answering
// over USB and let a failed firmware update be tried again: a flash command the flash controller doesn't finish is
// aborted (reply EE0000EE) and the controller reset; garbled flash writes/erases (wrong padding) are refused (201/223);
// a reload or clock switch needs the exact padding the software sends, so an upload stream that got out of step can't
// load a half-written flash; a partial command is dropped; and after a long time without commands the command handler
// and flash controller are reset. Timeouts are shortened for the simulation. Run with run_command_processor_tb.sh.
// Options: +onlylost (only the out-of-step upload streams), +skiphang (not the hung flash controller).
`timescale 1ns/1ps
module tb;
  // --- clocks: clk50 is the crystal; clk (from pllmain) is also 50 MHz
  reg clk50 = 0; always #10 clk50 = ~clk50;
  reg clk = 0; always #10 clk = ~clk;
  wire clkswitch, pllreset;

  // --- USB: bytes to the board, 32-bit replies from it
  reg [7:0] txq [0:8191]; integer txq_head = 0, txq_tail = 0;
  wire i_tready; wire i_tvalid = (txq_head != txq_tail); wire [7:0] i_tdata = txq[txq_head % 8192];
  always @(posedge clk) if (i_tvalid && i_tready) txq_head <= txq_head + 1;
  wire o_tvalid; wire [31:0] o_tdata; wire [3:0] o_tkeep; wire o_tlast; reg o_tready = 1;
  reg [31:0] resp [0:4095]; integer nresp = 0, nseen = 0;
  always @(posedge clk) if (o_tvalid && o_tready && o_tkeep != 0) begin resp[nresp % 4096] <= o_tdata; nresp <= nresp + 1; end

  // --- flash controller model (the asmi IP and the flash, 256 bytes of it): busy for a while after each operation;
  //     stuck_req makes it hang busy until it is reset
  wire [23:0] flash_addr; wire [7:0] flash_datain;
  wire flash_bulk_erase, flash_rden, flash_read, flash_write, flash_reset;
  reg busy = 0, stuck = 0, stuck_req = 0, flash_data_valid = 0; reg [7:0] flash_dataout = 0;
  wire flash_busy = busy | stuck;
  reg [7:0] mem [0:255]; integer k, busy_left = 0, flash_resets = 0; reg prev_w = 0, prev_e = 0, prev_r = 0, reading = 0;
  reg [7:0] raddr;
  initial for (k = 0; k < 256; k = k + 1) mem[k] = 8'hFF;
  always @(posedge flash_reset) flash_resets = flash_resets + 1;
  always @(posedge clk50) begin
    prev_w <= flash_write; prev_e <= flash_bulk_erase; prev_r <= flash_read; flash_data_valid <= 0;
    if (flash_reset) begin busy <= 0; stuck <= 0; busy_left <= 0; reading <= 0; end
    else begin
      if (stuck_req) stuck <= 1;
      if (flash_write && !prev_w) begin mem[flash_addr[7:0]] <= flash_datain; busy <= 1; busy_left <= 50; end
      else if (flash_bulk_erase && !prev_e) begin for (k = 0; k < 256; k = k + 1) mem[k] <= 8'hFF; busy <= 1; busy_left <= 3000; end
      else if (flash_read && !prev_r) begin busy <= 1; busy_left <= 20; reading <= 1; raddr <= flash_addr[7:0]; end
      else if (busy_left > 0) begin
        busy_left <= busy_left - 1;
        if (busy_left == 1) begin
          busy <= 0;
          if (reading) begin flash_data_valid <= 1; flash_dataout <= mem[raddr]; reading <= 0; end
        end
      end
    end
  end

  wire reloadflash;
  command_processor #(.WATCHDOG_LIMIT(50000), .RX_TIMEOUT(2500), .FLASH_TIMEOUT(5000), .IDLE_LIMIT(32'd400000)) dut (
    .rstn(1'b1), .clk(clk), .clk50(clk50),
    .i_tready(i_tready), .i_tvalid(i_tvalid), .i_tdata(i_tdata),
    .o_tready(o_tready), .o_tvalid(o_tvalid), .o_tdata(o_tdata), .o_tkeep(o_tkeep), .o_tlast(o_tlast),
    .pllreset(pllreset), .clkswitch(clkswitch), .spirx(8'd0), .spitxready(1'b1), .spirxdv(1'b1), .lockinfo(4'd1),
    .lvdsbitsin(560'd0), .overrange(4'd0), .boardin(8'd0), .lvdsin_spare(1'b0),
    .flash_addr(flash_addr), .flash_bulk_erase(flash_bulk_erase), .flash_datain(flash_datain), .flash_rden(flash_rden),
    .flash_read(flash_read), .flash_write(flash_write), .flash_reset(flash_reset), .flash_busy(flash_busy),
    .flash_data_valid(flash_data_valid), .flash_dataout(flash_dataout), .reloadflash(reloadflash),
    .acqstate(8'd0), .eventcounter(32'd0), .ram_address_triggered(10'd0), .sample_triggered(20'd0),
    .downsamplemergingcounter_triggered(8'd0), .triggerphase(9'd0), .eventtime(32'd0), .phase_diff(16'd0),
    .phase_diff_b(16'd0), .sample1_triggered(20'd0), .sample2_triggered(20'd0), .sample3_triggered(20'd0),
    .sample4_triggered(20'd0));

  // --- helpers
  integer fails = 0, passes = 0;
  task check(input ok, input [8*90:1] what); begin
    if (ok) begin passes = passes + 1; $display("PASS %0s", what); end
    else begin fails = fails + 1; $display("FAIL %0s   (got=%0d r=%h nresp=%0d nseen=%0d t=%0t)", what, got, r, nresp, nseen, $time); end
  end endtask
  task sendb(input [7:0] b); begin txq[txq_tail % 8192] = b; txq_tail = txq_tail + 1; end endtask
  task send8(input [7:0] b0, b1, b2, b3, b4, b5, b6, b7); begin
    sendb(b0); sendb(b1); sendb(b2); sendb(b3); sendb(b4); sendb(b5); sendb(b6); sendb(b7);
  end endtask
  reg [31:0] r; reg got;
  task reply(input integer max_cycles); integer n; begin   // the next reply, waiting up to max_cycles of clk50
    got = 0; n = 0;
    while (nresp <= nseen && n < max_cycles) begin @(posedge clk50); n = n + 1; end
    if (nresp > nseen) begin r = resp[nseen % 4096]; nseen = nseen + 1; got = 1; end else r = 32'hDEADDEAD;
  end endtask
  task cycles(input integer n); repeat (n) @(posedge clk50); endtask
  task drain; integer n0; begin  // wait until the board has sent everything and the input queue is empty, then resync
    n0 = -1;
    while (n0 != nresp || txq_head != txq_tail) begin n0 = nresp; cycles(5000); end
    nseen = nresp;
  end endtask
  reg [31:0] counters0, ver; integer t0, fr0, m, j;
  reg reload_seen = 0, clkswitch_seen = 0, erase_seen = 0;
  always @(posedge clk) begin if (reloadflash) reload_seen = 1; if (clkswitch) clkswitch_seen = 1; if (flash_bulk_erase) erase_seen = 1; end

  initial begin
    // wait for the command handler to be ready (after its bootup SPI command)
    t0 = 0; while (!i_tready && t0 < 200000) begin @(posedge clk50); t0 = t0 + 1; end
    check(i_tready, "ready for commands after bootup");
    cycles(1000); nseen = nresp; // (the bootup SPI command's reply, which the software flushes when it connects)

    send8(2,0,0,0,0,0,0,0); reply(2000); ver = r; check(got && r > 0 && r < 1000, "firmware version read");
    $display("  (firmware version %0d)", ver);

    if (!$test$plusargs("onlylost")) begin
    send8(16,0,0,5,8'hAB,100,101,102); reply(2000); check(got && r == 200, "flash write: reply 200");
    cycles(200); check(mem[5] == 8'hAB, "  and the byte is written");
    send8(16,0,0,6,8'h11,100,101,103); reply(2000); check(got && r == 201, "garbled flash write (bad padding): reply 201");
    cycles(200); check(mem[6] == 8'hFF, "  and nothing is written");
    send8(15,0,0,5,99,99,99,99); reply(2000); check(got && r == 32'hAB, "flash read returns the byte");

    send8(17,0,0,0,99,100,101,102); reply(2000); check(got && r == 222, "flash erase: reply 222");
    send8(14,13,0,0,99,99,99,99); reply(2000); check(got && r == 1, "  flash busy while erasing");
    cycles(4000);
    send8(14,13,0,0,99,99,99,99); reply(2000); check(got && r == 0, "  and not busy afterwards");
    check(mem[5] == 8'hFF, "  memory erased");
    send8(16,0,0,9,8'h33,100,101,102); reply(2000); cycles(200);
    send8(17,0,0,0,99,100,101,0); reply(2000); check(got && r == 223, "garbled flash erase (bad padding): reply 223");
    cycles(4000); check(mem[9] == 8'h33, "  and nothing is erased");

    if (!$test$plusargs("skiphang")) begin
    // a flash controller that hangs busy: the write is aborted with an error, the controller reset, and it works again
    fr0 = flash_resets;
    @(posedge clk50) stuck_req = 1; @(posedge clk50) stuck_req = 0;
    send8(16,0,0,7,8'h22,100,101,102); reply(8000); check(got && r == 32'hEE0000EE, "hung flash controller: write aborted with reply EE0000EE");
    check(flash_resets == fr0 + 1, "  and the flash controller is reset");
    send8(16,0,0,7,8'h22,100,101,102); reply(2000); check(got && r == 200, "  the next write works");
    cycles(200); check(mem[7] == 8'h22, "  and writes");
    send8(2,23,0,0,0,0,0,0); reply(2000); check(got && r[15:8] == 1, "  flash timeout counter is 1");
    send8(2,0,0,0,0,0,0,0); reply(2000); check(got && r == ver, "  still answering");

    end
    // part of a command, then nothing: dropped, and the next command is understood
    sendb(2); sendb(0); sendb(0);
    cycles(4000);
    send8(2,0,0,0,0,0,0,0); reply(2000); check(got && r == ver && nresp == nseen, "partial command dropped, next one answered");

    send8(2,19,1,0,100,100,100,101); reply(2000); check(got && r == 998 && !reloadflash, "reload without the right padding: refused (998), no reload");
    send8(2,19,1,7,100,100,100,100); reply(2000); check(got && r == 998 && !reloadflash, "reload with a wrong 4th byte: refused");
    send8(7,0,0,0,99,99,99,98); reply(2000); check(got && r[0] == 0 && !clkswitch, "clock switch without the right padding: not switched");

    // command 13 never returns: the existing watchdog brings the handler back
    send8(13,0,0,0,0,0,0,0); cycles(60000);
    send8(2,0,0,0,0,0,0,0); reply(2000); check(got && r == ver, "after command 13, the watchdog brings it back");

    // the clock switch toggles with the right padding (pllmain's automatic switchover handles a missing clock itself)
    send8(7,0,0,0,99,99,99,99); reply(2000); check(got && r[0] == 1 && clkswitch, "clock switch with the right padding: switched");
    send8(7,0,0,0,99,99,99,99); reply(2000); check(got && r[0] == 0 && !clkswitch, "  and back");

    end
    // a firmware upload stream that is out of step by m bytes (bytes lost on the way), for m = 1..7, over addresses
    // 0x000200-0x000227 with odd data: in step, those are harmless writes; out of step, the old firmware sees
    // "2,19,<odd>" (reload from flash) at 0x000213 for m=2, and "7,..." (clock switch) at 0x000207 for m=3
    for (k = 0; k < 64; k = k + 1) mem[k] = 8'h5A;
    for (m = 1; m < 8; m = m + 1) begin
      reload_seen = 0; clkswitch_seen = 0; erase_seen = 0;
      for (k = 0; k < 40; k = k + 1) begin
        if (k == 0) begin // the first m bytes of the first write are lost
          for (j = m; j < 8; j = j + 1) sendb(j == 0 ? 16 : j == 1 ? 0 : j == 2 ? 2 : j == 3 ? 0 : j == 4 ? 8'h13 : j == 5 ? 100 : j == 6 ? 101 : 102);
        end
        else send8(16, 0, 2, k[7:0], 8'h13, 100, 101, 102);
      end
      cycles(40*400 + 4000); drain; cycles(5000); nseen = nresp; // (and the rest of a partial command dropped)
      send8(2,0,0,0,0,0,0,0); reply(4000);
      $display("  stream %0d bytes out of step: reload %0d, clock switch %0d, erase %0d, answers afterwards %0d", m, reload_seen, clkswitch_seen, erase_seen, got && r == ver);
      check(!reload_seen && !clkswitch_seen && !erase_seen && got && r == ver, "upload stream out of step: no reload, clock switch or erase; answers afterwards");
      if (clkswitch) begin send8(7,0,0,0,99,99,99,99); reply(2000); end // (old firmware: switch back)
    end
    check(mem[60] == 8'h5A, "  nothing erased");

    if (!$test$plusargs("onlylost")) begin
    // no commands for IDLE_LIMIT: the handler and the flash controller are reset, and it still answers
    send8(2,23,0,0,0,0,0,0); reply(2000); counters0 = r; fr0 = flash_resets;
    cycles(410000);
    send8(2,23,0,0,0,0,0,0); reply(2000); check(got && r[7:0] == counters0[7:0] + 1, "idle reset after no commands for the limit");
    check(flash_resets == fr0 + 1, "  flash controller reset with it");
    send8(2,0,0,0,0,0,0,0); reply(2000); check(got && r == ver, "  still answering");

    send8(2,19,1,0,100,100,100,100); reply(2000); check(got && r == 999 && reloadflash, "reload with the software's padding: reloads (999)");

    end
    $display("SUMMARY %0d passed, %0d failed", passes, fails);
    $finish;
  end
  initial begin #100_000_000; $display("TIMEOUT"); $finish; end
endmodule
