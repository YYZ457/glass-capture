/* SPDX-License-Identifier: MIT
 *
 * sg_linedet.h —— 逐像素检测（行合并 → 逐列背景 → 3×3 → 相对门限）的 ARM 参考实现。
 * 规则、位宽、输出字格式与 PL 核 fpga/line_detect_v3 逐位一致；用来：
 *   1. 核对 PL（同一批行，两边输出字必须完全相同）；
 *   2. PL 不可用时的退路（慢，约 30 Mpx/s 量级，满速不够）。
 * 电脑上的同一份规则：host/detect/linedet.py。三份必须一起改。
 *
 * 输出字（32 位）：
 *   [31:30]=1 命中：[26:16] 第几拍（8 列一拍），[15:8] 偏亮掩码，[7:0] 偏暗掩码。命中中心在"上一组"。
 *   [31:30]=2 一组结束：[29:0] 这一组里背景正在重新锁定的拍数（这些列本组不报，计入"不可信面积"）。
 */
#ifndef SG_LINEDET_H
#define SG_LINEDET_H
#include <stddef.h>
#include <stdint.h>

#define SG_LD_WIDTH 16384
#define SG_LD_LANES 8
#define SG_LD_BEATS (SG_LD_WIDTH / SG_LD_LANES)
#define SG_LD_DARK 24
#define SG_LD_HOLD 160

struct sg_linedet {
    int bin, k;
    uint32_t seen;                      /* 已处理的组数（饱和在 2^30） */
    uint16_t bg[SG_LD_WIDTH];           /* 背景，12 位、Q4（×16） */
    uint8_t c[SG_LD_WIDTH];             /* 连续"偏离背景"的组数 */
    int16_t d1[SG_LD_WIDTH], d2[SG_LD_WIDTH];   /* 前一组、前两组的暗量 */
    int16_t v[SG_LD_WIDTH];             /* 本组的三行暗量和（临时） */
    uint32_t t[SG_LD_WIDTH];            /* 本组门限（临时） */
    uint8_t ok[SG_LD_WIDTH];            /* 本组该列可信（临时） */
};

/* bin 只能是 1 或 3；k = 门限 × 9 × bin × 256（3 行合并 6.2% → 428；不合并 7.5% → 173）。 */
int sg_linedet_init(struct sg_linedet *d, int bin, int k);
void sg_linedet_reset(struct sg_linedet *d);
/* 处理 groups 组（groups × bin 行，每行 stride 字节、前 16384 列有效）。
 * 输出字最多写 cap 个；返回真实总字数（> cap 说明装不下，调用方必须报错）。 */
size_t sg_linedet_run(struct sg_linedet *d, const uint8_t *rows, size_t stride, int groups, uint32_t *out, size_t cap);
#endif
