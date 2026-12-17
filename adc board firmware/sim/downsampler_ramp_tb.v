// Checks that the downsampler's samples are evenly spaced in time at the slowest merging (40 in single-channel mode, 20
// in two-channel mode, which downsampling builds on), with and without highres, for downsample stages 0 to 4: it feeds
// a ramp (all samples of clock c have the value c), writes the RAM words as triggerer.v does (a word every merging
// strobes of the downsample counter, which strobes every 2^downsample clocks), and checks that within each channel of
// a word every sample is exactly 2^downsample clocks after the one before it. (Without highres, slot 0 used to take a
// new sample every clock but move on only at the strobes, so the newest sample of each word was 1 clock after the one
// before it, not 2^downsample.)
// Usage: see run_downsampler_ramp_tb.sh
`timescale 1ns/1ps
module downsampler_ramp_tb;

reg clk = 0;
always #6.25 clk = ~clk;

reg [139:0] l1 = 0, l2 = 0, l3 = 0, l4 = 0;
wire [559:0] out;
integer dscounter = 1;
wire signed [11:0] sv[40];
reg [7:0] channeltype = 0, merging = 40;
reg highres = 0;
reg [4:0] downsample = 0;

downsampler dut (.clklvds(clk), .lvds1bits(l1), .lvds2bits(l2), .lvds3bits(l3), .lvds4bits(l4), .lvdsbitsout(out),
   .downsamplecounter(dscounter), .samplevalue(sv), .channeltype(channeltype), .downsamplemerging(merging),
   .highres(highres), .downsample(downsample));

// the ramp: c counts from 2100, and its 12 bits are each sample's value, so the samples run from -1996 up through -1
// and 0 without a jump (for the 4000 clocks or so a setting takes at most)
integer c = 2100, i, k, j, mcnt = 1, words = 0, errors = 0, checked = 0, two, h, d, ch;
reg ram_wr = 0;
integer v[40], order[40];
always @(posedge clk) begin
   if (ram_wr) begin
      words = words + 1;
      if (words >= 3) begin  // (the first words may hold samples from before the setting)
         for (j = 0; j < 40; j = j + 1) v[j] = $signed(out[14*j +: 12]);
         for (ch = 0; ch < (two ? 2 : 1); ch = ch + 1)
            for (j = 0; j < (two ? 19 : 39); j = j + 1) begin
               // the channel's samples, newest first: all 40 slots in single-channel mode; slots 0-9 then 20-29 for
               // channel 0 in two-channel mode, 10-19 then 30-39 for channel 1 (which comes out inverted)
               k = two ? (j < 10 ? j : j + 10) + 10 * ch : j;
               i = two ? (j + 1 < 10 ? j + 1 : j + 11) + 10 * ch : j + 1;
               checked = checked + 1;
               if ((ch ? v[i] - v[k] : v[k] - v[i]) != (1 << d)) begin
                  errors = errors + 1;
                  if (errors <= 10)
                     $display("ERROR: %s channel, highres %0d, downsample %0d, word %0d: slot %0d is %0d, slot %0d is %0d (%0d clocks apart, should be %0d)",
                        two ? "two" : "single", h, d, words, k, v[k], i, v[i], ch ? v[i] - v[k] : v[k] - v[i], 1 << d);
               end
            end
      end
   end
   // triggerer.v's counters
   if (dscounter[downsample]) begin
      dscounter <= 1;
      if (mcnt == merging) begin mcnt <= 1; ram_wr <= 1; end
      else begin mcnt <= mcnt + 1; ram_wr <= 0; end
   end
   else begin dscounter <= dscounter + 1; ram_wr <= 0; end
   c = c + 1;
   for (i = 0; i < 10; i = i + 1)
      for (k = 0; k < 12; k = k + 1) begin
         l1[10*k + i] <= c >> k & 1; l2[10*k + i] <= c >> k & 1; l3[10*k + i] <= c >> k & 1; l4[10*k + i] <= c >> k & 1;
      end
end

initial begin
   for (two = 0; two < 2; two = two + 1)
      for (h = 0; h < 2; h = h + 1)
         for (d = 0; d < 5; d = d + 1) begin
            @(negedge clk);
            channeltype = two; merging = two ? 20 : 40; highres = h; downsample = d;
            c = 2100; words = 0; mcnt = 1; dscounter = 1;
            wait (words == 5);
         end
   $display("%s: %0d sample spacings checked, %0d wrong", errors ? "FAIL" : "PASS", checked, errors);
   $finish;
end

endmodule
