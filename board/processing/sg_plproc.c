/* SPDX-License-Identifier: MIT
 * sg_plproc.c —— 见 sg_plproc.h。 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "sg_plproc.h"
#include "sg_err.h"
#include "sg_fpga.h"
#include "sg_particles.h"
#include "sg_glass.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define W 16384u
#define WORD_CAP (4u << 20)                 /* 每块最多 4M 个输出字（16 MB）；超过就报错，不静默丢 */

struct plproc {
    struct sg_plproc_params p;
    struct sg_fpga f;
    struct sg_particles *ps;
    size_t dst_off;
    uint32_t *words;
    struct sg_particle *done;
    uint32_t done_cap;
    struct sg_candidate *items;
    struct sg_particle *full;           /* 和 items 一一对应的完整颗粒（结果文件用） */
    uint32_t count, flags;
    uint8_t carry[3 * W], last[3 * W], tmp[3 * W];
    int ncarry, started, pl_reset, have_last;
    uint64_t group, last_group;
    /* 本次调用的行：先 ncarry 行 carry，再 view 的行 */
    const struct sg_image_view *view;
    uint64_t first_group;
    int groups;
    struct sg_plproc_stats st;
    struct sg_glass *glass;             /* NULL = 不算玻璃范围 */
    struct sg_glass_block gb;
    int have_gb;
};

static double ms_now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec * 1e-6;
}

static const uint8_t *row_ptr(struct plproc *pp, long r)
{
    if (r < pp->ncarry) return pp->carry + (size_t)r * W;
    return pp->view->pixels + (size_t)(r - pp->ncarry) * pp->view->stride;
}

static const uint8_t *group_rows(void *ctx, uint64_t g, size_t *stride)
{
    struct plproc *pp = ctx;
    const int bin = pp->p.bin;
    *stride = W;
    if (pp->have_last && g == pp->last_group) return pp->last;
    if (g < pp->first_group || g >= pp->first_group + (uint64_t)pp->groups) return NULL;
    const long r0 = (long)(g - pp->first_group) * bin;
    if (r0 >= pp->ncarry && pp->view->stride == W) return row_ptr(pp, r0);
    for (int k = 0; k < bin; ++k) memcpy(pp->tmp + (size_t)k * W, row_ptr(pp, r0 + k), W);
    return pp->tmp;
}

#define SEG_GROUPS 96                       /* 每段组数：bin 3 时 288 行（约 4.7 MB、PL 约 6 ms） */

static int seg_end(int i, int groups) { const int e = (i + 1) * SEG_GROUPS; return e < groups ? e : groups; }

/* 第 [y0, y1) 行（本次调用的行号：先 carry 后 view）拷进 PL 缓冲区同样位置 */
static void copy_rows(struct plproc *pp, long y0, long y1)
{
    for (long y = y0; y < y1; ++y) memcpy(pp->f.buf + (size_t)y * W, row_ptr(pp, y), W);
}

static void to_candidates(struct plproc *pp, uint32_t nd, uint64_t first_line)
{
    for (uint32_t i = 0; i < nd && i < pp->done_cap; ++i) {
        const struct sg_particle *q = &pp->done[i];
        if (pp->count >= pp->p.max_candidates) { pp->flags |= SG_CAND_FLAG_TRUNCATED; continue; }
        pp->full[pp->count] = *q;
        struct sg_candidate *c = &pp->items[pp->count++];
        c->x0 = q->x0;
        c->x1 = q->x1;
        c->y0 = (uint32_t)(int32_t)((int64_t)q->y0 - (int64_t)first_line);
        c->y1 = (uint32_t)(int32_t)((int64_t)q->y1 - (int64_t)first_line);
        c->area = q->pixels * (uint32_t)pp->p.bin;
        c->peak = q->peak > 0 ? (uint32_t)lroundf(q->peak) : 0;
        c->cx = (float)q->cx;
        c->cy = (float)(q->cy - (double)first_line);
    }
    if (nd > pp->done_cap) pp->flags |= SG_CAND_FLAG_TRUNCATED;
}

static int pl_process(void *context, const struct sg_image_view *v, uint32_t timeout_ms, struct sg_processing_result *r)
{
    struct plproc *pp = context;
    const int bin = pp->p.bin;
    int ret = sg_view_validate(v);
    if (ret) return ret;
    if (!r || v->width != W) return -EINVAL;
    const double t_start = ms_now();
    double t_pl = 0, t_copy = 0;              /* t_pl：ARM 干等 PL 的时间（流水后大部分 PL 时间被藏住） */
    pp->count = 0;
    pp->flags = SG_CAND_FLAG_SIGNED_ROWS;
    pp->have_gb = 0;
    uint32_t nd = 0;
    if (pp->started && (v->flags & SG_META_ID_DISCONTINUITY)) {
        /* 断流：开着的颗粒结束，背景重新锁定 */
        sg_particles_flush(pp->ps, pp->done, pp->done_cap, &nd);
        to_candidates(pp, nd, v->first_line);
        pp->started = 0;
    }
    if (!pp->started) {
        sg_particles_reset(pp->ps, v->first_line);
        if (pp->glass) sg_glass_reset(pp->glass);
        pp->started = 1;
        pp->pl_reset = 1;
        pp->ncarry = 0;
        pp->group = 0;
        pp->have_last = 0;
    }
    const long total = pp->ncarry + (long)v->height;
    const int groups = (int)(total / bin);
    const int left = (int)(total - (long)groups * bin);
    pp->view = v;
    if (groups > 0) {
        if ((size_t)groups * bin * W > pp->dst_off) return -EFBIG;
        /* 分段流水：PL 跑第 i+1 段的同时，ARM 连第 i 段的颗粒（PL 的状态跨段延续，结果和整块一次跑逐字相同）。
         * 每块耗时 ≈ 拷贝 + 一段的 PL + 连颗粒，而不是 拷贝 + 整块 PL + 连颗粒。 */
        const int nseg = (groups + SEG_GROUPS - 1) / SEG_GROUPS;
        pp->first_group = pp->group;
        pp->groups = groups;
        double t0 = ms_now();
        copy_rows(pp, 0, seg_end(0, groups) * bin);
        t_copy += ms_now() - t0;
        ret = sg_fpga_start(&pp->f, 0, pp->dst_off, seg_end(0, groups), bin, pp->p.k, pp->pl_reset, WORD_CAP);
        if (ret) return ret;
        pp->pl_reset = 0;
        for (int i = 0; i < nseg; ++i) {
            const int g0 = i * SEG_GROUPS, g1 = seg_end(i, groups);
            if (i + 1 < nseg) {                         /* PL 在跑第 i 段：先把第 i+1 段拷进去 */
                t0 = ms_now();
                copy_rows(pp, (long)g1 * bin, (long)seg_end(i + 1, groups) * bin);
                t_copy += ms_now() - t0;
            }
            uint32_t nout = 0;
            t0 = ms_now();
            ret = sg_fpga_wait(&pp->f, &nout, timeout_ms);
            t_pl += ms_now() - t0;
            if (ret) return ret;
            pp->st.words += nout;
            if (nout > WORD_CAP) return -ENOBUFS;
            t0 = ms_now();
            memcpy(pp->words, pp->f.buf + pp->dst_off, (size_t)nout * 4);
            pp->st.out_ms += ms_now() - t0;
            if (i + 1 < nseg) {
                ret = sg_fpga_start(&pp->f, (size_t)g1 * bin * W, pp->dst_off, seg_end(i + 1, groups) - g1, bin, pp->p.k, 0, WORD_CAP);
                if (ret) return ret;
            }
            t0 = ms_now();
            uint32_t nd2 = 0;
            ret = sg_particles_feed(pp->ps, pp->words, nout, pp->group + (uint64_t)g0, group_rows, pp, pp->done, pp->done_cap, &nd2);
            pp->st.feed_ms += ms_now() - t0;
            if (ret) {                                  /* PL 可能还在跑下一段：等它停下再返回，下次才能用 */
                uint32_t dummy;
                if (i + 1 < nseg) (void)sg_fpga_wait(&pp->f, &dummy, timeout_ms);
                return ret;
            }
            to_candidates(pp, nd2, v->first_line);
            nd += nd2;
        }
        /* 下一块的第一组的命中中心在本块最后一组：先存一份 */
        const long rl = (long)(groups - 1) * bin;
        for (int k = 0; k < bin; ++k) memcpy(pp->last + (size_t)k * W, row_ptr(pp, rl + k), W);
        pp->last_group = pp->group + (uint64_t)groups - 1;
        pp->have_last = 1;
        pp->group += (uint64_t)groups;
    }
    /* 玻璃范围：本块原始行每 8 行取 1 行（和 glass_roi.scan_pgm 一样从块首行起算），块结束分析一次 */
    if (pp->glass) {
        const double tg = ms_now();
        for (uint32_t y = 0; y < v->height; y += 8) sg_glass_add_row(pp->glass, v->pixels + (size_t)y * v->stride);
        pp->have_gb = !sg_glass_end_block(pp->glass, v->first_line, v->first_line + v->height, &pp->gb);
        if (pp->have_gb) pp->flags |= SG_CAND_FLAG_GLASS;
        pp->st.glass_ms += ms_now() - tg;
    }
    /* 凑不满一组的行留给下一块 */
    uint8_t keep[3 * W];
    for (int k = 0; k < left; ++k) memcpy(keep + (size_t)k * W, row_ptr(pp, total - left + k), W);
    memcpy(pp->carry, keep, (size_t)left * W);
    pp->ncarry = left;
    pp->view = NULL;

    memset(r, 0, sizeof *r);
    r->abi = SG_PROCESS_ABI;
    r->algorithm = SG_PLPROC_ALGORITHM;
    r->decision = SG_UNKNOWN;
    r->sequence = v->sequence;
    r->first_line = v->first_line;
    r->pixel_count = (uint64_t)v->width * v->height;
    r->above_threshold = pp->count;
    /* 截断不算处理错误（流水线会因此中止）：它已在网口消息的 flags bit0 里标出，电脑端会看到 */
    r->error_flags = 0;
    r->minimum = 255;
    uint64_t unused = 0;
    for (uint32_t y = 0; y < v->height; y += 16) {          /* 亮度统计抽 1/16 行，够看趋势、省 CPU */
        const unsigned char *row = v->pixels + (size_t)y * v->stride;
        for (uint32_t x = 0; x < v->width; x += 16384) sg_stats_row(row + x, 16384, 255, &r->sum, &unused, &r->minimum, &r->maximum);
    }
    r->sum *= 16;
    const double t_all = ms_now() - t_start;
    pp->st.blocks++;
    pp->st.particles += pp->count;
    pp->st.copy_ms += t_copy;
    pp->st.pl_ms += t_pl;
    pp->st.total_ms += t_all;
    if (t_all > pp->st.max_ms) pp->st.max_ms = t_all;
    return 0;
}

int sg_plproc_stats(const struct sg_processor *p, struct sg_plproc_stats *out)
{
    if (!sg_plproc_is(p) || !out) return -EINVAL;
    *out = ((const struct plproc *)p->context)->st;
    return 0;
}

static void pl_close(void *context)
{
    struct plproc *pp = context;
    if (!pp) return;
    sg_fpga_close(&pp->f);
    sg_particles_close(pp->ps);
    sg_glass_close(pp->glass);
    free(pp->words);
    free(pp->done);
    free(pp->items);
    free(pp->full);
    free(pp);
}

int sg_plproc_open(struct sg_processor *p, const struct sg_plproc_params *params, char *err, size_t errlen)
{
    if (!p || !params || (params->bin != 1 && params->bin != 3) || params->k < 0 || params->k > 4095 ||
        !params->max_candidates || params->max_candidates > SG_CANDIDATES_MAX_LABELS || !params->max_frame_bytes)
        return -EINVAL;
    struct plproc *pp = calloc(1, sizeof *pp);
    if (!pp) return -ENOMEM;
    pp->p = *params;
    pp->dst_off = ((size_t)params->max_frame_bytes + 3u * W + 0xFFFFF) & ~(size_t)0xFFFFF;
    int ret = sg_fpga_open(&pp->f, pp->dst_off + (size_t)WORD_CAP * 4, err, errlen);
    if (ret) { free(pp); return ret; }
    pp->done_cap = 1u << 16;
    pp->words = malloc((size_t)WORD_CAP * 4);
    pp->done = malloc((size_t)pp->done_cap * sizeof *pp->done);
    pp->items = malloc((size_t)params->max_candidates * sizeof *pp->items);
    pp->full = malloc((size_t)params->max_candidates * sizeof *pp->full);
    if (!pp->words || !pp->done || !pp->items || !pp->full || sg_particles_open(&pp->ps, params->bin, 1u << 20)) {
        pl_close(pp);
        return -ENOMEM;
    }
    if (params->glass_roi && (ret = sg_glass_open(&pp->glass, W, NULL))) {
        if (err) snprintf(err, errlen, "glass roi: %s", strerror(-ret));
        pl_close(pp);
        return ret;
    }
    p->context = pp;
    p->process = pl_process;
    p->close = pl_close;
    return 0;
}

int sg_plproc_is(const struct sg_processor *p) { return p && p->process == pl_process; }

int sg_plproc_glass(const struct sg_processor *p, const struct sg_glass_block **b)
{
    if (!sg_plproc_is(p) || !b) return -EINVAL;
    const struct plproc *pp = p->context;
    if (!pp->glass || !pp->have_gb) return -ENODATA;
    *b = &pp->gb;
    return 0;
}

int sg_plproc_last(const struct sg_processor *p, const struct sg_candidate **c, uint32_t *count, uint32_t *flags)
{
    if (!sg_plproc_is(p) || !c || !count || !flags) return -EINVAL;
    const struct plproc *pp = p->context;
    *c = pp->items;
    *count = pp->count;
    *flags = pp->flags;
    return 0;
}

int sg_plproc_last_particles(const struct sg_processor *p, const struct sg_particle **q, uint32_t *count, uint32_t *flags)
{
    if (!sg_plproc_is(p) || !q || !count || !flags) return -EINVAL;
    const struct plproc *pp = p->context;
    *q = pp->full;
    *count = pp->count;
    *flags = pp->flags;
    return 0;
}

int sg_plproc_flush(struct sg_processor *p)
{
    if (!sg_plproc_is(p)) return -EINVAL;
    struct plproc *pp = p->context;
    uint32_t nd = 0;
    pp->count = 0;
    pp->flags = SG_CAND_FLAG_SIGNED_ROWS;
    pp->have_gb = 0;
    if (!pp->started) return 0;
    int ret = sg_particles_flush(pp->ps, pp->done, pp->done_cap, &nd);
    to_candidates(pp, nd, 0);
    pp->st.particles += pp->count;
    pp->started = 0;
    return ret;
}
