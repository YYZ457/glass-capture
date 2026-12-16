# glass-capture

透明玻璃表面微颗粒线扫检测：采集、板上检测、中控台。

```text
相机 JAI SW-WS2-CL16K（16384 像素/行）
  │ Camera Link（单线 Base 3 Tap）
SG3000 采集卡
  │ PCIe
ZCU102（ARM Linux）── 逐像素检测在 PL，连颗粒 / 玻璃范围 / 标定在 ARM      board/、fpga/
  │ 串口发命令，网口取结果（I6、I8）
电脑中控台（浏览器页面）                                                  host/
```

验收目标：1 mm 玻璃上 ≥ 30 µm 的颗粒检得出、检得准。方向：以后去掉电脑，中控台搬到板载触控屏。

## 文档

| 想知道 | 看 |
|---|---|
| 现在做到哪、下一步做什么 | [docs/NEXT_STEPS.md](docs/NEXT_STEPS.md) |
| 怎么上板、中控台怎么用、出错查什么 | [docs/BRINGUP.md](docs/BRINGUP.md) |
| 每个文件管什么、验证到什么程度 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 实测数据、踩过的坑 | [docs/FIELD_NOTES.md](docs/FIELD_NOTES.md) |
| 层与层之间的约定（寄存器、驱动、网口、板上结果）| [docs/interfaces/](docs/interfaces/) |
| 为什么这样做 | [docs/decisions/](docs/decisions/) |
| 检测、标定、玻璃范围的方案 | [docs/design/](docs/design/) |
| 厂家资料和核对结论 | [docs/vendor/README.md](docs/vendor/README.md) |
| 给 AI 助手的规则 | [CLAUDE.md](CLAUDE.md) |

同一件事只在一处写：现状只写进 NEXT_STEPS，文件状态只写进 ARCHITECTURE，实测数只写进 FIELD_NOTES，其他地方放链接。

## 常用命令

```powershell
python host/console/launch.py        # 启动中控台
```
```powershell
python tools/make_sd_bundle.py       # 交叉编译板上程序，生成 dist/glass-capture（make 和 ARM64 gcc 要在 PATH 里，见 CLAUDE.md）
```
```powershell
python -X utf8 -m pytest -q host/tests   # defects / frames 几组要仓库外的样例数据，没有会报错
```

Linux 上另有 `make -C board check`（接口能编译）、`make -C board test`（假卡 + 单元测试）。

## 不在仓库里

CAD、采集到的图像、SD 卡启动文件（见 `platform/`）、HLS / Vivado 工程输出、PL 比特流（约 26 MB，打包时从构建目录取）。
