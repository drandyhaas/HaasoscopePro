// Icarus Verilog testbench of triggerer.v's RAM writing, for the readout window the software sets (see
// readout_window_check.py, which writes the plan, runs this, and checks the results). For each plan line it takes two
// events: the first fills the RAM; the second is triggered right after its pre-trigger words are written, the earliest
// a trigger can come. Then it checks the words the readout of the second event would read: all must have been written
// in that event (none left from the event before), in time order (the end of the event didn't overwrite its start).
// Plan lines: type nread preoffset prelength postlength tot
//   type 1: a rising edge, which stays high (for the time over threshold), as soon as the triggerer looks for it
//   type 4: a forced capture (auto trigger), as in the LVDS phase calibration
// Result lines: RESULT <line> <stale words> <overwritten words>
`timescale 1ns/1ps
module readout_window_tb;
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

  integer i, n, cyc = 0;
  always @(posedge clk) cyc <= cyc + 1;
  integer wtime [0:1023]; // the cycle each RAM address was last written in
  always @(posedge clk) if (ram_wr) wtime[ram_wr_address] = cyc;
  task setall(input integer v); for (i = 0; i < 40; i = i + 1) sv[i] = v; endtask
  task arm; begin @(negedge clk); triggerlive = 1; repeat (6) @(negedge clk); triggerlive = 0; end endtask
  task readout; begin @(negedge clk); didreadout = 1; repeat (6) @(negedge clk); didreadout = 0; end endtask
  task wait_state(input [7:0] s); begin
    n = 0; while (acqstate != s && n < 200000) begin @(negedge clk); n = n + 1; end
    if (acqstate != s) begin $display("TIMEOUT waiting for state %0d (in %0d)", s, acqstate); $finish; end
  end endtask
  task take_event(input integer type_); begin
    setall(-1000); arm;
    if (type_ == 1) begin wait_state(2); setall(1000); end // (state 2: below threshold seen, now looking for above)
    wait_state(251);
  end endtask

  integer fd, line, type_, nread, preoffset, prelength, postlength, tot, armed, S, stale, disorder, prev, k;
  initial begin
    lowerthresh = {-12'sd2048, -12'sd100}; upperthresh = {12'sd2047, 12'sd100};
    trigger_options[0] = 0; trigger_options[1] = 0;
    setall(-1000);
    for (i = 0; i < 1024; i = i + 1) wtime[i] = -1;
    fd = $fopen("readout_window_plan.txt", "r");
    if (fd == 0) begin $display("no readout_window_plan.txt"); $finish; end
    line = 0;
    while ($fscanf(fd, "%d %d %d %d %d %d\n", type_, nread, preoffset, prelength, postlength, tot) == 6) begin
      triggertype = type_; triggerToT = tot; prelengthtotake = prelength; lengthtotake = postlength;
      repeat (10) @(negedge clk);
      take_event(type_); readout; wait_state(0); // the event before, which fills the RAM
      repeat (100) @(negedge clk);
      armed = cyc; take_event(type_); // the event that is read out
      repeat (3) @(negedge clk);
      S = (ram_address_triggered - preoffset) & 1023;
      // stale: written before this event was armed; overwritten: written after the last word read (by the end of
      // the event, which went round the RAM)
      stale = 0; disorder = 0; prev = wtime[(S + nread - 1) & 1023];
      for (k = 0; k < nread; k = k + 1) begin
        if (wtime[(S + k) & 1023] < armed) stale = stale + 1;
        else if (k < nread - 1 && wtime[(S + k) & 1023] > prev) disorder = disorder + 1;
      end
      $display("RESULT %0d %0d %0d", line, stale, disorder);
      readout; wait_state(0);
      line = line + 1;
    end
    $display("DONE %0d", line);
    $finish;
  end
endmodule
