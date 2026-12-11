open_project -reset prj
set_top line_detect
add_files line_detect.cpp
add_files -tb tb.cpp
open_solution -reset s1
set_part {xczu9eg-ffvb1156-2-e}
create_clock -period 5 -name default
csim_design
csynth_design
set env(ROWS) 24
cosim_design
exit
