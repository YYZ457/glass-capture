# Vivado 2022.1：ZCU102 上的 PL 设计 —— sg_detect 挂在 DDR 旁边，Linux 下用 fpga_manager 在线加载。
# 不生成、不替换 BOOT.BIN：板上 FSBL 配好的 PS 不变，这里 PS 端口位宽必须和板上现状一致
# （2026-12-11 只读实测：HPM0/1_FPD 128 位 AFI_FS=0xA00；HPM0_LPD 32 位；HP0–3、HPC0/1 128 位 RDCTRL/WRCTRL=0x3B0）。
#
# 地址：
#   0xA000_0000  sg_detect 控制寄存器（偏移见 HLS 生成的 xsg_detect_hw.h）
#   0xA001_0000  ID 寄存器（只读常数 0x53474431 "SGD1"），软件先读它确认是我们的比特流
#   0x8002_0000  axi_intc 占位：原来的 PL 设计在这里有中断控制器且 Linux 驱动还绑着，
#                保留同地址的同类 IP，万一驱动访问也有应答，不会把总线挂死
# 时钟：pl_clk0（板上 fclk0 现为 99.99 MHz）。
#
# 运行（工程放 D 盘）：
#   cd D:\SG3000_Captures\fpga_build
#   D:\Xilinx\Vivado\2022.1\bin\vivado.bat -mode batch -source <本目录>\build.tcl
# 输出：D:\SG3000_Captures\fpga_build\out\sg_pl.bit、sg_pl.bit.bin（给 fpga_manager）、sg_pl.xsa、报告
set here  [file dirname [file normalize [info script]]]
set build [pwd]
set iprepo $build/sg_detect_hls/s1/impl/ip
set out $build/out
file mkdir $out

create_project -force sg_pl $build/sg_pl -part xczu9eg-ffvb1156-2-e
set_property board_part xilinx.com:zcu102:part0:3.4 [current_project]
set_property ip_repo_paths [list $iprepo] [current_project]
update_ip_catalog

create_bd_design sg_pl
set ps [create_bd_cell -type ip -vlnv [lindex [get_ipdefs *zynq_ultra_ps_e*] end] ps]
apply_bd_automation -rule xilinx.com:bd_rule:zynq_ultra_ps_e -config {apply_board_preset "1"} $ps
set_property -dict [list \
    CONFIG.PSU__USE__M_AXI_GP0 {1} CONFIG.PSU__MAXIGP0__DATA_WIDTH {128} \
    CONFIG.PSU__USE__M_AXI_GP1 {0} \
    CONFIG.PSU__USE__M_AXI_GP2 {1} CONFIG.PSU__MAXIGP2__DATA_WIDTH {32} \
    CONFIG.PSU__USE__S_AXI_GP2 {1} CONFIG.PSU__SAXIGP2__DATA_WIDTH {128} \
    CONFIG.PSU__USE__S_AXI_GP0 {0} CONFIG.PSU__USE__S_AXI_GP1 {0} \
    CONFIG.PSU__USE__S_AXI_GP3 {0} CONFIG.PSU__USE__S_AXI_GP4 {0} CONFIG.PSU__USE__S_AXI_GP5 {0} \
    CONFIG.PSU__USE__IRQ0 {0} CONFIG.PSU__USE__IRQ1 {0} \
    CONFIG.PSU__FPGA_PL0_ENABLE {1} CONFIG.PSU__CRL_APB__PL0_REF_CTRL__FREQMHZ {100} \
    CONFIG.PSU__FPGA_PL1_ENABLE {0} CONFIG.PSU__FPGA_PL2_ENABLE {0} CONFIG.PSU__FPGA_PL3_ENABLE {0} \
] $ps

set rst [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset:5.0 rst]
connect_bd_net [get_bd_pins ps/pl_clk0] [get_bd_pins rst/slowest_sync_clk]
connect_bd_net [get_bd_pins ps/pl_resetn0] [get_bd_pins rst/ext_reset_in]

set det [create_bd_cell -type ip -vlnv glass-capture:hls:sg_detect:1.0 det]

# 控制：HPM0_FPD → SmartConnect → sg_detect + ID
set sc_ctl [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect:1.0 sc_ctl]
set_property -dict [list CONFIG.NUM_SI {1} CONFIG.NUM_MI {2}] $sc_ctl
connect_bd_intf_net [get_bd_intf_pins ps/M_AXI_HPM0_FPD] [get_bd_intf_pins sc_ctl/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins sc_ctl/M00_AXI] [get_bd_intf_pins det/s_axi_control]

set id [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_gpio:2.0 id]
set_property -dict [list CONFIG.C_ALL_INPUTS {1} CONFIG.C_GPIO_WIDTH {32}] $id
set idc [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 idc]
set_property -dict [list CONFIG.CONST_WIDTH {32} CONFIG.CONST_VAL {0x53474431}] $idc
connect_bd_net [get_bd_pins idc/dout] [get_bd_pins id/gpio_io_i]
connect_bd_intf_net [get_bd_intf_pins sc_ctl/M01_AXI] [get_bd_intf_pins id/S_AXI]

# 数据：sg_detect 两个主口 → SmartConnect → S_AXI_HP0_FPD（DDR）
set sc_mem [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect:1.0 sc_mem]
set_property -dict [list CONFIG.NUM_SI {2} CONFIG.NUM_MI {1}] $sc_mem
connect_bd_intf_net [get_bd_intf_pins det/m_axi_gmem0] [get_bd_intf_pins sc_mem/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins det/m_axi_gmem1] [get_bd_intf_pins sc_mem/S01_AXI]
connect_bd_intf_net [get_bd_intf_pins sc_mem/M00_AXI] [get_bd_intf_pins ps/S_AXI_HP0_FPD]

# 占位中断控制器：HPM0_LPD → axi_intc @ 0x8002_0000
set sc_lpd [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect:1.0 sc_lpd]
set_property -dict [list CONFIG.NUM_SI {1} CONFIG.NUM_MI {1}] $sc_lpd
set intc [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_intc:4.1 intc]
set_property -dict [list CONFIG.C_IRQ_CONNECTION {1}] $intc
set zero [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant:1.1 zero]
set_property -dict [list CONFIG.CONST_WIDTH {1} CONFIG.CONST_VAL {0}] $zero
connect_bd_net [get_bd_pins zero/dout] [get_bd_pins intc/intr]
connect_bd_intf_net [get_bd_intf_pins ps/M_AXI_HPM0_LPD] [get_bd_intf_pins sc_lpd/S00_AXI]
connect_bd_intf_net [get_bd_intf_pins sc_lpd/M00_AXI] [get_bd_intf_pins intc/s_axi]

# 时钟、复位
foreach p {ps/maxihpm0_fpd_aclk ps/maxihpm0_lpd_aclk ps/saxihp0_fpd_aclk det/ap_clk id/s_axi_aclk intc/s_axi_aclk \
           sc_ctl/aclk sc_mem/aclk sc_lpd/aclk} {
    connect_bd_net [get_bd_pins ps/pl_clk0] [get_bd_pins $p]
}
foreach p {det/ap_rst_n id/s_axi_aresetn intc/s_axi_aresetn} {
    connect_bd_net [get_bd_pins rst/peripheral_aresetn] [get_bd_pins $p]
}
foreach p {sc_ctl/aresetn sc_mem/aresetn sc_lpd/aresetn} {
    connect_bd_net [get_bd_pins rst/interconnect_aresetn] [get_bd_pins $p]
}

# 地址
assign_bd_address
set_property offset 0xA0000000 [get_bd_addr_segs ps/Data/SEG_det_Reg]
set_property range 64K [get_bd_addr_segs ps/Data/SEG_det_Reg]
set_property offset 0xA0010000 [get_bd_addr_segs ps/Data/SEG_id_Reg]
set_property range 64K [get_bd_addr_segs ps/Data/SEG_id_Reg]
set_property offset 0x80020000 [get_bd_addr_segs ps/Data/SEG_intc_Reg]
set_property range 64K [get_bd_addr_segs ps/Data/SEG_intc_Reg]
foreach s [get_bd_addr_segs -of_objects [get_bd_addr_spaces]] { puts "ADDR $s [get_property OFFSET $s] [get_property RANGE $s]" }
validate_bd_design
save_bd_design

make_wrapper -files [get_files sg_pl.bd] -top
add_files -norecurse [file normalize $build/sg_pl/sg_pl.gen/sources_1/bd/sg_pl/hdl/sg_pl_wrapper.v]
set_property top sg_pl_wrapper [current_fileset]

launch_runs impl_1 -to_step write_bitstream -jobs 8
wait_on_run impl_1
if {[get_property PROGRESS [get_runs impl_1]] != "100%"} { error "实现没有完成" }
open_run impl_1
report_timing_summary -file $out/timing.rpt
report_utilization -file $out/utilization.rpt
set wns [get_property STATS.WNS [get_runs impl_1]]
puts "WNS = $wns"
if {$wns < 0} { error "时序不满足：WNS = $wns" }
file copy -force [get_property DIRECTORY [get_runs impl_1]]/sg_pl_wrapper.bit $out/sg_pl.bit
write_hw_platform -fixed -include_bit -force $out/sg_pl.xsa

# fpga_manager 要的 .bin 由 bootgen 生成（make_bin.ps1），这里只写 bif
set bif [open $out/sg_pl.bif w]
puts $bif "all:\n{\n  \[destination_device = pl\] $out/sg_pl.bit\n}"
close $bif
puts "DONE $out/sg_pl.bit"
