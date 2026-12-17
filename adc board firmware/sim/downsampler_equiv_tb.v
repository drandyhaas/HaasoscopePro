// Checks that downsampler.v gives exactly what another version of it gives (downsampler_ref, made from that version by
// run_downsampler_equiv_tb.sh), clock by clock: the same lvdsbitsout and samplevalue for random ADC data, with the
// settings (channel type, merging, highres, downsample) changing at random, from every clock to rarely, and the
// downsample counter counting up as in the triggerer, with a jump now and then.
// Usage: vvp -n downsampler_equiv_tb.vvp [+clocks=200000] [+seed=1]
`timescale 1ns/1ps
module downsampler_equiv_tb;

reg clk = 0;
always #6.25 clk = ~clk;

reg [139:0] l1 = 0, l2 = 0, l3 = 0, l4 = 0;
integer dscounter = 0;
reg [7:0] channeltype = 0, downsamplemerging = 1;
reg highres = 0;
reg [4:0] downsample = 0;

wire [559:0] out_new, out_ref;
wire signed [11:0] sv_new[40], sv_ref[40];

downsampler dut (.clklvds(clk), .lvds1bits(l1), .lvds2bits(l2), .lvds3bits(l3), .lvds4bits(l4), .lvdsbitsout(out_new),
   .downsamplecounter(dscounter), .samplevalue(sv_new), .channeltype(channeltype), .downsamplemerging(downsamplemerging),
   .highres(highres), .downsample(downsample));
downsampler_ref reference (.clklvds(clk), .lvds1bits(l1), .lvds2bits(l2), .lvds3bits(l3), .lvds4bits(l4), .lvdsbitsout(out_ref),
   .downsamplecounter(dscounter), .samplevalue(sv_ref), .channeltype(channeltype), .downsamplemerging(downsamplemerging),
   .highres(highres), .downsample(downsample));

integer clocks = 200000, seed = 1, n = 0, errors = 0, hold = 0, i, k;
integer counts[0:255];
integer fsmode = 0, fsrun = 0;
reg [139:0] fsbits[0:3];
reg [7:0] merges[0:7];
initial begin merges[0]=1; merges[1]=2; merges[2]=4; merges[3]=8; merges[4]=10; merges[5]=20; merges[6]=40; merges[7]=3; end

function automatic [139:0] rnd140;
   input dummy;
   rnd140 = {$urandom, $urandom, $urandom, $urandom, $urandom};
endfunction

always @(posedge clk) begin
   // the ADC data: random, or for a while every sample at full scale, negative or positive, on all buses or some (so
   // that the sums reach their largest sizes; inverting -2048 is a special case). Bit k of sample i of a bus is bit
   // 10k+i of its lvdsbits, so -2048 has bits 110..119 set and 2047 bits 0..109.
   if (fsrun == 0) begin fsmode = ($urandom % 3 == 0) ? 1 + $urandom % 3 : 0; fsrun = 1 + $urandom % 200; end
   fsrun = fsrun - 1;
   for (k = 0; k < 4; k = k+1) begin
      case (fsmode == 3 ? 1 + $urandom % 2 : fsmode)
         1: fsbits[k] = {20'd0, 10'h3ff, 110'd0};
         2: fsbits[k] = {20'd0, 10'h000, {110{1'b1}}};
         default: fsbits[k] = rnd140(0);
      endcase
      fsbits[k][139:120] = $urandom; // (the clock and strobe bits)
   end
   l1 <= fsbits[0]; l2 <= fsbits[1]; l3 <= fsbits[2]; l4 <= fsbits[3];
   dscounter <= ($urandom % 1000 == 0) ? $urandom : dscounter + 1;
   if (hold == 0) begin
      // a new setting: held for 1 to 3 clocks, or for up to 300 (long enough for the slowest downsampling to fill up)
      channeltype <= $urandom;
      downsamplemerging <= merges[$urandom % 8];
      highres <= $urandom;
      downsample <= ($urandom % 4 == 0) ? $urandom : $urandom % 4;
      hold = ($urandom % 3 == 0) ? 1 + $urandom % 3 : 10 + $urandom % 300;
   end
   else hold = hold - 1;
end

always @(negedge clk) begin
   n = n + 1;
   if (out_new !== out_ref) begin
      errors = errors + 1;
      if (errors <= 10) $display("ERROR at clock %0d: lvdsbitsout differs (channeltype %h, merging %0d, highres %0d, downsample %0d): %h vs %h",
                                 n, channeltype, downsamplemerging, highres, downsample, out_new, out_ref);
   end
   for (k = 0; k < 40; k = k+1) if (sv_new[k] !== sv_ref[k]) begin
      errors = errors + 1;
      if (errors <= 10) $display("ERROR at clock %0d: samplevalue[%0d] differs: %h vs %h", n, k, sv_new[k], sv_ref[k]);
   end
   counts[{dut.channeltype_sync[0], dut.highres_sync, dut.downsamplemerging_sync[5:0]}] =
      counts[{dut.channeltype_sync[0], dut.highres_sync, dut.downsamplemerging_sync[5:0]}] + 1;
end

initial begin
   for (i = 0; i < 256; i = i+1) counts[i] = 0;
   if ($value$plusargs("clocks=%d", clocks)) ;
   if ($value$plusargs("seed=%d", seed)) ;
   k = $urandom(seed);
   repeat (clocks) @(posedge clk);
   $write("clocks per setting (two channel, highres, merging):");
   for (i = 0; i < 256; i = i+1) if (counts[i]) $write(" %0d/%0d/%0d:%0d", i[7], i[6], i[5:0], counts[i]);
   $display("");
   $display("%s: %0d clocks compared, %0d differences", errors ? "FAIL" : "PASS", n, errors);
   $finish;
end

endmodule
