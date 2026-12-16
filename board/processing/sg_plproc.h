/* SPDX-License-Identifier: MIT
 *
 * sg_plproc.h —— 连续采集流水线的"PL 检测"处理器（sg3000-stream --processor pl）。
 *
 * 每块：像素拷进 PL 缓冲区 → PL 逐像素检测（sg_fpga）→ 命中字 → 颗粒（sg_particles，跨块不断开）
 *       → 本块结束的颗粒变成候选（struct sg_candidate），由网口出口照常发出。
 * 行合并跨块：块的行数不是 bin 的整数倍时，多出来的行留到下一块一起算（carry），状态不断。
 * 断流（块号跳变）时：开着的颗粒全部结束，PL 背景重新锁定。
 *
 * 候选坐标：列同原图；行是"相对本块第一行"的有符号 32 位整数——颗粒可能从前几块就开始了，所以 y0 可以为负。
 * 网口消息 flags 第 1 位置 1 表示这种格式（见 docs/interfaces/I6_board_host.md）。
 * area = 命中像素数 × bin（原图像素单位）；peak = 最大暗量（灰度）。
 */
#ifndef SG_PLPROC_H
#define SG_PLPROC_H
#include <stdint.h>
#include "sg_candidates.h"
#include "sg_processing.h"
#include "sg_glass.h"
#include "sg_particles.h"

#define SG_PLPROC_ALGORITHM 3
#define SG_CAND_FLAG_TRUNCATED 1u
#define SG_CAND_FLAG_SIGNED_ROWS 2u
#define SG_CAND_FLAG_GLASS 4u        /* 候选后面跟本块的玻璃范围（sg_glass，流式临时结果），见 I6 */

struct sg_plproc_params {
    int bin, k;                     /* 1 或 3；k 见 sg_linedet.h */
    uint32_t max_candidates;        /* 每块最多发出的颗粒数；多了截断并打标志 */
    uint64_t max_frame_bytes;
    int glass_roi;                  /* 1：每块顺带算玻璃范围（每 8 行取 1 行，sg_glass），随候选发给电脑；不影响检测本身 */
};

/* 每块耗时（毫秒）：拷进 PL 缓冲、PL 运行、整个 process（含连颗粒、统计）。 */
struct sg_plproc_stats {
    uint64_t blocks, words, particles;
    double copy_ms, pl_ms, out_ms, feed_ms, glass_ms, total_ms, max_ms;   /* 拷入 PL、干等 PL（分段流水后只剩没藏住的部分）、取回命中字、连颗粒、整块 */
};

int sg_plproc_open(struct sg_processor *p, const struct sg_plproc_params *params, char *err, size_t errlen);
int sg_plproc_stats(const struct sg_processor *p, struct sg_plproc_stats *out);
int sg_plproc_is(const struct sg_processor *p);
/* 最近一块结束的颗粒；flags 见上面两个位。 */
int sg_plproc_last(const struct sg_processor *p, const struct sg_candidate **c, uint32_t *count, uint32_t *flags);
/* 最近一块结束的颗粒，完整字段（坐标是流的绝对行号，= 整片扫描 PGM 的行号）；和 sg_plproc_last 一一对应、同样截断。 */
int sg_plproc_last_particles(const struct sg_processor *p, const struct sg_particle **q, uint32_t *count, uint32_t *flags);
/* 流结束时调用（sg_pipeline_run 返回之后、和 process 不同时）：把还开着的颗粒全部结束，
 * 之后 sg_plproc_last / sg_plproc_last_particles 取到的就是这些"收尾"颗粒（不再有玻璃范围）。 */
int sg_plproc_flush(struct sg_processor *p);
/* 最近一块的玻璃范围（流式临时结果）；没开 glass_roi 或这块没算出来返回 -ENODATA。 */
int sg_plproc_glass(const struct sg_processor *p, const struct sg_glass_block **b);
#endif
