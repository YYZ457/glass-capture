# Vitis HLS 2022.1：C 仿真 → 综合 → C/RTL 协同仿真 → 导出 IP（给 ../sg_pl/ 的 Vivado 工程用）。
# 工程目录很大，放 D 盘；源文件从本目录读。运行：
#   python make_rows.py D:\SG3000_Captures\scans\glass-20261205-044228.pgm 102350 300 D:\SG3000_Captures\fpga_build\rows.bin
#   cd D:\SG3000_Captures\fpga_build
#   $env:ROWS_BIN="D:\SG3000_Captures\fpga_build\rows.bin"; D:\Xilinx\Vitis_HLS\2022.1\bin\vitis_hls.bat -f <本目录>\build.tcl
# 跳过协同仿真：$env:SKIP_COSIM="1"
set here [file dirname [file normalize [info script]]]
set core [file normalize $here/../line_detect_v3]
open_project -reset sg_detect_hls
set_top sg_detect
add_files $here/sg_detect.cpp -cflags "-I$core"
add_files $core/line_detect.cpp -cflags "-I$core"
add_files -tb $here/tb_top.cpp -cflags "-I$core -I$here"
open_solution -reset s1 -flow_target vivado
set_part {xczu9eg-ffvb1156-2-e}
create_clock -period 5 -name default
config_interface -m_axi_addr64
csim_design
csynth_design
if {![info exists env(SKIP_COSIM)]} {
    set env(ROWS) 24
    cosim_design
}
export_design -format ip_catalog -vendor glass-capture -library hls -version 1.0 -display_name "sg_detect"
exit
