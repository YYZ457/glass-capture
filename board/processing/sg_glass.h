/* SPDX-License-Identifier: MIT
 *
 * sg_glass.h —— 玻璃范围（ROI）：哪些列是玻璃。不碰缺陷检测本身，只在检测之后用来
 * 把颗粒分成"玻璃外 / 靠边 / 玻璃内"，并给出以玻璃边为原点的横坐标。
 *
 * 电脑参考版 host/detect/glass_roi.py，逐位一致（全整数运算）；判据和参数含义见那个文件的说明。
 *
 * 用法：
 *   每块（例如 2000 行）里隔几行调一次 sg_glass_add_row()（例如每 8 行一行，A53 上可忽略），
 *   块结束调 sg_glass_end_block() 得到这块的结果（流式，临时）。
 *   一片玻璃结束后，对这片所有块调 sg_glass_finalize()（原地改），再用 sg_glass_classify()
 *   给颗粒做最终判断。测试玻璃上贴边的图案能连续几块像边，所以最终判断以收尾结果为准。
 */
#ifndef SG_GLASS_H
#define SG_GLASS_H
#include <stddef.h>
#include <stdint.h>

enum { SG_GLASS_SEARCH = 0, SG_GLASS_PRESENT = 1 };
/* 边的类型：亮线；台阶且玻璃外比玻璃内亮；台阶且玻璃外更暗 */
enum { SG_GLASS_KIND_NONE = 0, SG_GLASS_KIND_GLINT = 1, SG_GLASS_KIND_STEP_BRIGHT = 2, SG_GLASS_KIND_STEP_DARK = 3 };
enum { SG_GLASS_OUTSIDE = 0, SG_GLASS_NEAR_EDGE = 1, SG_GLASS_INSIDE = 2 };

struct sg_glass_params {
    int32_t sat, dark_pct, tol_pct, step_pct, flat_pct;
    int32_t gap, win, win_min, glint_max, glint_reach, band_pct, clear, margin;
    int32_t level_jump_pct, confirm, radius, lost, present_pct;
};

/* 这块单独检测到的边（没找到 found = 0） */
struct sg_glass_det {
    int32_t found, edge, kind, inner;
};

/* 跟踪后的一侧 */
struct sg_glass_side {
    int32_t state;              /* SG_GLASS_SEARCH / SG_GLASS_PRESENT */
    int32_t edge;               /* 玻璃物理边所在列；没有为 -1 */
    int32_t inner;              /* ROI 边界：左侧为 x0（含），右侧为 x1（不含）；没有为 -1 */
    int32_t kind;               /* SG_GLASS_KIND_* */
    int32_t held;               /* 这块沿用上次值 */
    int32_t jumped;             /* 这块换到了新位置（两片玻璃接缝等） */
};

struct sg_glass_block {
    uint32_t index;
    uint64_t row0, row1;        /* 这块覆盖的行，半开 */
    uint32_t rows_used;         /* 实际参与统计的行数 */
    uint32_t level;             /* 玻璃参考灰度（0–255） */
    struct sg_glass_det det_left, det_right;
    struct sg_glass_side left, right;
    int32_t roi_x0, roi_x1;     /* 玻璃 ROI，半开；某侧没边就到图像边 */
};

struct sg_glass;

void sg_glass_default_params(struct sg_glass_params *p);
/* params 为 NULL 用默认值。width >= 4 × win。成功返回 0，否则负 errno。 */
int sg_glass_open(struct sg_glass **out, uint32_t width, const struct sg_glass_params *params);
void sg_glass_close(struct sg_glass *s);
/* 新的一片玻璃 / 新的一段流：清空跟踪状态。 */
void sg_glass_reset(struct sg_glass *s);
/* 往当前块里加一行（width 个 Mono8 像素）。 */
void sg_glass_add_row(struct sg_glass *s, const uint8_t *row);
/* 结束当前块：分析、跟踪、写 out。块里一行都没有返回 -EINVAL。 */
int sg_glass_end_block(struct sg_glass *s, uint64_t row0, uint64_t row1, struct sg_glass_block *out);
/* 一片玻璃结束：按整片决定每侧有没有边，原地改 blocks 的 left / right / roi。返回 0 或 -EINVAL。 */
int sg_glass_finalize(const struct sg_glass_params *params, uint32_t width, struct sg_glass_block *blocks, size_t n);
/* 颗粒质心列 cx → SG_GLASS_OUTSIDE / NEAR_EDGE（ROI 内、离有边一侧的边界 < near 列）/ INSIDE。 */
int sg_glass_classify(const struct sg_glass_block *b, double cx, int32_t near);
/* 以玻璃左边（没有左边就用右边，结果为负）为原点的横向位置 µm；两侧都没边返回 -1 且不写 *out_um。 */
int sg_glass_x_um(const struct sg_glass_block *b, double cx, double um_per_px, double *out_um);
#endif
