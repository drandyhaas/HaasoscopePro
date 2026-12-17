// Icarus Verilog testbench of the acquisition path, wired as in coincidence.bdf: ADC samples on the LVDS lanes ->
// downsampler -> triggerer -> RAM -> command_processor readout over USB. It takes one event per line of a plan file,
// each a rising edge (a linear ramp) at a chosen time, and talks to the board with the commands the software sends.
// For each event it writes the replies and the readout bytes to a dump file, which acquisition_check.py runs through
// the software's DataProcessor to see where the edge lands. Run with run_acquisition_tb.sh.
// Plan lines: two_channel merging downsample highres offset ramp tot delay glitch
//   offset: the edge's time in samples of the channel, after the start of a downsample merging group
//   ramp:   the edge's rise time in samples of the channel
//   tot:    the time over threshold setting (in RAM words), delay the trigger delay (in RAM words)
//   glitch: -1, or the time of a short pulse above the threshold before the edge, as offset (GLITCH_LEN samples long,
//           within one clock, so it is too short for a time over threshold > 0 and must not be taken as the trigger)
`timescale 1ns/1ps
module acquisition_tb;
  reg clklvds = 0; always #6.25 clklvds = ~clklvds; // pllmain c1, 80 MHz: 40 samples a clock (20 a channel in two-channel mode)
  reg clk = 0;     always #10 clk = ~clk;           // pllmain c2, 50 MHz: command processor and the RAM's read side
  reg clk50 = 0;   always #10 clk50 = ~clk50;

  // --- USB: bytes to the board, 32-bit words from it
  reg [7:0] txq [0:8191]; integer txq_head = 0, txq_tail = 0;
  wire i_tready; wire i_tvalid = (txq_head != txq_tail); wire [7:0] i_tdata = txq[txq_head % 8192];
  always @(posedge clk) if (i_tvalid && i_tready) txq_head <= txq_head + 1;
  wire o_tvalid; wire [31:0] o_tdata; wire [3:0] o_tkeep; wire o_tlast; reg o_tready = 1;
  reg [31:0] resp [0:4095]; integer nresp = 0, nseen = 0;
  always @(posedge clk) if (o_tvalid && o_tready && o_tkeep != 0) begin resp[nresp % 4096] <= o_tdata; nresp <= nresp + 1; end

  // --- the ADC: a waveform that is lo until edge_t, then ramps to hi over ramp samples (times in samples of the channel)
  reg two_ch = 0;
  localparam integer NEVER = 32'h3fffffff;
  localparam integer GLITCH_LEN = 4;
  integer edge_t = NEVER, glitch_t = NEVER, ramp = 8, lo = -1000, hi = 1000;
  function automatic integer wave(input integer t);
    if (t >= glitch_t && t < glitch_t + GLITCH_LEN) wave = hi;
    else wave = (t < edge_t) ? lo : (t >= edge_t + ramp) ? hi : lo + (hi - lo) * (t - edge_t) / ramp;
  endfunction

  // Each bus carries 10 samples a clock, bit k of sample i on lane bit 10*k+i; sample 9 is the earliest. In single-
  // channel mode the four buses take turns (bus 1, 2, 3, 4, then the next sample time); in two-channel mode buses 1 and
  // 3 take turns on channel 0, and buses 2 and 4 on channel 1, which the downsampler inverts (both channels get the same
  // waveform). The clk lanes carry 341 (0101010101), the str lanes 0. (Built with a lookup table, since Icarus is slow
  // at writing single bits.)
  reg [119:0] spread [0:4095]; // a 12-bit value with bit k moved to bit 10*k
  integer ncyc = 0, per, t, v, b, s, k;
  reg [139:0] lvds1bits, lvds2bits, lvds3bits, lvds4bits, lb;
  function automatic [139:0] busword(input integer val); integer j; begin // val in all 10 samples of a bus
    busword = {4'b0000, 10'b0101010101, 120'd0};
    for (j = 0; j < 10; j = j + 1) busword = busword | (spread[val & 4095] << j);
  end endfunction
  reg [139:0] loword, hiword, nloword, nhiword;
  initial begin
    for (v = 0; v < 4096; v = v + 1) begin spread[v] = 0; for (k = 0; k < 12; k = k + 1) spread[v][10*k] = v[k]; end
    loword = busword(lo); hiword = busword(hi); nloword = busword(-lo); nhiword = busword(-hi);
  end
  always @(negedge clklvds) begin
    ncyc = ncyc + 1;
    per = two_ch ? 20 : 40;
    if (per*ncyc + per - 1 < edge_t && (per*ncyc + per - 1 < glitch_t || per*ncyc >= glitch_t + GLITCH_LEN)) begin // all lo
      lvds1bits = loword; lvds3bits = loword;
      lvds2bits = two_ch ? nloword : loword; lvds4bits = two_ch ? nloword : loword;
    end
    else if (per*ncyc >= edge_t + ramp) begin // all hi
      lvds1bits = hiword; lvds3bits = hiword;
      lvds2bits = two_ch ? nhiword : hiword; lvds4bits = two_ch ? nhiword : hiword;
    end
    else for (b = 0; b < 4; b = b + 1) begin
      lb = {4'b0000, 10'b0101010101, 120'd0};
      for (s = 0; s < 10; s = s + 1) begin // s: time slot; the bus's sample 9-s
        if (!two_ch) v = wave(40*ncyc + 4*s + b);
        else if (b % 2 == 0) v = wave(20*ncyc + 2*s + b/2);
        else v = -wave(20*ncyc + 2*s + (b-1)/2);
        lb = lb | (spread[v & 4095] << (9 - s));
      end
      case (b) 0: lvds1bits = lb; 1: lvds2bits = lb; 2: lvds3bits = lb; default: lvds4bits = lb; endcase
    end
  end

  // --- the data path
  wire signed [11:0] samplevalue [40];
  wire [559:0] lvdsbitsout, ram_q;
  wire [31:0] downsamplecounter, eventcounter, eventtime;
  wire ram_wr; wire [9:0] ram_wr_address, ram_rd_address, ram_address_triggered;
  wire [7:0] acqstate, downsamplemergingcounter_triggered; wire [8:0] triggerphase;
  wire [19:0] sample_triggered, sample1_triggered, sample2_triggered, sample3_triggered, sample4_triggered;
  wire signed [23:0] lowerthresh, upperthresh;
  wire [15:0] lengthtotake, prelengthtotake;
  wire triggerlive, didreadout, triggerchan, dorolling, highres;
  wire [7:0] triggertype, triggerToT, channeltype, downsamplemerging;
  wire [3:0] auxoutselector; wire [4:0] downsample; wire [1:0] firstlast;
  wire [7:0] trigger_options [2];
  wire [23:0] neo_color [2];
  wire lvdsout_trig, lvdsout_trig_b, auxout, led;

  downsampler ds (.clklvds(clklvds), .lvds1bits(lvds1bits), .lvds2bits(lvds2bits), .lvds3bits(lvds3bits),
    .lvds4bits(lvds4bits), .lvdsbitsout(lvdsbitsout), .downsamplecounter(downsamplecounter), .samplevalue(samplevalue),
    .channeltype(channeltype), .downsamplemerging(downsamplemerging), .highres(highres), .downsample(downsample));

  triggerer trig (.clklvds(clklvds), .rstn(1'b1), .ram_wr(ram_wr), .ram_wr_address(ram_wr_address),
    .samplevalue(samplevalue), .lvdsin_trig(1'b0), .lvdsout_trig(lvdsout_trig), .lvdsin_trig_b(1'b0),
    .lvdsout_trig_b(lvdsout_trig_b), .exttrigin(1'b0), .auxout(auxout), .led(led), .acqstate(acqstate),
    .eventcounter(eventcounter), .ram_address_triggered(ram_address_triggered), .sample_triggered(sample_triggered),
    .downsamplemergingcounter_triggered(downsamplemergingcounter_triggered), .triggerphase(triggerphase),
    .downsamplecounter(downsamplecounter), .eventtime(eventtime), .sample1_triggered(sample1_triggered),
    .sample2_triggered(sample2_triggered), .sample3_triggered(sample3_triggered), .sample4_triggered(sample4_triggered),
    .lowerthresh(lowerthresh), .upperthresh(upperthresh), .lengthtotake(lengthtotake), .prelengthtotake(prelengthtotake),
    .triggerlive(triggerlive), .didreadout(didreadout), .triggertype(triggertype), .triggerToT(triggerToT),
    .triggerchan(triggerchan), .dorolling(dorolling), .auxoutselector(auxoutselector), .channeltype(channeltype),
    .downsamplemerging(downsamplemerging), .downsample(downsample), .firstlast(firstlast),
    .trigger_options(trigger_options));

  rambuffer ram (.data(lvdsbitsout), .rdaddress(ram_rd_address), .rdclock(clk), .wraddress(ram_wr_address),
    .wrclock(clklvds), .wren(ram_wr), .q(ram_q));

  wire pllreset, clkswitch, reloadflash, flash_reset;
  // (no flash or remote update block: the startup's boot check gives up quickly and runs this image)
  command_processor #(.BOOTSEL_TIMEOUT(20'd2000), .RU_TIMEOUT(20'd500)) cp (
    .rstn(1'b1), .clk(clk), .clk50(clk50),
    .i_tready(i_tready), .i_tvalid(i_tvalid), .i_tdata(i_tdata),
    .o_tready(o_tready), .o_tvalid(o_tvalid), .o_tdata(o_tdata), .o_tkeep(o_tkeep), .o_tlast(o_tlast),
    .pllreset(pllreset), .clkswitch(clkswitch), .spirx(8'd0), .spitxready(1'b1), .spirxdv(1'b1), .lockinfo(4'd1),
    .ram_rd_address(ram_rd_address), .lvdsbitsin(ram_q), .overrange(4'd0), .boardin(8'd0), .lvdsin_spare(1'b0),
    .flash_reset(flash_reset), .flash_busy(1'b0), .flash_data_valid(1'b0), .flash_dataout(8'd0), .reloadflash(reloadflash),
    .ru_busy(1'b0), .ru_data_out(29'd0),
    .neo_color(neo_color),
    .lowerthresh(lowerthresh), .upperthresh(upperthresh), .lengthtotake(lengthtotake), .prelengthtotake(prelengthtotake),
    .triggerlive(triggerlive), .didreadout(didreadout), .triggertype(triggertype), .triggerToT(triggerToT),
    .triggerchan(triggerchan), .dorolling(dorolling), .auxoutselector(auxoutselector), .channeltype(channeltype),
    .downsamplemerging(downsamplemerging), .highres(highres), .downsample(downsample), .firstlast(firstlast),
    .trigger_options(trigger_options),
    .acqstate(acqstate), .eventcounter(eventcounter), .ram_address_triggered(ram_address_triggered),
    .sample_triggered(sample_triggered), .downsamplemergingcounter_triggered(downsamplemergingcounter_triggered),
    .triggerphase(triggerphase), .eventtime(eventtime), .phase_diff(16'd0), .phase_diff_b(16'd0),
    .sample1_triggered(sample1_triggered), .sample2_triggered(sample2_triggered), .sample3_triggered(sample3_triggered),
    .sample4_triggered(sample4_triggered));

  // --- helpers
  task sendb(input [7:0] x); begin txq[txq_tail % 8192] = x; txq_tail = txq_tail + 1; end endtask
  task send8(input [7:0] b0, b1, b2, b3, b4, b5, b6, b7); begin
    sendb(b0); sendb(b1); sendb(b2); sendb(b3); sendb(b4); sendb(b5); sendb(b6); sendb(b7);
  end endtask
  reg [31:0] r; reg got;
  task reply(input integer max_cycles); integer n; begin   // the next 32-bit word, waiting up to max_cycles of clk
    got = 0; n = 0;
    while (nresp <= nseen && n < max_cycles) begin @(posedge clk); n = n + 1; end
    if (nresp > nseen) begin r = resp[nseen % 4096]; nseen = nseen + 1; got = 1; end else r = 32'hDEADDEAD;
  end endtask
  task cycles(input integer n); repeat (n) @(posedge clk); endtask
  integer errors = 0;
  reg verbose = 0;
  initial verbose = $test$plusargs("verbose");
  always #20000 if (verbose) $display("t=%0t ns: acqstate %0d, cp state %0d, replies %0d, read %0d", $time, trig.acqstate, cp.state, nresp, nseen);
  task fail(input [8*80:1] what); begin errors = errors + 1; $display("ERROR %0s (t=%0t)", what, $time); end endtask

  // --- the software's settings (as in hardware_controller.py)
  localparam integer EXPECT_SAMPLES = 20, EXTRA = 5, TRIGGERPOS = 8, TRIGGERSHIFT = 2; // (short events, for speed)
  localparam integer TRIGGERLEVEL = 127, TRIGGERDELTA = 2;
  integer fplan, fdump, n, nev = 0, two, merging, dsamp, hres, offset, rmp, tot, delay, glitch, w, nwords, nwait;
  integer last_two = -1, last_merging = -1, last_ds = -1, last_hres = -1, last_tot = -1, last_delay = -1;
  reg [7:0] st, tp, dsmc;
  reg [31:0] post;
  reg [8*256:1] planfile, dumpfile;

  task arm_cmd; begin // command 1, as the software polls: trigger type 1 (rising edge), channel type, post-trigger length
    post = EXPECT_SAMPLES + EXTRA - TRIGGERPOS + 1 - tot; // (data_processor.readout_lengths, on a board triggering itself)
    send8(1, 1, two_ch, 99, post[7:0], post[15:8], post[23:16], post[31:24]);
  end endtask

  initial begin
    if (!$value$plusargs("plan=%s", planfile)) planfile = "acquisition_plan.txt";
    if (!$value$plusargs("dump=%s", dumpfile)) dumpfile = "acquisition_dump.txt";
    fplan = $fopen(planfile, "r"); fdump = $fopen(dumpfile, "w");
    if (fplan == 0) begin $display("ERROR can't open %0s", planfile); $finish; end

    n = 0; while (!i_tready && n < 200000) begin @(posedge clk); n = n + 1; end
    cycles(1000); nseen = nresp; // (the bootup SPI command's reply)
    send8(2, 0, 0, 0, 0, 0, 0, 0); reply(2000); $display("firmware version %0d", r);
    $fwrite(fdump, "VERSION %0d\n", r);
    $fwrite(fdump, "SETTINGS %0d %0d %0d %0d %0d\n", EXPECT_SAMPLES, EXTRA, TRIGGERPOS, TRIGGERLEVEL, TRIGGERDELTA);
    send8(2, 8, 0, 0, 100, 100, 100, 100); reply(2000);  // not rolling
    send8(2, 14, 0, 0, 99, 99, 99, 99); reply(2000);     // neither first nor last board
    send8(2, 10, 0, 0, 100, 100, 100, 100); reply(2000); // auxout off

    while (!$feof(fplan)) begin
      n = $fscanf(fplan, "%d %d %d %d %d %d %d %d %d\n", two, merging, dsamp, hres, offset, rmp, tot, delay, glitch);
      if (n == 9) begin
        two_ch = two; ramp = rmp; edge_t = NEVER; glitch_t = NEVER;
        if (two != last_two || merging != last_merging || dsamp != last_ds || hres != last_hres || tot != last_tot ||
            delay != last_delay) begin
          send8(9, dsamp, hres, merging, 100, 100, 100, 100); reply(2000);
          // (128: no runt rejection)
          send8(8, TRIGGERLEVEL + 1, TRIGGERDELTA, 0, TRIGGERPOS + TRIGGERSHIFT, tot, 0, 128); reply(2000);
          send8(2, 7, TRIGGERPOS + 5 + tot, 0, 0, 0, 0, 0); reply(2000); // (pre-trigger length, see readout_lengths)
          send8(2, 20, delay, 0, 0, 0, 0, 0); reply(2000); // trigger delay, no holdoff
          last_two = two; last_merging = merging; last_ds = dsamp; last_hres = hres; last_tot = tot; last_delay = delay;
        end
        // arm (the first command 1 once the triggerer is idle) and wait until it is armed: it has filled the pre-trigger
        // samples and seen the signal below the lower threshold (state 2), and now waits for it to go above the upper one
        nwait = 0;
        while (trig.acqstate != 2 && nwait < 400000) begin
          if (trig.acqstate == 0 || trig.acqstate == 251) begin arm_cmd; reply(2000); end
          cycles(20); nwait = nwait + 20;
        end
        if (trig.acqstate != 2) fail("never armed");
        // the edge: offset samples after the start of a merging group (and of a downsample group)
        @(negedge clklvds);
        while (!(trig.downsamplemergingcounter == 1 && trig.downsamplecounter == 1)) @(negedge clklvds);
        if (glitch >= 0) glitch_t = (ncyc + 4) * (two ? 20 : 40) + glitch;
        edge_t = (ncyc + 4) * (two ? 20 : 40) + offset;
        // poll as the software does, until the event is ready
        r = 0; nwait = 0;
        while (r[7:0] != 251 && nwait < 4000) begin cycles(50); arm_cmd; reply(2000); nwait = nwait + 1; end
        if (r[7:0] != 251) fail("no trigger");
        st = r[15:8];
        send8(2, 4, 100, 100, 100, 100, 100, 100); reply(2000); dsmc = r[7:0]; tp = r[15:8];
        nwords = (EXPECT_SAMPLES + EXTRA) * 2 * 50 / 4;
        post = nwords * 4;
        send8(0, 99, 99, 99, post[7:0], post[15:8], post[23:16], post[31:24]);
        $fwrite(fdump, "EVENT %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d\n", two, merging, dsamp, hres, offset,
                rmp, edge_t, st, tp, dsmc, nwords, tot, delay, glitch);
        for (w = 0; w < nwords; w = w + 1) begin
          reply(4000);
          if (!got) begin fail("readout short"); w = nwords; end
          $fwrite(fdump, "%08x\n", r);
        end
        edge_t = NEVER; glitch_t = NEVER;
        nev = nev + 1;
      end
    end
    $fwrite(fdump, "END %0d %0d\n", nev, errors);
    $fclose(fdump);
    $display("SUMMARY %0d events, %0d errors", nev, errors);
    $finish;
  end
endmodule
