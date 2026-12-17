// the main module: gets commands from USB, and takes actions
module command_processor (
   input  wire        rstn,
   input  wire        clk, // the main 50 MHz clock
   
   // to talk to data I/O FT232H USB2
   output wire        i_tready, // AXI-stream slave
   input  wire        i_tvalid, // ...
   input  wire [ 7:0] i_tdata,
   input  wire        o_tready, // AXI-stream master
   output wire        o_tvalid, // ...
   output wire [31:0] o_tdata,
   output wire [ 3:0] o_tkeep,
   output wire        o_tlast,

   output reg pllreset, // to reset pll's

   // to talk over SPI
   output reg  [7:0] spitx,
   input  reg  [7:0] spirx,
   input  reg        spitxready,
   output reg        spitxdv,
   input  reg        spirxdv,
   output reg  [7:0] spics, // which chip to talk to

   input wire  [3:0] lockinfo, // clock info

   // reading from RAM
   output reg  [9:0]    ram_rd_address=0,
   input wire  [559:0]  lvdsbitsin, // input bits from fifo

   // to adjust pll phases
   output reg  [2:0] phasecounterselect, // Dynamic phase shift counter Select. 000:all 001:M 010:C0 011:C1 100:C2 101:C3 110:C4. Registered in the rising edge of scanclk.
   output reg        phaseupdown=1, // Dynamic phase shift direction; 1:UP, 0:DOWN. Registered in the PLL on the rising edge of scanclk.
   output reg  [3:0] phasestep,
   output reg        scanclk=0,

   output reg  [2:0] spimisossel=0, //which spimiso to listen to
   output reg [11:0] debugout, 
   input wire  [3:0] overrange,  //ORA0,A1,B0,B1
   output reg  [1:0] spi_mode=0,
   input wire  [7:0] boardin,
   output wire [7:0] boardout=0,
   output reg        spireset_L=1'b1,
   output reg        clkswitch=0, // to switch between external clock and internal oscillator
   input wire        lvdsin_spare,
   output reg        lvdsout_spare=0,
   input wire        clk50, // needed while doing pllreset
   output reg        clk_over_4, // clock output for flash and RGB LEDs

   // for flash firmware updating
   output reg [23:0] flash_addr,
   output reg        flash_bulk_erase,
   output reg [7:0]  flash_datain,
   output reg        flash_rden,
   output reg        flash_read,
   output reg        flash_write,
   output wire       flash_reset,
   input             flash_busy,
   input             flash_data_valid,
   input [7:0]       flash_dataout,
   
   // to turn control LVDS clk off
   output reg clkout_ena=1,
   
   // to RGB LEDs
   output reg [23:0] neo_color[2],
   output reg send_color,
   
   // outputs to triggerer
   output reg signed [23:0]  lowerthresh,  // [11:0] = threshold, [23:12] = threshold2
   output reg signed [23:0]  upperthresh,  // [11:0] = threshold, [23:12] = threshold2
   output reg [15:0] lengthtotake,
   output reg [15:0] prelengthtotake,
   output reg        triggerlive,
   output reg        didreadout,
   output reg [7:0]  triggertype,
   output reg [7:0]  triggerToT,
   output reg        triggerchan,
   output reg        dorolling,
   output reg [3:0]  auxoutselector,
   output reg [7:0]  channeltype,
   output reg [7:0]  downsamplemerging,
   output reg        highres,
   output reg [4:0]  downsample,
   output reg [1:0]  firstlast,
   output reg [7:0]  trigger_options [2], // trigger_delay, trigger_holdoff
   
   output reg reloadflash=0,
   
   // synced inputs from triggerer
   input [7:0]    acqstate,
   input [31:0]   eventcounter,
   input [9:0]    ram_address_triggered,
   input [19:0]   sample_triggered,
   input [7:0]    downsamplemergingcounter_triggered,
   input [8:0]    triggerphase,
   input [31:0]   eventtime,
   input [15:0]    phase_diff,
   input [15:0]    phase_diff_b,

   input [19:0]   sample1_triggered,
   input [19:0]   sample2_triggered,
   input [19:0]   sample3_triggered,
   input [19:0]   sample4_triggered

);

integer version = 33, version_minor = 0; // firmware versions (software 33.x works with firmware 33; the minor version stays 0)

// these first 10 debugout's go to LEDs on the board
assign debugout[0] = clkswitch;
assign debugout[1] = clkout_ena;
assign debugout[2] = send_color;
assign debugout[3] = lvdsin_spare;
assign debugout[4] = lockinfo[0]; //locked
assign debugout[5] = lockinfo[1]; //activeclock
assign debugout[6] = lockinfo[2]; //clkbad0
assign debugout[7] = lockinfo[3]; //clkbad1
assign debugout[8] = boardin[0]; // extra inputs on PCB, mirrored to LEDs for now
assign debugout[9] = boardin[1];

assign debugout[10]= flash_busy; // doesn't actually go to a pin or LED anymore, it's used for auxout
assign debugout[11]= fanon; // the cooling fan (could be PWM'ed for finer control)
// boardin[2] is 12Vconnected
// boardin[3] is PG12V
// boardin[5] is Lockdetect (from ADF4350)
// boardin[6] is Muxout (from ADF4350)
// boardin[7] is Calstat (from ADC)

// boardout[3] is the 1kHz square wave going to the front panel
// other 7 boardout's are for controlling relays

// variables in clk domain, reading out of the RAM buffer
localparam [3:0] INIT=4'd0, RX=4'd1, PROCESS=4'd2, TX_DATA_CONST=4'd3, TX_DATA1=4'd4, TX_DATA2=4'd5, TX_DATA3=4'd6, TX_DATA4=4'd7, PLLCLOCK=4'd8, BOOTUP=4'd9;
reg [ 3:0]  state = INIT;
reg         didbootup = 0;
integer     watchdog_counter = 0;
integer     watchdog_timer = 0; // counts up to WATCHDOG_LIMIT
parameter   WATCHDOG_LIMIT = 500_000_000; // 10 seconds at 50 MHz
parameter   RX_TIMEOUT = 25_000_000; // 0.5 seconds at 50 MHz: drop a partly received command if the rest never comes
integer     rx_idle_timer = 0; // clocks since the last byte of a partly received command
// Safeguards, so that a board stays reachable over USB and a failed firmware upload can be retried:
parameter   FLASH_TIMEOUT = 100_000_000; // 2 s at 50 MHz: a flash command waiting this long for the flash controller is
                                         // aborted with an error reply (0xEE0000EE), and the flash controller is reset
parameter   [31:0] IDLE_LIMIT = 32'd3_000_000_000; // 60 s at 50 MHz without a command: reset the command handler and
                                         // the flash controller (the software sends commands every ~10 s while running)
integer     flash_timer = 0;             // clocks the current flash command has been waiting
reg [31:0]  idle_timer = 0;              // clocks since the last command
reg [6:0]   flash_reset_hold = 0;        // >0: flash controller held in reset
reg [7:0]   flash_timeout_count = 0, idle_reset_count = 0; // (read with command 2, 23)
reg [7:0]   garbled_count = 0; // commands refused for their padding (read with command 2, 23)
reg [ 3:0]  rx_counter = 0;
reg [ 7:0]  rx_data[7:0];
integer     length = 0;
reg [ 3:0]  spistate = 0;
reg [5:0]   channel = 0;
reg [5:0]   channel2 = 0; // the "channel" we are sending out for two-channel mode, to reorder samples
reg [5:0]   spicscounter = 0;
reg [7:0]   pllclock_counter = 0; // for clock phase
reg [7:0]   scanclk_cycles = 0;
reg [9:0]   ram_preoffset = 0;
integer     overrange_counter[4];
reg [15:0]  probecompcounter = 0;
reg [3:0]   flashstate=0, flashbusycounter=0;
reg         fanon = 0; 
reg [7:0]   fanpwm = 0; 
reg [31:0]  o_tdatatemp = 0;
reg         clkstrprob = 0;
reg [3:0]   numones=0, numones2=0;

// synced inputs from other clocks: the triggerer's from its 80 MHz clock, the phase detectors' from their 400 MHz one.
// The LVDS calibration moves those against this one, so these are taken as asynchronous: they're read once they've
// settled (after acqstate says 251, or the measurement is done), and acqstate itself, read as it changes, gets a
// synchronizer that never gives a mix of two values.
wire [ 7:0] acqstate_sync;
bus_sync #(.W(8)) acqstate_bus_sync (.clk(clk), .d(acqstate), .q(acqstate_sync));
integer     eventcounter_sync = 0;
reg [ 9:0]  ram_address_triggered_sync = 0;
reg [19:0]  sample_triggered_sync = 0;
reg [19:0]  sample1_triggered_sync = 0;
reg [19:0]  sample2_triggered_sync = 0;
reg [19:0]  sample3_triggered_sync = 0;
reg [19:0]  sample4_triggered_sync = 0;
reg [7:0]   downsamplemergingcounter_triggered_sync = 0;
reg [8:0]   triggerphase_sync = 0;
integer     eventtime_sync = 0;
reg [7:0]   boardin_sync = 0;
reg [3:0]   overrange_sync1 = 0, overrange_sync = 0; // (from the ADC, on its own clock)
reg [15:0]   phase_diff_sync = 0, phase_diff_sync1 = 0;
reg [15:0]   phase_diff_b_sync = 0, phase_diff_b_sync1 = 0;

// Trigger threshold in ADC counts, 16*(x-128)+8, from a sum of 8-bit settings (level +- hysteresis +- runt width).
// Saturated to the 12-bit signed ADC range: a threshold beyond full scale must stay there, not wrap to the other end.
function automatic [11:0] thresh_from_setting(input integer x);
   integer t;
   begin
      t = 16*(x - 128) + 8;
      if (t > 2047) t = 2047;
      else if (t < -2048) t = -2048;
      thresh_from_setting = t[11:0];
   end
endfunction

// Sequence of register writes that triggers sending 4 bytes usb response.
`define SEND_STD_USB_RESPONSE \
   length <= 4; \
   o_tvalid <= 1'b1; \
   state <= TX_DATA_CONST;

// The commands that change something lasting (a readout, which marks the event read; SPI writes to the ADC, clock chip
// and DACs; the SPI mode; PLL resets and phase steps; downsampling; relays and clock splitter; the clock output to the
// next board; the fan; the board's place in the chain; the trigger delay and holdoff; the watchdog test) are carried
// out only with the padding the software sends. Garbled data, such as a command stream that got out of step because
// bytes were lost (a firmware upload, say), is refused and counted. A refused command still sends the reply it would
// have sent (GARBLED_REPLY, or the unchanged value), except a readout, phase step or watchdog test, which send none.
`define GARBLED_REPLY 32'hEE0000ED
`define COUNT_GARBLED if (garbled_count != 8'hff) garbled_count <= garbled_count + 8'd1;

integer i;
always @ (posedge clk) begin

   eventcounter_sync <= eventcounter;
   ram_address_triggered_sync <= ram_address_triggered;
   sample_triggered_sync <= sample_triggered;
   sample1_triggered_sync <= sample1_triggered;
   sample2_triggered_sync <= sample2_triggered;
   sample3_triggered_sync <= sample3_triggered;
   sample4_triggered_sync <= sample4_triggered;
   downsamplemergingcounter_triggered_sync <= downsamplemergingcounter_triggered;
   triggerphase_sync <= triggerphase;
   eventtime_sync <= eventtime;
   phase_diff_sync1 <= phase_diff;
   phase_diff_b_sync1 <= phase_diff_b;
   phase_diff_sync <= phase_diff_sync1;
   phase_diff_b_sync <= phase_diff_b_sync1;
   boardin_sync <= boardin;
   overrange_sync1 <= overrange;
   overrange_sync <= overrange_sync1;
   for (i=0;i<4;i=i+1) if (overrange_sync[i]) overrange_counter[i] <= overrange_counter[i] + 1;

   if (probecompcounter==16'd25000) begin
      boardout[3] <= ~boardout[3]; // for probe compensation, 1kHz
      probecompcounter <= 0;
   end
   else probecompcounter <= probecompcounter + 16'd1;

   // Watchdog timer: increment when not in RX state, check for timeout
   if (state == RX) begin
      watchdog_timer <= 0; // reset timer when in RX state
   end
   else if (state != INIT && state != BOOTUP) begin
      if (watchdog_timer >= WATCHDOG_LIMIT) begin
         // Watchdog timeout! Force return to INIT
         watchdog_counter <= watchdog_counter + 1;
         watchdog_timer <= 0;
         // Will be handled in the default case of state machine
      end
      else begin
         watchdog_timer <= watchdog_timer + 30'd1;
      end
   end

   if (flash_reset_hold != 0) flash_reset_hold <= flash_reset_hold - 7'd1;
   if (state == RX && i_tvalid && rx_counter == 7) idle_timer <= 0; // a complete command arrived
   else if (idle_timer < IDLE_LIMIT) idle_timer <= idle_timer + 32'd1;

   case (state)
   INIT : begin
      spireset_L <= 1'b1;
      pllreset2 <= 1'b0;
      rx_counter <= 0;
      length <= 0;
      spistate <= 0;
      spitxdv <= 1'b0;
      spics <= 8'hff;
      channel <= 6'd0;
      channel2 <= 6'd0;
      triggerlive <= 1'b0;
      didreadout <= 1'b0;
      rx_idle_timer <= 0;
      // leave no command half done (e.g. after the watchdog), so the next one starts from the beginning
      spicscounter <= 0;
      flashstate <= 0;
      flashbusycounter <= 0;
      flash_rden <= 1'b0;
      flash_read <= 1'b0;
      flash_write <= 1'b0;
      flash_bulk_erase <= 1'b0;
      if (didbootup) state <= RX;
      else state <= BOOTUP;
   end

   RX : begin
      if (i_tvalid) begin // get 8 bytes
         rx_data[rx_counter] <= i_tdata;
         rx_idle_timer <= 0;
         if (rx_counter==7) begin
            state <= PROCESS;
            rx_counter <= 0;
            flash_timer <= 0;
         end
         else rx_counter <= rx_counter + 4'd1;
      end
      else if (rx_counter != 0) begin // in the middle of a command
         if (rx_idle_timer >= RX_TIMEOUT) begin // the rest never came: drop it, so later commands aren't misaligned
            rx_counter <= 0;
            rx_idle_timer <= 0;
         end
         else rx_idle_timer <= rx_idle_timer + 1;
      end
   end

   PROCESS : begin // do something, based on the command in the first byte
      case (rx_data[0])
      0 : begin // send a length of bytes from the RAM buffer (padding 0,99,99,99,<length>)
         if (rx_data[1]==99 && rx_data[2]==99 && rx_data[3]==99) begin
            length <= {rx_data[7],rx_data[6],rx_data[5],rx_data[4]};
            ram_rd_address <= ram_address_triggered_sync - ram_preoffset; // set the address to read from at the triggered point - an offset, to see what happened before the trigger
            state <= TX_DATA1;
         end
         else begin // garbled: no reply, as for an unknown command
            `COUNT_GARBLED
            length <= 0;
            o_tvalid <= 1'b0;
            state <= INIT;
         end
      end

      1 : begin // sets length of data to take, activates trigger for new event if we don't already have one
         triggertype <= rx_data[1]; // while we're at it, set the trigger type
         channeltype <= rx_data[2]; // and the channel type (bit0: single or dual, bit1: oversampling (swapped inputs))
         lengthtotake <= {rx_data[5],rx_data[4]};
         if (acqstate_sync == 0) triggerlive <= 1'b1; // gets reset in INIT state
         o_tdata <= {4'd0,sample_triggered_sync,acqstate_sync}; // return acqstate, so we can see if we have an event ready to be read out, and which samples triggered (to prevent jitter)
         `SEND_STD_USB_RESPONSE
      end

      2 : begin // reads version or does other stuff
         case (rx_data[1]) 
         0: o_tdata <= version;
         1: o_tdata <= {24'd0,boardin_sync};
         2: o_tdata <= overrange_counter[rx_data[2][1:0]];
         3: o_tdata <= eventcounter_sync;
         4: o_tdata <= {16'd0,triggerphase_sync[7:0],downsamplemergingcounter_triggered_sync};
         5: begin
            lvdsout_spare <= rx_data[2][0]; // used for telling order of devices
            o_tdata <= {8'd0, 7'd0,lvdsin_spare, 4'd0,lockinfo, 7'd0,~clkswitch};
         end
         6: begin // old on/off fan control (padding 2,6,<on>,100,100,100,100,100)
            if (rx_data[3]==100 && rx_data[4]==100 && rx_data[5]==100 && rx_data[6]==100 && rx_data[7]==100) begin
               if (rx_data[2][0]) fanpwm <= 8'hff;
               else fanpwm <= 8'h00;
               o_tdata <= fanon;
            end
            else begin
               `COUNT_GARBLED
               o_tdata <= `GARBLED_REPLY;
            end
         end
         7: begin
            prelengthtotake <= {rx_data[3],rx_data[2]};
            o_tdata <= prelengthtotake;
         end
         8: begin
            dorolling <= rx_data[2][0];
            o_tdata <= dorolling;
         end
         9: begin // the clock output to the next board (padding 2,9,<on>,0,99,99,99,99)
            if (rx_data[3]==0 && rx_data[4]==99 && rx_data[5]==99 && rx_data[6]==99 && rx_data[7]==99) begin
               clkout_ena <= rx_data[2][0];
               o_tdata <= {31'd0,clkout_ena};
            end
            else begin
               `COUNT_GARBLED
               o_tdata <= `GARBLED_REPLY;
            end
         end
         10: begin
            auxoutselector <= rx_data[2][3:0];
            o_tdata <= {28'd0,auxoutselector};
         end
         11: o_tdata <= eventtime_sync;
         12: o_tdata <= {16'd0,phase_diff_sync};
         13: o_tdata <= {16'd0,phase_diff_b_sync};
         14: begin // the board's place in the chain (padding 2,14,<firstlast>,0,99,99,99,99)
            if (rx_data[3]==0 && rx_data[4]==99 && rx_data[5]==99 && rx_data[6]==99 && rx_data[7]==99) begin
               firstlast <= rx_data[2][1:0];
               o_tdata <= {30'd0,firstlast};
            end
            else begin
               `COUNT_GARBLED
               o_tdata <= `GARBLED_REPLY;
            end
         end
         15: o_tdata <= {12'd0, sample1_triggered_sync};
         16: o_tdata <= {12'd0, sample2_triggered_sync};
         17: o_tdata <= {12'd0, sample3_triggered_sync};
         18: o_tdata <= {12'd0, sample4_triggered_sync};
         19: begin // reload the firmware from flash: only with the padding the software sends (2,19,1,0,100,100,100,100),
                   // so that garbled data (e.g. a firmware upload that got out of step) can't load a half-written flash
            if (rx_data[3]==0 && rx_data[4]==100 && rx_data[5]==100 && rx_data[6]==100 && rx_data[7]==100) begin
               reloadflash <= rx_data[2][0];
               o_tdata <= 999;
            end
            else o_tdata <= 998;
         end
         20: begin // trigger delay and holdoff (padding 2,20,<delay>,<holdoff>,0,0,0,0)
            if (rx_data[4]==0 && rx_data[5]==0 && rx_data[6]==0 && rx_data[7]==0) begin
               trigger_options[0] <= rx_data[2];
               trigger_options[1] <= rx_data[3];
               o_tdata <= 120;
            end
            else begin
               `COUNT_GARBLED
               o_tdata <= `GARBLED_REPLY;
            end
         end
         21: begin // new pwm fan control (padding 2,21,<pwm>,100,100,100,100,100)
            if (rx_data[3]==100 && rx_data[4]==100 && rx_data[5]==100 && rx_data[6]==100 && rx_data[7]==100) begin
               fanpwm <= rx_data[2];
               o_tdata <= {24'd0,fanpwm};
            end
            else begin
               `COUNT_GARBLED
               o_tdata <= `GARBLED_REPLY;
            end
         end
         22: o_tdata <= watchdog_counter;
         23: o_tdata <= {8'd0, garbled_count, flash_timeout_count, idle_reset_count}; // safeguard counters
         default: o_tdata <= 0;
         endcase
         `SEND_STD_USB_RESPONSE
      end

      3 : begin // SPI command (padding 3,<cs>,<bytes 1-4>,100,<number of bytes: 2, 3 or 4>)
         case (spistate)
         0 : begin
            if (rx_data[6]!=100 || (rx_data[7]!=2 && rx_data[7]!=3 && rx_data[7]!=4)) begin // garbled
               `COUNT_GARBLED
               o_tdata <= `GARBLED_REPLY;
               `SEND_STD_USB_RESPONSE
            end
            else begin
               spimisossel <= rx_data[1][2:0]; // select requested data from chip
               spics[rx_data[1][2:0]] <= 1'b0; //select requested chip
               spitx <= rx_data[2]; //first byte to send
               if (spicscounter==6'd10) begin // wait a bit for cs to go low
                  spicscounter <= 6'd0;
                  spistate <= 4'd1;
               end
               else spicscounter <= spicscounter + 6'd1;
            end
         end
         1 : begin
            if (spitxready) begin
               spitxdv <= 1'b1;
               if (rx_data[7]==2) spistate <= 4'd4; //sending 2 bytes
               else spistate <= 4'd2; // sending more than 2 bytes
            end
         end
         2 : begin
            spitxdv <= 1'b0;
            spitx <= rx_data[3];//second byte to send
            spistate <= 4'd3;
         end
         3 : begin
            if (spitxready) begin
               spitxdv <= 1'b1;
               spistate <= 4'd4;
            end
         end
         4 : begin
            spitxdv <= 1'b0;
            spitx <= rx_data[4];//third byte to send (ignored during read)
            if (spirxdv) begin
               spistate <= 4'd5;
               o_tdata[15:8] <= spirx; // send back the SPI data read during byte 1 (used for slowadc)
            end
         end
         5 : begin
            if (spitxready) begin
               spitxdv <= 1'b1;
               if (rx_data[7]==4) spistate <= 4'd6; // send the 4th byte
               else spistate <= 4'd8; // skip the 4th byte
            end
         end
         6 : begin
            spitxdv <= 1'b0;
            spitx <= rx_data[5];//fourth byte to send
            spistate <= 4'd7;
         end
         7 : begin
            if (spitxready) begin
               spitxdv <= 1'b1;
               spistate <= 4'd8;
            end
         end
         8 : begin
            spitxdv <= 1'b0;
            if (spirxdv) begin
               spistate <= 4'd9;
               o_tdata[7:0] <= spirx; // send back the SPI data read
            end
         end
         9 : begin
            if (spicscounter==6'd35) begin // wait a bit before setting cs high
               spicscounter<=6'd0;
               spistate <= 4'd0;
               `SEND_STD_USB_RESPONSE
            end
            else spicscounter <= spicscounter + 6'd1;
         end
         default : spistate <= 4'd0;
         endcase
      end

      4 : begin // set SPI_MODE (see SPI_Master.v) (padding 4,<mode>,0,0,0,0,0,0)
         if (rx_data[2]==0 && rx_data[3]==0 && rx_data[4]==0 && rx_data[5]==0 && rx_data[6]==0 && rx_data[7]==0) begin
            spireset_L <= 1'b0;
            spi_mode <= rx_data[1][1:0];
            o_tdata <= rx_data[1];
         end
         else begin
            `COUNT_GARBLED
            o_tdata <= `GARBLED_REPLY;
         end
         `SEND_STD_USB_RESPONSE
      end

      5 : begin // reset plls (padding 5,99,99,99,100,100,100,100)
         if (rx_data[1]==99 && rx_data[2]==99 && rx_data[3]==99 &&
             rx_data[4]==100 && rx_data[5]==100 && rx_data[6]==100 && rx_data[7]==100) begin
            pllreset2 <= 1'b1;
            o_tdata <= 5;
         end
         else begin
            `COUNT_GARBLED
            o_tdata <= `GARBLED_REPLY;
         end
         `SEND_STD_USB_RESPONSE
      end

      6 : begin // for clock phase adjustment (padding 6,<pll 0-3>,<counter 0-6>,<up 0-1>,100,100,100,100), no reply
         if (rx_data[1]<=3 && rx_data[2]<=6 && rx_data[3]<=1 &&
             rx_data[4]==100 && rx_data[5]==100 && rx_data[6]==100 && rx_data[7]==100) begin
            phasecounterselect <= rx_data[2][2:0];// 000:all 001:M 010:C0 011:C1 100:C2 101:C3 110:C4.
            phaseupdown <= rx_data[3][0]; // up or down
            scanclk <= 1'b0; // start low
            phasestep[rx_data[1]] <= 1'b1; // assert - the index here selects which pll to adjust
            pllclock_counter <= 0;
            scanclk_cycles <= 0;
            state <= PLLCLOCK;
         end
         else begin // garbled: no reply, as for a phase step
            `COUNT_GARBLED
            state <= INIT;
         end
      end

      7 : begin // try to switch clocks: only with the padding the software sends (7,0,0,0,99,99,99,99), so that garbled
                // data can't switch a board to a clock that isn't there
         if (rx_data[4]==99 && rx_data[5]==99 && rx_data[6]==99 && rx_data[7]==99) begin
            clkswitch <= ~clkswitch;
            o_tdata <= {8'd0,8'd0,4'd0,lockinfo,7'd0,~clkswitch};
         end
         else o_tdata <= {8'd0,8'd0,4'd0,lockinfo,7'd0,clkswitch};
         `SEND_STD_USB_RESPONSE
      end

      8 : begin // trigger settings
         // Pack threshold and threshold2 into 24-bit variables [11:0]=thresh, [23:12]=thresh2
         if (rx_data[7] >= 8'd128) begin
            // No runt rejection: set thresh2 to min/max
            lowerthresh <= {
                -12'd2048, // lowerthresh2
                thresh_from_setting(rx_data[1] - rx_data[2]) // lowerthresh
                };
            upperthresh <= {
                12'd2047,  // upperthresh2
                thresh_from_setting(rx_data[1] + rx_data[2]) // upperthresh
                };
         end else begin
            // Runt rejection enabled
            lowerthresh <= {
                thresh_from_setting(rx_data[1] - rx_data[2] - rx_data[7]),  // lowerthresh2
                thresh_from_setting(rx_data[1] - rx_data[2]) // lowerthresh
                };
            upperthresh <= {
                thresh_from_setting(rx_data[1] + rx_data[2] + rx_data[7]), // upperthresh2
                thresh_from_setting(rx_data[1] + rx_data[2]) // upperthresh
                };
         end
         ram_preoffset <= (rx_data[3][1:0]<<8) + rx_data[4];
         triggerToT <= rx_data[5];
         triggerchan <= rx_data[6][0];
         o_tdata <= 8;
         `SEND_STD_USB_RESPONSE
      end

      9 : begin // downsample and highres settings (padding 9,<downsample>,<highres>,<merging>,100,100,100,100)
         if (rx_data[4]==100 && rx_data[5]==100 && rx_data[6]==100 && rx_data[7]==100) begin
            downsample <= rx_data[1][4:0];
            highres <= rx_data[2][0];
            downsamplemerging <= rx_data[3];
            o_tdata <= 9;
         end
         else begin
            `COUNT_GARBLED
            o_tdata <= `GARBLED_REPLY;
         end
         `SEND_STD_USB_RESPONSE
      end

      10 : begin // boardout controls: relays and clock splitter (padding 10,<bit>,<0 or 1>,0,0,0,0,0)
         if (rx_data[2]<=1 && rx_data[3]==0 && rx_data[4]==0 && rx_data[5]==0 && rx_data[6]==0 && rx_data[7]==0) begin
            boardout[rx_data[1][2:0]] <= rx_data[2][0]; // set bit given by rx_data1 to value in rx_data2
            o_tdata <= boardout;
         end
         else begin
            `COUNT_GARBLED
            o_tdata <= `GARBLED_REPLY;
         end
         `SEND_STD_USB_RESPONSE
      end

      11 : begin // LED controls
         neo_color[0] <= {rx_data[4],rx_data[3],rx_data[2]};
         neo_color[1] <= {rx_data[7],rx_data[6],rx_data[5]};
         send_color <= rx_data[1][0];
         o_tdata <= 123;
         `SEND_STD_USB_RESPONSE
      end

      12 : begin // not used yet
         o_tdata <= 0;
         `SEND_STD_USB_RESPONSE
      end

      13 : begin // test watchdog timer - doesn't return! (padding 13,0,0,0,0,0,0,0)
         if (rx_data[1]!=0 || rx_data[2]!=0 || rx_data[3]!=0 || rx_data[4]!=0 || rx_data[5]!=0 || rx_data[6]!=0 ||
             rx_data[7]!=0) begin // garbled: don't hang
            `COUNT_GARBLED
            state <= INIT;
         end
      end

      14 : begin // read-register function
         // Returns register or wire value indentified by a number in rx_data[1]
         case (rx_data[1])
            0 : o_tdata <= {22'd0, ram_preoffset};
            1 : o_tdata <= {22'd0, ram_address_triggered_sync};
            2 : o_tdata <= {28'd0, spistate};
            3 : begin
               o_tdata <= version_minor;
               `SEND_STD_USB_RESPONSE
            end
            // ...
            13: o_tdata <= {31'd0, flash_busy}; // actually using this one
            default: o_tdata <= 123_456_789;
         endcase
         `SEND_STD_USB_RESPONSE
      end

      15 : begin // read from flash
         case (flashstate)
         0 : begin
            if (!flash_busy && flash_reset_hold == 0) begin // (not while the flash controller is being reset)
               flash_addr <= {rx_data[1],rx_data[2],rx_data[3]};
               if (flashbusycounter==8) begin // wait for flash to not be busy, then start (need extra 2 clk_over_4 cycles according to note in datasheet)
                  flashbusycounter<=0;
                  flash_rden <= 1'b1;
                  flash_read <= 1'b1;
                  flashstate <= 4'd1;
               end
               else flashbusycounter <= flashbusycounter+4'd1;
            end
         end
         1 : begin
            if (flash_busy) begin // once busy, read has started
               if (flashbusycounter==4) begin // wait for addr to register
                  flashbusycounter<=0;
                  flash_rden <= 1'b0;
                  flash_read <= 1'b0;
                  flashstate <= 4'd2;
               end
               else flashbusycounter <= flashbusycounter+4'd1;
            end
         end
         2 : begin
            if (flash_data_valid) begin // once we got data, we're done
               flashstate <= 4'd0;
               o_tdata <= {8'd0, 8'd0, 8'd0, flash_dataout};
               `SEND_STD_USB_RESPONSE
            end
         end
         default : flashstate <= 4'd0;
         endcase
      end

      16 : begin // write to flash
         case (flashstate)
         0 : begin
            if (!flash_busy && flash_reset_hold == 0) begin // (not while the flash controller is being reset)
               flash_addr <= {rx_data[1],rx_data[2],rx_data[3]};
               flash_datain <= rx_data[4];
               if (flashbusycounter==8) begin // wait for flash to not be busy, then start (need extra 2 clk_over_4 cycles according to note in datasheet)
                  flashbusycounter<=0;
                  flashstate <= 4'd1;
               end
               else flashbusycounter <= flashbusycounter+4'd1;
            end
         end
         1 : begin
            if (flashbusycounter==4) begin // wait for data and addr to register
               flashbusycounter<=0;
               if (rx_data[5]==100 && rx_data[6]==101 && rx_data[7]==102) begin
                  flash_write <= 1'b1;
                  flashstate <= 4'd2;
               end
               else flashstate <= 4'd4; // not done: the command is garbled
            end
            else flashbusycounter <= flashbusycounter+4'd1;
         end
         2 : begin
            if (flash_busy) begin // once busy
               if (flashbusycounter==4) begin // wait for write to start
                  flashbusycounter<=0;
                  flash_write <= 1'b0;
                  flashstate <= 4'd3;
               end
               else flashbusycounter <= flashbusycounter+4'd1;
            end
         end
         3 : begin // we'll return immediately, future operations will wait for busy to be deasserted
            flashstate <= 4'd0;
            o_tdata <= {8'd0, 8'd0, 8'd0, 8'd200};
            `SEND_STD_USB_RESPONSE
         end
         4 : begin // garbled command, nothing written
            flashstate <= 4'd0;
            o_tdata <= {8'd0, 8'd0, 8'd0, 8'd201};
            `SEND_STD_USB_RESPONSE
         end
         default : flashstate <= 4'd0;
         endcase
      end

      17 : begin // erase flash
         case (flashstate)
         0 : begin
            if (!flash_busy && flash_reset_hold == 0) begin // (not while the flash controller is being reset)
               if (flashbusycounter==12) begin // wait for flash to not be busy, then start (need extra 2 clk_over_4 cycles according to note in datasheet)
                  flashbusycounter<=0;
                  if (rx_data[5]==100 && rx_data[6]==101 && rx_data[7]==102) begin
                     flash_bulk_erase <= 1'b1;
                     flashstate <= 4'd1;
                  end
                  else flashstate <= 4'd3; // not done: the command is garbled
               end
               else flashbusycounter <= flashbusycounter+4'd1;
            end
         end
         1 : begin
            if (flash_busy) begin // once busy, erase has started
               if (flashbusycounter==12) begin // wait for erase to start
                  flashbusycounter<=0;
                  flash_bulk_erase <= 1'b0;
                  flashstate <= 4'd2;
               end
               else flashbusycounter <= flashbusycounter+4'd1;
            end
         end
         2 : begin // we'll return immediately, future operations will wait for busy to be deasserted
            flashstate <= 4'd0;
            o_tdata <= {8'd0, 8'd0, 8'd0, 8'd222};
            `SEND_STD_USB_RESPONSE
         end
         3 : begin // garbled command, nothing erased
            flashstate <= 4'd0;
            o_tdata <= {8'd0, 8'd0, 8'd0, 8'd223};
            `SEND_STD_USB_RESPONSE
         end
         default : flashstate <= 4'd0;
         endcase
      end

      default : begin // some command we didn't know, don't send anything back, just return
         length <= 0;
         o_tvalid <= 1'b0;
         state <= INIT;
      end

      endcase
   end

   TX_DATA_CONST : begin
      if (o_tready) begin
         if (length >= 4) begin
            length <= length - 16'd4;
         end else begin
            length <= 0;
            o_tvalid <= 1'b0;
            state <= INIT;
         end
      end
   end

   TX_DATA1 : begin
      o_tvalid <= 1'b0;
      if (o_tready) begin
         state <= TX_DATA2; // wait for data
      end
   end

   TX_DATA2 : begin
      o_tvalid <= 1'b0;
      if (o_tready) begin
         channel <= 6'd0;
         channel2 <= 6'd0;
         state <= TX_DATA3; // wait for data
      end
   end

   TX_DATA3 : begin
      if (o_tready) begin
         o_tvalid <= 1'b1;
         if (channel==48) begin
            if (clkstrprob) o_tdata <= {16'hbeef,16'h01}; // marker, clkstr problem
            else o_tdata <= {16'hbeef,16'h00}; // marker, no problems
         end
         else if (channel==44 || channel==46) begin
            numones=0;
            numones2=0;
            for (i=0; i<10; i++) begin
               if (channel==44) begin
                  o_tdatatemp[i] = lvdsbitsin[14*(0+i)+13]; //samplestr 0-9
                  o_tdatatemp[i+16] = lvdsbitsin[14*(10+i)+13]; //samplestr 10-19
               end
               else begin
                  o_tdatatemp[i] = lvdsbitsin[14*(20+i)+13]; //samplestr 20-29
                  o_tdatatemp[i+16] = lvdsbitsin[14*(30+i)+13]; //samplestr 30-39
               end
               if (o_tdatatemp[i]) numones=numones+4'd1;
               if (o_tdatatemp[i+16]) numones2=numones2+4'd1;
            end
            for (i=0; i<6; i++) begin
               o_tdatatemp[i+10] = 0; //padding
               o_tdatatemp[i+26] = 0; //padding
            end
            if (numones>1 || numones2>1) clkstrprob<=1'b1; // issue with str
            o_tdata <= o_tdatatemp;
         end
         else if (channel==40 || channel==42) begin
            for (i=0; i<10; i++) begin
               if (channel==40) begin
                  o_tdatatemp[i] = lvdsbitsin[14*(0+i)+12]; //sampleclk 0-9
                  o_tdatatemp[i+16] = lvdsbitsin[14*(10+i)+12]; //sampleclk 10-19
               end
               else begin
                  o_tdatatemp[i] = lvdsbitsin[14*(20+i)+12]; //sampleclk 20-29
                  o_tdatatemp[i+16] = lvdsbitsin[14*(30+i)+12]; //sampleclk 30-39
               end
            end
            for (i=0; i<6; i++) begin
               o_tdatatemp[i+10] = 0; //padding
               o_tdatatemp[i+26] = 0; //padding
            end
            if ( (o_tdatatemp[9:0]!=10'd341 && o_tdatatemp[9:0]!=10'd682) ||
                 (o_tdatatemp[25:16]!=10'd341 && o_tdatatemp[25:16]!=10'd682) ) clkstrprob<=1'b1; // issue with clk
            o_tdata <= o_tdatatemp;
         end
         else begin // data
            if (channeltype[0]==1'b0) begin // single channel mode
               o_tdata  <= {lvdsbitsin[14*(38-channel) +: 12], 4'd0, lvdsbitsin[14*(39-channel) +: 12], 4'd0};
            end
            else begin // two channel mode
               o_tdata  <= {lvdsbitsin[14*(38-channel2) +: 12], 4'd0, lvdsbitsin[14*(39-channel2) +: 12], 4'd0};
            end
            clkstrprob <= 1'b0; // assume no clkstr problems, will check in next steps
         end
         channel <= channel + 6'd2;
         channel2 <= channel2 + 6'd2;
         state <= TX_DATA4;
      end
   end

   TX_DATA4 : begin
      if (o_tready) begin
         o_tvalid <= 1'b0;
         if (length >= 4) begin
            length <= length - 16'd4;

            if (channel==10) channel2 <= 6'd20;
            if (channel==20) channel2 <= 6'd10;
            if (channel==30) channel2 <= 6'd30;

            if (channel==50) begin
               channel <= 0;
               ram_rd_address <= ram_rd_address + 10'd1;
               state <= TX_DATA1;
            end
            else state <= TX_DATA3;
         end
         else begin
            length <= 0;
            channel <= 0;
            channel2 <= 0;
            didreadout <= 1'b1; // tell it we have read out this event (could be moved earlier?)
            state <= RX;
         end
      end
   end

   PLLCLOCK : begin // to step the clock phase, you have to toggle scanclk a few times
      pllclock_counter <= pllclock_counter+8'd1;
      if (pllclock_counter[4]) begin
         scanclk <= ~scanclk;
         pllclock_counter <= 0;
         scanclk_cycles <= scanclk_cycles + 8'd1;
         if (scanclk_cycles>5) phasestep[rx_data[1]] <= 1'b0; // deassert!
         if (scanclk_cycles>7) state <= INIT;
      end
   end

   BOOTUP : begin // runs once at startup
      didbootup <= 1'b1;

      neo_color[0] <= 24'h0f0f0f; // B R G
      neo_color[1] <= 24'h0f0f0f;
      send_color <= 1'b1;

      rx_data[0] <= 8'd3; // SPI command
      rx_data[1] <= 8'd0; // talk to ADC
      rx_data[2] <= 8'h00; // ADC address 1
      rx_data[3] <= 8'h02; // ADC address 2
      rx_data[4] <= 8'h03; // power down ADC
      rx_data[6] <= 8'd100; // (the padding of an SPI command, see command 3)
      rx_data[7] <= 8'd3; // 3 bytes
      state <= PROCESS;
   end

   default : state <= INIT;
   endcase

   // Watchdog timeout handler: force return to INIT if timeout occurred
   if (watchdog_timer >= WATCHDOG_LIMIT && state != RX && state != INIT && state != BOOTUP) begin
      o_tvalid <= 1'b0;
      state <= INIT;
   end

   // A flash command that has waited too long for the flash controller: abort it with an error reply, and reset the
   // flash controller, so the board keeps answering and the firmware upload can be tried again
   if (state == PROCESS && (rx_data[0] == 15 || rx_data[0] == 16 || rx_data[0] == 17)) begin
      if (flash_timer >= FLASH_TIMEOUT) begin
         flash_timer <= 0;
         flashstate <= 0;
         flashbusycounter <= 0;
         flash_rden <= 1'b0;
         flash_read <= 1'b0;
         flash_write <= 1'b0;
         flash_bulk_erase <= 1'b0;
         flash_reset_hold <= 7'd127;
         flash_timeout_count <= flash_timeout_count + 8'd1;
         o_tdata <= 32'hEE0000EE;
         `SEND_STD_USB_RESPONSE
      end
      else flash_timer <= flash_timer + 1;
   end

   // No command for a long time: start the command handler over, and reset the flash controller
   if (idle_timer >= IDLE_LIMIT && !(state == RX && i_tvalid)) begin // (not while a byte arrives)
      idle_timer <= 0;
      idle_reset_count <= idle_reset_count + 8'd1;
      flash_reset_hold <= 7'd127;
      o_tvalid <= 1'b0;
      state <= INIT;
   end
end

// fan PWM control
pwm_generator fan_pwm_control (
   .clk(clk50),
   .rst_n(rstn),
   .duty_cycle(fanpwm),
   .pwm_out(fanon)
);

// make 12.5 MHz clock, for flash and RGB LEDs. (It's made from this module's clock, c2, not from clk50, as they hand data to
// each other: on a board that takes its clock from the board before it over LVDS, c2 comes from that board's crystal.)
reg clk_over_4_counter = 0;
always @ (posedge clk) begin
   if (clk_over_4_counter) clk_over_4 <= ~clk_over_4;
   clk_over_4_counter <= clk_over_4_counter + 1'b1;
end

// for pll reset, need to run the logic on the crystal directly, not the pll output
reg [1:0] pllresetstate=0;
reg pllreset2=0;
always @ (posedge clk50) begin
   case (pllresetstate)
   0 : begin
      if (pllreset2) begin
         pllreset <= 1'b1;
         pllresetstate <= 2'd1;
      end
   end
   1 : begin
      pllreset<=1'b0;
      if (!pllreset2) pllresetstate <= 2'd0;
   end
   endcase
end

assign flash_reset = ~rstn | (flash_reset_hold != 0); // active high flash controller reset signal
assign i_tready = (state == RX); // for FT232H data output
assign o_tkeep  = (length>=4) ? 4'b1111 : (length==3) ? 4'b0111 :(length==2) ? 4'b0011 : (length==1) ? 4'b0001 : /*length==0*/ 4'b0000;
assign o_tlast  = (length>=4) ? 1'b0 : 1'b1;

endmodule
