# 交接：现状和下一步（2026-12-01）

写给接手的 AI 助手（Claude Code、Fable、Gemini）和负责人。先读这一页，再按需读链接。

> **2026-12-05 上板新发现（最优先）**：流式对焦能出数（快速 DMA 下 10 kHz、50 块/s、`id_discontinuities=0`），
> 但三次运行都在**卡累计送出约 4 GiB**（`16384×200` 的第 1311 块，1310 块 = 4,292,608,000 B < 2³²）时报 `-71 EPROTO`。
> 疑为包头 32 位 `src_addr` 在 4 GiB 处回绕，被 `sg_block.c` 的 `src_addr + payload_len ≤ 2³²` 校验拒收；**未确认，不要按猜测改校验**。
> 这同样会挡住 M1 的 `15 kHz × 30 s`（约 7.4 GB）。已给 `sg3000-stream` 加失败诊断（`FailedStage` / `LastHeader` / `LastGoodHeader`），
> 重编进 `dist/glass-capture/`（2026-12-05 01:50），待拷 SD 卡后跑一次对焦到出错，读会话日志里的这三行再定处理方式。
> **02:27 实板诊断已拿到**：`LastGoodHeader block=1310 src=0xffaa0000 src_end=0x0ffdc0000`，`LastHeader`（第 1311 块）`src=0xffdc0000 payload=3276800 src_end=0x1000e0000`，
> 每块都是单包（`seq=0x80000001`）、`src = (block_id-1) × 3276800`，即 `src_addr` 是从 0 起单调递增的 32 位字节地址，第 1311 块跨过 2³² 超出 0xe0000 字节，
> 被 `check packet bounds` 拒收。**推测**卡的 32 位地址在 2³² 处回绕（前 0x240000 字节在 0xffdc0000 起、后 0xe0000 字节在 0 起），
> 拟把 DMA 在 4 GiB 处拆成两段读，并用 `TestPattern=3`（水平渐变）跨边界那一块做 `PGMRamp MATCH` 实测验证后才算确认。
> **已实现待验证（02:35）**：`sg_block.c` 在 2³² 处截断每次 DMA、后半段从 0 读，跨界包计入 `addr_wraps`（ended JSON）并不再拒收；`sg3000-stream --wrap-check` 把跨界块和其后一块与上一块逐字节比；中控台 设置 → 诊断 →「4 GiB 地址回绕验证」一键跑（先开测试图）。通过前不要当已解决。
> **02:47 实板验证通过**（TestPattern=3）：baseline 块 2、跨界块 1311（src=0xffdc0000）、其后块 1312（src=**0x000e0000**，证实卡自己的地址也回绕）与前一块均 0 字节不同，`addr_wraps=1`。**遗留**：测试图每块一样，块 1 当初写在地址 0 的内容也一样，所以"后半段读到的是块 1 的旧数据"这种情况区分不出来（块 1312 落在 0xe0000 是强旁证，但不是证明）。要彻底排除：用有噪声的实景，把跨界块后半段与块 1 开头逐字节比（真回绕应只有噪声级相同，旧数据会 100% 相同）。
> **Ctrl+C 从来没生效过（02:55 查明并修复）**：板上 initramfs 的 sh 没有控制终端（启动日志 `can't access tty; job control turned off`，`/proc/$$/stat` tty_nr=0），串口 ^C 只回显、SIGINT 无人接收。以前"能停"是因为流每 26 秒被 4 GiB bug 弄崩；4 GiB 修好后停止就卡死。中控台在「检查板卡」时探测 `setsid -c true`，之后每条命令以 `setsid -c sh -c '…'` 执行（新会话把串口设为控制终端）。实板：停止实时 0.2 s、实时中改参数 0.9 s 生效。
> **网口预览拖垮采集（03:07 发现并修复）**：原图在处理线程里同步发送，电脑端稍慢就卡住处理，队列 4 块（10 kHz 约 80 ms）满后 -ENOBUFS。改为 `sg3000-stream` 内独立预览线程，忙时跳过该张预览（结束打印 `NetPreview sent/skipped`），采集不受影响；网口真出错仍报错。另：Ctrl+C 打断 DMA 的 -EINTR 现记为取消。实板压测（电脑端 4 线程持续拉图）：25 s、1245 块、0 不连续、0 队列满，预览 sent=62 skipped=62，停止 0.4 s。该版本先经网口 wget 临时放进板上 /tmp 验证，之后已用下面的「经网口更新 SD 卡」固化。
> **经网口更新 SD 卡（03:20 新增，实板用过 3 次）**：设置 → 驱动与程序 →「经网口更新 SD 卡」。电脑在网口地址临时开 8771 端口、只给 dist/glass-capture 白名单文件；板子 wget 到 /tmp 核对 SHA256 → 写 SD 的 glass-capture.new → drop_caches 后从卡读回再核对 → 旧目录改名 glass-capture.prev → sync、卸载 → 自动「从 SD 加载程序」。以后改板上程序不用拔卡。
> **网口掉成百兆（03:25 查明）**：板子 dmesg 有一次 `Link is Down` 后以 `100Mbps/Full` 重连（DP83867 降速），电脑网卡也是 100 Mbps；预览发送实测每张 279 ms ≈ 11.7 MB/s。需重插 / 更换网线恢复千兆。程序侧已加 TCP_NODELAY、发送耗时统计（`NetPreview send_ms_avg/max`）和"欠一张就补发"，百兆下预览 3.5 张/秒。
> **整片扫描（04:00 上线，中控台 1.2）**：「连续运行」页改成「整片扫描」（旧吞吐测试保留为第二个页签，旧「短录存 SD」删除）。流程：开始 → 板上 `sg3000-stream --save-pgm` 不丢行录进板上内存 → 点「停止」→ `sg3000-capture send-long` 按 2000 行分块（每块 CRC32 + 块号）经网口传到 `D:/SG3000_Captures/scans/glass-*.pgm`（电脑边收边写盘）→ 传完才删板上文件；传失败文件留在板上，可「重新传输」/「丢弃」（下次扫描前会自动检出）。页面：整片 8×8 缩略（最暗/平均/最亮）、点哪看哪的原始像素、电脑上分块跑候选（第一版算法）。
> **板上内存盘只有 1.8 GiB 的坑（03:55 查明）**：根文件系统是 initramfs（tmpfs，`size=1878372k` = 内存一半），`df` 找不到挂载点，所以旧短录按 `MemAvailable` 算出 3.1 GB 上限，实际 1.87 GB 时 `ENOSPC`（负责人 03:28 的短录就是这么失败的）。现在扫描单独挂 `tmpfs /tmp/sg3000-scan`（大小 = MemAvailable − 640 MiB ≈ 3.2 GB），容量用 `stat -f` 读，`--max-bytes` 设成容量 − 64 MiB，录满时 `limit_reached` 正常停并提示，不再 ENOSPC。10 kHz 可录约 19 秒，15 kHz 约 13 秒。
> 另修：按「停止」后终端回显的 `^C` 和 `SAVED_PGM` / `SAVED_LAST` 粘在同一行，原来按行首匹配会误判失败。
> 实板：两次各约 2 秒录制（`16384×19400` / `16384×19800`，0 跳块、0 队列满、队列峰值 1），百兆网传输 10.4 MB/s（3 GB 一片要约 5 分钟，千兆约 30 秒）。**遗留**：网口仍是百兆；扫描时块高沿用卡上当前 `CameraHeight`（这次是实时对焦留下的 200），功能不受影响。
> **标定板整片扫描实测（04:42，`glass-20261205-044228`，16384×116800，10 kHz，曝光 90 µs）**：负责人看「最暗」缩略图效果最好，8 µm 点阵可见。离线量（脚本在会话草稿区，未入库）：
> - 横向：定位点阵 1 mm 间距 = 214.9 px → **物方像素 4.65 µm/px**（视场约 76 mm，不是之前按 80 mm 估的 4.88）；φ0.2 定位点宽 43 px ✓。
> - 扫描方向：1 mm = 650–692 行（平均约 670）→ **1.49 µm/行，图像纵向拉长约 3.1 倍**，点是竖椭圆；传送速度约 14.9 mm/s，波动约 ±3%。要方像素：这个速度下行频 ≈ 14.9 mm/s ÷ 4.65 µm ≈ **3.2 kHz**（同时 3.2 GB 能录约 60 s ≈ 0.9 m，而不是现在的 17 cm）。
> - **定大小用"挡光面积"（2026-12-07 核实，取代之前的 10×直径²）**：每像素挡光比例 a =（背景 − 灰度）/（背景 − 24），24 是全黑定位点的灰度；面积 = Σa × 4.65 µm × 每行 µm，等效直径 = √(4/π × 面积)。没有拟合系数。`glass-20261205-043509`（9 组点阵齐全）盲检：设计 8/10/15/20/25/30/50 µm → 量得约 8.5/10.5/16/21.5/26/31/52 µm（偏大约 3–6%）。8–30 µm 各组在干净的 30 列里全部检出；5 µm 基本检不出，2 µm 检不出。同板每 3 行取 1 行（约 4.4 µm/行，模拟快 3 倍，不含运动模糊和曝光变短）仍全部检出 8 µm。`glass-20261205-044228` 全宽盲检：8 µm 80%、10 µm 94%、15 µm 及以上 100%。
> - **门限可以低很多（2026-12-07，离线，未进程序）**：上面的漏检是门限太高（12% ≈ 17 倍噪声）。先 3 行合 1 行、再 3×3 平均，门限降到 6.2%（约 9 倍噪声）：044228 全宽 8 µm 及以上全部检出、5 µm 68%，22 cm² 里反向（偏亮）计数 0 个；043509 不改参数复核，干净 30 列里 5 µm 120/120。再低到 4.8% 误检开始变多。2 µm 仍检不出。笔迹附近背景估计会坏掉，有误检。
> - **传统算法 vs 学长 YOLO（同 300 张 GCDD 验证图、同 mAP50 口径）**：学长板上 88.8%（日志复算，他报 88.62%；电脑复刻放低置信度门限可到 91.2%）；纯规则 88.5%；规则 + 小型决策树 94.4%。同样取前 360 个输出时严格命中 343 : 339、找到位置 357 : 354（YOLO 略多），差距主要在小点。脚本 `D:\SG3000_Captures\classic_vs_yolo`。
> - **实时检测方案（2026-12-07，负责人要求上 FPGA）**：`docs/design/realtime_detection_plan.md`（算法、输出三层、上板步骤）；逐像素核 `fpga/line_detect_v3`（RTL 仿真通过，未上板）；架构改动提议 `docs/decisions/D004_pl_pixel_stage.md`（待确认）。论文素材在 `docs/论文素材/`。上一条的 94.4% 是离线版，能部署的简化版是 90.8%，和 YOLO 没有统计差别。
> - **更正**：044228 缺 30 / 50 µm 不是"空白 11 mm"，是台子在约 110500 行停了（后面每行都一样）；前约 23000 行台子也还没动。
> - **灰尘**：044228 点阵区内侧 22.1 cm²（去掉左侧玻璃边缘一条）里有约 480 个不在点阵上的颗粒（≥10 µm 约 18.5 个/cm²，≥20 µm 约 6 个/cm²，≥30 µm 约 2.7 个/cm²；之前写的 1400 个 / 42 个/cm² 混进了玻璃崩边，作废），大小和标定点完全重叠，外观分不开，只能靠 1 mm 点阵位置区分。所以标定板只用来算检出率和尺寸误差，点阵外的检出**不能算误报**。
> 临时办法：对焦时 `LineRate` 降到 2000 Hz（约 2 分钟才撞到），出错后重新点「实时」（每次开始采集卡地址重新计）。
>
> **同日中控台新增「网口实时看图」**（只改电脑端，板上沿用已有 `--tcp` / `--tcp-frame-every`）：网口配好后实时对焦每 N 块发一块原图（N 按行频算，目标约 5 张/秒，10 kHz 时 N=10、约 16 MB/s），电脑只在内存留最新一块；页签给出整行缩略、原始像素放大、逐像素轮廓与调制度，用来看标定板 12.5/25 µm 线对（旧的 128 段轮廓每段 128 px，分不开 2.5 px 的线）。另修：实时中串口掉线导致「实时」按钮一直显示运行中。

---

## 1. 现在到哪了（全部实板验证过，除非标了"待上板"）

| 环节 | 状态 | 依据 |
|---|---|---|
| 驱动 `sg3000_rx.ko`（`cam_serial=1` + `dma_fast=1`，1 MiB 缓存 DMA，vermagic `5.15.19-xilinx-v2022.1`） | ✅ | 2026-11-21 实板加载确认 `CAM_SERIAL=Y`、`DMA_FAST=Y`（`1048576-byte transfers`） |
| 相机 GenCP：读型号、读 XML、读写白名单参数、暗场/亮场 FFC | ✅ | 实板测通曝光/行频/数字位移/增益/测试图/FFC；`TestPattern=3` 确认 `0..255` 全 8 位正常 |
| 相机和卡切 **Base 3 Tap、16384 宽**（单线 B 方案）与单帧存 SD 卡（`save_sd`） | ✅ | 实板采通 `16384×2000` 并经中控台「存到 SD 卡」验证 `sync + umount` |
| 连续采集 + 短录长图（`sg3000-stream --save-pgm / --max-bytes` + 中控台 `short_record` + 网页分块读超大 PGM） | ✅ | 2026-11-21 实板 `dma_fast=1` + `5000 Hz × 20s` 跑通 `16384×100000`（50 块、`1562.5 MB`、`id_discontinuities=0`、`queue_full_events=0`、`queue_peak=1`、`dma_ms=5088`、`wait_ms=15013`）；已抢救前 60,818 行至 `D:\SG3000_Captures\short-20261121-224231-partial-60818.pgm` 并确认实拍图案清晰；SD 卡实测 FAT32 写入约 `~19 MB/s` |
| **流式实时对焦（新架构，`2026-11-30`）** | 🟡 **待上板** | 已彻底删除旧版每帧 `capture + pgm-stats + rm -f`（2.6–4s/帧）慢循环；改用 `sg_pgm_focus_window()` + `sg3000-stream --processor focus --focus-rows 200 --profile-bins 128 --emit-ms 200 --save-last`，进入实时自动临时切 `CameraHeight=200`、退出自动恢复、经精简 `SGFOCUS` hex 行与 `150 ms` 前端轮询实现约 `4–5 Hz` 刷新。ARM64 程序已重编进 `dist/glass-capture/`，44 项离线单测全过，**待拷入 SD 卡后实板验证** |
| **M1 剩余实测**：`15 kHz` 满速 30s、`sg3000-capture bench`（A53 算力基准）、`PGMNoiseFit` 噪声模型 | 🟡 **待上板** | 已集成在中控台「设置 → 诊断 → 一键上板测试」（`board_session.sh`），尚未完整跑完一轮 |
| **M2 真值样片与硬件准备** | 🟡 **进行中** | 负责人已定制**打标玻璃板**（尚未到货）；千兆网线尚未接通（接通后可配 `设置 → 网络` 并扩展“实时调焦同步看图”） |
| 检测方案与行业参考库 | 🟡 第 1.1 版 | `docs/design/detection_plan.md`（已确认：≥30 µm、1 mm 玻璃、不区分正反面、传送带无编码器、视场略大于 80 mm）；本地已整理 `docs/references/`（10 篇 KLA/日立/Lasertec 专利 + 5 篇论文/白皮书 + `READING_GUIDE.md`） |
| 处理线程与快筛 `sg_screen` | 🟡 待 `bench` 实测 | `sg_stats` 已用 NEON；`sg_screen` 已写好单测但未接入 `sg3000-stream`；待一键测试第 8 步拿到 A53 实测 `x15k` 倍率 |

**最终目标**：15 kHz × 16384 像素 = 246 MB/s，单线 Base 3 Tap（读一行 64.3 µs < 一行 66.7 µs），依据见 `docs/decisions/D002_bandwidth.md`。

---

## 2. 当前本地 Git 分支与工作区状态（Claude Code 接手必看）

- 当前检出分支：**`gemini/sd-save-and-short-record`**（基于 `origin/main` `3bd774b`）
  - 已推送提交 `bd41b30`：`save_sd`（单帧存 SD）、`short_record`（`--save-pgm` / `--max-bytes` + initramfs `/proc/meminfo` 容量保护 + 网页分块读 GB 级 PGM）。
  - **本地工作区未提交改动**（`2026-11-30` 新增，已通过 `pytest` 44 passed、`node --check`、Vitis ARM64 全量语法检查与静态重编）：
    - `board/processing/sg_pgmcheck.{h,c}`：`sg_pgm_focus_window()` 单遍小窗口快算
    - `board/apps/sg_stream_main.c`：`--processor focus`、`--focus-rows`、`--profile-bins`、`--save-last`、`SGFOCUS` 输出
    - `host/console/transport.py`、`host/console/web/{app.js,index.html}`、`host/tests/test_console.py`：流式实时对焦（已删旧慢循环）
    - `dist/glass-capture/`：已用 Vitis ARM64 GCC 重编的 `sg3000-capture`、`sg3000-stream`、`sg_status` + 保留原 `sg3000_rx.ko` + 刷新 `SHA256SUMS`（**尚未拷到 SD 卡**）
  - 本地未跟踪目录：`docs/references/`（专利与论文 PDF + `READING_GUIDE.md`，体积较大，按需决定是否入库或加入 `.gitignore`）。

---

## 3. 下次进实验室做什么（按优先级）

1. **先把新版 `dist/glass-capture/` 拷到 SD 卡根目录覆盖 `glass-capture/`**（让板子拿到支持 `--processor focus` 的新版 `sg3000-stream`）。
2. **验证流式实时对焦**：连串口 → 一键初始化 → 点「实时」→ 观察刷新频率是否提升至 `~4–5 Hz`、拧镜头时边缘宽度/锐度是否跟手、期间改曝光是否自动暂停/写入/续流、停止后 `CameraHeight` 是否恢复为 `2000`。
3. **补跑一次「一键上板测试」（约 4–6 分钟，闭环 M1）**：
   - 位置：中控台 设置 → 诊断 →「一键上板测试」（板上等价 `sh /tmp/sg3000-board/board_session.sh`）。
   - **拍实拍图步骤请保持场景静止、画面有亮有暗**（例如遮半边），以拟合出实测相机噪声模型 `PGMNoiseFit`。
   - 重点核对结果包（`D:\SG3000_Captures\board-session\sg3000-session-*\`）：
     - `Ramp ... MATCH` 且 `missing=none`；
     - `15 kHz` 30 秒 `StreamSummary` 的 `discontinuities=0`、`queue_full=0`；
     - `Bench name=stats / screen / candidates ... x15k=`（确认 A53 单核余量）；
     - `PGMNoiseFit ... e_per_dn=` 与 `read_var`。
4. **拿到网线后**：用「设置 → 网络」打通 ZCU102 ↔ 电脑千兆直连，并在流式对焦中加上「网口实时带图预览」（单块 `16384×200` 仅 `3.2 MB`，千兆网可做到 5–10 fps 边看图边调焦）。
5. **定制打标玻璃板到货后（进入 M2 / M3）**：
   - 标定实际 `µm/pixel` 与传送带速度/行频匹配；
   - 按 `docs/design/detection_plan.md` 第 2.4 节做明场透射 vs 低角度暗场对比噪声比（CNR）实验，锁定最终打光方案；
   - 补齐 `detection_plan.md` 第 10 节剩余硬件台账（镜头型号/光圈、现有光源、颗粒材质、漏检/误报指标）。
   - 不透光颗粒的验收用标定板 GC-CAL-01（`docs/design/calib_target/`，待询价）：扫描图先过 `verify/plate_register.py` 把板上真值换成像素坐标，再交给 `verify/V4`；宣称"检出率 ≥ 99%"需要 ≥ 300 个真值颗粒。

---

## 4. 协作规则（避免冲突）

- **只有 Claude / Fable 推 `main` 上的源码，并负责生成正式 `dist/` 里的程序。** Gemini 的改动推 `gemini/*` 分支（如 `gemini/sd-save-and-short-record`），待 Claude Code Review / 补跑 Linux `make -C board test` 后合入 `main`。
- 如驱动源码有改动，重编 `.ko` 命令：
  ```sh
  KDIR=<内核树> KERNEL_ANALYSIS=<kernel_analysis 目录> CROSS_COMPILE=aarch64-none-elf- sh board/driver/module.sh
  python tools/make_sd_bundle.py --bin-dir dist/glass-capture --ko board/driver/output/module/sg3000_rx.ko
  ```
  必须看到 `Compile and target ABI checks passed.`。
- 硬规则与必跑测试见 `CLAUDE.md` / `GEMINI.md`。

---

## 5. 其他待办（按优先级）

1. 若一键测试表明 `dma_fast=1` 在 `15 kHz` 下仍吃紧：按 `dma_stats` 决定是否做零拷贝 SG DMA。
2. `dma_fast=1` 经 `15 kHz` 验收后，将驱动加载默认切为 `dma_fast=1`。
3. 接网线后：把实时对焦（`CameraHeight=200`）经 `tx_tcp` 同步吐图给网页端，实现边看图边调焦。
4. 相机串口提速到 460800（非必须，读 XML/寄存器快 4 倍）。
5. A 方案（第二根 Camera Link 线，EightyBit 10 Tap）：仅当相机拒绝 `15 kHz` 单线且无法降速时才启用。
