// Tests bus_sync.v: a bus that changes on the edges of an 80 MHz clock, at random (from every clock to rarely), comes
// into a 50 MHz one. Each bit reaches the synchronizer after its own random delay, from 0 to +skew= ns, new for each
// change: so captures as it changes give mixes of the old and new bits, as different routing and metastable flip-flops
// would. The 80 MHz clock is a little slow, so its phase slides through every phase against the other's.
// Checks that every value the synchronizer gives is one the bus really had when it was caught, and that it gives the
// bus's value once that has settled. With skew within 5 ns (as coincidence.sdc keeps it) it passes; with much more it
// can fail, e.g. +skew=9 +width=3.
// Usage: iverilog -g2012 -o bus_sync_tb.vvp bus_sync_tb.v ../bus_sync.v && vvp -n bus_sync_tb.vvp [+skew=4.5] [+width=8]
`timescale 1ns/1ps
module bus_sync_tb;

localparam W = 8;
real skew = 4.5;
integer width = W, seed = 1, nclk = 400000, errors = 0, ngiven = 0, nmixed = 0;
reg c1 = 0, c2 = 0;
reg [W-1:0] d = 0, dsk = 0;
wire [W-1:0] q;

bus_sync #(.W(W)) dut (.clk(c2), .d(dsk), .q(q));

always #6.251 c1 = ~c1; // (12.502 ns)
always #10 c2 = ~c2;

// the bus's history: the times it changed and the values it took
localparam H = 256;
real ht[0:H-1];
reg [W-1:0] hv[0:H-1];
integer hn = 0;
real last_change = -1000;

function automatic reg [W-1:0] value_at(input real t);
   integer k;
   value_at = 0;
   for (k = hn-1; k >= 0 && k >= hn-H; k = k-1) if (ht[k%H] <= t) begin value_at = hv[k%H]; k = -1; end
endfunction

// whether the bus had value v at some time in [a, b]
function automatic bit had(input reg [W-1:0] v, input real a, input real b);
   integer k;
   had = (value_at(a) == v);
   for (k = hn-1; k >= 0 && k >= hn-H && ht[k%H] > a; k = k-1) if (ht[k%H] <= b && hv[k%H] == v) had = 1;
endfunction

reg [W-1:0] mask;
integer mode = 0, run = 0, i;
reg [W-1:0] nv;
always @(posedge c1) begin
   if (run == 0) begin mode = $urandom(seed) % 3; run = 1 + $urandom % 200; end
   run = run - 1;
   // mode 0: changes every clock, 1: every few, 2: rarely
   if ((mode == 0) || (mode == 1 && $urandom % 4 == 0) || (mode == 2 && $urandom % 40 == 0)) begin
      nv = $urandom & mask;
      if (nv == d) nv = ~d & mask;
      d = nv;
      ht[hn%H] = $realtime; hv[hn%H] = d; hn = hn + 1;
      last_change = $realtime;
   end
end

genvar b;
generate for (b = 0; b < W; b = b+1) begin : skewed
   real dly;
   always @(d[b]) begin
      dly = skew * ($urandom % 1000) / 1000.0;
      dsk[b] <= #(dly) d[b];
   end
end endgenerate

reg [W-1:0] qlast = 0;
real e;
always @(posedge c2) begin
   e = $realtime;
   #1;
   if (q != qlast) begin
      ngiven = ngiven + 1;
      // q came from captures 20 and 40 ns ago, of the bus as it was up to skew ns before them
      if (!had(q, e-20-skew, e-20) && !had(q, e-40-skew, e-40)) begin
         errors = errors + 1;
         if (errors <= 10) $display("ERROR at %0.3f: gave %h, which the bus didn't have when it was caught", e, q);
      end
   end
   // (how often the first flip-flops caught neither the old value nor the new one: a mix, which mustn't come through)
   if (dut.s1 != value_at(e-skew) && dut.s1 != value_at(e)) nmixed = nmixed + 1;
   qlast = q;
   if (last_change < e - 40 - skew - 0.01 && q != d) begin
      errors = errors + 1;
      if (errors <= 10) $display("ERROR at %0.3f: gives %h, the bus has been %h since %0.3f", e, q, d, last_change);
   end
end

initial begin
   if ($value$plusargs("skew=%f", skew)) ;
   if ($value$plusargs("width=%d", width)) ;
   if ($value$plusargs("seed=%d", seed)) ;
   mask = (1 << width) - 1;
   ht[0] = -1000; hv[0] = 0; hn = 1;
   repeat (nclk) @(posedge c1);
   $display("%s: skew %0.1f ns, width %0d: %0d values given, %0d mixes caught (and held back), %0d errors",
            errors ? "FAIL" : "PASS", skew, width, ngiven, nmixed, errors);
   $finish;
end

endmodule
