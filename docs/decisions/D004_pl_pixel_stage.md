# D004 · 逐像素检测放 PL，候选处理放 ARM

**状态**：已采纳（2026-12-11，负责人要求"检测算法写进 PL、标定算法写进 ARM，以后不要上位机"）。取代 D001 第 1、2 条。

**事实**：
- 负责人 2026-12-07 要求检测部署到 FPGA、实时运行；2026-12-11 确认实施。
- D001 当时的障碍之一是 PL 太慢（22 Mpx/s，差 11 倍）。`fpga/line_detect_v3` 实板 793 Mpx/s（100 MHz × 8 像素），是相机满速 246 Mpx/s 的 3.2 倍。
- 板上镜像是标准 PetaLinux 2022.1 ZCU102：有 fpga_manager、CMA（256 MB）、`/dev/mem`，可以在 Linux 下在线加载 PL，不动 BOOT.BIN。

**做法**（已实现，见 `ARCHITECTURE.md`）：
1. 行合并、背景、3×3、门限放 PL（`fpga/sg_detect`）；连通、尺寸、标定、判定放 ARM（`sg_particles`、`sg_calib`）。
2. PL 挂在内存旁边（内存 → PL → 内存），不插进 PCIe 采集通路，采集驱动不改。
3. ARM 参考实现 `sg_linedet` 一直保留，当标准答案和退路；电脑上的 `host/detect/linedet.py` 是同一套规则。
4. PL 在 Linux 下在线加载（`sg3000-pl load`），不替换 BOOT.BIN；PS 端口位宽按板上现状配（只读实测）。

**限制**：板子重启后要重新加载 PL；颗粒很多的画面里 ARM 连颗粒是瓶颈（3.9 万颗粒/块时每块约 110 ms）。
