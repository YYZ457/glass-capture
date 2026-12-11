# 架构

状态：✅ 实机日志证明 ｜ 🟡 写了但没上板跑过 ｜ ⬜ 空，待写 ｜ ❓ 缺外部信息（厂家资料）

## 1. 全链路

```
相机 SF6200-CL16K（出厂默认配置）
  │ Camera Link Base ················ I1
SG3000 卡（块先存在卡上 DDR）
  │ PCIe / XDMA，每次 64 KiB，轮询 ·· I2 寄存器、I3 块头
ZCU102 · ARM · Linux 5.15（PL 不在通路里，D001）
  driver/ ──ioctl── I4
  capture/ ── I5 ── stream/ ── processing/ ── transport/
  │ 现在：USB 串口 115200；计划：千兆网 ·· I6
电脑 host/
```

满速约 252 MB/s，原图出不了板子，最终要板上检测（D002）。

## 2. 依赖方向

只能从上往下调用：

```
apps ─▶ stream ─▶ processing
  │        │
  │        └────▶ capture ─▶ (sg_capture_io 回调表) ─▶ capture/sg_io_linux.c ─ioctl─▶ driver
  └─▶ transport、camera_ctrl ─▶ capture/sg_session
```

`host/` 不认识任何寄存器，只认 I6 和 `docs/interfaces/schemas/`。

## 3. 文件清单

### include/ — 跨模块共享

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg3000_regs.h` | **所有**寄存器地址和魔数，每条标可信度 | ✅ 已从源码抽出 |
| `sg3000_rx_uapi.h` | 驱动 ⇄ 用户态的 4 个 ioctl | ✅ 原样 |
| `sg_capture_io.h` | 协议层向下的回调表 | ✅ 原样 |
| `sg_frame.h` | 采集块结构体 | ✅ 原样 |
| `sg_err.h` | 每个错误码在本项目里的含义 | ✅ |
| `sg_pl_uapi.h` | PL 驱动 ABI（提议，无实现）| 🟡 |

### board/driver/ — 只搬字节，不认识相机

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg3000_rx.c` | PCIe 绑定、BAR 映射、寄存器白名单、DMA、出错隔离 | ✅ 2026-11-14 已编译并通过 12382 符号 ABI 检查；实机 `cam_serial=0` 采图与旧驱动一致，`cam_serial=1` 已打通 port0 `camera-probe`；白名单已去掉端口 1（单路卡碰它会 PCIe Slave error），**需重编 .ko**。见 `docs/bringup_report_2026-11-14.md` |
| `sg3000_rx.c` `dma_fast=1` | 走缓存的 1 MiB 流式 DMA 缓冲区（不再每次 memset）；`/sys/.../dma_stats` 计时 | ✅ ARM64 `.ko` 已编译（`f818b3f`）并实板验证 `DMA_FAST=Y`（`1048576-byte transfers`、`5000 Hz × 20s` 50 块零丢块）；15 kHz 满速对比待跑一键测试 |
| `Kbuild`、`module.sh`、`verify_module.py` | 构建 .ko 并检查目标内核 ABI | ✅ 仅改路径 |

### board/capture/ — 和卡的固件对话（原 `sg3000_capture_core.c` 拆成 5 份）

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg_session` | 会话、超时参数、读写小工具、帧释放 | ✅ 实机单帧与读 XML 验证通过 |
| `sg_mailbox` | 邮箱报文收发 | ✅ 实机验证通过（严格寄存器读 + 存储块读 `sg_mbx_read_block` + 卡参数写 `sg_mbx_write_value`：`CameraWidth` `4096 -> 16384` 读回一致且断电恢复默认） |
| `sg_preflight` | 只读体检 | ✅ 实机验证通过 |
| `sg_block` | 块头读取、校验（纯函数）、分块 DMA；跨 4 GiB 的包在 2³² 处拆两段读（`addr_wraps` 计数） | ✅ 实机单帧采集验证通过；✅ 4 GiB 拆读 2026-12-05 实板测试图验证通过（跨界块与前后块逐字节一致，下一块 src=0x000e0000）；🟡 尚未排除"读到块 1 旧数据"，待实景噪声比对 |
| `sg_acq` | 开始 / 取块 / 停止状态机，单帧便捷函数 | ✅ 实机单帧采集验证通过 |
| `sg_cardxml` | 从卡存储读出卡自己的 GenICam XML（URL 在逻辑地址 0x190）| ✅ 实机读出 `SG3000V100R001C00XB046.zip`（38,217 B，每包固定 `0x100` 请求） |
| `sg_io_linux` | 回调表的 ioctl 实现（原来两个程序各抄一份，现合并）| ✅ 实机验证通过 |

### board/processing/ — 一块像素进，一个结果出

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg_processing.h` | 处理器接口 | ✅ 原样 |
| `sg_view.c` | 输入合法性检查 | 🟡 已迁移，电脑上测过 |
| `sg_stats.c` | CPU 诊断统计（不是缺陷判定）；ARM64 上内层循环是 NEON（`sg_stats_row`）| 🟡 单测通过（x86 + qemu-aarch64），A53 速度待 `bench` 实测 |
| `sg_pl_backend.c` | 旧的 PL 处理器占位（另一套 ioctl ABI，不编译）| ⛔ 已由下面 `sg_fpga` + `sg_plproc` 取代（D004）|
| `sg_candidates` | 颗粒候选检测（第一版算法）| 🟡 已写，和 `host/detect/candidates.py` 输出一致；没对过真值 |
| `sg_linedet` | 逐像素检测的 ARM 参考实现，与 PL 核、`host/detect/linedet.py` 逐位一致（截位照硬件）| ✅ 2026-12-11 实板：同一帧 PL 与 ARM 输出字逐字一致（bin 3 / bin 1、标定板 9498 行）；电脑上与 Python、HLS 模型对拍（`test_linedet.py`）；31 Mpx/s，只作核对和退路 |
| `sg_fpga` | 用户态驱动 PL 核：fpga_manager 在线加载、CMA dma-heap 连续缓冲（pagemap 查物理地址、`/dev/mem` 非缓存映射）、AXI-Lite 寄存器启动/轮询；`start`/`wait` 分开（PL 后台跑时 ARM 干别的）；加载成功写 `/run/sg_pl.loaded`，没有它就不碰 PL 地址（开机时 PL 里是旧设计，读 0xA0000000 会挂总线） | ✅ 2026-12-11 实板：加载、ID、读写 DDR、793 Mpx/s；🟡 加载标记、start/wait 已编译，待上板 |
| `sg_particles` | 命中字 → 颗粒：8 邻接并查集，跨块不断开；挡光面积法估等效面积。下标池用空闲链回收（不再涨到上百万再整理），暗量按 bin 行整数和算、每段一次除法 | ✅ 实板跑通；提速后和提速前逐个相同（挡光面积仅浮点求和顺序差 <0.1%）；🟡 尺寸未对真值 |
| `sg_calib` | 标定板标定的板上版（孤立点 → 基向量 → 逐格认点阵 → 拟合），逐函数照 `calib.py` | ✅ 电脑上与 Python 同一批点结果一致（`test_calib_c.py`）；2026-12-11 实板：044228 截图 4.6495 µm/像素（电脑版 4.6500），1.7 s |
| `sg_glass` | 玻璃范围（哪些列是玻璃）：找两侧玻璃边（亮线 / 台阶），跨块跟踪，收尾按整片定；给颗粒分 玻璃外 / 靠边 / 玻璃内。全整数，和 `host/detect/glass_roi.py` 逐位一致（另一分支 aa32bfd 合入）| ✅ 电脑：4 张实扫 C = Python（原作者）；实时路径逐块 = Python（`test_plproc_c`）；🟡 未上板；玻璃前后边未做 |
| `sg_plproc` | `sg3000-stream --processor pl`：每块分段（96 组）流水——PL 跑下一段时 ARM 连上一段的颗粒；每块顺带算玻璃范围（`sg_glass`，每 8 行取 1 行，`--no-glass` 关）；候选经网口发（行坐标有符号、相对本块，flags bit1；玻璃范围 flags bit2）| ✅ 2026-12-11 实板 10 kHz × 20 s：100 块全处理、0 丢块、0 队列满；纹理很重的画面（约 3.6 万颗粒/块）每块平均 84 ms、最长 140 ms（提速前 167 / 257），PL 只剩 4 ms 没藏住；电脑上 `test_plproc_c` 证明分段/跨块和整段一次逐项相同 |

### board/stream/

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg_pipeline` | 采集线程 → 有界队列 → 处理线程（含 `max_bytes` 字节上限停机，停机时置 `limit_reached`，ended JSON 带出）| ✅ 实机 5000 Hz × 20s（50 块，`id_discontinuities=0`，`queue_full_events=0`）通过；`limit_reached` 2026-12-05 已编译，实板未触发过 |
| `sg_linecheck` | 块号连续性、累计行数、实际行频 | 🟡 已写，电脑上测过（还没接进程序）|

### board/camera_ctrl/ — 相机控制（I7）

| 文件 | 职责 | 状态 |
|---|---|---|
| `cam_regs.h` | 相机寄存器地址 | ✅ 已用从相机读出的 16K XML 逐条核对（更正波特率地址、时钟 96 MHz）|
| `cam_serial` | 串口邮箱初始化 / 收发 / 波特率 + GenCP 读写 | ✅ 实机 `cam_serial=1` + `port=0, baud=115200` 读出 `JAI / SW-WS2-CL16K-50M-SDE`；单路卡禁碰 port1（见 `docs/bringup_report_2026-11-14.md`） |
| `cam_xml` | GenCP 清单表 → 从相机本身读 GenICam XML；按块读内存（重试 + 清残留）| ✅ 实板读出相机 XML（18,279 B，2 s）|
| `processing/sg_pgmcheck` | 板上查图：亮度分位、8 个位、测试图渐变、缩略图、噪声模型（`PGMNoise`）、线轮廓与对焦（`sg_pgm_profile`）及流式小窗口单遍快算（`sg_pgm_focus_window`）| ✅ `sg_pgm_check` / `sg_pgm_profile` 已实板验证；🟡 `sg_pgm_focus_window` 已交叉编译，待上板 |
| `processing/sg_screen` | 快筛：每列一对 8 位阈值，NEON 一次比 16 个像素，输出命中段（检测方案第 4.3 节第 ① 级）| 🟡 单测通过；只有 `bench` 在用，未接入 `sg3000-stream` |
| `apps/sg_bench.c` | `sg3000-capture bench`：各处理环节在本机的 MB/s（不碰采集卡）| 🟡 x86 / qemu 跑过 |
| `cam_set` | `camera-set` 白名单 + 换算（CL 模式、Tap、测试图、曝光、数字/模拟增益）| 🟡 单测通过；CL 模式 / Tap 已实板写通，其余待测 |
| `cam_config` | 宽度、行频、曝光、触发、测试图案、User Set | 🟡 已写在 cam_serial 之上；地址待 16K XML 核对 |

### board/transport/

| 文件 | 职责 | 状态 |
|---|---|---|
| `tx_jsonl` | 结果写成 `SGJSON` 行到 stdout（经串口给中控台）| 🟡 已迁移，输出能被 telemetry.py 解析 |
| `tx_tcp` | 经网口发原图块 / 候选 / 状态（I6）| 🟡 已写，本机回环和 rx_tcp 对通，SHA256 一致 |

### board/apps/ — 只做参数解析和组装

| 文件 | 程序 | 状态 |
|---|---|---|
| `sg_status.c` | `sg_status` 只读体检；`--card-xml DIR` 读卡 XML | ✅ 实机体检与 `--card-xml` 读出均通过 |
| `sg_capture_main.c` | `sg3000-capture` 单帧；`send` 经网口发图；`send-long` 整片扫描长图按 2000 行分块经网口发（每块 CRC32、块号从 1 连续）；`card-set` / `camera-set`（白名单 + 读回）；`camera-probe` / `camera-xml` / `camera-regs` / `camera-read`（只读）；失败时打印 `FailedStage` / `LastHeader`；`version` | ✅ `preflight` / `capture`（4096×2000 及 Base 1X3 `16384×2000`）/ `version` / `card-set` / `camera-set` / `camera-probe`（port0）实机全部通过；`send-long` 2026-12-05 实板两次（`16384×19400`、`16384×19800`，百兆网 10.4 MB/s）通过 |
| `sg_stream_main.c` | `sg3000-stream` 连续；`--processor stats|candidates|focus`、`--tcp`、`--save-pgm` / `--max-bytes` 短录长图、`--focus-rows` / `--profile-bins` / `--save-last` 流式对焦 | ✅ `stats` 与 `--save-pgm` 实机 `5000 Hz × 20s`（`16384×100000`，`id_discontinuities=0`，`stop_error=0`）通过；🟡 `--processor focus`（`SGFOCUS`）2026-12-05 上板能出数，但每次在卡累计送出约 4 GiB（`16384×200` 第 1311 块）时 `-EPROTO`，疑为 32 位 `src_addr` 回绕，待确认；同日加失败诊断 `FailedStage` / `LastHeader` / `LastGoodHeader`（只打印），已重编待上板 |
| `board/scripts/autostart.sh` | 开机自启第二段（在 SD 程序目录，随 SD 包更新）：校验并拷程序、insmod、`sg3000-pl load`；结果写 `/run/sg3000-autostart.status`，从不写 SD | 🟡 已打包，待上板重启验证 |
| `host/console/bootimg.py` | 开机自启第一段：由原 `image.ub` 生成 `sgimage.ub`（内核/设备树原样，内存盘末尾加 `/init.d/95-sgauto` 和 `/etc/sgauto.sh`）和 `uEnv.txt`；原文件都不动，删 uEnv.txt 即撤销 | 🟡 用板子真 image.ub 在电脑上生成并自检通过；待装到 SD、重启验证 |
| `board/scripts/board_session.sh` | 一键上板测试（BRINGUP 5⅞ + 5⁹），结果打包 | 🟡 busybox ash 下对假板子跑通；待上板 |
| `pgm_write` | 原子写 PGM；`pgm_open_rows` 只读头并核对文件长度（`send-long` 用）| 🟡 已写，电脑上测试通过；`pgm_open_rows` 实板经 `send-long` 用过 |

### 其他

| 目录 | 内容 | 状态 |
|---|---|---|
| `host/console/`、`host/tests/` | 中控台 1.2（Python 网页服务 + 串口/网口通道 + 相机控制/FFC + 单帧存 SD `save_sd` + 流式对焦 `live` + 网口实时图 + **整片扫描 `scan`**（替代旧短录 `short_record`）+ 吞吐测试 `stream` + 离线检测）及测试 | ✅ 单帧、FFC、`save_sd`、流式对焦、网口实时图已实板验证；✅ 整片扫描 2026-12-05 实板：录到点停止 → 自动经网口传到 `D:/SG3000_Captures/scans`、板上待传文件检出与重传均通过；73 项离线测试通过 |
| `docs/references/` | 行业专利与论文参考库（10 篇 KLA/日立/Lasertec 专利 + 5 篇论文/白皮书 + `READING_GUIDE.md`）| 本地已归档（未入 git） |
| `host/receiver/rx_tcp.py` | I6 接收端（命令行 + 中控台内置）；文件名带接收器启动时刻（中控台重启后不和旧文件重名）；`frame_hook` 让实时对焦期间的原图只进内存、不落盘，整片扫描时把分块交给 `scan.LongWriter` 直接写盘 | ✅ 实时看图与整片扫描 2026-12-05 实板用过 |
| `host/console/scan.py` | 整片扫描电脑端：长图边收边写盘（块号 / 宽度 / 总行数校验）、8×8 平均/最暗/最亮缩略图、按行 seek 读原始像素、按 2000 行分块跑候选检测（`detect/candidates.py`，与板上同算法）| ✅ 实板两片 `16384×~19600` 收、看、检测（324 MB 约 5 s）通过 |
| `host/console/calib.py` | 标定板自动标定（2026-12-10）：分块找暗点 → 去掉挤成团的碎块 → 最近邻距离峰值估点距 → 逐格认 1 mm 点阵编号 → 最小二乘出横向 µm/像素、纵向 µm/行（逐排）、台速、标定板摆放角、相机倾斜、视场左/中/右像素尺寸；结果存 `<扫描名>-calib.json`，可设为 `scans/calibration.json`（当前标定）。中控台「整片扫描」页：毫米读数、按标定显示方像素 | 🟡 离线：3 张实拍标定板扫描横向 4.650–4.656 µm/像素；`test_calib.py` 合成点阵 7 项通过；中控台页面实测一次（约 2 分钟/1.9 GB） |
| `host/detect/candidates.py` | 候选检测 Python 参考（和板上 C 同算法）| 🟡 已写 |
| `host/detect/sim_particles.py`、`detect_v1.py`、`study_detectability.py` | 检测方案的依据：颗粒成像仿真、下一版算法的原型（只在电脑上跑）、可检性表 | 🟡 仿真条件下测过；默认参数多为假设，待实测替换 |
| `docs/design/detection_plan.md` | 检测方案设计：光学、成像方式、算力、算法、验证、路线图 | 第 1 版 |
| `fpga/` | 三个 HLS/RTL 包，原样保留，不细分（D001）| 🟡 |
| `fpga/line_detect_v3/` | 逐像素检测核（行合并 → 逐列背景 → 3×3 → 门限，8 像素/周期），方案见 `docs/design/realtime_detection_plan.md` | ✅ 经 `sg_detect` 上板，与 ARM 参考逐字一致 |
| `fpga/sg_detect/` | HLS 顶层：DDR 读像素 → `line_detect` → 命中字写回 DDR（m_axi + AXI-Lite）| ✅ C 仿真、C/RTL 协同仿真通过，导出 IP |
| `fpga/sg_pl/` | Vivado 2022.1 工程脚本：ZCU102 PS + `sg_detect`（HP0 128 位、HPM0_FPD 控制）+ ID 寄存器 + 0x8002_0000 占位中断控制器；输出 `.bit.bin` 给 fpga_manager | ✅ 100 MHz 时序余量 3.96 ns；LUT 2.9 %、BRAM 3.5 %；2026-12-11 实板在线加载 |
| `board/apps/sg_pl_main.c` | `sg3000-pl`：`load` / `status` / `selftest`（PL 对 ARM 逐字比对）/ `detect`（整图颗粒表）/ `calib`（板上标定）/ `replay`（文件按 2000 行一块走实时处理器，测每块耗时）| ✅ 2026-12-11 实板全部跑通 |
| `docs/论文素材/` | 论文用的事实数据（不含自拍图像）| — |
| `verify/V1-V4` | 测试图案、行完整性、暗场、真值比对（V4 可用 `--roi` 只数颗粒区的误报，并按尺寸列检出率）| 🟡 已写，合成图测过；V1 渐变公式待手册确认 |
| `verify/plate_register.py` | 标定板配准：板上 mm 真值 → 图上像素真值（给 V4），并报像素尺寸、畸变、旋转、翻面、速度是否匹配 | 🟡 模拟扫描图测过（畸变、旋转、速度 ±5%、翻面掉头，颗粒最大误差 0.16 像素）；待真板 |
| `tools/calib_target.py`、`docs/design/calib_target/` | 标定玻璃板 GC-CAL-01 版图生成（GDS / DXF / 真值）和设计说明 | 🟡 待厂家报价 |
| `board/tests/` | 假卡测试、单元测试（`make -C board test`，x86 和 ARM64 模拟器都过）| 🟡 |
| `tools/make_sd_bundle.py` | 交叉编译 → `dist/glass-capture/`（拷到 SD 卡）| 🟡 |
| `dist/glass-capture/` | 编译好的 ARM64 板上程序 + SHA256SUMS | ✅ 已上板校验并运行 |
| `docs/BRINGUP.md` | 上板步骤 | — |
| `platform/` | 启动文件 | ⚠️ 只在 SD 卡上 |
| `legacy/` | 原始代码，只读，迁移参照 | ✅ 仍可编译 |
| `docs/vendor/` | 厂家 SDK 头文件、示例源码、同系列相机 XML、外部报告（带核对表）| ✅ 2026-11-07 收入 |

## 4. 填写顺序

1. `sg_session` → `sg_mailbox` → `sg_preflight` → `sg_io_linux` → `apps/sg_status`：第一个能上板跑的新程序，只读零风险
2. `sg_block` → `sg_acq` → `pgm_write` → `apps/sg_capture_main`：和 legacy 采同一帧，逐字节对比
3. 去掉二进制补丁（D003）
4. `verify/V2`、`V3`：现在就能做，不需要镜头
5. Windows + VisionKit 一趟：填 I1、I2 待办、I7，跑 V1
6. `tx_tcp` + `rx_tcp`：告别串口
7. `sg_linecheck`、`sg_pipeline`、`apps/sg_stream_main`：连续采集上板
8. 检测：host 上跑通 + V4，再写 `sg_candidates`

每一步：迁移 → `make -C board check` → 上板对比 legacy → 更新本文件状态列。
