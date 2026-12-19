// Icarus Verilog testbench of up to 3 boards chained by LVDS sync cables, each wired as in coincidence.bdf (downsampler,
// triggerer, RAM, command processor, and the two phase detectors), with the delays of the LVDS trigger paths and of the
// chained clocks taken from the timing analysis of the firmware build (see multiboard_check.py, which writes them as
// plusargs), and of the cables. It runs the commands of a plan file, so multiboard_check.py can do what the software
// does (calibrate the LVDS trigger delays from the phase detectors, then take events) and check where each board's data
// put an edge that all boards see at the same time. Run with run_multiboard_tb.sh.
//
// The clocks: each board's c1 (the triggerer's clock, as at its registers) is R below plus its LVDS phase steps, and
// the samples it gets at an edge of c1 are the ADC's from a pipeline delay before that edge, less the steps, plus where
// its samples are (data, in ns): a word is the bits c0 caught before the edge of c1, which are the same while c0 stays
// in the same eye of the ADC's bits, so the samples move by whole bits of steps, and by half bits with the phase of
// the ADC's output after a PLL reset (see the software's lvds_sync, data_steps). Board 0
// runs on its own oscillator; each next board's R follows from the board before's c1 at its lvdsout_clk pin, the
// cable, and its PLL (which puts c1 at the registers a fixed time after the lvdsin_clk pin), less the steps it makes
// to undo the steps of the board before (the software's compensation), when those are on.
//
// Plan lines:
//   CMD b c0 c1 c2 c3 c4 c5 c6 c7   send the command to board b, dump its reply ("REPLY b value")
//   POLL b tt ct                    the trigger type and channel type board b is polled with (command 1)
//   EVENT edge_ns ramp_ns sma_ns readout
//       arms the boards, puts the edge (lo to hi over ramp_ns) at edge_ns after board 0's next clock edge, and a pulse
//       on the SMA input of every board at sma_ns after it (if sma_ns >= 0); waits for all boards' events, and dumps
//       "EVENT b acqstate sample_triggered" and "PREDATA b reply" for each, and their data if readout
//   END
`timescale 1ns/1ps

module mb_board #(parameter integer IDX = 0) (
   input clklvds, input clkfast, input clk,
   input lvdsin_trig_pin, input lvdsin_trig_b_pin, input exttrigin,
   output reg lvdsout_trig_pin = 0, output reg lvdsout_trig_b_pin = 0
);
  // delays (ns), from c1 at the registers to the output pins, and from the input pins to the registers
  real d_out_trig = 5, d_out_trigb = 4, d_in_trig = 7, d_in_trigb = 7, d_pd_trig = 7, d_pdn_trig = 7, d_pd_trigb = 7,
       d_pdn_trigb = 7, d_start_trig = 1, d_start_trigb = 1;
  localparam integer LO = -1000, HI = 1000; // (as multiboard_tb's)
  real pipe_ns = 100; // from a sample's time to the c1 edge after which it is in the triggerer
  initial begin
    if ($value$plusargs("d_out_trig=%f", d_out_trig)) ; if ($value$plusargs("d_out_trigb=%f", d_out_trigb)) ;
    if ($value$plusargs("d_in_trig=%f", d_in_trig)) ; if ($value$plusargs("d_in_trigb=%f", d_in_trigb)) ;
    if ($value$plusargs("d_pd_trig=%f", d_pd_trig)) ; if ($value$plusargs("d_pdn_trig=%f", d_pdn_trig)) ;
    if ($value$plusargs("d_pd_trigb=%f", d_pd_trigb)) ; if ($value$plusargs("d_pdn_trigb=%f", d_pdn_trigb)) ;
    if ($value$plusargs("d_start_trig=%f", d_start_trig)) ; if ($value$plusargs("d_start_trigb=%f", d_start_trigb)) ;
  end

  // --- transport delays of the LVDS trigger paths
  wire lvdsout_trig, lvdsout_trig_b;
  reg in_trig = 0, in_trig_b = 0, pd_trig = 0, pdn_trig = 0, pd_trigb = 0, pdn_trigb = 0;
  reg st_trig = 0, st_trigb = 0;
  always @(lvdsout_trig) begin
    lvdsout_trig_pin <= #(d_out_trig) lvdsout_trig; st_trig <= #(d_start_trig) lvdsout_trig;
  end
  always @(lvdsout_trig_b) begin
    lvdsout_trig_b_pin <= #(d_out_trigb) lvdsout_trig_b; st_trigb <= #(d_start_trigb) lvdsout_trig_b;
  end
  always @(lvdsin_trig_pin) begin
    in_trig <= #(d_in_trig) lvdsin_trig_pin; pd_trig <= #(d_pd_trig) lvdsin_trig_pin;
    pdn_trig <= #(d_pdn_trig) lvdsin_trig_pin;
  end
  always @(lvdsin_trig_b_pin) begin
    in_trig_b <= #(d_in_trigb) lvdsin_trig_b_pin; pd_trigb <= #(d_pd_trigb) lvdsin_trig_b_pin;
    pdn_trigb <= #(d_pdn_trigb) lvdsin_trig_b_pin;
  end

  // --- USB: bytes to the board, 32-bit words from it
  reg [7:0] txq [0:8191]; integer txq_head = 0, txq_tail = 0;
  wire i_tready; wire i_tvalid = (txq_head != txq_tail); wire [7:0] i_tdata = txq[txq_head % 8192];
  always @(posedge clk) if (i_tvalid && i_tready) txq_head <= txq_head + 1;
  wire o_tvalid; wire [31:0] o_tdata; wire [3:0] o_tkeep; wire o_tlast; reg o_tready = 1;
  reg [31:0] resp [0:4095]; integer nresp = 0, nseen = 0;
  always @(posedge clk) if (o_tvalid && o_tready && o_tkeep != 0) begin resp[nresp % 4096] <= o_tdata; nresp <= nresp + 1; end
  task sendb(input [7:0] x); begin txq[txq_tail % 8192] = x; txq_tail = txq_tail + 1; end endtask
  task send8(input [7:0] b0, b1, b2, b3, b4, b5, b6, b7); begin
    sendb(b0); sendb(b1); sendb(b2); sendb(b3); sendb(b4); sendb(b5); sendb(b6); sendb(b7);
  end endtask
  reg [31:0] r; reg got;
  task reply(input integer max_cycles); integer n; begin
    got = 0; n = 0;
    while (nresp <= nseen && n < max_cycles) begin @(posedge clk); n = n + 1; end
    if (nresp > nseen) begin r = resp[nseen % 4096]; nseen = nseen + 1; got = 1; end else r = 32'hDEADDEAD;
  end endtask

  // --- the ADC: samples of multiboard_tb's waveform at this board's sample times (single-channel mode)
  reg [119:0] spread [0:4095]; // a 12-bit value with bit k moved to bit 10*k
  integer v, k, s, b;
  reg [139:0] lvds1bits, lvds2bits, lvds3bits, lvds4bits, lb, loword, hiword;
  function automatic [139:0] busword(input integer val); integer j; begin
    busword = {4'b0000, 10'b0101010101, 120'd0};
    for (j = 0; j < 10; j = j + 1) busword = busword | (spread[val & 4095] << j);
  end endfunction
  initial begin
    for (v = 0; v < 4096; v = v + 1) begin spread[v] = 0; for (k = 0; k < 12; k = k + 1) spread[v][10*k] = v[k]; end
    loword = busword(LO); hiword = busword(HI);
    lvds1bits = loword; lvds2bits = loword; lvds3bits = loword; lvds4bits = loword;
  end
  always @(posedge didreadout) if (multiboard_tb.verbose) $display("t=%0t: board %0d didreadout", $time, IDX);
  always @(trig.acqstate) if (multiboard_tb.verbose) $display("t=%0t: board %0d acqstate %0d", $time, IDX, trig.acqstate);
  real t0; // the time of the first sample of the samples the triggerer gets at the next c1 edge
  always @(negedge clklvds) begin
    t0 = $realtime + 6.25 - pipe_ns - multiboard_tb.step[IDX] + multiboard_tb.data[IDX];
    if (t0 + 39 * 0.3125 < multiboard_tb.edge_abs) begin
      lvds1bits = loword; lvds2bits = loword; lvds3bits = loword; lvds4bits = loword;
    end
    else if (t0 >= multiboard_tb.edge_abs + multiboard_tb.ramp_ns) begin
      lvds1bits = hiword; lvds2bits = hiword; lvds3bits = hiword; lvds4bits = hiword;
    end
    else for (b = 0; b < 4; b = b + 1) begin
      lb = {4'b0000, 10'b0101010101, 120'd0};
      for (s = 0; s < 10; s = s + 1) begin // s: time slot; the bus's sample 9-s
        v = multiboard_tb.wave(t0 + (4 * s + b) * 0.3125);
        lb = lb | (spread[v & 4095] << (9 - s));
      end
      case (b) 0: lvds1bits = lb; 1: lvds2bits = lb; 2: lvds3bits = lb; default: lvds4bits = lb; endcase
    end
  end

  // --- the data path, as in acquisition_tb.v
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
  wire auxout, led;

  downsampler ds (.clklvds(clklvds), .lvds1bits(lvds1bits), .lvds2bits(lvds2bits), .lvds3bits(lvds3bits),
    .lvds4bits(lvds4bits), .lvdsbitsout(lvdsbitsout), .downsamplecounter(downsamplecounter), .samplevalue(samplevalue),
    .channeltype(channeltype), .downsamplemerging(downsamplemerging), .highres(highres), .downsample(downsample));

  triggerer trig (.clklvds(clklvds), .rstn(1'b1), .ram_wr(ram_wr), .ram_wr_address(ram_wr_address),
    .samplevalue(samplevalue), .lvdsin_trig(in_trig), .lvdsout_trig(lvdsout_trig), .lvdsin_trig_b(in_trig_b),
    .lvdsout_trig_b(lvdsout_trig_b), .exttrigin(exttrigin), .auxout(auxout), .led(led), .acqstate(acqstate),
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

  // the phase detectors: inst7 (start lvdsout_trig, stop lvdsin_trig_b) and inst10 (start lvdsout_trig_b, stop
  // lvdsin_trig). The rising- and falling-edge halves have their own paths from the stop input, so each is simulated
  // twice, with the delay of one half, and that half's bits taken. (start goes to start_s1 alone, for both.)
  wire [15:0] pd7p, pd7n, pd10p, pd10n;
  phase_detector inst7p (.clk_fast(clkfast), .stop(pd_trigb), .start(st_trig), .phase_diff(pd7p));
  phase_detector inst7n (.clk_fast(clkfast), .stop(pdn_trigb), .start(st_trig), .phase_diff(pd7n));
  phase_detector inst10p (.clk_fast(clkfast), .stop(pd_trig), .start(st_trigb), .phase_diff(pd10p));
  phase_detector inst10n (.clk_fast(clkfast), .stop(pdn_trig), .start(st_trigb), .phase_diff(pd10n));
  wire [15:0] phase_diff = {pd7p[15:14], pd7n[13:12], pd7p[11:0]};
  wire [15:0] phase_diff_b = {pd10p[15:14], pd10n[13:12], pd10p[11:0]};

  wire pllreset, clkswitch, reloadflash, flash_reset;
  // (no flash or remote update block: the startup's boot check gives up quickly and runs this image)
  command_processor #(.BOOTSEL_TIMEOUT(20'd2000), .RU_TIMEOUT(20'd500)) cp (
    .rstn(1'b1), .clk(clk), .clk50(clk),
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
    .triggerphase(triggerphase), .eventtime(eventtime), .phase_diff(phase_diff), .phase_diff_b(phase_diff_b),
    .sample1_triggered(sample1_triggered), .sample2_triggered(sample2_triggered), .sample3_triggered(sample3_triggered),
    .sample4_triggered(sample4_triggered));
endmodule


module multiboard_tb;
  localparam integer NB = 3;
  integer nboards = 2;
  // the analog waveform all boards see: lo until edge_abs, then a ramp to hi over ramp_ns
  localparam integer lo = -1000, hi = 1000; // (as mb_board's)
  real edge_abs = 1.0e12, ramp_ns = 2.5;
  function automatic integer wave(input real t);
    if (t < edge_abs) wave = lo;
    else if (t >= edge_abs + ramp_ns) wave = hi;
    else wave = lo + $rtoi((hi - lo) * (t - edge_abs) / ramp_ns);
  endfunction

  // --- clocks. delays (ns): c1 at the registers to the lvdsout_clk pin, and the lvdsin_clk pin to c1 at the registers;
  // c3 at the phase detectors relative to c1 at the registers (without phase steps); per cable (board i to i+1) its
  // delay for the clock and for each trigger direction; per board its phase steps and where its samples are (in ns)
  real d_out_clk = 1.5, d_clkin_c1 = 1.8, c3_ofs = 0;
  real cab_clk [0:NB-1], cab_fwd [0:NB-1], cab_bwd [0:NB-1], step [0:NB-1], data [0:NB-1], rgrid [0:NB-1];
  integer comp = 1;
  reg [NB-1:0] c1 = 0, c3 = 0;
  reg clk = 0; always #10 clk = ~clk; // the command processors' clock (asynchronous to the others)
  integer i;
  real tmp;
  reg [8*32:1] name;
  initial begin
    for (i = 0; i < NB; i = i + 1) begin cab_clk[i] = 1.0; cab_fwd[i] = 1.0; cab_bwd[i] = 1.0; step[i] = 0; data[i] = 0; end
    if ($value$plusargs("nboards=%d", nboards)) ;
    if ($value$plusargs("d_out_clk=%f", d_out_clk)) ; if ($value$plusargs("d_clkin_c1=%f", d_clkin_c1)) ;
    if ($value$plusargs("c3_ofs=%f", c3_ofs)) ; if ($value$plusargs("comp=%d", comp)) ;
    for (i = 0; i < NB; i = i + 1) begin // (per cable and per board: arrays can't take plusargs directly)
      $sformat(name, "cab_clk%0d=%%f", i); if ($value$plusargs(name, tmp)) cab_clk[i] = tmp;
      $sformat(name, "cab_fwd%0d=%%f", i); if ($value$plusargs(name, tmp)) cab_fwd[i] = tmp;
      $sformat(name, "cab_bwd%0d=%%f", i); if ($value$plusargs(name, tmp)) cab_bwd[i] = tmp;
      $sformat(name, "step%0d=%%f", i); if ($value$plusargs(name, tmp)) step[i] = tmp;
      $sformat(name, "data%0d=%%f", i); if ($value$plusargs(name, tmp)) data[i] = tmp; else data[i] = step[i];
    end
    rgrid[0] = 3.0;
    for (i = 1; i < NB; i = i + 1)
      rgrid[i] = rgrid[i-1] + step[i-1] + d_out_clk + cab_clk[i-1] + d_clkin_c1 - (comp ? step[i-1] : 0.0);
    for (i = 0; i < NB; i = i + 1) $display("board %0d: R %f ns, c1 %f ns (mod 12.5)", i, rgrid[i],
                                             rgrid[i] + step[i] - 12.5 * $floor((rgrid[i] + step[i]) / 12.5));
    // the clocks, from their phases (those of boards not used stay off; the phase detectors' run only from when the
    // boards are armed until the event is ready, see c3_on)
    fork
      begin #(rgrid[0] + step[0] - 12.5 * $floor((rgrid[0] + step[0]) / 12.5)); forever #6.25 c1[0] = ~c1[0]; end
      begin #(rgrid[1] + step[1] - 12.5 * $floor((rgrid[1] + step[1]) / 12.5)); forever #6.25 c1[1] = ~c1[1]; end
      begin if (nboards > 2) begin #(rgrid[2] + step[2] - 12.5 * $floor((rgrid[2] + step[2]) / 12.5));
            forever #6.25 c1[2] = ~c1[2]; end end
      // (c3 is stepped with c1, see HardwareController.do_phase)
      begin #(rgrid[0] + step[0] + c3_ofs - 2.5 * $floor((rgrid[0] + step[0] + c3_ofs) / 2.5)); forever #1.25 c3[0] = ~c3[0]; end
      begin #(rgrid[1] + step[1] + c3_ofs - 2.5 * $floor((rgrid[1] + step[1] + c3_ofs) / 2.5)); forever #1.25 c3[1] = ~c3[1]; end
      begin if (nboards > 2) begin #(rgrid[2] + step[2] + c3_ofs - 2.5 * $floor((rgrid[2] + step[2] + c3_ofs) / 2.5));
            forever #1.25 c3[2] = ~c3[2]; end end
    join_none
  end
  // (the phase detectors' clocks run only from when the boards are armed until the event is ready, which makes the
  // simulation much faster; each switched while it is low, so it never makes a short pulse; +c3always to keep them on)
  reg c3_on = 0, c3always = 0;
  reg [NB-1:0] c3en = 0;
  initial c3always = $test$plusargs("c3always");
  always @(negedge c3[0]) c3en[0] <= c3_on || c3always;
  always @(negedge c3[1]) c3en[1] <= c3_on || c3always;
  always @(negedge c3[2]) c3en[2] <= c3_on || c3always;
  wire [NB-1:0] c3g = c3 & c3en;

  // --- the boards and cables (board i's lvdsout_trig goes to board i+1's lvdsin_trig, and board i+1's lvdsout_trig_b
  // to board i's lvdsin_trig_b)
  wire [NB-1:0] out_trig, out_trig_b;
  reg [NB-1:0] in_trig = 0, in_trig_b = 0, sma = 0;
  always @(out_trig[0]) in_trig[1] <= #(cab_fwd[0]) out_trig[0];
  always @(out_trig[1]) in_trig[2] <= #(cab_fwd[1]) out_trig[1];
  always @(out_trig_b[1]) in_trig_b[0] <= #(cab_bwd[0]) out_trig_b[1];
  always @(out_trig_b[2]) in_trig_b[1] <= #(cab_bwd[1]) out_trig_b[2];
  mb_board #(0) b0 (.clklvds(c1[0]), .clkfast(c3g[0]), .clk(clk), .lvdsin_trig_pin(in_trig[0]),
    .lvdsin_trig_b_pin(in_trig_b[0]), .exttrigin(sma[0]), .lvdsout_trig_pin(out_trig[0]), .lvdsout_trig_b_pin(out_trig_b[0]));
  mb_board #(1) b1 (.clklvds(c1[1]), .clkfast(c3g[1]), .clk(clk), .lvdsin_trig_pin(in_trig[1]),
    .lvdsin_trig_b_pin(in_trig_b[1]), .exttrigin(sma[1]), .lvdsout_trig_pin(out_trig[1]), .lvdsout_trig_b_pin(out_trig_b[1]));
  mb_board #(2) b2 (.clklvds(c1[2]), .clkfast(c3g[2]), .clk(clk), .lvdsin_trig_pin(in_trig[2]),
    .lvdsin_trig_b_pin(in_trig_b[2]), .exttrigin(sma[2]), .lvdsout_trig_pin(out_trig[2]), .lvdsout_trig_b_pin(out_trig_b[2]));

  // --- per-board helpers
  reg [31:0] r; reg got;
  task bsend(input integer bd, input [7:0] x0, x1, x2, x3, x4, x5, x6, x7); begin
    case (bd) 0: b0.send8(x0, x1, x2, x3, x4, x5, x6, x7); 1: b1.send8(x0, x1, x2, x3, x4, x5, x6, x7);
      default: b2.send8(x0, x1, x2, x3, x4, x5, x6, x7); endcase
  end endtask
  task breply(input integer bd, input integer max_cycles); begin
    case (bd) 0: begin b0.reply(max_cycles); r = b0.r; got = b0.got; end
      1: begin b1.reply(max_cycles); r = b1.r; got = b1.got; end
      default: begin b2.reply(max_cycles); r = b2.r; got = b2.got; end endcase
  end endtask
  function [7:0] bacq(input integer bd);
    case (bd) 0: bacq = b0.trig.acqstate; 1: bacq = b1.trig.acqstate; default: bacq = b2.trig.acqstate; endcase
  endfunction

  // --- the plan
  integer EXPECT_SAMPLES = 20, EXTRA = 5, TRIGGERPOS = 8; // (as in acquisition_tb.v; +expect=, +triggerpos= for long cables)
  reg [7:0] poll_tt [0:NB-1], poll_ct [0:NB-1];
  integer fplan, fdump, n, bd, c [0:7], nwait, w, nwords, readout, errors = 0, nev = 0;
  real e_ns, rmp, sma_ns, tnow;
  reg [8*16:1] op;
  reg [8*256:1] planfile, dumpfile;
  reg [31:0] post;
  reg [NB-1:0] done;
  reg verbose = 0;
  initial verbose = $test$plusargs("verbose");
  always #20000 if (verbose) $display("t=%0t: acqstates %0d %0d %0d", $time, bacq(0), bacq(1), bacq(2));
  task arm_cmd(input integer bd); begin
    post = EXPECT_SAMPLES + EXTRA - TRIGGERPOS + 1;
    bsend(bd, 1, poll_tt[bd], poll_ct[bd], 99, post[7:0], post[15:8], post[23:16], post[31:24]);
  end endtask
  function armed(input integer bd); // waiting for its trigger
    case (poll_tt[bd]) 1, 2: armed = (bacq(bd) == 2); 3, 30: armed = (bacq(bd) == 5); 5: armed = (bacq(bd) == 7);
      default: armed = 1; endcase
  endfunction

  initial begin
    for (i = 0; i < NB; i = i + 1) begin poll_tt[i] = 1; poll_ct[i] = 0; end
    if ($value$plusargs("expect=%d", EXPECT_SAMPLES)) ; if ($value$plusargs("triggerpos=%d", TRIGGERPOS)) ;
    if (!$value$plusargs("plan=%s", planfile)) planfile = "multiboard_plan.txt";
    if (!$value$plusargs("dump=%s", dumpfile)) dumpfile = "multiboard_dump.txt";
    fplan = $fopen(planfile, "r"); fdump = $fopen(dumpfile, "w");
    if (fplan == 0) begin $display("ERROR can't open %0s", planfile); $finish; end
    #1;
    n = 0; while (!(b0.i_tready && b1.i_tready) && n < 200000) begin @(posedge clk); n = n + 1; end
    repeat (1000) @(posedge clk);
    b0.nseen = b0.nresp; b1.nseen = b1.nresp; b2.nseen = b2.nresp; // (the bootup SPI commands' replies)
    $display("t=%0t: boards up", $time);
    for (i = 0; i < NB; i = i + 1) $fwrite(fdump, "RGRID %0d %f %f\n", i, rgrid[i], step[i]);
    while (!$feof(fplan)) begin
      n = $fscanf(fplan, "%s", op);
      if (n != 1) ;
      else if (op == "CMD") begin
        n = $fscanf(fplan, "%d %d %d %d %d %d %d %d %d\n", bd, c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]);
        bsend(bd, c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]); breply(bd, 4000);
        if (!got) begin errors = errors + 1; $display("ERROR no reply from board %0d", bd); end
        $fwrite(fdump, "REPLY %0d %0d\n", bd, r);
      end
      else if (op == "POLL") begin
        n = $fscanf(fplan, "%d %d %d\n", bd, c[0], c[1]);
        poll_tt[bd] = c[0]; poll_ct[bd] = c[1];
      end
      else if (op == "EVENT") begin
        n = $fscanf(fplan, "%f %f %f %d\n", e_ns, rmp, sma_ns, readout);
        // arm all boards (the first command 1 once a triggerer is idle) and wait until all are armed
        nwait = 0;
        while (!(armed(0) && armed(1) && (nboards < 3 || armed(2))) && nwait < 40000) begin
          for (bd = 0; bd < nboards; bd = bd + 1)
            if (bacq(bd) == 0 || bacq(bd) == 251) begin arm_cmd(bd); breply(bd, 2000); end
          repeat (20) @(posedge clk); nwait = nwait + 20;
        end
        if (nwait >= 40000) begin errors = errors + 1; $display("ERROR never armed: %0d %0d %0d", bacq(0), bacq(1), bacq(2)); end
        c3_on = 1; #500;
        @(posedge c1[0]); tnow = $realtime;
        ramp_ns = rmp; edge_abs = tnow + e_ns;
        if (sma_ns >= 0) begin
          fork begin #(e_ns + sma_ns) sma = {NB{1'b1}}; #200 sma = 0; end join_none
        end
        // poll as the software does, until every board's event is ready
        done = 0; nwait = 0;
        while (done != ((1 << nboards) - 1) && nwait < 400) begin
          repeat (50) @(posedge clk);
          for (bd = 0; bd < nboards; bd = bd + 1) if (!done[bd]) begin
            arm_cmd(bd); breply(bd, 2000);
            if (r[7:0] == 251) begin done[bd] = 1; $fwrite(fdump, "EVENT %0d %0d %0d\n", bd, r[7:0], r[15:8]); end
          end
          nwait = nwait + 1;
        end
        for (bd = 0; bd < nboards; bd = bd + 1) if (!done[bd]) begin
          $fwrite(fdump, "EVENT %0d %0d %0d\n", bd, bacq(bd), 255); $display("board %0d missed the event", bd);
        end
        c3_on = 0;
        $fwrite(fdump, "EDGE %f %f\n", edge_abs, ramp_ns);
        for (bd = 0; bd < nboards; bd = bd + 1) if (done[bd]) begin
          bsend(bd, 2, 4, 100, 100, 100, 100, 100, 100); breply(bd, 2000);
          $fwrite(fdump, "PREDATA %0d %0d\n", bd, r);
        end
        if (readout) begin for (bd = 0; bd < nboards; bd = bd + 1) if (done[bd]) begin
          nwords = (EXPECT_SAMPLES + EXTRA) * 2 * 50 / 4;
          post = nwords * 4;
          bsend(bd, 0, 99, 99, 99, post[7:0], post[15:8], post[23:16], post[31:24]);
          $fwrite(fdump, "DATA %0d %0d\n", bd, nwords);
          for (w = 0; w < nwords; w = w + 1) begin
            breply(bd, 4000);
            if (!got) begin errors = errors + 1; $display("ERROR readout short"); w = nwords; end
            $fwrite(fdump, "%08x\n", r);
          end
        end end
        else begin for (bd = 0; bd < nboards; bd = bd + 1) if (done[bd]) begin // (a short readout, which re-arms it)
          bsend(bd, 0, 99, 99, 99, 4, 0, 0, 0); breply(bd, 4000);
        end end
        edge_abs = 1.0e12;
        nev = nev + 1;
        if (verbose) $display("t=%0t: event %0d done", $time, nev);
        $fflush(fdump);
      end
      else if (op == "END") begin
        n = 0;
      end
    end
    $fwrite(fdump, "END %0d %0d\n", nev, errors);
    $fclose(fdump);
    $display("SUMMARY %0d events, %0d errors", nev, errors);
    $finish;
  end
endmodule
