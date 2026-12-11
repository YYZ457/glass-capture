/* 电脑上核对实时路径 sg_plproc（分段流水、跨块 carry、断流收尾）和"整段一次"的结果逐项一致。
 * 用法：plproc_pc 帧.pgm bin 块行数 [最多行数]
 *   A：按"块行数"一块交给 sg_plproc（PL 用 fake_fpga.c 代替），最后送一块带断流标志的 1 行图把开着的颗粒收尾；
 *   B：sg_linedet 整段 + sg_particles 一次连完 + flush。
 * 两边换算成同样的候选（绝对行号），排序后比较：整数字段完全相同，质心差 < 0.01。退出码 0 = 一致。 */
#include "sg_linedet.h"
#include "sg_particles.h"
#include "sg_plproc.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define W SG_LD_WIDTH

struct item { long long x0, x1, y0, y1; unsigned area, peak; double cx, cy; };

static int cmp(const void *a, const void *b)
{
    const struct item *p = a, *q = b;
    if (p->y0 != q->y0) return p->y0 < q->y0 ? -1 : 1;
    if (p->x0 != q->x0) return p->x0 < q->x0 ? -1 : 1;
    if (p->x1 != q->x1) return p->x1 < q->x1 ? -1 : 1;
    if (p->y1 != q->y1) return p->y1 < q->y1 ? -1 : 1;
    return 0;
}

struct rows_ctx { const uint8_t *im; int bin; uint64_t ngroups; };

static const uint8_t *rows_fn(void *ctx, uint64_t g, size_t *stride)
{
    struct rows_ctx *r = ctx;
    *stride = W;
    return g < r->ngroups ? r->im + (size_t)g * r->bin * W : NULL;
}

int main(int argc, char **argv)
{
    if (argc < 4) { fprintf(stderr, "usage: plproc_pc frame.pgm bin block_rows [max_rows]\n"); return 2; }
    const int bin = atoi(argv[2]), k = bin == 3 ? 428 : 173;
    const long block = atol(argv[3]);
    FILE *f = fopen(argv[1], "rb");
    char magic[3] = {0};
    long w, h, mx;
    if (!f || fscanf(f, "%2s %ld %ld %ld", magic, &w, &h, &mx) != 4 || strcmp(magic, "P5") || w != W) { fprintf(stderr, "need P5 16384\n"); return 1; }
    fgetc(f);
    if (argc > 4 && atol(argv[4]) < h) h = atol(argv[4]);
    uint8_t *im = malloc((size_t)h * W + W);
    if (!im || fread(im, W, (size_t)h, f) != (size_t)h) { fprintf(stderr, "read failed\n"); return 1; }
    fclose(f);
    memset(im + (size_t)h * W, 128, W);                  /* 收尾用的 1 行 */

    const size_t cap = 1u << 21;
    struct item *A = malloc(cap * sizeof *A), *B = malloc(cap * sizeof *B);
    size_t na = 0, nb = 0;

    /* A：实时路径 */
    struct sg_processor proc = {0};
    struct sg_plproc_params prm = {bin, k, 1u << 16, (uint64_t)block * W, 1};
    char err[256] = "";
    if (sg_plproc_open(&proc, &prm, err, sizeof err)) { fprintf(stderr, "open: %s\n", err); return 1; }
    long done = 0, seq = 0;
    unsigned truncated = 0;
    for (;;) {
        const int last = done >= h;
        const long n = last ? 1 : (h - done < block ? h - done : block);
        struct sg_image_view v = {im + (size_t)done * W, (uint64_t)seq, (uint64_t)done, 0, (uint64_t)n * W, W, (uint32_t)n, W,
                                  SG_PIXEL_MONO8, 0, last ? SG_META_ID_DISCONTINUITY : 0};
        struct sg_processing_result res;
        int ret = proc.process(proc.context, &v, 5000, &res);
        if (ret) { fprintf(stderr, "process %d at %ld\n", ret, done); return 1; }
        const struct sg_candidate *c;
        uint32_t cnt, flags;
        sg_plproc_last(&proc, &c, &cnt, &flags);
        if (flags & SG_CAND_FLAG_TRUNCATED) ++truncated;
        for (uint32_t i = 0; i < cnt && na < cap; ++i, ++na)
            A[na] = (struct item){c[i].x0, c[i].x1, (long long)v.first_line + (int32_t)c[i].y0, (long long)v.first_line + (int32_t)c[i].y1,
                                  c[i].area, c[i].peak, c[i].cx, (double)v.first_line + c[i].cy};
        const struct sg_glass_block *gb;
        if (!last && !sg_plproc_glass(&proc, &gb))       /* 每块的玻璃范围（流式），给测试和 Python 版逐块比 */
            printf("GLASS %u %llu %llu %d %d %d %d %d %d\n", gb->index, (unsigned long long)gb->row0, (unsigned long long)gb->row1,
                   gb->roi_x0, gb->roi_x1, gb->left.state, gb->left.edge, gb->right.state, gb->right.edge);
        ++seq;
        if (last) break;
        done += n;
    }
    struct sg_plproc_stats st;
    sg_plproc_stats(&proc, &st);
    proc.close(proc.context);

    /* B：整段一次 */
    static struct sg_linedet d;
    sg_linedet_init(&d, bin, k);
    const int groups = (int)(h / bin);
    uint32_t *words = malloc((size_t)groups * (SG_LD_BEATS + 1) * 4);
    size_t nw = sg_linedet_run(&d, im, W, groups, words, (size_t)groups * (SG_LD_BEATS + 1));
    struct sg_particles *ps;
    sg_particles_open(&ps, bin, 1u << 20);
    sg_particles_reset(ps, 0);
    struct sg_particle *pd = malloc(cap * sizeof *pd);
    uint32_t nd = 0, nd2 = 0;
    struct rows_ctx rc = {im, bin, (uint64_t)groups};
    sg_particles_feed(ps, words, nw, 0, rows_fn, &rc, pd, (uint32_t)cap, &nd);
    sg_particles_flush(ps, pd + nd, (uint32_t)(cap - nd), &nd2);
    nd += nd2;
    for (uint32_t i = 0; i < nd && nb < cap; ++i, ++nb) {
        const struct sg_particle *q = &pd[i];
        B[nb] = (struct item){q->x0, q->x1, (long long)q->y0, (long long)q->y1, q->pixels * (unsigned)bin,
                              q->peak > 0 ? (unsigned)lroundf(q->peak) : 0, (float)q->cx, q->cy};
    }
    sg_particles_close(ps);

    qsort(A, na, sizeof *A, cmp);
    qsort(B, nb, sizeof *B, cmp);
    size_t bad = 0;
    double dmax = 0;
    for (size_t i = 0; i < na && i < nb; ++i) {
        const struct item *p = &A[i], *q = &B[i];
        const double dc = fmax(fabs(p->cx - q->cx), fabs(p->cy - q->cy));
        if (dc > dmax) dmax = dc;
        if (p->x0 != q->x0 || p->x1 != q->x1 || p->y0 != q->y0 || p->y1 != q->y1 || p->area != q->area || p->peak != q->peak || dc > 0.01) {
            if (bad < 5) fprintf(stderr, "diff %zu: A %lld %lld %lld %lld %u %u | B %lld %lld %lld %lld %u %u\n", i, p->x0, p->x1, p->y0, p->y1,
                                 p->area, p->peak, q->x0, q->x1, q->y0, q->y1, q->area, q->peak);
            ++bad;
        }
    }
    printf("rows %ld block %ld bin %d: realtime %zu, whole %zu, mismatches %zu, max centroid diff %.4f, truncated blocks %u, blocks %llu\n",
           h, block, bin, na, nb, bad, dmax, truncated, (unsigned long long)st.blocks);
    return (na == nb && !bad && !truncated) ? 0 : 1;
}
