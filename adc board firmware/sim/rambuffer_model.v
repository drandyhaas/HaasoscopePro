// Simulation model of rambuffer.v (an altsyncram megafunction, which Icarus Verilog doesn't have): a simple dual-port
// RAM of 1024 words of 560 bits, written on wrclock, read on rdclock with the read address and the output both
// registered (address_reg_b and outdata_reg_b = CLOCK1), so q follows rdaddress two rdclock edges later.
module rambuffer (
   input  [559:0] data,
   input  [9:0]   rdaddress,
   input          rdclock,
   input  [9:0]   wraddress,
   input          wrclock,
   input          wren,
   output reg [559:0] q
);
   reg [559:0] mem [0:1023];
   reg [9:0]   rdaddress_reg = 0;
   integer i;
   initial begin
      for (i = 0; i < 1024; i = i + 1) mem[i] = 0;
      q = 0;
   end
   always @(posedge wrclock) if (wren) mem[wraddress] <= data;
   always @(posedge rdclock) begin
      rdaddress_reg <= rdaddress;
      q <= mem[rdaddress_reg];
   end
endmodule
