`timescale 1ns/1ps
// Tests phase_detector.v: random measurements of both kinds, random times apart. As on the board, start comes a fixed
// time after an edge of the 80 MHz clock (every fifth edge of the 400 MHz one, from the same PLL), and stop at any time
// (from another board). Each must count once (phase_diff[15:14] goes up by one) and measure the time between the
// edges (decoded as the software does, lvds_sync.decode_phase_diff) to within its resolution: half a tick, at the end
// that isn't in step with the clock (the counts on the rising edges alone would be within one).
// Run: iverilog -g2012 -o phase_detector_tb.vvp phase_detector_tb.v ../phase_detector.v && vvp -n phase_detector_tb.vvp
module phase_detector_tb;
  reg clk = 0, start = 0, stop = 0;
  wire [15:0] pd;
  phase_detector dut (.clk_fast(clk), .stop(stop), .start(start), .phase_diff(pd));
  always #1.25 clk = ~clk; // 400 MHz
  integer tick = 0;
  always @(posedge clk) tick = tick + 1;
  localparam real DSTART = 1.2; // (from the 80 MHz clock's edge, within the window coincidence.sdc gives the path)
  task c1_edge; begin @(posedge clk); while (tick % 5 != 0) @(posedge clk); end endtask

  integer seed = 1, k, errors = 0, nfirst = 0, nsecond = 0, rising, d, kind = 0;
  reg [1:0] nmeas;
  real dt, decoded, res, resmin [0:1], resmax [0:1], gap, tstop;

  initial begin
    if ($value$plusargs("seed=%d", seed)) ;
    resmin[0] = 1e9; resmax[0] = -1e9; resmin[1] = 1e9; resmax[1] = -1e9;
    #1000;
    // (the first measurement after power-up has no count before it: the software takes the ones after it)
    stop = 1; #25 stop = 0; #300;
    nmeas = pd[15:14];
    for (k = 0; k < 3000; k = k + 1) begin
      // runs of the same kind, as a board measures in the calibration; between them, measurements of the other kind
      kind = ($urandom(seed) % 8 == 0) ? !kind : kind;
      seed = seed + 1;
      gap = 200 + ($urandom(seed) % 100000) / 100.0; seed = seed + 1; // (so the counters wrap at any phase)
      #(gap);
      if (kind == 0) begin
        // first kind: this board sent the trigger (start, a clock long), stop is its echo, up to 1 us later
        dt = 15 + ($urandom(seed) % 100000) / 100.0; seed = seed + 1;
        c1_edge; #(DSTART);
        start = 1; #12.5 start = 0; #(dt - 12.5) stop = 1; #25 stop = 0;
        // (from the end of start to the end of stop)
        dt = dt - 12.5 + 25;
      end else begin
        // second kind: a trigger arrived (stop, three clocks long), caught at a clock edge, and echoed (start) at the
        // edge after it
        stop = 1; tstop = $realtime;
        c1_edge; c1_edge; #(DSTART);
        dt = $realtime - tstop;
        start = 1;
        fork #(37.5 - dt) stop = 0; #12.5 start = 0; join
      end
      #100;
      if (pd[15:14] != nmeas + 2'd1) begin
        errors = errors + 1;
        $display("ERROR %0d: kind %0d, dt %f: count %0d after %0d", k, kind + 1, dt, pd[15:14], nmeas);
      end
      nmeas = pd[15:14];
      rising = pd[11:0];
      d = (pd[13:12] - rising + 1) & 3;
      if (d == 3) begin errors = errors + 1; $display("ERROR %0d: kind %0d, dt %f: falling count off (%h)", k, kind + 1, dt, pd); end
      else begin
        decoded = rising + (d - 1) / 2.0;
        res = decoded - dt / 2.5;
        if (res < -2 || res > 0.5) begin // (it measures the ticks less one, give or take the start's phase)
          errors = errors + 1; $display("ERROR %0d: kind %0d, dt %f: measured %f", k, kind + 1, dt, decoded);
        end
        if (res < resmin[kind]) resmin[kind] = res;
        if (res > resmax[kind]) resmax[kind] = res;
        if (kind == 0) nfirst = nfirst + 1; else nsecond = nsecond + 1;
      end
    end
    for (k = 0; k < 2; k = k + 1) begin
      $display("kind %0d: %0d measurements, decoded less the time (ticks) from %f to %f", k + 1, k ? nsecond : nfirst,
               resmin[k], resmax[k]);
      if (resmax[k] - resmin[k] > 0.51) begin errors = errors + 1; $display("ERROR more than half a tick"); end
      if (resmax[k] - resmin[k] < 0.4) begin errors = errors + 1; $display("ERROR too few phases tried"); end
    end
    if (errors == 0) $display("PASS"); else $display("FAIL: %0d errors", errors);
    $finish;
  end
endmodule
