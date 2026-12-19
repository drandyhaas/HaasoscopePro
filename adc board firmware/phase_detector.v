module phase_detector (
   input clk_fast, // clk to count with
   input stop,     // echo signal
   input start,    // signal
   output reg [15:0] phase_diff // the measurement (see below)
);

// Measures the time between start and stop, in ticks of clk_fast (400 MHz), counting on its rising edges, and on its
// falling edges for half-tick resolution. The value is kept until the next measurement.
//
// If start comes first (this board sent a trigger, and stop is its echo from another board): the ticks from the end
// of start to the end of stop (less one).
// If stop comes first, less than 31 ticks before start (a trigger arrived, and start is this board's echo of it): the
// ticks from the beginning of stop to the beginning of start (less one). (Events are much further apart than that,
// so an echo that came back for the first kind is never taken for such a stop.) On the board that echoes, this is how
// long it took to catch the trigger and echo it, which tells where the trigger arrived relative to the board's clock.
// (The software reads the first kind on the board that sent the trigger, and the second on the one that echoed it.)
//
// phase_diff[11:0]:  the count on the rising edges (up to 4095 ticks, 10 us: a round trip over 100 ft cables takes
//                    about 0.6 us)
// phase_diff[13:12]: the low two bits of the count on the falling edges (which is within 1 of the other)
// phase_diff[15:14]: the number of measurements made, modulo 4 (so the software can tell a new one from an old one)
// (Firmware before 33 gave the two counts in 8 bits each.)
//
// At 400 MHz there is time for little logic between registers, so every condition is worked out a tick ahead into a
// register of its own, the same for start and stop, which leaves the measured differences as they were.

// stop arrives asynchronously to clk_fast (it comes from another board), so pass it through two flip-flops before it
// controls the counters and capture registers. Otherwise an edge near a clock edge could reset or capture only some of
// the bits, giving a garbage count. start comes from this board's triggerer, on the 80 MHz clock from the same PLL: its
// path to start_s1 is timed (coincidence.sdc) so that start_s1 always catches it at the same edge, whatever the build
// and however the LVDS phase calibration has moved the triggerer's clock (the measurement then doesn't change with
// them). It goes through the same flip-flops as stop, so the measured difference is unchanged.
reg start_s1 = 0, start_s2 = 0, start_s3 = 0, stop_s1 = 0, stop_s2 = 0, stop_s3 = 0;
reg clear = 0, start_rise = 0, stop_rise = 0, stop_fall = 0; // (as seen in start_s2 and stop_s2 a tick before)
always @(posedge clk_fast) begin
   start_s1   <= start;
   start_s2   <= start_s1;
   start_s3   <= start_s2;
   stop_s1    <= stop;
   stop_s2    <= stop_s1;
   stop_s3    <= stop_s2;
   clear      <= start_s2 && !stop_s2;
   start_rise <= start_s2 && !start_s3;
   stop_rise  <= stop_s2 && !stop_s3;
   stop_fall  <= !stop_s2 && stop_s3;
end

reg [11:0] count = 0, first_kind = 0;
reg [4:0] since_stop = 5'h1f, second_kind = 0; // ticks since stop rose (it wraps around, which only near_end sees)
reg near_end = 0, window = 0; // window: stop rose less than 31 ticks ago
reg stop_after_start = 0;     // stop rose since start last rose
reg stop_first = 0;           // the last measurement was of the second kind
reg [1:0] nmeas = 0;
wire stop_first_now = start_rise && window && stop_after_start;
always @(posedge clk_fast) begin
   count <= clear ? 12'd0 : count + 12'd1;
   if (stop_s3) first_kind <= count;
   since_stop <= stop_rise ? 5'd0 : since_stop + 5'd1;
   // (not as stop rises: since_stop counts on from the last time, and would close the window it opens if it were at 29)
   near_end <= (since_stop == 5'd29) && !stop_rise;
   window <= stop_rise ? 1'b1 : (near_end ? 1'b0 : window);
   stop_after_start <= stop_rise ? 1'b1 : (start_rise ? 1'b0 : stop_after_start);
   if (start_rise) stop_first <= stop_first_now;
   if (stop_first_now) second_kind <= since_stop;
   // (the first kind is done when stop ends; if it ends before the start of the second kind, as it can the first time
   // a board measures that kind, this counts two measurements, and the software takes the next one)
   if (stop_first_now || (stop_fall && !stop_first)) nmeas <= nmeas + 2'd1;
   phase_diff[11:0] <= stop_first ? {7'd0, second_kind} : first_kind;
   phase_diff[15:14] <= nmeas;
end


// the same on the falling edges, for half-tick resolution (only the low two bits of its count are needed)
reg startn_s1 = 0, startn_s2 = 0, startn_s3 = 0, stopn_s1 = 0, stopn_s2 = 0, stopn_s3 = 0;
reg clearn = 0, startn_rise = 0, stopn_rise = 0;
always @(negedge clk_fast) begin
   startn_s1   <= start_s1; // (half a tick after start_s1: so start crosses from the 80 MHz clock in start_s1 only)
   startn_s2   <= startn_s1;
   startn_s3   <= startn_s2;
   stopn_s1    <= stop;
   stopn_s2    <= stopn_s1;
   stopn_s3    <= stopn_s2;
   clearn      <= startn_s2 && !stopn_s2;
   startn_rise <= startn_s2 && !startn_s3;
   stopn_rise  <= stopn_s2 && !stopn_s3;
end

reg [1:0] countn = 0, first_kindn = 0, second_kindn = 0;
reg [4:0] since_stopn = 5'h1f;
reg near_endn = 0, windown = 0, stopn_after_start = 0, stopn_first = 0;
wire stopn_first_now = startn_rise && windown && stopn_after_start;
always @(negedge clk_fast) begin
   countn <= clearn ? 2'd0 : countn + 2'd1;
   if (stopn_s3) first_kindn <= countn;
   since_stopn <= stopn_rise ? 5'd0 : since_stopn + 5'd1;
   near_endn <= (since_stopn == 5'd29) && !stopn_rise;
   windown <= stopn_rise ? 1'b1 : (near_endn ? 1'b0 : windown);
   stopn_after_start <= stopn_rise ? 1'b1 : (startn_rise ? 1'b0 : stopn_after_start);
   if (startn_rise) stopn_first <= stopn_first_now;
   if (stopn_first_now) second_kindn <= since_stopn[1:0];
   phase_diff[13:12] <= stopn_first ? second_kindn : first_kindn;
end

endmodule
