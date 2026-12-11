# CLAUDE.md —— 给 Claude Code 及所有 AI 助手的项目规则与本地交接

玻璃微颗粒线扫检测：相机 JAI SW-WS2-CL16K-50M-SDE（SF6200-CL16K）→ SG3000 采集卡（PCIe）→ ZCU102（aarch64 Linux 5.15.19-xilinx-v2022.1）→ 电脑。

负责人是工科学生，C 基础一般：**解释要简短，用中文；改动要小、可验证。**
**协作提醒**：负责人希望理解直接影响实拍与检测效果的核心架构/算法原理，保持课题主体性——做改动前先说清原理与取舍，不要把负责人变成纯测试员。

---

## 先读（按顺序）

0. `docs/NEXT_STEPS.md` —— **最新现状（2026-12-01）、未上板的新改动、下一步任务与分支协作规则**
1. `docs/OVERVIEW.md` —— 哪些已成黑箱、哪些是当前真正的攻关点
2. `ARCHITECTURE.md` —— 全链路、依赖方向、每个文件的职责和实机验证状态
3. `docs/BRINGUP.md` —— 上板操作步骤与中控台使用说明
4. `docs/design/detection_plan.md` —— 检测方案（30 µm 颗粒、1 mm 玻璃、明/暗场、算力与里程碑）
5. `docs/references/READING_GUIDE.md` —— 本地整理好的 10 篇 KLA/日立/Lasertec 专利与 5 篇光学/检测论文导读
6. `docs/decisions/` —— 已定架构决策，不要推翻：D001 FPGA 不进数据通路；D002 原图出不了板子，只发候选；D003 不给二进制打补丁

---

## 硬规则（与 `GEMINI.md` 完全一致）

- **不要猜寄存器，不要试写寄存器。** 所有地址在 `include/sg3000_regs.h`，每条标了可信度。驱动 `cam_serial=1` 默认关闭，不要改成默认打开。驱动和邮箱各有写白名单，不要放宽。
- **绝不向相机写 `UserSetSave`（`0x01600318`）或 `FFCUserSetSave`（`0x01102d08`）**，所有运行时参数断电自动恢复。
- **不要修改二进制文件**（D003）。改了板上 C 代码就重新交叉编译并打包：`python tools/make_sd_bundle.py`。
- **不要静默丢数据。** 队列满、候选截断、块号跳变都必须明确报错或打标志。
- **错误约定**：成功返回 `0`，失败返回负 `errno`（见 `include/sg_err.h`）。
- **板上程序既有输出文字不要破坏**：`host/console/transport.py` 和 `telemetry.py` 用正则解析 `DDRInitialStatus=`、`Saved complete Mono8 frame:`、`SGJSON {...}`、`SGFOCUS {...}`、`SAVED_PGM`、`SAVED_LAST` 等。
- **串口命令必须是纯 ASCII**（`transport.py` 发给板子的 shell 命令不能含中文，单行 ≤ 1000 字节）。
- **`legacy/` 只读**，仅作迁移参照。
- **卡参数写白名单**在 `sg_mbx_write_allowed()`（`board/capture/sg_mailbox.c`）与中控台 `CARD_SET_RANGES`（`host/console/transport.py`）两处必须一致；`DeviceReboot`、`ManualFPGAReload` 永不加入。
- **卡邮箱两种读**：寄存器用 `sg_mbx_read`（严格检查）；卡存储（URL / XML）用 `sg_mbx_read_block`。
- **驱动白名单改动**必须跑 `driver_whitelist_test`。
- **检测算法 C 和 Python 两份必须一致**：`board/processing/sg_candidates.c` ↔ `host/detect/candidates.py`。
- **板上程序静态链接**，不依赖动态库或域名解析。

---

## 本机环境与验证命令（Windows）

- 本仓库根路径：`C:\Users\YANYZ\Desktop\glass-capture\glass-capture`
- 本机安装有 Xilinx Vitis 2022.1 的 ARM64 交叉编译器（可用于交叉编译板上静态程序与语法检查）：
  - `D:\Xilinx\Vitis\2022.1\gnu\aarch64\nt\aarch64-linux\bin\aarch64-linux-gnu-gcc.exe`
  - `D:\Xilinx\Vitis\2022.1\gnu\aarch64\nt\aarch64-linux\bin\aarch64-linux-gnu-strip.exe`
- 本机无宿主 x86 `gcc`（且 WSL 服务未启用），因此 `host/tests/test_board_sim.py` 会自动 skip，Linux 下需补跑 `make -C board test`。
- 改完必跑的本机检查：
  ```powershell
  node --check host/console/web/app.js
  python -m pytest -q host/tests/test_console.py host/tests/test_candidates_ref.py host/tests/test_audit_transport.py
  ```
- `host/tests` 里 `defects` / `frames` / `offline_frames` 需要仓库外的 `sample_output_16k/` 与 DLL，缺失属已知情况；`test_detect_study.py` 在 Windows 下运行建议设 `PYTHONIOENCODING=utf-8`。
- 改了板上 C 代码：用上述 ARM64 GCC 做全量 `-std=c11 -O2 -Wall -Wextra -Werror -D_GNU_SOURCE -fsyntax-only` 检查并重新编译更新 `dist/glass-capture/`，同时更新 `ARCHITECTURE.md` 状态列。
