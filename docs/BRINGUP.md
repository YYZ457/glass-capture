# 上板步骤：从拷 SD 卡到采到第一帧

按顺序做。每一步都写了"应该看到什么"；看到的不一样就停下，把那一步中控台日志发给 Claude（见文末）。

## 0. 准备

| 东西 | 说明 |
|---|---|
| ZCU102 + SD 卡 | 现在能正常启动 Linux 的那张卡（里面有 `sg3000-linux-20261023/` 目录和驱动 `sg3000_rx.ko`） |
| USB 线 | 接 J83（串口，控制用） |
| 网线 | **板子网口直接连电脑网口**（可选，但强烈建议：回传一张图从约 7 分钟变成约 1 秒） |
| 相机 | 和以前一样接在 SG3000 卡的 Port 0，上电 |
| Windows 电脑 | 装 Python 3.10 以上 |

## 1. 拷程序到 SD 卡（每次程序更新都要做）

> 板子已经能连上、网口也配好时，**不用拔卡**：中控台 设置 → 驱动与程序 →「经网口更新 SD 卡」，会把电脑上的 `dist/glass-capture` 写进卡里（两次 SHA256 核对，旧版留在 `glass-capture.prev`）并自动重新加载。下面的拔卡步骤用于第一次或网口不可用时。

1. 板子断电，取出 SD 卡，插到电脑上。
2. 把仓库里的 **`dist/glass-capture` 整个文件夹**拷到 SD 卡第一个分区（FAT，Windows 能直接看到的那个）的根目录，
   和原来的 `sg3000-linux-20261023` 文件夹并列。原来的文件一个都不要删。
3. 弹出 SD 卡，插回板子。

`dist/glass-capture/` 里是本仓库编译好的 ARM64 程序（`sg3000-capture`、`sg3000-stream`、`sg_status`）和校验文件 `SHA256SUMS`。
驱动 `.ko` 继续用 SD 卡旧目录里那一份。

> 不要再用旧版中控台（`SG3000Workbench`）。它会自动往程序里打字节补丁（D003），新程序不需要。

## 2. 电脑上启动中控台（第一次）

在仓库根目录打开终端：

```
pip install -r host/console/requirements.txt
```

```
python host/console/launch.py
```

浏览器会打开中控台。图像默认存到 `D:\SG3000_Captures`（想换位置就先设环境变量 `SG_CAPTURES_DIR`）。

## 3. 配电脑网口（用网线时，第一次）

1. Windows 设置 → 网络 → 以太网（接板子的那个网卡）→ IP 分配 → 编辑 → 手动 → IPv4：
   - IP 地址 `192.168.1.10`，子网掩码 `255.255.255.0`，网关留空
2. 第一次在中控台 设置 → 网络 点「配置并测试」时，Windows 防火墙会弹窗问 Python 能不能接收连接 → **勾选"专用"和"公用"，允许**。
   没弹窗但测试失败时：控制面板 → Windows Defender 防火墙 → 允许应用通过防火墙 → 找到 python.exe，两个都勾上。

## 4. 中控台里的操作顺序（中控台 1.1）

**不知道下一步做什么，就看「采集」页左侧的调试向导**：连接与初始化 → 验证链路 → 调亮度 → 对焦与调平 → 平场校正 → 连续运行。每一步写了做什么、带着要点的按钮，做完自动打勾（显示区右上角「向导」可以收起 / 打开）。
实时采集中可以直接改曝光时间、行频、数字位移、增益、黑电平、TDI 和测试图（回车即写入，下一帧生效）；输出模式和平场校正要先停止实时。

界面：顶部是工具栏（**采集 / 连续运行 / 离线分析** 三个工作区，**单帧 / 实时 / 停止 / 保存到电脑**，右上角**设备**按钮、帮助、设置），中间显示线轮廓或图像，右侧是相机属性，底部状态栏显示当前操作和各设备状态，点状态栏右端「日志」展开原始日志。

板子上电，等 Linux 启动完（约 30 秒）：

| 步骤 | 点什么 | 应该看到 |
|---|---|---|
| 1 | 右上角「设备」→ 选 J83 对应的串口 → 连接 | 连接后自动开始「一键初始化」 |
| 2 | （自动）唤醒终端 → 检查板卡 → 加载程序与驱动 → 采集卡体检 → 单线模式 → 读取相机参数 | 设备面板 7 项全部打勾，按钮变成「已就绪」；任何一步失败，顶部出现红色横幅并停在那一步，可以在设备面板里单独「重做」那一步 |
| 3 | 设置 → 网络：填电脑 IP `192.168.1.10`、板子 IP `192.168.1.20` → 配置并测试 | "已连通 → 192.168.1.10:8770"，状态栏「网口」变绿 |
| 4 | 工具栏「单帧」 | 线轮廓出现；下方读数条有平均灰度、饱和、位、边缘宽度、锐度 |
| 5 | 工具栏「保存到电脑」 | 「图像」页签显示整张图（网口约 1 秒，串口约 7 分钟） |
| 5½ | 网口配好后点「实时」，切到「网口实时图」页签 | 上：整行缩略，点击选位置；中：原始像素放大（最近邻）；下：逐像素轮廓和调制度。图只在内存，不存盘；想留哪张点「保存这一张」 |
| 6 | 顶部「整片扫描」→ 右边保存到「电脑 D 盘（网口）」、时长「直到点停止」→「开始扫描」→ 让玻璃匀速通过 → 整片过去后点「停止（玻璃已过）」 | 顶部数字先显示已录行数，停止后变成传输百分比；完成后左边出整片缩略图（最暗 / 平均 / 最亮），点哪里右边显示那里的原始像素；右边「检测这一片」在电脑上跑候选，点列表一行跳过去。文件在 `D:/SG3000_Captures/scans/`。板上内存最多约 3.2 GB（10 kHz 约 19 秒）；传输失败文件留在板上，可「重新传输」或「丢弃」 |

没有网线就跳过第 3 步，第 5 步会走串口（约 7 分钟，别中断）。

旧版按钮在哪：

| 旧版 | 1.1 里 |
|---|---|
| 00 唤醒终端 / 01 检查板卡 / 02 从 SD 加载程序 | 设备面板的初始化清单（一键或逐项「执行 / 重做」） |
| 02½ 只读体检 / 03 检查采集条件 | 设置 → 采集卡 →「体检」/「只查采集条件」；结果表在同一页 |
| 02¾ 读取采集卡 XML | 设置 → 采集卡 → 采集卡 XML「导出」 |
| 写入采集卡（card-set） | 设置 → 采集卡 → 参数 |
| C1 相机信息 / C2 读取相机 XML / C3 读相机寄存器 | 相机属性右上角「⋯」菜单 |
| 写入相机（camera-set） | 相机属性面板：改完数值按回车即写入（下拉框选完即写入） |
| 一键切 Base 3 Tap | 设备面板「单线模式」或相机「⋯」菜单 |
| 04 采集一帧 / 05 回传 | 工具栏「单帧」/「保存到电脑」 |
| 连续接收与处理 | 「连续运行」工作区 |
| S 一键上板测试 / CPU 基准 / 读取内核日志 | 设置 → 诊断 |
| 驱动 DMA 模式 / 卸载驱动 | 设置 → 驱动与程序 |
| 导出本次日志 | 状态栏「日志」→ 面板右上角「导出」 |

所有对相机和采集卡的修改都只改运行时的值，断电恢复。中控台不提供"保存到相机"的入口。

## 4½. 调亮度、对焦、平场校正（装镜头之后）

1. **验证链路**：相机属性 → 高级 → 测试图选「水平渐变」→「单帧」：线轮廓是整齐的锯齿，读数条里 8 个位全亮。然后测试图切回「关闭」。
2. **调亮度**：点「实时」（每 2–4 秒一帧）。先加光、开光圈，再调 采集 → 曝光时间（不能超过一行的时间）、数字位移（×2 = 亮一倍）。读数条的 P50 到 150–200、饱和为 0。
   模拟增益在相机默认 Binning=1 时被相机 XML 锁定（面板上显示锁），不用管；需要更多信号用 高级 → TDI 级数 2。
3. **对焦**：放一条与扫描线垂直的黑白直边（黑胶带、刀片），拧对焦环看「锐度趋势」曲线：升到顶再降，回到顶点；「边缘宽度」≤ 2 px 变绿。
4. **调平**：换横跨整个视场的刻度尺或条纹，看「宽度方向 8 段锐度」：一头高一头低就调相机俯仰 / 与玻璃的平行度。
5. **焦点位置**：玻璃两面都要检，最后把焦点推到厚度中间（1 mm 玻璃约 0.33 mm 光学厚度）。
6. **平场校正**（镜头、光圈、光源、行频、增益都定了之后）：相机属性 → 平场校正：
   校正组选「用户 1」（出厂组不能校正）→ 盖镜头盖「暗场校正 · 执行」→ 拿掉镜头盖、光源均匀照满、无玻璃，「亮场校正 · 执行」→ 打开「启用」→「单帧」看线轮廓变平。
   结果只在相机内存里，断电恢复，每次上电要重做。

## 5. 连续采集 + 颗粒候选

先在 设置 → 驱动与程序 把 DMA 模式切到「快速」（15 kHz 需要）。然后「连续运行」工作区：处理选 **颗粒候选**，时长 30 秒 →「开始」。

- 每块的候选坐标（网口已配置时）存到 `D:\SG3000_Captures\candidates\*.json`
- 「判定」显示每块候选个数；吞吐要到 246 MB/s（15 kHz）且没有队列满、块号不连续
- 这是第一版算法，参数没对过真值，**候选不是缺陷判定**

## 5½. 16K 宽度实验（卡参数，旧驱动即可）

前提：第 4 节 1–8 步都通过，**网口已配置**（16K 一块约 32 MB，走串口要半小时以上）。

1. **先读，不写。** 点 设置 → 采集卡「体检」，把日志里 `== Card params ==` 一整段记下来，尤其是这几项：
   - `CameraWidth`、`CameraHeight`、`DeviceTapGeometry`、`ClConfiguration`、`CameraScanType`
   - `LineRateHz`：相机实际行频；0 表示卡没收到行
   - `CameraClockMHz`：Camera Link 像素时钟
   - `CLFvalLval`
2. **对照组**：保持现在的宽度（多半是 4096），用黑纸遮住视野左半边，采一张并回传。
3. **改宽度**：设置 → 采集卡 → 参数，选 `CameraWidth`，填 `16384`，点「写入」。
   - 成功会显示"4096 → 16384（已读回确认）"。
   - 板上命令行等价：`/tmp/sg3000-board/sg3000-capture card-set CameraWidth 16384`
4. **再采一帧**（遮挡保持不变）：应该看到 `Saved complete Mono8 frame: 16384 x 2000, 32768000 bytes`，然后回传。
5. **判断**：
   - 16K 图里左半边是黑的、右半边正常 → 相机本来就在输出 16384 宽，问题解决。
   - 图里出现 4 段重复，或有错位、斜纹 → 相机实际宽度或 Tap 和卡不一致。记下现象，**不要自己改 Tap**，发回来分析。
   - 04 超时（-110）或报错 → 改回 4096（`card-set CameraWidth 4096`，或者直接断电，卡参数断电即恢复默认），发日志回来。
6. **断电重启后**再做一次「02½」，看 `CameraWidth` 是不是回到了默认值。这能确认卡参数会不会保存。

规矩：
- 只改 `CameraWidth`，其他参数先不动。
- 只能在采集停止时写（程序会自己检查）。
- ~~`ClConfiguration` 不要改：相机现在是 Base。~~ 2026-11-14 实测推翻了这个假设（`CLChipStatus=3`、位错乱），见第 5¾ 节。

**2026-11-14 结果**：写入读回正常、断电恢复 4096；但只改宽度后采图 2 秒报 -110。原因待第 5¾ 节第 5 步的 `FailedStage` 定位。

## 5¾. 相机 XML 与 Camera Link 模式对齐（需要新驱动 cam_serial=1）

**为什么要做**：4096 宽的基准图里 24 位只有 7 位在动（`col%3` 掩码 `0x47/0x46/0xc0`）：相机和卡的 Camera Link 模式不一致。
（当时把 `CLChipStatus=3` 读成"两颗芯片锁钟"是错的：按卡 XML，bit0 是"总状态"、bit1 才是芯片 1，所以 3 = 只有芯片 1 在用且正常。）
先从相机本身读出它的 XML 和实际配置，再让卡跟相机一致。

前提：SD 卡用本次的新 `dist/glass-capture/`，加新编译的 `sg3000_rx.ko`（第 5 步之前不重编也能跑，端口 1 由程序拦截）。
**不要用 `--port 1`**（单路卡，会让 PCIe 总线报错死机）。

1. 「02 从 SD 加载程序」→「02½ 只读体检」。
2. **C1 相机信息**：应看到 `CameraModel=SW-WS2-CL16K-50M-SDE` 和 `CameraManifest[0] ... type=zip ...`。中控台会自动以 `cam_serial=1` 重载驱动。
   - 板上等价：`/tmp/sg3000-board/sg3000-capture camera-probe`
3. **C2 读取相机 XML**：几十 KB 约 10–60 秒。成功显示"相机 XML 已存到电脑 …，SHA1 与相机一致"。文件在 `D:\SG3000_Captures\camera-xml\`。
   - 板上等价：`/tmp/sg3000-board/sg3000-capture camera-xml /tmp/sg3000-board/camera-xml`
4. **C3 读相机寄存器**：会列出 `Width`、`PixelFormat`、`ClConfiguration`、`DeviceTapGeometry`、`AcquisitionLineRate`、`ExposureTime` 等的当前值，存成 `camera-regs-*.txt`。
   **把 XML 文件和这个 txt 一起发给 Claude**，然后再做下面的 A 或 B。

**2026-11-14 结果**（实测报告第 8 节）：第 1–4 步全部通过。相机确认是 **16384 × Mono8 × EightyBit（10 Tap）× 85 MHz × 10 kHz**。
卡切到 EightyBit 后预检报 -95（程序写死了 Base，已改），而且 **第 2、3 路像素时钟始终为 0**（`0x10002020` bit1、bit2；卡 XML 定义）→ **第二根 Camera Link 线上没有信号**。

接下来二选一。**A 是最终方案**（50 kHz 要靠它），**B 不用第二根线、今天就能出 16K 图**（10 kHz 以内够用）。

### A 方案：接第二根线，卡切 EightyBit

1. **先查线**（断电操作）：相机背后两个 Camera Link 口、采集卡上两个口，**两根线都要接**，且相机口 1 ↔ 卡口 1、相机口 2 ↔ 卡口 2，不要交叉。记下卡上口的丝印。
2. 上电，「02」→「02½」。此时卡还是 Base，看 `pixel clocks`：**bit1、bit2 应该变成 1**（例如 `0x5f` 或 `0x1f`）。还是 0 就停下，拍照发回来（线、口、丝印）。
3. `card-set ClConfiguration 4`（卡固件会自动把 Tap 设为 10）→ `card-set CameraWidth 16384`。
4. 「02½」：应 `Preflight passed`，`CLChipStatus = 15` 或至少 bit0 = 1，`LineRateHz ≈ 10000`。如果看到 `missing clocks 1 2 (EightyBit needs BOTH Camera Link cables...)`，就是第二根线仍没信号。
5. 采一帧：`sg3000-capture capture --output /tmp/sg3000-console/deca16k.pgm --timeout-ms 10000 --control-timeout-ms 2000`，经网口回传看图。

### B 方案：相机和卡都切 Base 3 Tap（只用一根线）

依据：相机 XML 里 Base 时可选 `Geometry_1X2 / 1X3`。Base 3 Tap × 85 MHz 一行 16384 像素约 64 µs，当前 10 kHz 行频（100 µs/行）装得下；上限约 15 kHz。

1. 断电重启（卡回到 Base / 3 Tap / 4096，相机回到 EightyBit）。「02」→「02½」。
2. **改相机**（中控台：设备面板「单线模式」一步完成；或板上命令），顺序固定：
   1. `sg3000-capture camera-set ClConfiguration 0` → 应显示 `3 -> 0, readback 0`
   2. `sg3000-capture camera-set DeviceTapGeometry 3` → `readback 3`（相机 XML 规定只有 Base 时才能改 Tap）
3. 相机「⋯」→「按 XML 读取寄存器表」确认 `ClConfiguration = 0 (Base)`、`DeviceTapGeometry = 3`。
4. **卡保持 Base / 3 Tap**，只改宽度：`card-set CameraWidth 16384`。
5. 「02½」：`Preflight passed`，`LineRateHz ≈ 10000`。
6. 采一帧（同 A 第 5 步）。判断：
   - 正常的话，**24 位里不再只有 7 位在动**，灰度分布连续。遮住一半视野应该能看到对应的半边变暗。
   - 如果每行末尾有 1–2 像素错位（16384 不能被 3 整除），换 `camera-set DeviceTapGeometry 2` 并 `card-set DeviceTapGeometry 2` 再试（2 Tap 一行 96 µs，10 kHz 刚好装得下）。
7. 恢复：相机和卡都是断电恢复（`camera-set` 不写 User Set，不会改变相机的上电默认）。

### 两个方案共用

- 失败时把 `FailedStage` / `StopFailedStage` / `LastHeader` 三行和「02½」全文原样发回来。
- 只用这些写操作：卡 `card-set`（5 个参数）、相机 `camera-set`（2 个参数）。其余全部只读。

## 5⅞. 测试图验证位映射 + 调亮（B 方案跑通之后）

> **一键版**：中控台 设置 → 诊断 →「一键上板测试」（或板上 `sh /tmp/sg3000-board/board_session.sh`）把本节和第 5⁹ 节全部跑完，结果包自动取回。下面是手动分步版，一键版某步失败时照着单独重做。
> 一键版最后还会跑 CPU 基准（`sg3000-capture bench`，不碰采集卡），并在每张实拍图上算噪声模型（`PGMNoise` 行）。**拍实拍图时请保持场景不动、画面里有亮有暗**，结果怎么看见 `docs/NEXT_STEPS.md` 第 2 节。

**2026-11-14 结果**：B 方案（相机和卡都 Base 3 Tap，宽 16384）采图、连续流都通过（实测报告第 10 节）。
但图很暗（明暗场景最大值 14），强光下按位或也只有 `0x3f`：**第 6、7 位从没出现过**。是光不够，还是链路丢了最高两位，看实拍图分不清。

前提：已按第 5¾ 节 B 方案把相机切成 Base / 3 Tap、卡宽度 16384，「02½」通过。所有 `camera-set` 都只改运行时值，相机断电恢复。

1. **测试图（先做，判断位映射）**：
   1. `sg3000-capture camera-set TestPattern 3`（水平灰度渐变）。中控台：相机属性 → 高级 → 测试图选「水平渐变」。
   2. 采一帧，回传电脑，然后运行：`python -I verify/V1_testpattern.py 图.pgm --pattern ramp`
   3. 看 `bits:` 那一行：
      - `missing=[]`，并且某个公式显示 `MATCH` → **链路完全正确**，暗只是光的问题，接着做第 2 步。
      - `missing=[6, 7]` → **最高两位在相机→卡这段丢了**。停下，把 V1 的完整输出和 `OR by column %3` 那一行发回来。
      - 都不 MATCH，但 8 位都在 → 把 `first row[:16]` 发回来（公式和猜的不一样）。
   4. 可选：`camera-set TestPattern 1`（全黑）、`2`（全白，应为 255），用 `--pattern black` / `--pattern white` 各验一次。
   5. **关掉测试图**：`camera-set TestPattern 0`。
2. **调亮（实拍）**，一次只改一项，每改一次采一帧看 `max` 和均值：
   1. 曝光：`camera-set ExposureTime 90`（单位微秒；10 kHz 时一行 100 µs，相机会按行频限制上限，超了程序直接拒绝并打印允许范围）。
   2. 数字位移：`camera-set DigitalShift 1`（0..4 = ×1 / ×2 / ×4 / ×8 / ×16）。模拟增益 `AnalogGain` 在 Binning=1（相机默认）时被相机 XML 锁定，程序会拒绝写入。
   3. 还不够再用数字增益：`camera-set DigitalGain 2.0`（0.10..15.99 倍）。
   4. 最根本的还是光源和光圈：目标是背景灰度在 150–200、不饱和。
3. 把每一步的 `CameraSet ... readback` 行、`CameraValue` 行和图的统计发回来。

## 5⁹. DMA 吞吐与 15 kHz（需要新 `.ko`）

> 一键版同上（设置 → 诊断 →「一键上板测试」）。旧 `.ko` 没有 `dma_fast` 时它会跳过快速模式那几步，其余照常。

**目标**：15 kHz × 16384 = 246 MB/s 连续不丢块。现在只有约 50–80 MB/s。改动见 I4「DMA 吞吐」。

前提：B 方案已跑通（相机和卡都是 Base 3 Tap、宽 16384）；**网口可以不接**（只看统计，不回传图）。

1. **旧模式基准**（新 `.ko` 不带 `dma_fast`）：
   ```
   rmmod sg3000_rx; insmod /tmp/sg3000-board/sg3000_rx.ko cam_serial=1
   echo 0 > /sys/bus/pci/devices/0000:01:00.0/dma_stats
   /tmp/sg3000-board/sg3000-stream --source hardware --processor stats --seconds 30 --queue 4 --max-frame-mib 48
   cat /sys/bus/pci/devices/0000:01:00.0/dma_stats
   ```
   记下 `ended` 那一行（`received`、`id_discontinuities`、`dma_ms`、`wait_ms`）和 `dma_stats`。30 秒是为了看卡的缓存会不会被撑爆（会的话 `id_discontinuities` 不为 0）。
2. **快速模式**：
   ```
   rmmod sg3000_rx; insmod /tmp/sg3000-board/sg3000_rx.ko cam_serial=1 dma_fast=1
   dmesg | tail -3          # 应看到 "fast cached DMA, 1048576-byte transfers"
   ```
   重复第 1 步的 stream 和 `cat`。
3. **快速模式搬的数据对不对**（逐像素验证）：`camera-set TestPattern 3` → `capture --output /tmp/sg3000-console/fast-ramp.pgm --timeout-ms 10000` → 回传 → `python -I verify/V1_testpattern.py fast-ramp.pgm --pattern ramp` 必须有 `MATCH`（和第 5⅞ 节旧模式的结果一致）。记下 `DMAStats ... MBps=` 那一行。最后 `camera-set TestPattern 0`。
4. **10 kHz 判断**：快速模式下 30 秒 `received` 应约等于 150（10 kHz × 30 s ÷ 2000 行），`id_discontinuities = 0`，`wait_ms` 占大头。
5. **提到 15 kHz**（只在第 4 步通过后）：
   - `sg3000-capture camera-set LineRate 15000` → 应显示 `9600 -> 6400`、`CameraValue LineRate = 15000.0 Hz`。被拒绝时它会打印相机允许的行频范围，原样发回来。
   - 曝光会被限制在一行之内（66.7 µs）：之前设过更长的曝光，先 `camera-set ExposureTime 50`。
   - 「02½」：`LineRateHz ≈ 15000`。
   - 重复第 1 步的 30 秒 stream：`received` 约 225，`id_discontinuities = 0`。
6. 把每一步的 `ended` 行、`dma_stats`、`DMAStats` 行发回来。哪一步不过就停在哪一步。

## 6. 采到图之后可以马上做的验证（电脑上，不用板子）

```
python -I verify/V3_dark_stats.py D:\SG3000_Captures\某张盖镜头盖的图.pgm --save-background bg.csv
```

```
python -I verify/V2_line_integrity.py D:\SG3000_Captures\某张图.pgm
```

```
python -I host/detect/candidates.py D:\SG3000_Captures\某张图.pgm --threshold 25 > cands.json
```

- V3：盖上镜头盖采 2~3 张，看暗噪声；`bg.csv` 就是检测用的背景标定
- V2：用黑纸遮住传感器（视野）左半边采一张，回答"宽度到底是 4096 还是 16384"

## 7. 出问题时

| 现象 | 多半是 | 先做 |
|---|---|---|
| 02 报"没有 glass-capture 文件夹" | 第 1 步没拷，或拷进了子文件夹 | 检查 SD 根目录下直接就是 `glass-capture\sg3000-capture` |
| 02 报 `sha256sum` FAILED | 拷贝不完整 | 重新拷整个文件夹 |
| 02 报 `can't open 'sg3000-capture\r'` | 旧版中控台 + Windows 检出把 SHA256SUMS 变成了 CRLF | 用新版中控台（已自动去掉 `\r`）；或者删掉本地 `dist` 文件夹后 `git checkout -- dist` 重新检出 |
| 体检报"打不开采集卡设备" | 驱动没加载 / 别的程序占着卡 | 设置 → 诊断 →「读取内核日志」，看 `sg3000_rx` 相关行 |
| 03 报 `Link has been severed (-67)` | Camera Link 时钟没锁定 | 相机上电了吗？线插在 Port 0 吗？看体检里 `pixel clocks` 那一行 |
| 03 报 `(-95)` | CL 配置 / 彩色 / 位深不是 Base / 黑白 / 8 位 | 相机配置被改过；用 VisionKit 恢复 |
| 04 超时 `(-110)` | 相机没在出图（触发模式？） | 记下日志，不要连续重试 |
| 网口测试失败 | 网线 / 电脑 IP / 防火墙 | 按第 3 步逐项检查 |

## 8. 需要发给 Claude 的东西

每次上板后，把下面这些发过来，下一步就能继续推进：

1. 中控台日志面板「导出」的文件（整个流程的完整记录）
2. **体检**（设置 → 采集卡）的完整日志输出（驱动信息 + 时钟寄存器每一位）
3. 采到的第一张图（PGM），以及遮住左半边的那张（V2 用）
4. 盖镜头盖采的 2~3 张图（V3 用）
5. 如果有：Windows 上 VisionKit 导出的**这台 16K 相机**的 GenICam XML（`cam_regs.h` 现在用的是 8K 型号的地址）
5½. 16K 宽度实验：改宽度前后两次 `== Card params ==` 全段，以及两张遮半边的图
5¾. **C2 读到的相机 XML 文件 + C3 的 `camera-regs-*.txt`**；第 5 步失败时的 `FailedStage` / `LastHeader` 几行
5⁹. **两种 DMA 模式各自的 `ended` 行、`dma_stats`、`DMAStats` 行；15 kHz 的同样三项**
5⅞. **V1 对测试图的完整输出**（尤其 `bits:` 和 `OR by column %3` 两行）；调亮每一步的 `CameraSet` / `CameraValue` 行和图统计
6. **设置 → 采集卡 → 采集卡 XML「导出」读到的文件**（`D:\SG3000_Captures\card-xml\` 里；`CameraWidth` 的地址在里面，见 I2 第 5 节）
