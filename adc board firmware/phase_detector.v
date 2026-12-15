module phase_detector (
   input clk_fast, // clk to count with
   input stop,     // echo signal
   input start,    // signal
   output reg [15:0] phase_diff // clk ticks between start and stop
);

// start and stop arrive asynchronously to clk_fast (stop comes from another board, and the path from start is not timed),
// so pass each through two flip-flops before it controls the 8-bit counter and capture register.
// Otherwise an edge near a clock edge could reset or capture only some of the bits, giving a garbage count.
// Both get the same delay, so the measured difference is unchanged.
reg start_s1 = 0, start_s2 = 0, stop_s1 = 0, stop_s2 = 0;
always @(posedge clk_fast) begin
   start_s1 <= start;
   start_s2 <= start_s1;
   stop_s1  <= stop;
   stop_s2  <= stop_s1;
end

reg [7:0] phase_diff1 = 0;
always @(posedge clk_fast) begin
   if (start_s2 && !stop_s2) begin
      phase_diff1 <= 0;
   end
   else phase_diff1 <= phase_diff1 + 8'd1;
   if (stop_s2) begin
      phase_diff[7:0] <= phase_diff1;
   end
end

// same on the falling edge, for half-clock resolution
reg startn_s1 = 0, startn_s2 = 0, stopn_s1 = 0, stopn_s2 = 0;
always @(negedge clk_fast) begin
   startn_s1 <= start;
   startn_s2 <= startn_s1;
   stopn_s1  <= stop;
   stopn_s2  <= stopn_s1;
end

reg [7:0] phase_diff2 = 0;
always @(negedge clk_fast) begin
   if (startn_s2 && !stopn_s2) begin
      phase_diff2 <= 0;
   end
   else phase_diff2 <= phase_diff2 + 8'd1;
   if (stopn_s2) begin
      phase_diff[15:8] <= phase_diff2;
   end
end

endmodule
