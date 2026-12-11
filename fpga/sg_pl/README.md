# sg_pl · ZCU102 上的 PL 设计（在线加载）

把 `fpga/sg_detect`（HLS）挂在 DDR 旁边：PL 从内存读像素、把命中字写回内存，ARM 经 AXI-Lite 启动。
Linux 下用 fpga_manager 在线加载，**不生成、不替换 BOOT.BIN**。

## 构建（工程在 D 盘）

```powershell
cd D:\SG3000_Captures\fpga_build
```
```powershell
$env:ROWS_BIN="D:\SG3000_Captures\fpga_build\rows.bin"; D:\Xilinx\Vitis_HLS\2022.1\bin\vitis_hls.bat -f C:\Users\YANYZ\Desktop\glass-capture\glass-capture\fpga\sg_detect\build.tcl
```
```powershell
D:\Xilinx\Vivado\2022.1\bin\vivado.bat -mode batch -nojournal -log vivado.log -source C:\Users\YANYZ\Desktop\glass-capture\glass-capture\fpga\sg_pl\build.tcl
```
```powershell
cd out; D:\Xilinx\Vitis\2022.1\bin\bootgen.bat -image sg_pl.bif -arch zynqmp -process_bitstream bin -w on
```
再 `python tools/make_sd_bundle.py`，它会把 `out/sg_pl.bit.bin` 打进 SD 包；中控台「经网口更新 SD」→「加载 PL」。

## 约定

| 项 | 值 | 依据 |
|---|---|---|
| 时钟 | pl_clk0，板上 fclk0 = 99.99 MHz | 只读实测 `/sys/bus/platform/devices/fclk0/set_rate` |
| PS 端口 | HPM0_FPD 128 位（控制）、HP0 128 位（数据）、HPM0_LPD 32 位 | 只读实测 AFI_FS = 0xA00 / 0x0，AFIFM RDCTRL/WRCTRL = 0x3B0 |
| 0xA000_0000 | sg_detect 控制寄存器（偏移见 HLS 生成的 `xsg_detect_hw.h`）| |
| 0xA001_0000 | ID = 0x53474431（"SGD1"），软件先读它 | |
| 0x8002_0000 | axi_intc 占位：原来的 PL 设计在这里有中断控制器且 Linux 驱动还绑着，同地址放一个，避免万一访问时总线挂死 | |

2026-12-11 结果：WNS +3.96 ns（10 ns 周期），LUT 2.9 %、FF 2.1 %、BRAM 3.5 %、DSP 0.6 %；实板 793 Mpx/s，与 ARM 参考逐字一致。
