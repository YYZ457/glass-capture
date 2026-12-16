/* SPDX-License-Identifier: MIT
 *
 * sg_scanres.h —— 整片扫描的检测结果文件（板上写，板上 / 电脑 / 以后的触控屏读）。
 *
 * 边录边检（sg3000-stream --processor pl --save-pgm X.pgm --results X）时，每块结束的颗粒追加进
 *   X-particles.bin    定长记录，格式见 docs/interfaces/I8_board_results.md（64 字节头 + 每颗 48 字节，小端）
 * 流结束后（close）：
 *   1. 整片玻璃范围收尾（sg_glass_finalize：按整片决定左右各有没有边），
 *   2. 每颗按它质心所在块的收尾 ROI 标 板外 / 靠边 / 板内（sg_glass_classify，只标，不删），
 *   3. 回写文件头（颗粒数、标志），写 X-summary.json（计数、每块玻璃范围），
 *   4. 原子改名发布（.tmp → 正式名）；commit = 0 时删掉临时文件，什么都不留。
 * 不静默丢数据：某块颗粒超过上限被截断时，文件头 flags bit0 置 1，summary 里列出是哪几块。
 */
#ifndef SG_SCANRES_H
#define SG_SCANRES_H
#include <stddef.h>
#include <stdint.h>
#include "sg_particles.h"
#include "sg_glass.h"

#define SG_SCANRES_MAGIC "SGPART01"
#define SG_SCANRES_HEADER_BYTES 64u
#define SG_SCANRES_RECORD_BYTES 48u
#define SG_SCANRES_NEAR_COLUMNS 200    /* 离有边一侧的 ROI 边界不到这么多列（≈1 mm）算"靠边"，和 rx_tcp.GLASS_NEAR_COLUMNS 一致 */

/* 文件头 flags */
#define SG_SCANRES_F_TRUNCATED 1u      /* 有块的颗粒超过上限被截断（结果不完整） */
#define SG_SCANRES_F_GLASS_FINAL 2u    /* glass 字段是整片收尾后的判断 */
#define SG_SCANRES_F_GLASS 4u          /* 有玻璃范围（没开 glass_roi 时 glass 字段全是 255） */
/* 记录 flags */
#define SG_SCANRES_R_TAIL 1u           /* 流结束时还开着、收尾结束的颗粒（可能被录制终点切断） */

enum { SG_SCANRES_GLASS_UNKNOWN = 255 };

struct sg_scanres_counts {
    uint64_t total, dark, bright;
    uint64_t inside, near_edge, outside, unknown;   /* close 之后才有；之前全算 unknown */
    uint64_t rows;
    uint32_t blocks, truncated_blocks;
    int glass_final;
};

struct sg_scanres;

/* prefix：结果文件前缀（如 /tmp/sg3000-scan/glass-20261216-101500），文件名在后面加 -particles.bin / -summary.json。
 * 正式文件已存在返回 -EEXIST。 */
int sg_scanres_open(struct sg_scanres **out, const char *prefix, uint32_t width, int bin);
/* 一块：[row0, row1) 是这块的行；q/n 是这块结束的颗粒；block_flags 用 sg_plproc 的 flags（bit0 截断）；
 * glass 为 NULL 表示这块没有玻璃范围。 */
int sg_scanres_block(struct sg_scanres *r, uint64_t row0, uint64_t row1, const struct sg_particle *q, uint32_t n,
                     uint32_t block_flags, const struct sg_glass_block *glass);
/* 流结束时收尾结束的颗粒（sg_plproc_flush 之后取到的）。 */
int sg_scanres_tail(struct sg_scanres *r, const struct sg_particle *q, uint32_t n, uint32_t block_flags);
void sg_scanres_counts(const struct sg_scanres *r, struct sg_scanres_counts *c);
/* commit 非 0：收尾、分类、写 summary、发布；extra_json 为 NULL 或 "\"key\":value,..."（不带花括号）追加进 summary。
 * out 非 NULL 时写最终计数（含 板内 / 靠边 / 板外）。无论成败都会释放 r。返回 0 或负 errno。 */
int sg_scanres_close(struct sg_scanres *r, int commit, const char *extra_json, struct sg_scanres_counts *out);
/* summary 文件名 / 颗粒文件名（close 后仍可用之前算好的字符串：调用者给缓冲区）。 */
int sg_scanres_paths(const char *prefix, char *particles, size_t plen, char *summary, size_t slen);

/* ---- 读（板上服务和测试用）---- */
struct sg_scanres_header {
    uint64_t count, rows;
    uint32_t width, bin, flags, blocks;
    int32_t near_columns;
};
struct sg_scanres_record {
    uint32_t x0, x1, y0, y1;
    float cx, cy;
    uint32_t area;
    float peak, blocked_px, background;
    uint8_t polarity, glass;
    uint16_t flags;
    uint32_t block;
};
int sg_scanres_parse_header(const uint8_t *buf, size_t len, struct sg_scanres_header *h);
void sg_scanres_decode(const uint8_t *buf, struct sg_scanres_record *rec);
void sg_scanres_encode(const struct sg_scanres_record *rec, uint8_t *buf);
#endif
