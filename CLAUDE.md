# 给 AI 助手的项目规则

玻璃微颗粒线扫检测：相机 JAI SW-WS2-CL16K → SG3000 采集卡（PCIe）→ ZCU102（aarch64 Linux 5.15.19-xilinx-v2022.1）→ 电脑。

负责人是工科学生，C 基础一般：**解释要简短，用中文；改动要小、可验证。**
负责人希望理解直接影响实拍与检测效果的核心原理，保持课题主体性：改动前先说清原理与取舍，不要把负责人变成纯测试员。

## 先读

1. `README.md`：全景和文档目录
2. `docs/NEXT_STEPS.md`：现状、回实验室先做什么、待办、协作
3. `ARCHITECTURE.md`：每个文件的职责和验证状态
4. 按需：`docs/FIELD_NOTES.md`（实测数和坑）、`docs/BRINGUP.md`（操作）、`docs/interfaces/`（约定）、`docs/design/`（方案）、`docs/references/READING_GUIDE.md`（专利和论文导读）

`docs/decisions/` 里已定的不要推翻：原图出不了板子，在板上检测（D002）；不给二进制打补丁（D003）；逐像素检测放 PL、候选处理放 ARM（D004，取代 D001 第 1、2 条）。

## 硬规则

- **不要猜寄存器，不要试写寄存器。** 所有地址在 `include/sg3000_regs.h`，每条标了可信度；新的逆向结论记到 `docs/vendor/reverse_engineering_*.md`，写明反汇编地址。驱动和邮箱各有写白名单，不要放宽。
- **驱动参数 `cam_serial` 的默认值是关，不要改成默认开。** 中控台和开机自启在 insmod 时显式写 `cam_serial=1 dma_fast=1`。
- **绝不向相机写 `UserSetSave`（`0x01600318`）或 `FFCUserSetSave`（`0x01102d08`）**，所有运行时参数断电自动恢复。
- **不要修改二进制文件**（D003）。改了板上 C 代码就重新编译打包：`python tools/make_sd_bundle.py`。
- **不要替换板上的 `BOOT.BIN`。** PL 在 Linux 下在线加载。
- **不要静默丢数据。** 队列满、候选截断、块号跳变都必须明确报错或打标志。
- **错误约定**：成功返回 `0`，失败返回负 `errno`（见 `include/sg_err.h`）。
- **板上程序既有输出文字不要改**：`transport.py` 和 `telemetry.py` 用正则解析 `DDRInitialStatus=`、`Saved complete Mono8 frame:`、`SGJSON {...}`、`SGSCAN {...}`、`SGPL {...}`、`SGFOCUS {...}`、`SAVED_PGM`、`SAVED_LAST` 等。
- **串口命令必须是纯 ASCII**，单行 ≤ 1000 字节（含 `setsid` 包装）。
- **`legacy/` 只读**，仅作迁移参照。
- **卡参数写白名单**在 `sg_mbx_write_allowed()`（`board/capture/sg_mailbox.c`）与 `CARD_SET_RANGES`（`host/console/transport.py`）两处必须一致。加新参数前先在 `docs/vendor/card_xml/` 查值域，只加需要的那一个；`DeviceReboot`、`ManualFPGAReload` 永不加入。
- **卡邮箱两种读**：寄存器用 `sg_mbx_read`（严格检查）；卡存储（URL / XML）用 `sg_mbx_read_block`。不要把严格检查放宽到寄存器读上。
- **驱动白名单改动**必须跑 `driver_whitelist_test`（`make -C board test`）。
- **C 和 Python 两份算法必须一致**，改一边就改另一边：`sg_candidates.c` ↔ `candidates.py`、`sg_linedet.c` ↔ `linedet.py`、`sg_glass.c` ↔ `glass_roi.py`、`sg_calib.c` ↔ `calib.py`。
- **板上程序静态链接**，不依赖动态库或域名解析。

## 文档怎么维护

- 一件事只在一处写，别处放链接：现状和待办 → NEXT_STEPS；文件职责和状态 → ARCHITECTURE；实测数和坑 → FIELD_NOTES；操作步骤 → BRINGUP；接口 → `docs/interfaces/`。
- **改写，不追加。** 做完的从待办里删掉，过时的直接换成现在的说法；过程和旧版本在 git 历史里，不留在文档里。
- 没上板的明确写"未上板"，实测数带日期。

## 改完必跑（Windows）

```powershell
node --check host/console/web/app.js; node --check host/console/web/scan.js
```
```powershell
python -X utf8 -m pytest -q host/tests/test_console.py host/tests/test_candidates_ref.py host/tests/test_audit_transport.py host/tests/test_scan.py host/tests/test_net_live.py host/tests/test_scan_board_c.py host/tests/test_plproc_c.py
```

改了板上 C 代码，另外：
- 用 ARM64 gcc（`D:\Xilinx\Vitis\2022.1\gnu\aarch64\nt\aarch64-linux\bin\`）对全部源文件做 `-std=c11 -O2 -Wall -Wextra -Werror -D_GNU_SOURCE -fsyntax-only` 检查；
- 重新打包 `dist/`：把上面的目录和 `D:\Xilinx\Vitis\2022.1\gnuwin\bin`（make）加进 PATH 再跑 `tools/make_sd_bundle.py`；
- 更新 `ARCHITECTURE.md` 的状态。

已知情况：
- `defects` / `frames` / `offline_frames` 几组测试要仓库外的 `sample_output_16k/` 和 DLL，没有会报错。
- `test_board_sim.py` 和 `make -C board test` 只能在 Linux 上跑（本机没有 WSL）。本机用 Vitis HLS 自带的 MinGW gcc 编板上 C 来测，没有它对应的测试会跳过。
