# sg_detect · 内存接口的逐像素检测核（HLS）

`line_detect`（`../line_detect_v3`）外面包一层数据流：m_axi 从 DDR 读像素 → 核 → 命中字经 m_axi 写回 DDR；参数和启动走 AXI-Lite。

- `src`：groups × bin 行，每行 16384 字节，连续。`dst`：命中字，最多写 `cap` 个；`nout` 永远是真实总数，`nout > cap` 软件必须报错。
- `reset = 1` 背景重新锁定（新扫描）；`reset = 0` 接着上一次调用（跨块连续）。
- 输出字格式见 `../line_detect_v3/line_detect.h`；ARM 版 `board/processing/sg_linedet.c`、电脑版 `host/detect/linedet.py` 逐位一致。

测试平台 `tb_top.cpp`：实拍 300 行，分两次调用（状态要接上），与普通数组模型逐像素比对；再测 `cap` 不够时 `nout` 仍是真实总数。
2026-12-11：C 仿真、C/RTL 协同仿真（24 行）通过，所有循环 II = 1。构建命令见 `../sg_pl/README.md`。
