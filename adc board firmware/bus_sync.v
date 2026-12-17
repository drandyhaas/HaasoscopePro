// Brings a bus from another clock into this one. A capture as the bus changes can give a mix of its old and new bits
// (some bits not yet there, or caught as they change and resolved either way); this passes a capture on only once the
// next one agrees with it, so what it gives is always a value the bus really had. That needs the bus to change only on
// the edges of its own clock (the 80 MHz one, here: 12.5 ns apart), and its bits to reach the first flip-flops within
// 5 ns of each other (coincidence.sdc): then two captures in a row, a clock here (20 ns) apart, can't both be mixes.
// It gives a new value two or three clocks after it comes.
module bus_sync #(parameter W = 8) (
   input wire         clk,
   input wire [W-1:0] d,
   output reg [W-1:0] q = 0
);

reg [W-1:0] s1 = 0, s2 = 0;
always @(posedge clk) begin
   s1 <= d;
   s2 <= s1;
   if (s1 == s2) q <= s2;
end

endmodule
