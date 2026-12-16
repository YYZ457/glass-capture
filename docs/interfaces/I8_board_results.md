# I8 · 板上整片扫描结果与请求接口

整片扫描默认**原图留在板上**（GB 级，网口和 SD 卡都来不及整张搬），板上一边录一边用 PL 检测；
电脑（以后是板载触控屏）只拿检测结果，要看哪块原图再按区域请求。本页是这个接口的约定，
板上实现在 `board/processing/sg_scanres.c`（结果文件）和 `board/transport/sg_scanserve.c` + `board/apps/sg_scan_main.c`（请求接口），
电脑端在 `host/console/transport.py`（`_scan_results` / `_scan_region` / `board_roi_png`）和 `host/console/scan.py`。

状态：🟡 电脑上测通（同一份 C 代码用 MinGW 编，`host/tests/test_scan_board_c.py`：结果文件不丢颗粒、玻璃分类和 Python 参考版逐颗相同、
预览 / 区域 / 小图像素逐个对上、中控台经 HTTP 取结果和框选存原图端到端）；**未上板**。

## 1. 板上文件（内存盘 `/tmp/sg3000-scan/`）

一次扫描名 `glass-YYYYmmdd-HHMMSS`（同一秒第二片加 `-2`），由中控台起名：

| 文件 | 谁写 | 内容 |
|---|---|---|
| `NAME.pgm` | `sg3000-stream --save-pgm` | 整片原图，P5 Mono8，头固定 27 字节 `"P5\n%6u %12u\n255\n"` |
| `NAME-particles.bin` | `sg3000-stream --processor pl --results /tmp/sg3000-scan/NAME` | 颗粒表（下面第 2 节）|
| `NAME-summary.json` | 同上 | 汇总（第 3 节）|

三个文件同进同退：长图因丢块 / 队列满 / 出错没发布时，结果也不发布（只留 `.tmp` 再被删）。写到一半的都是 `*.tmp`，接口不列出。

## 2. 颗粒表 `SGPART01`（小端）

文件头 64 字节：

| 偏移 | 类型 | 字段 |
|---|---|---|
| 0 | char[8] | `"SGPART01"` |
| 8 | u32 | 头长 = 64 |
| 12 | u32 | 每条长 = 48 |
| 16 | u64 | 颗粒数 N |
| 24 | u32 | 图宽（16384）|
| 28 | u32 | PL 行合并 bin（3 或 1）|
| 32 | u32 | flags：bit0 有块的颗粒超过上限被截断（结果不完整）；bit1 glass 字段是整片收尾后的判断；bit2 有玻璃范围 |
| 36 | i32 | "靠边"的距离：200 列（≈ 1 mm）|
| 40 | u64 | 总行数 |
| 48 | u32 | 块数 |
| 52 | 12 字节 | 保留，0 |

然后 N 条，每条 48 字节：

| 偏移 | 类型 | 字段 |
|---|---|---|
| 0 | u32 ×4 | x0, x1, y0, y1：外接框，半开区间；y 是整片 PGM 的行号 |
| 16 | f32 ×2 | cx, cy：命中像素质心 |
| 24 | u32 | area：命中像素数 × bin（原图像素）|
| 28 | f32 | peak：最大暗量（偏亮颗粒为最大亮量），灰度 |
| 32 | f32 | blocked_px：等效不透光面积（像素 × 行）；等效直径 d = 2·√(blocked_px · µm/像素 · µm/行 / π) |
| 36 | f32 | background：颗粒处背景灰度 |
| 40 | u8 | polarity：1 偏暗，2 偏亮 |
| 41 | u8 | glass：0 板外，1 靠边，2 板内，255 没有玻璃范围 |
| 42 | u16 | flags：bit0 = 录制终点时还开着、收尾才结束的颗粒（可能被终点切断）|
| 44 | u32 | block：在第几块结束 |

玻璃分类：录完后先对整片所有块做 `sg_glass_finalize`（按整片决定左右各有没有边），每颗再按**质心所在块**的收尾 ROI 判断（`sg_glass_classify`），
和 `host/detect/glass_roi.py` 的 `finalize` + `classify` 一致。只标不删。

## 3. 汇总 `NAME-summary.json`

```text
{"schema":"sg-scan-summary-1","particles_file":"NAME-particles.bin","header_bytes":64,"record_bytes":48,
 "width":16384,"rows":..,"blocks":..,"bin":3,
 "particles":..,"dark":..,"bright":..,"inside":..,"near_edge":..,"outside":..,"unknown":0,"tail_particles":..,
 "near_columns":200,"glass_final":true,"truncated_blocks":0,"truncated_list":[],
 "glass_fields":["row0","row1","roi_x0","roi_x1","left_state","left_edge","right_state","right_edge","level"],
 "glass":[[row0,row1,roi_x0,roi_x1,左状态,左边列,右状态,右边列,玻璃灰度], ...],
 "pgm":"NAME.pgm","elapsed_ms":..,"limit_reached":false,"queue_peak":..,"pl_process_ms_avg":..,"pl_process_ms_max":..}
```

`sg3000-stream` 结束时还在串口打印一行 `SGSCAN {"event":"summary",...}`（计数部分），录制中每秒一行
`SGSCAN {"event":"progress","rows":..,"blocks":..,"particles":..,"dark":..,"bright":..,"truncated_blocks":..}`——没有网线时中控台也能看到数。

## 4. 请求接口（`sg3000-scan serve`，HTTP/1.0，端口 8772）

只读、只有 GET、一次处理一个请求；开机自启脚本在后台启动它，中控台发现没在跑也会经串口起一个。
没网线时同样的请求可以在板上 shell 里跑：`sg3000-scan request --dir /tmp/sg3000-scan "GET /api/v1/scans"`（把整个 HTTP 响应写到标准输出）。

| 请求 | 回复 |
|---|---|
| `GET /api/v1/ping` | `{"ok":true,"server":"sg3000-scan 0.1","api":1}` |
| `GET /api/v1/scans` | `{"scans":[{"name","width","height","bytes","particles"(没有结果为 -1),"summary"}]}`，只列完整的 PGM |
| `GET /api/v1/scans/NAME/summary` | 第 3 节的 JSON |
| `GET /api/v1/scans/NAME/particles` | 第 2 节的文件，原样 |
| `GET /api/v1/scans/NAME/preview?kind=min\|mean\|max&factor=16&fmt=pgm\|bmp` | 长宽各缩 factor 倍（2–64，默认 16）的预览：每 factor×factor 取最暗 / 平均（四舍五入）/ 最亮；最后不足 factor 行的一组按实际行数算，右边不足 factor 列的丢掉。第一次请求这一片时整片读一遍（3 GB 约几秒，ARM 上 factor=16 用 NEON），三种一起算好缓存 |
| `GET /api/v1/scans/NAME/roi?x=&y=&w=&h=&step=1&kind=mean&fmt=pgm\|bmp` | 区域 [x, x+w) × [y, y+h) 原图；超出图的部分裁掉；step > 1 时每 step×step 按 kind 池化缩小（框选大区域时用）；输出最多 64 MiB，更大的分条请求 |
| `GET /api/v1/scans/NAME/crops?ids=3,17,42&size=64` | 多颗缺陷的原分辨率小图：以质心为中心 size×size（8–512），推进图内；二进制 `"SGCROP01"` + u32 个数 + u32 0，然后每颗 u32 id, x0, y0, w, h + w×h 像素 |
| `GET /api/v1/scans/NAME/crop?id=3&size=64&fmt=bmp\|pgm` | 一颗的小图，默认 BMP（浏览器 / 触控屏直接显示）|

出错一律回 JSON `{"error":"..."}`：400 参数不对（含扫描名不合法），404 没有这片 / 这颗，405 不是 GET，413 太大，500 读文件失败。
图像格式：PGM（`image/x-portable-graymap`）或 8 位灰度 BMP（`image/bmp`，自上而下）；板上不带 zlib，所以不出 PNG，电脑端自己转。

## 5. 电脑端存什么（`D:/SG3000_Captures/scans/`）

录完自动取回（几秒）：`NAME.result.json`（汇总 + 录制参数 + 小图索引）、`NAME-particles.bin`（原样）、`NAME-p16-{min,mean,max}.png`、
`NAME-crops.bin`（板内 / 靠边优先、挡光面积从大到小前 600 颗的 64×64 小图）。原图不传，除非手动「整张传电脑」或框选「存原图」
（存成 `NAME-xX-yY-WxH.pgm`）。

## 6. 以后

- 触控屏：同一个接口，`127.0.0.1:8772`。还缺"控制"一侧（开始 / 停止扫描、相机参数），现在还走串口命令，下一步要么在 `sg3000-scan` 里加 POST，
  要么单独一个控制进程；那时再定权限（现在只读，所以不设认证）。
- 颗粒记录要加字段时换魔数（`SGPART02`）、改记录长度；现在两边（C 的 `sg_scanres_parse_header`、Python 的 `scan.parse_particles`）都只认 `SGPART01` / 48 字节，认不出就报错，不猜。
