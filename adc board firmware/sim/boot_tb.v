// Icarus Verilog testbench of the two-image boot in command_processor.v (see "Two firmware images" there): what the
// factory image does at startup, for one scenario per run, against a model of the remote update block (ru_model.v) and
// of the configuration flash (the asmi IP and a 2 MB EPCS16, with bulk and sector erase). Timeouts are shortened.
// Scenario options:
//   +mode=<0 factory, 1 application>  +reason=<the factory image's start reason, 0-31>  +marker (the application
//   image's marker is in the flash)  +rudead / +rustuck (the remote update block never answers / stays busy)
//   +ruignore (the remote update block takes no write: the application image mustn't be started)
//   +flashdead (the flash controller never returns data)  +stay (send 2,24,1 while a reload waits)
//   +reload (send 2,19 after startup)  +cmds (the flash commands: protection of the factory image, sector erase)
// Prints PASS/FAIL lines and a SUMMARY. Run with run_boot_tb.sh.
`timescale 1ns/1ps
module tb;
  reg clk50 = 0; always #10 clk50 = ~clk50;
  reg clk = 0; always #10 clk = ~clk;
  wire clkswitch, pllreset;
  localparam integer WINDOW = 40000; // BOOT_WINDOW for the simulation

  // --- USB
  reg [7:0] txq [0:8191]; integer txq_head = 0, txq_tail = 0;
  wire i_tready; wire i_tvalid = (txq_head != txq_tail); wire [7:0] i_tdata = txq[txq_head % 8192];
  always @(posedge clk) if (i_tvalid && i_tready) txq_head <= txq_head + 1;
  wire o_tvalid; wire [31:0] o_tdata; wire [3:0] o_tkeep; wire o_tlast; reg o_tready = 1;
  reg [31:0] resp [0:4095]; integer nresp = 0, nseen = 0;
  always @(posedge clk) if (o_tvalid && o_tready && o_tkeep != 0) begin resp[nresp % 4096] <= o_tdata; nresp <= nresp + 1; end

  // --- the flash (2 MB) and its controller: busy for a while after each operation
  wire [23:0] flash_addr; wire [7:0] flash_datain;
  wire flash_bulk_erase, flash_sector_erase, flash_rden, flash_read, flash_write, flash_reset;
  reg busy = 0, flash_data_valid = 0, flashdead = 0; reg [7:0] flash_dataout = 0;
  wire flash_busy = busy;
  reg [7:0] mem [0:2097151]; integer k, busy_left = 0, sector_erases = 0, bulk_erases = 0, flash_writes = 0;
  reg prev_w = 0, prev_e = 0, prev_s = 0, prev_r = 0, reading = 0; reg [23:0] raddr, last_sector_addr;
  initial for (k = 0; k < 2097152; k = k + 1) mem[k] = 8'hFF;
  always @(posedge clk50) begin
    prev_w <= flash_write; prev_e <= flash_bulk_erase; prev_s <= flash_sector_erase; prev_r <= flash_read; flash_data_valid <= 0;
    if (flash_reset) begin busy <= 0; busy_left <= 0; reading <= 0; end
    else begin
      if (flash_write && !prev_w) begin mem[flash_addr] <= mem[flash_addr] & flash_datain; flash_writes = flash_writes + 1; busy <= 1; busy_left <= 50; end
      else if (flash_bulk_erase && !prev_e) begin for (k = 0; k < 2097152; k = k + 1) mem[k] <= 8'hFF; bulk_erases = bulk_erases + 1; busy <= 1; busy_left <= 3000; end
      else if (flash_sector_erase && !prev_s) begin
        for (k = 0; k < 65536; k = k + 1) mem[{flash_addr[23:16], 16'd0} + k] <= 8'hFF;
        sector_erases = sector_erases + 1; last_sector_addr = flash_addr; busy <= 1; busy_left <= 2000;
      end
      else if (flash_read && !prev_r) begin busy <= 1; busy_left <= 20; reading <= 1; raddr <= flash_addr; end
      else if (busy_left > 0) begin
        busy_left <= busy_left - 1;
        if (busy_left == 1) begin
          busy <= 0;
          if (reading) begin if (!flashdead) flash_data_valid <= 1; flash_dataout <= mem[raddr]; reading <= 0; end
        end
      end
    end
  end

  // --- the remote update block
  wire [2:0] ru_param; wire ru_read_param, ru_write_param, ru_busy; wire [1:0] ru_read_source; wire [23:0] ru_data_in;
  wire [28:0] ru_data_out; wire reloadflash; wire clk_over_4;
  ru_model ru (.clock(clk_over_4), .reset(flash_reset), .param(ru_param), .read_param(ru_read_param),
    .read_source(ru_read_source), .write_param(ru_write_param), .data_in(ru_data_in), .reconfig(reloadflash),
    .busy(ru_busy), .data_out(ru_data_out));

  command_processor #(.WATCHDOG_LIMIT(50000), .RX_TIMEOUT(2500), .FLASH_TIMEOUT(5000), .IDLE_LIMIT(32'd4000000),
                      .BOOT_WINDOW(WINDOW), .BOOTSEL_TIMEOUT(20'd20000), .RU_TIMEOUT(20'd2000)) dut (
    .rstn(1'b1), .clk(clk), .clk50(clk50), .clk_over_4(clk_over_4),
    .i_tready(i_tready), .i_tvalid(i_tvalid), .i_tdata(i_tdata),
    .o_tready(o_tready), .o_tvalid(o_tvalid), .o_tdata(o_tdata), .o_tkeep(o_tkeep), .o_tlast(o_tlast),
    .pllreset(pllreset), .clkswitch(clkswitch), .spirx(8'd0), .spitxready(1'b1), .spirxdv(1'b1), .lockinfo(4'd1),
    .lvdsbitsin(560'd0), .overrange(4'd0), .boardin(8'd0), .lvdsin_spare(1'b0),
    .flash_addr(flash_addr), .flash_bulk_erase(flash_bulk_erase), .flash_datain(flash_datain), .flash_rden(flash_rden),
    .flash_read(flash_read), .flash_write(flash_write), .flash_reset(flash_reset), .flash_busy(flash_busy),
    .flash_data_valid(flash_data_valid), .flash_dataout(flash_dataout), .flash_sector_erase(flash_sector_erase),
    .ru_param(ru_param), .ru_read_param(ru_read_param), .ru_read_source(ru_read_source), .ru_write_param(ru_write_param),
    .ru_data_in(ru_data_in), .ru_busy(ru_busy), .ru_data_out(ru_data_out), .reloadflash(reloadflash),
    .acqstate(8'd0), .eventcounter(32'd0), .ram_address_triggered(10'd0), .sample_triggered(20'd0),
    .downsamplemergingcounter_triggered(8'd0), .triggerphase(9'd0), .eventtime(32'd0), .phase_diff(16'd0),
    .phase_diff_b(16'd0), .sample1_triggered(20'd0), .sample2_triggered(20'd0), .sample3_triggered(20'd0),
    .sample4_triggered(20'd0));

  // --- helpers
  integer fails = 0, passes = 0;
  task check(input ok, input [8*100:1] what); begin
    if (ok) begin passes = passes + 1; $display("PASS %0s", what); end
    else begin fails = fails + 1; $display("FAIL %0s   (r=%h got=%0d t=%0t)", what, r, got, $time); end
  end endtask
  task sendb(input [7:0] b); begin txq[txq_tail % 8192] = b; txq_tail = txq_tail + 1; end endtask
  task send8(input [7:0] b0, b1, b2, b3, b4, b5, b6, b7); begin
    sendb(b0); sendb(b1); sendb(b2); sendb(b3); sendb(b4); sendb(b5); sendb(b6); sendb(b7);
  end endtask
  reg [31:0] r; reg got;
  task reply(input integer max_cycles); integer n; begin
    got = 0; n = 0;
    while (nresp <= nseen && n < max_cycles) begin @(posedge clk50); n = n + 1; end
    if (nresp > nseen) begin r = resp[nseen % 4096]; nseen = nseen + 1; got = 1; end else r = 32'hDEADDEAD;
  end endtask
  task cycles(input integer n); repeat (n) @(posedge clk50); endtask
  task status; begin send8(2,24,0,0,100,100,100,100); reply(3000); end endtask
  task flash_idle; integer n; begin n = 0; while ((busy || flash_busy) && n < 100000) begin cycles(1); n = n + 1; end end endtask

  // when reconfig first went high: had the startup (BOOTUP) run, and was the board's handler started?
  reg reconf_seen = 0, bootup_at_reconf = 0; integer reconf_time = 0;
  always @(posedge clk) if (reloadflash && !reconf_seen) begin reconf_seen = 1; bootup_at_reconf = dut.didbootup; reconf_time = $time; end

  integer mode, reason, t0; reg marker, jump, window_jump, ignore, tried;
  initial begin
    if (!$value$plusargs("mode=%d", mode)) mode = 0;
    if (!$value$plusargs("reason=%d", reason)) reason = 0;
    marker = $test$plusargs("marker");
    ru.mode = mode; ru.reason = reason; ru.dead = $test$plusargs("rudead"); ru.stuck = $test$plusargs("rustuck");
    ignore = $test$plusargs("ruignore"); ru.ignore_writes = ignore;
    flashdead = $test$plusargs("flashdead");
    if (marker) begin mem[24'h1F0000] = 8'hA5; mem[24'h1F0001] = 8'h5A; mem[24'h1F0002] = 8'hC3; mem[24'h1F0003] = 8'h3C; end
    tried = mode == 0 && marker && reason == 0 && !ru.dead && !ru.stuck && !flashdead; // (starts it at power-up)
    jump = tried && !ignore;
    window_jump = mode == 0 && marker && reason == 1 && !ru.dead && !ru.stuck && !flashdead && !ignore;
    $display("scenario: mode %0d, reason %0d, marker %0d%0s%0s%0s%0s%0s%0s", mode, reason, marker,
             ru.dead ? ", remote update block dead" : "", ru.stuck ? ", remote update block stuck busy" : "",
             ignore ? ", remote update block takes no write" : "",
             flashdead ? ", flash returns nothing" : "", $test$plusargs("stay") ? ", stay" : "",
             $test$plusargs("reload") ? ", reload" : "");

    if (jump) begin
      // powered up with an application image: it's started right away, before the startup (BOOTUP) runs
      t0 = 0; while (!reconf_seen && t0 < 30000) begin cycles(1); t0 = t0 + 1; end
      cycles(100); // (the block takes the reconfiguration on its clock)
      check(reconf_seen && ru.reconfigs == 1, "the application image is started");
      check(!bootup_at_reconf, "  before the startup runs (no SPI to the ADC, no USB)");
      check(ru.reconfig_address_written && ru.reconfig_address == 24'h130000, "  from 0x130000");
      check(ru.wd_written && ru.reconfig_wd == 0, "  with its watchdog off");
      check(ru.ignored_writes == 0, "  every write taken (read_source 00)");
      check(ru.bad_reads == 0, "  no reads of meaningless parameters");
      $display("  (after %0d us)", reconf_time / 1000);
    end
    else begin
      t0 = 0; while (!i_tready && t0 < 100000) begin cycles(1); t0 = t0 + 1; end
      check(i_tready, "the factory image runs: ready for commands");
      cycles(1000); nseen = nresp; // (the bootup SPI command's reply)
      send8(2,0,0,0,0,0,0,0); reply(2000); check(got && r > 0 && r < 1000, "  answers (firmware version)");
      status;
      check(got && r[31], "  boot status: has the two-image boot");
      if (!ru.dead && !ru.stuck) begin
        check(r[30] && r[29], "  boot status: read from the remote update block");
        check(r[28] == (mode != 0), "  boot status: which image runs");
        check(r[27] == (marker && !flashdead), "  boot status: the marker");
        check(mode != 0 || r[20:16] == reason, "  boot status: the start reason");
        if (tried) begin
          check(r[21] && !reconf_seen, "  boot status: starting the application image was refused (settings not taken)");
          check(r[15] && r[14:0] == 0, "  boot status: what was read back (watchdog on, address 0)");
          check(ru.ignored_writes == 2, "  (both writes were ignored)");
        end
        else check(!r[21], "  boot status: nothing refused");
      end
      else if (ru.dead) check(r[30] && !r[29], "  boot status: the remote update block didn't answer");
      else check(!r[30], "  boot status: the remote update block is still busy");
      check(ru.bad_reads == 0, "  no reads of meaningless parameters");
      if (window_jump) begin
        check(r[25] && !reconf_seen, "  the application reloaded: it's started again after a while");
        if ($test$plusargs("stay")) begin
          send8(2,24,1,0,100,100,100,100); reply(3000); check(got && r[31], "  2,24,1 (stay): answered");
          status; check(got && r[26] && !r[25], "  then the boot status: stays, nothing pending");
          cycles(3 * WINDOW);
          check(!reconf_seen, "  and isn't started");
        end
        else begin
          t0 = 0; while (!reconf_seen && t0 < 3 * WINDOW) begin cycles(1); t0 = t0 + 1; end
          cycles(100);
          check(reconf_seen && ru.reconfigs == 1 && ru.reconfig_address == 24'h130000 && ru.reconfig_wd == 0, "  started (from 0x130000, watchdog off)");
        end
      end
      else begin
        cycles(3 * WINDOW);
        check(!reconf_seen, "  the application image isn't started");
      end
      if ($test$plusargs("reload") && !reconf_seen) begin
        send8(2,19,1,0,100,100,100,100); reply(2000); check(got && r == 999, "2,19 (reload): 999");
        t0 = 0; while (!reconf_seen && t0 < 20000) begin cycles(1); t0 = t0 + 1; end
        cycles(100);
        if (mode == 0 && !ru.dead && !ru.stuck && ignore) begin
          check(!reconf_seen, "  the block takes no write: the application image isn't started");
          status; check(got && r[21], "  boot status: refused");
          send8(2,0,0,0,0,0,0,0); reply(2000); check(got && r > 0 && r < 1000, "  still answers (firmware version)");
        end
        else if (mode == 0 && !ru.dead && !ru.stuck)
          check(reconf_seen && ru.reconfig_address_written && ru.reconfig_address == 24'h130000 && ru.reconfig_wd == 0
                && ru.ignored_writes == 0, "  the factory image starts the application image (0x130000, watchdog off)");
        else if (mode != 0)
          check(reconf_seen && ru.writes == 0, "  the application image reloads (the factory image starts), nothing written");
        else if (ru.dead) check(reconf_seen, "  reconfig anyway");
        else check(!reconf_seen, "  (the block is busy: no reconfiguration)");
      end
      if ($test$plusargs("cmds")) begin
        // the factory image's part (below 0x130000) is written only after a bulk erase
        mem[24'h000005] = 8'hFF; mem[24'h120000] = 8'h00; mem[24'h130010] = 8'h00; mem[24'h1F0010] = 8'h00;
        send8(16,8'h00,8'h00,8'h05,8'h12,100,101,102); reply(3000); check(got && r == 202, "write below 0x130000: refused (202)");
        cycles(200); check(mem[24'h000005] == 8'hFF, "  nothing written");
        send8(16,8'h12,8'hFF,8'hFF,8'h12,100,101,102); reply(3000); check(got && r == 202, "write at 0x12FFFF: refused (202)");
        send8(16,8'h13,8'h00,8'h05,8'h12,100,101,102); reply(3000); check(got && r == 200, "write at 0x130005: 200");
        flash_idle; check(mem[24'h130005] == 8'h12, "  written");
        // sector erases: only of the application image's part
        send8(18,8'h13,0,0,99,100,101,102); reply(3000); check(got && r == 224, "sector erase 0x13: 224");
        cycles(10); check(busy && last_sector_addr[23:16] == 8'h13, "  erasing sector 0x13");
        flash_idle; check(mem[24'h130010] == 8'hFF && mem[24'h130005] == 8'hFF, "  erased");
        send8(18,8'h1F,0,0,99,100,101,102); reply(3000); check(got && r == 224, "sector erase 0x1F (the marker): 224");
        flash_idle; check(mem[24'h1F0010] == 8'hFF, "  erased");
        k = sector_erases;
        send8(18,8'h12,0,0,99,100,101,102); reply(3000); check(got && r == 225, "sector erase 0x12 (factory image): refused (225)");
        send8(18,8'h00,0,0,99,100,101,102); reply(3000); check(got && r == 225, "sector erase 0x00: refused (225)");
        send8(18,8'h20,0,0,99,100,101,102); reply(3000); check(got && r == 225, "sector erase 0x20 (no such sector): refused");
        send8(18,8'h13,0,0,99,100,101,101); reply(3000); check(got && r == 225, "sector erase with wrong padding: refused");
        send8(18,8'h13,1,0,99,100,101,102); reply(3000); check(got && r == 225, "sector erase with a wrong byte 2: refused");
        flash_idle; check(sector_erases == k && mem[24'h120000] == 8'h00, "  none of these erased anything");
        send8(2,23,0,0,0,0,0,0); reply(3000); check(got && r[23:16] == 2, "  the two garbled ones counted in 2,23");
        // after a bulk erase, the factory image's part may be written
        send8(17,0,0,0,99,100,101,102); reply(3000); check(got && r == 222, "bulk erase: 222");
        flash_idle; status; check(got && r[24], "  boot status: the factory image's part may be written now");
        send8(16,8'h00,8'h00,8'h05,8'h34,100,101,102); reply(3000); check(got && r == 200, "  write at 0x000005: 200");
        flash_idle; check(mem[24'h000005] == 8'h34, "  written");
      end
    end
    $display("SUMMARY %0d passed, %0d failed", passes, fails);
    $finish;
  end
  initial begin #200_000_000; $display("FAIL timeout"); $display("SUMMARY %0d passed, %0d failed", passes, fails + 1); $finish; end
endmodule
