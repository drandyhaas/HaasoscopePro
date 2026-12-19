// Icarus Verilog testbench of triggerer.v's trigger delay (state 242): a delayed edge trigger fires, and the triggerer
// doesn't stay waiting for good when the settings change while it waits: the downsample merging lowered below the
// trigger's place in its merging group (the time base made faster), or the trigger type changed. It goes back to the
// start (state 0) and takes the next event. Run with run_triggerer_delay_tb.sh.
`timescale 1ns/1ps
module triggerer_delay_tb;
  reg clk = 0; always #6.25 clk = ~clk; // 80 MHz
  reg signed [11:0] sv [40];
  reg signed [23:0] lowerthresh, upperthresh;
  reg [15:0] lengthtotake = 10, prelengthtotake = 5;
  reg triggerlive = 0, didreadout = 0, triggerchan = 0, dorolling = 0;
  reg [7:0] triggertype = 0, triggerToT = 0, channeltype = 0, downsamplemerging = 1;
  reg [3:0] auxoutselector = 0; reg [4:0] downsample = 0; reg [1:0] firstlast = 0;
  reg [7:0] trigger_options [2];
  wire ram_wr; wire [9:0] ram_wr_address, ram_address_triggered;
  wire [7:0] acqstate, dsmct; wire [8:0] triggerphase; wire [19:0] st, s1, s2, s3, s4;
  wire [31:0] eventcounter, downsamplecounter, eventtime;
  wire lo1, lo2, auxout, led;
  triggerer t (.clklvds(clk), .rstn(1'b1), .ram_wr(ram_wr), .ram_wr_address(ram_wr_address), .samplevalue(sv),
    .lvdsin_trig(1'b0), .lvdsout_trig(lo1), .lvdsin_trig_b(1'b0), .lvdsout_trig_b(lo2), .exttrigin(1'b0),
    .auxout(auxout), .led(led), .acqstate(acqstate), .eventcounter(eventcounter),
    .ram_address_triggered(ram_address_triggered), .sample_triggered(st), .downsamplemergingcounter_triggered(dsmct),
    .triggerphase(triggerphase), .downsamplecounter(downsamplecounter), .eventtime(eventtime),
    .sample1_triggered(s1), .sample2_triggered(s2), .sample3_triggered(s3), .sample4_triggered(s4),
    .lowerthresh(lowerthresh), .upperthresh(upperthresh), .lengthtotake(lengthtotake),
    .prelengthtotake(prelengthtotake), .triggerlive(triggerlive), .didreadout(didreadout), .triggertype(triggertype),
    .triggerToT(triggerToT), .triggerchan(triggerchan), .dorolling(dorolling), .auxoutselector(auxoutselector),
    .channeltype(channeltype), .downsamplemerging(downsamplemerging), .downsample(downsample), .firstlast(firstlast),
    .trigger_options(trigger_options));

  integer i, n, fails = 0, passes = 0;
  task setall(input integer v); for (i = 0; i < 40; i = i + 1) sv[i] = v; endtask
  task check(input ok, input [8*80:1] what); begin
    if (ok) begin passes = passes + 1; $display("PASS %0s", what); end
    else begin fails = fails + 1; $display("FAIL %0s (acqstate %0d)", what, acqstate); end
  end endtask
  task arm; begin @(negedge clk); triggerlive = 1; repeat (6) @(negedge clk); triggerlive = 0; end endtask
  task readout; begin @(negedge clk); didreadout = 1; repeat (6) @(negedge clk); didreadout = 0; end endtask
  task wait_state(input [7:0] s, input integer max); begin
    n = 0; while (acqstate != s && n < max) begin @(negedge clk); n = n + 1; end
  end endtask
  // arm, then an edge while the merging counter is at `at`: the trigger waits in 242 (trigger delay 20 RAM words)
  task edge_into_242(input [7:0] at); begin
    setall(-1000); arm; wait_state(2, 100000);
    while (t.downsamplemergingcounter != at) @(negedge clk);
    setall(1000); wait_state(242, 1000);
  end endtask
  // back to state 0 and through an event with the current settings
  task next_event_ok(input [8*80:1] what); begin
    wait_state(0, 100); check(acqstate == 0, what);
    edge_into_242(1); wait_state(251, 200000); check(acqstate == 251, "  and the next event fires");
    readout; wait_state(0, 100);
  end endtask

  initial begin
    lowerthresh = {-12'sd2048, -12'sd100}; upperthresh = {12'sd2047, 12'sd100};
    trigger_options[0] = 20; trigger_options[1] = 0; // a trigger delay of 20 RAM words
    downsamplemerging = 40; triggertype = 1; // rising edge
    setall(-1000); repeat (10) @(negedge clk);

    edge_into_242(30); check(acqstate == 242 && dsmct == 30, "edge at merging counter 30: waits in 242");
    wait_state(251, 200000); check(acqstate == 251, "  and fires after the delay");
    readout; wait_state(0, 100);

    edge_into_242(30); check(acqstate == 242, "edge at merging counter 30 again: waits in 242");
    downsamplemerging = 4; // the time base made faster while it waits
    wait_state(0, 2000000); // (25 ms)
    next_event_ok("merging lowered to 4 while waiting: back to state 0, not stuck in 242");

    edge_into_242(3); check(acqstate == 242, "merging 4, edge at counter 3: waits in 242");
    downsamplemerging = 8; // raised: its place in the group still comes
    wait_state(251, 200000); check(acqstate == 251, "merging raised to 8 while waiting: still fires");
    readout; wait_state(0, 100);

    edge_into_242(3); check(acqstate == 242, "edge at counter 3: waits in 242");
    triggertype = 4; // e.g. the software forcing captures for the LVDS phase calibration
    wait_state(0, 1000); check(acqstate == 0, "trigger type changed while waiting: back to state 0");
    triggertype = 1;
    next_event_ok("  then with the type back");

    $display("SUMMARY %0d passed, %0d failed", passes, fails);
    $finish;
  end
  initial begin #200_000_000; $display("TIMEOUT"); $display("SUMMARY %0d passed, %0d failed", passes, fails + 1); $finish; end
endmodule
