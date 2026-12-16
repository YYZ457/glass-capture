/* 电脑上走一遍"边录边检 → 结果文件"（sg3000-stream --processor pl --results 的同一套调用）：
 *   按块交给 sg_plproc（PL 用 fake_fpga.c 代替）→ 每块结束的颗粒 + 玻璃范围交给 sg_scanres；
 *   流结束 sg_plproc_flush → sg_scanres_tail；close 时整片收尾、分类、写文件。
 * 再用 sg_linedet 整段 + sg_particles 一次连完 + flush 数一遍颗粒数，两边必须相同（结果文件不丢颗粒）。
 * 用法：scanres_pc 帧.pgm bin 块行数 结果前缀     退出码 0 = 颗粒数一致且文件写成。 */
#include "sg_linedet.h"
#include "sg_particles.h"
#include "sg_plproc.h"
#include "sg_scanres.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define W SG_LD_WIDTH

struct rows_ctx { const uint8_t *im; int bin; uint64_t ngroups; };

static const uint8_t *rows_fn(void *ctx, uint64_t g, size_t *stride)
{
    struct rows_ctx *r = ctx;
    *stride = W;
    return g < r->ngroups ? r->im + (size_t)g * r->bin * W : NULL;
}

int main(int argc, char **argv)
{
    if (argc < 5) { fprintf(stderr, "usage: scanres_pc frame.pgm bin block_rows prefix\n"); return 2; }
    const int bin = atoi(argv[2]), k = bin == 3 ? 428 : 173;
    const long block = atol(argv[3]);
    FILE *f = fopen(argv[1], "rb");
    char magic[3] = {0};
    long w, h, mx;
    if (!f || fscanf(f, "%2s %ld %ld %ld", magic, &w, &h, &mx) != 4 || strcmp(magic, "P5") || w != W) { fprintf(stderr, "need P5 16384\n"); return 1; }
    fgetc(f);
    uint8_t *im = malloc((size_t)h * W);
    if (!im || fread(im, W, (size_t)h, f) != (size_t)h) { fprintf(stderr, "read failed\n"); return 1; }
    fclose(f);

    struct sg_processor proc = {0};
    struct sg_plproc_params prm = {bin, k, 1u << 16, (uint64_t)block * W, 1};
    char err[256] = "";
    if (sg_plproc_open(&proc, &prm, err, sizeof err)) { fprintf(stderr, "open: %s\n", err); return 1; }
    struct sg_scanres *res;
    int ret = sg_scanres_open(&res, argv[4], W, bin);
    if (ret) { fprintf(stderr, "scanres open %d\n", ret); return 1; }
    long done = 0, seq = 0;
    while (done < h) {
        const long n = h - done < block ? h - done : block;
        struct sg_image_view v = {im + (size_t)done * W, (uint64_t)seq, (uint64_t)done, 0, (uint64_t)n * W, W, (uint32_t)n, W,
                                  SG_PIXEL_MONO8, 0, 0};
        struct sg_processing_result r;
        if ((ret = proc.process(proc.context, &v, 5000, &r))) { fprintf(stderr, "process %d\n", ret); return 1; }
        const struct sg_particle *q;
        const struct sg_glass_block *gb = NULL;
        uint32_t cnt, flags;
        sg_plproc_last_particles(&proc, &q, &cnt, &flags);
        if (sg_plproc_glass(&proc, &gb)) gb = NULL;
        if ((ret = sg_scanres_block(res, v.first_line, v.first_line + v.height, q, cnt, flags, gb))) { fprintf(stderr, "block %d\n", ret); return 1; }
        ++seq;
        done += n;
    }
    const struct sg_particle *q;
    uint32_t cnt, flags;
    if (sg_plproc_flush(&proc) || sg_plproc_last_particles(&proc, &q, &cnt, &flags) || sg_scanres_tail(res, q, cnt, flags)) {
        fprintf(stderr, "tail failed\n");
        return 1;
    }
    const uint32_t tail = cnt;
    proc.close(proc.context);
    struct sg_scanres_counts c;
    if ((ret = sg_scanres_close(res, 1, "\"test\":true", &c))) { fprintf(stderr, "close %d\n", ret); return 1; }

    /* 整段一次：颗粒总数 */
    static struct sg_linedet d;
    sg_linedet_init(&d, bin, k);
    const int groups = (int)(h / bin);
    uint32_t *words = malloc((size_t)groups * (SG_LD_BEATS + 1) * 4);
    size_t nw = sg_linedet_run(&d, im, W, groups, words, (size_t)groups * (SG_LD_BEATS + 1));
    struct sg_particles *ps;
    sg_particles_open(&ps, bin, 1u << 20);
    sg_particles_reset(ps, 0);
    const size_t cap = 1u << 21;
    struct sg_particle *pd = malloc(cap * sizeof *pd);
    uint32_t nd = 0, nd2 = 0;
    struct rows_ctx rc = {im, bin, (uint64_t)groups};
    sg_particles_feed(ps, words, nw, 0, rows_fn, &rc, pd, (uint32_t)cap, &nd);
    sg_particles_flush(ps, pd + nd, (uint32_t)(cap - nd), &nd2);
    sg_particles_close(ps);
    printf("SCANRES rows=%llu blocks=%u particles=%llu whole=%u tail=%u dark=%llu bright=%llu inside=%llu near=%llu outside=%llu unknown=%llu final=%d truncated=%u\n",
           (unsigned long long)c.rows, c.blocks, (unsigned long long)c.total, nd + nd2, tail, (unsigned long long)c.dark,
           (unsigned long long)c.bright, (unsigned long long)c.inside, (unsigned long long)c.near_edge,
           (unsigned long long)c.outside, (unsigned long long)c.unknown, c.glass_final, c.truncated_blocks);
    return c.total == (uint64_t)(nd + nd2) && !c.truncated_blocks ? 0 : 1;
}
