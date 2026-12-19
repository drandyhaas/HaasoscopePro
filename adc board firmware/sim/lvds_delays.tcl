# Prints the delays the multi-board simulation needs: for each path, every clock version of it, as
#   RESULT <model> <name> data_delay=<ns> clock_skew=<ns> arrival=<ns> from_clock=<name> to_clock=<name>
proc clkname {c} { if {[catch {set n [get_clock_info -name $c]}]} { return "none" } ; return $n }
proc show {model name from to} {
  if {[get_collection_size $from] == 0 || [get_collection_size $to] == 0} { puts "RESULT $model $name none"; return }
  foreach kind {-setup -hold} {
    set ps [get_timing_paths -from $from -to $to $kind -npaths 20 -pairs_only]
    foreach_in_collection p $ps {
      puts "RESULT $model $name kind=$kind data_delay=[get_path_info $p -data_delay] clock_skew=[get_path_info $p -clock_skew] arrival=[get_path_info $p -arrival_time] launch=[get_path_info $p -launch_time] latch=[get_path_info $p -latch_time] from_clock=[clkname [get_path_info $p -from_clock]] to_clock=[clkname [get_path_info $p -to_clock]] from=[get_node_info -name [get_path_info $p -from]] to=[get_node_info -name [get_path_info $p -to]]"
    }
  }
}
project_open coincidence -revision coincidence
foreach model {slow fast} {
  create_timing_netlist -model $model
  read_sdc
  update_timing_netlist
  set tr  [get_registers -nowarn *triggerer*|lvdsout_trig]
  set trb [get_registers -nowarn *triggerer*|lvdsout_trig_b]
  show $model out_trig   $tr  [get_ports lvdsout_trig]
  show $model out_trigb  $trb [get_ports lvdsout_trig_b]
  show $model out_clk    [get_pins -nowarn -compatibility_mode *pllmain*pll1|clk[1]] [get_ports lvdsout_clk]
  show $model in_sync_trig   [get_ports lvdsin_trig]   [get_registers -nowarn *triggerer*|lvdsin_trig_sync]
  show $model in_sync_trigb  [get_ports lvdsin_trig_b] [get_registers -nowarn *triggerer*|lvdsin_trig_b_sync]
  show $model in_fall_trigb  [get_ports lvdsin_trig_b] [get_registers -nowarn *triggerer*|lvdsin_trig_b_fall]
  show $model in_fall_trig   [get_ports lvdsin_trig]   [get_registers -nowarn *triggerer*|lvdsin_trig_fall]
  show $model in_pd_trig     [get_ports lvdsin_trig]   [get_registers -nowarn *inst10*|stop_s1]
  show $model in_pdn_trig    [get_ports lvdsin_trig]   [get_registers -nowarn *inst10*|stopn_s1]
  show $model in_pd_trigb    [get_ports lvdsin_trig_b] [get_registers -nowarn *inst7*|stop_s1]
  show $model in_pdn_trigb   [get_ports lvdsin_trig_b] [get_registers -nowarn *inst7*|stopn_s1]
  show $model start_pd_trig   $tr  [get_registers -nowarn *inst7*|start_s1]
  show $model start_pd_trigb  $trb [get_registers -nowarn *inst10*|start_s1]
  foreach {name f t} [list \
      start_pd_trig   [get_registers -nowarn *triggerer*|lvdsout_trig]   [get_registers -nowarn *inst7*|start_s1] \
      start_pd_trigb  [get_registers -nowarn *triggerer*|lvdsout_trig_b] [get_registers -nowarn *inst10*|start_s1] \
      out_trig_rp     [get_registers -nowarn *triggerer*|lvdsout_trig]   [get_ports lvdsout_trig] ] {
    foreach mm {max min} {
      if {$mm == "max"} { catch {report_path -from $f -to $t -npaths 1 -stdout} r } else { catch {report_path -from $f -to $t -npaths 1 -min_path -stdout} r }
      puts "RPATH $model $name $mm [string range $r 0 200]"
    }
  }
  delete_timing_netlist
}
project_close
