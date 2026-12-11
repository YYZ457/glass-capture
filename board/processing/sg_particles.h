/* SPDX-License-Identifier: MIT
 *
 * sg_particles.h —— PL（或 sg_linedet）输出字 → 颗粒。ARM 上做，只处理命中，量很小。
 *
 *   1. 每组的命中像素按列连成"段"（同极性、列相邻）；
 *   2. 段和上一组的段 8 邻接就连起来（并查集），跨调用、跨块不断开——颗粒不会被块边界切成两半；
 *   3. 某个颗粒在新的一组里没有段了，它就结束了，交给调用者；
 *   4. 量：外接框、命中像素数、质心、最暗处比背景暗多少（peak），
 *      以及挡光面积法的等效不透光面积 blocked_px = Σ max(0, 背景 − 像素) / (背景 − 24) × bin。
 *      背景取段两侧 2–4 列外的中位数；像素是该组 bin 行的平均。等效直径 d = 2·√(blocked_px·px_um·row_um/π)。
 *
 * 坐标：列是原图列；行是"流的第几行"（从 reset 时给的 row0 起算，原图行单位）。
 * 命中字的组号约定见 sg_linedet.h：第 j 组输出的命中，中心在第 j−1 组。
 */
#ifndef SG_PARTICLES_H
#define SG_PARTICLES_H
#include <stddef.h>
#include <stdint.h>

struct sg_particle {
    uint32_t x0, x1;            /* 列，半开区间 */
    uint64_t y0, y1;            /* 行，半开区间（流的行号） */
    uint32_t pixels;            /* 命中像素数（组单位：一组算一个像素高） */
    uint32_t polarity;          /* 1 偏暗，2 偏亮 */
    double cx, cy;              /* 命中像素的质心（列、行） */
    float peak;                 /* 最大暗量（偏亮时为最大亮量），灰度 */
    float blocked_px;           /* 等效不透光面积，原图像素 × 行 */
    float background;           /* 颗粒处背景灰度（各段背景的平均） */
};

/* 取第 group 组（绝对组号）的 bin 行像素；拿不到返回 NULL（那就只给位置、不量暗量）。 */
typedef const uint8_t *(*sg_group_rows_fn)(void *ctx, uint64_t group, size_t *stride);

struct sg_particles;

int sg_particles_open(struct sg_particles **out, int bin, uint32_t max_open);
void sg_particles_close(struct sg_particles *s);
/* 新的一段流（或断流后）：已开着的颗粒全部结束；以后的组从 0 数，第 0 组从流的 row0 行开始。 */
void sg_particles_reset(struct sg_particles *s, uint64_t row0);
/* 喂一次调用的输出字；first_group 是这次调用的第一组的绝对组号。结束的颗粒写进 done（最多 cap 个），
 * *ndone 为真实个数（> cap 说明装不下，多的没写进去）。返回 0 或负 errno（-ENOSPC：同时开着的颗粒太多）。 */
int sg_particles_feed(struct sg_particles *s, const uint32_t *words, size_t n, uint64_t first_group,
                      sg_group_rows_fn rows, void *ctx, struct sg_particle *done, uint32_t cap, uint32_t *ndone);
/* 收尾：把还开着的颗粒全部结束（流结束时调用）。 */
int sg_particles_flush(struct sg_particles *s, struct sg_particle *done, uint32_t cap, uint32_t *ndone);
#endif
