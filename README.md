# glass-capture

透明玻璃表面微颗粒线扫检测 · 采集与处理代码。

相机 JAI SW-WS2-CL16K-50M-SDE（凌云光型号 SF6200-CL16K-50M）→ 凌云光 SG3000 采集卡 → ZCU102（ARM Linux）→ 电脑。

厂家资料与核对结论：`docs/vendor/README.md`。

## 这个仓库是什么状态

- **2026-11-14**：`16384 × 2000` 实板采通（单线 Base 3 Tap），相机 GenCP 可读写。
- **2026-11-21**：`dma_fast=1`（1 MiB 缓存 DMA）实板验证通过；`5000 Hz × 20s` 连续短录长图（`16384 × 100000`，50 块零丢块）与中控台存 SD 卡、网页分块看超大 PGM 跑通。
- **2026-11-30**：流式实时对焦（`sg3000-stream --processor focus` + `CameraHeight=200` 自动切回 + `SGFOCUS` 精简输出）已实现并重编 `dist/glass-capture/`，待拷卡上板验证；定制打标玻璃板在途。
- **详细现状、当前分支和下一步看 `docs/NEXT_STEPS.md`；给 AI 助手的规则看 `CLAUDE.md` / `GEMINI.md`。**

**要上板：看 `docs/BRINGUP.md`。** 板上程序已编译好放在 `dist/glass-capture/`，拷到 SD 卡根目录覆盖 `glass-capture/` 即可；中控台 设置 → 诊断 →「一键上板测试」一次跑完 M1 待测项。

## 从哪读起

1. `docs/OVERVIEW.md`：全景图，哪些是黑箱、哪些还要攻关（先读这个）
1. `ARCHITECTURE.md`：全链路、依赖方向、每个文件的职责和状态、填写顺序
2. `docs/interfaces/`：层与层之间的约定。**写代码前先改这里，代码跟着约定走**
3. `include/sg3000_regs.h`：所有寄存器地址，每条标着是厂家给的、观察出来的还是猜的
4. `docs/decisions/`：为什么这样做

## 每个骨架文件的头部写着

- **职责**：只做什么
- **依赖 / 被谁用**
- **迁移来源**：legacy 里第几行到第几行
- **怎么验证**：做完怎么证明它是对的

## 常用命令

```
python host/console/launch.py                        # 启动中控台（Windows）
make -C board check                                  # 电脑上检查所有接口能编译
make -C board test                                   # 假卡测试 + 单元测试
python tools/make_sd_bundle.py                       # 交叉编译并生成 dist/glass-capture（需要 aarch64-linux-gnu-gcc）
board/driver/module.sh                               # 构建驱动（需要对应内核源码）
python -m pytest host/tests -q                       # 中控台测试
```

`host/tests` 里离线检测演示（defects / frames）的测试需要原始 zip 包里的 `sample_output_16k/` 和预编译 DLL，仓库里没有，会报错；其余应全部通过。

## 不在这里的东西

CAD、清洗箱、物料清单、实机日志、采集到的图像、HLS 生成的 IP 和预编译二进制。
原始完整包：`玻璃检测_FPGA模块包_20261024.zip`。
