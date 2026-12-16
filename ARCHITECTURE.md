# 架构

每个文件管什么、验证到什么程度。状态：✅ 实板验证过 ｜ 🟡 写了，没上板 ｜ 💻 只在电脑上用，测过 ｜ ⛔ 不再用。
实测数在 [FIELD_NOTES](docs/FIELD_NOTES.md)，接口细节在 [interfaces](docs/interfaces/)。改了文件就更新这里的状态，一格一两句。

## 1. 全链路

```text
相机 16384 像素/行
  │ Camera Link 单线 Base 3 Tap ········· I1，相机串口 I7
SG3000 卡（块先存在卡上 DDR）
  │ PCIe / XDMA，每次 1 MiB（申请不到退回 64 KiB）· I2 寄存器、I3 块头
ZCU102 · ARM Linux 5.15
  driver/ ──ioctl── I4
  capture/ ── I5 ── stream/ ── processing/ ── transport/
                                 │
                                 └─ 像素 → DDR → PL 检测核 → 命中字 → ARM 连颗粒（D004）
  │ 串口发命令；网口：候选和原图 I6，扫描结果按需请求 I8
电脑 host/
```

满速 246 MB/s，原图来不及整张传出板子，所以在板上检测（D002）。

## 2. 依赖方向

只能从上往下调用：

```text
apps ─▶ stream ─▶ processing
  │        └────▶ capture ─▶ (sg_capture_io 回调表) ─▶ sg_io_linux.c ─ioctl─▶ driver
  └─▶ transport、camera_ctrl ─▶ capture/sg_session
```

`host/` 不认识寄存器，只认 I6、I8 和 `docs/interfaces/schemas/`。

## 3. 文件清单

### include/ — 跨模块共享

| 文件 | 职责 |
|---|---|
| `sg3000_regs.h` | **所有**寄存器地址和魔数，每条标可信度 |
| `sg3000_rx_uapi.h` | 驱动和用户态的 4 个 ioctl |
| `sg_capture_io.h`、`sg_frame.h` | 协议层向下的回调表；采集块结构体 |
| `sg_err.h` | 每个错误码在本项目里的含义 |
| `sg_pl_uapi.h` | ⛔ 早期的 PL 驱动 ABI 提议，没有实现 |

### board/driver/ — 只搬字节，不认识相机

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg3000_rx.c` | PCIe 绑定、寄存器白名单、DMA、出错隔离。`cam_serial=1` 放开相机串口；`dma_fast=1` 用 1 MiB 缓存 DMA，申请不到自动退回 64 KiB | ✅ 10 kHz 连续；15 kHz 满速没测 |
| `module.sh`、`verify_module.py` | 构建 .ko，检查目标内核 ABI | ✅ |

### board/capture/ — 和卡的固件对话

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg_session` | 会话、超时、读写小工具、帧释放 | ✅ |
| `sg_mailbox` | 邮箱收发；卡参数写白名单 | ✅ |
| `sg_preflight` | 只读体检 | ✅ |
| `sg_block` | 块头校验、分块 DMA；跨 4 GiB 的包拆两段读 | ✅ 测试图验证；实景比对待做 |
| `sg_acq` | 开始 / 取块 / 停止状态机 | ✅ |
| `sg_cardxml` | 从卡上读它自己的 XML | ✅ |
| `sg_io_linux` | 回调表的 ioctl 实现 | ✅ |

### board/processing/ — 像素进，结果出

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg_processing.h`、`sg_view.c` | 处理器接口；输入合法性检查 | ✅ |
| `sg_linedet` | 逐像素检测的 ARM 参考实现，和 PL 核、`linedet.py` 逐位一致；只作核对和退路 | ✅ |
| `sg_fpga` | 在线加载 PL、连续缓冲、启动 / 等待检测核；本次开机没加载过就不碰 PL 地址 | ✅ |
| `sg_particles` | 命中字 → 颗粒：8 邻接，跨块不断开；用挡光面积估等效大小 | ✅ 尺寸没对真值 |
| `sg_plproc` | 实时处理器（`--processor pl`）：PL 跑下一段时 ARM 连上一段；顺带算玻璃范围；流结束时收尾还开着的颗粒 | ✅ 10 kHz 0 丢块；玻璃范围和收尾 🟡 |
| `sg_glass` | 玻璃在哪些列；颗粒分板内 / 靠边 / 板外。和 `glass_roi.py` 逐位一致 | 🟡 4 张实扫在电脑上验证；前后边没做 |
| `sg_scanres` | 整片扫描的结果文件（I8），和原图同进同退 | 🟡 |
| `sg_calib` | 标定板标定的板上版，逐函数照 `calib.py` | ✅ |
| `sg_stats.c` | 灰度统计（不是缺陷判定）| ✅ |
| `sg_candidates` | 第一版候选检测，和 `candidates.py` 一致；只剩对比用 | 🟡 没对真值 |
| `sg_pgmcheck` | 板上查图：分位、8 个位、测试图、噪声、线轮廓 | ✅ 噪声模型 🟡 |
| `sg_screen` | 快筛，只有 `bench` 在用 | 🟡 |
| `sg_pl_backend.c` | 旧占位，不编译，由 `sg_fpga` + `sg_plproc` 取代 | ⛔ |

### board/stream/、transport/、camera_ctrl/

| 文件 | 职责 | 状态 |
|---|---|---|
| `sg_pipeline` | 采集线程 → 有界队列 → 处理线程；队列满、到字节上限都明确停机 | ✅ |
| `sg_linecheck` | 块号连续性、实际行频（没接进程序）| 🟡 |
| `tx_jsonl` | 结果写成 `SGJSON` 行到标准输出 | ✅ |
| `tx_tcp` | 网口发原图块 / 候选 / 状态（I6）| ✅ |
| `sg_scanserve` | 扫描结果请求接口的处理逻辑（I8）：预览、区域原图、缺陷小图 | 🟡 |
| `cam_serial`、`cam_regs.h` | 相机串口和 GenCP 读写；寄存器地址（按相机自己的 XML 核对过）| ✅ |
| `cam_xml` | 从相机读 XML | ✅ |
| `cam_set` | `camera-set` 白名单和换算 | ✅ |
| `cam_config` | 早期的配置封装 | 🟡 |

### board/apps/、board/scripts/ — 程序入口

| 文件 | 内容 | 状态 |
|---|---|---|
| `sg_status.c` | `sg_status`：只读体检，读卡 XML | ✅ |
| `sg_capture_main.c` | `sg3000-capture`：单帧、传图、卡 / 相机参数读写、CPU 基准 | ✅ `bench` 🟡 |
| `sg_stream_main.c` | `sg3000-stream`：连续采集，各种处理器，`--save-pgm` 录长图，`--results` 边录边检 | ✅ `--results` 🟡 |
| `sg_pl_main.c` | `sg3000-pl`：加载 PL、自检、整图检测、标定、回放 | ✅ |
| `sg_scan_main.c` | `sg3000-scan`：结果请求接口（HTTP 8772，只读）| 🟡 |
| `pgm_write.c`、`sg_bench.c` | 原子写 PGM；CPU 基准 | ✅ / 🟡 |
| `autostart.sh` | 开机自启：拷程序、加载驱动和 PL、起结果接口；从不写 SD | 🟡 |
| `board_session.sh` | 一键上板测试 | 🟡 没完整跑过 |

### host/ — 电脑

| 文件 | 职责 | 状态 |
|---|---|---|
| `console/server.py`、`web/`、`launch.py` | 中控台页面和本机服务 | ✅ 1.3 的扫描页 🟡 |
| `console/transport.py` | 串口独占、所有板上操作、扫描流程、板上接口的客户端 | ✅ 1.3 的初始化去重和板上扫描 🟡 |
| `console/scan.py` | 整片原图的收、看、裁；板上结果的保存和读取 | ✅ 板上结果 🟡 |
| `console/calib.py` | 标定板自动标定 | 💻 3 张实扫 4.650–4.656 µm/像素 |
| `console/bootimg.py` | 生成开机自启用的 `sgimage.ub`，原文件不动 | 🟡 没装到 SD |
| `console/genicam.py`、`telemetry.py` | 按相机 XML 翻译寄存器；解析板上输出行 | ✅ |
| `console/defects.py`、`offline_frames.py`、`process_frame.py` | 离线分析页 | 💻 要样例数据 |
| `receiver/rx_tcp.py` | I6 接收端 | ✅ |
| `detect/` | `linedet.py`、`glass_roi.py`、`candidates.py` 是板上算法的参考版；`sim_particles.py`、`detect_v1.py`、`study_detectability.py` 是方案依据 | 💻 仿真参数多为假设 |
| `tests/` | 中控台和算法测试；板上 C 用 Vitis HLS 自带的 MinGW 编来测 | 💻 |

### 其他

| 目录 | 内容 | 状态 |
|---|---|---|
| `fpga/line_detect_v3`、`sg_detect`、`sg_pl` | 在用的 PL 检测核、HLS 顶层、Vivado 工程脚本 | ✅ |
| `fpga/` 其余三个包 | 早期 IP，原样保留 | ⛔ |
| `verify/V1–V4`、`plate_register.py` | 测试图、行完整性、暗场、真值比对、标定板配准 | 💻 配准等真板 |
| `tools/make_sd_bundle.py` | 交叉编译并打包到 `dist/glass-capture/` | 💻 |
| `tools/calib_target.py` | 标定玻璃板 GC-CAL-01 的版图和真值 | 💻 待询价 |
| `board/tests/` | 假卡和单元测试（Linux）；电脑对拍程序（MinGW）| 💻 |
| `platform/` | 启动文件，目前只在 SD 卡上 | 待收进来 |
| `legacy/` | 原始代码，只读 | — |
