# I6 · 板子 → 电脑

## 现在（legacy）

- 控制：电脑经 USB 串口（115200）往板上 shell 敲命令（`host/console/transport.py`）
- 图像：板上 gzip → hexdump 文本 → 串口回传，一帧压缩后约 1.7 MB，约 7 分钟
- 连续采集结果：板上程序每行输出 `SGJSON {...}`（`board/transport/tx_jsonl.c`）

## 网口（🟡 tx_tcp / rx_tcp 已实现，本机回环测过，没上板）

TCP，板子主动连电脑（只接受数字 IPv4 地址，板上程序静态链接、不做域名解析），默认端口 8770。每条消息 = 固定 32 字节头 + 负载，小端：

| 偏移 | 类型 | 字段 |
|---|---|---|
| 0 | u32 | 魔数 `"GCAP"` |
| 4 | u16 | 版本 = 1 |
| 6 | u16 | 类型：1 原图块 / 2 候选列表 / 3 状态 |
| 8 | u64 | 消息序号 |
| 16 | u32 | block_id |
| 20 | u32 | 负载字节数 |
| 24 | u32 | 负载 CRC32（IEEE，等于 Python `zlib.crc32`）|
| 28 | u32 | 保留 |

- 类型 1 负载：u32 width、u32 height、再接 width×height 字节 Mono8
- 类型 2 负载：u32 count、u32 flags（bit0 = 板上截断了，候选比发来的多；bit1 = 行坐标 y0、y1 是相对本块首行的**有符号** 32 位，cy 同样相对本块——`--processor pl` 用：颗粒跨块不切开，从前一块开始的 y0 为负），再接 count × 32 字节：x0 y0 x1 y1 area peak（u32，bit1 时 y0 y1 为 i32）、cx cy（f32），逐字段小端写，不直接发结构体内存；bit2 = 后面再跟本块的玻璃范围 100 字节（25 个小端 i32：index rows_used level；det_left、det_right 各 found edge kind inner；left、right 各 state edge inner kind held jumped；roi_x0 roi_x1——字段含义同 `board/processing/sg_glass.h`，板上流式临时结果；电脑端按它给每个候选标 glass = outside / near_edge / inside，只标不删）；其他位为 0，收到未知位要报错
- 类型 3 负载：一行 JSON（不带换行）

序号从 1 开始逐条 +1；接收端发现序号跳、魔数/版本/长度/CRC 不对，就断开这条连接，不跳过坏消息。

电脑端落盘：原图 → `frames/*.pgm`；候选 → `candidates/*.json`，格式 `board-candidates-v0`
（`frame-candidates-v1` 是中控台离线检测专用的，字段对不上板上数据，所以另起一个）；状态 → `status.jsonl`。

## 带宽

满速原图 ≈ 252 MB/s，千兆网 ≈ 110 MB/s：类型 1 只用于调试和抽样。见 D002。
