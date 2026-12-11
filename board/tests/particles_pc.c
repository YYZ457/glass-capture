/* 电脑上测 sg_particles 的速度和结果（提速前后对比用）。
 * 用法：particles_pc 帧.pgm [bin k 重复次数 输出.csv 最多行数]
 * 先用 ARM 参考 sg_linedet 得到命中字（和 PL 逐字一致），再把整帧分成 2000 行一块喂给 sg_particles，
 * 分别计时"带量暗量"和"不量暗量"，输出颗粒表（可选）供提速前后逐行比对。 */
#include "sg_linedet.h"
#include "sg_particles.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define W SG_LD_WIDTH

static double now_s(void) { return (double)clock() / CLOCKS_PER_SEC; }

struct rows_ctx { const uint8_t *im; int bin; uint64_t ngroups; };

static const uint8_t *rows_fn(void *ctx, uint64_t g, size_t *stride)
{
    struct rows_ctx *r = ctx;
    *stride = W;
    return g < r->ngroups ? r->im + (size_t)g * r->bin * W : NULL;
}

int main(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: particles_pc frame.pgm [bin k reps out.csv]\n"); return 2; }
    int bin = argc > 2 ? atoi(argv[2]) : 3, k = argc > 3 ? atoi(argv[3]) : (bin == 3 ? 428 : 173);
    int reps = argc > 4 ? atoi(argv[4]) : 5;
    FILE *f = fopen(argv[1], "rb");
    if (!f) { perror(argv[1]); return 1; }
    char magic[3] = {0};
    long w, h, mx;
    if (fscanf(f, "%2s %ld %ld %ld", magic, &w, &h, &mx) != 4 || strcmp(magic, "P5") || w != W) { fprintf(stderr, "need P5 16384\n"); return 1; }
    fgetc(f);
    if (argc > 6 && atol(argv[6]) < h) h = atol(argv[6]);
    uint8_t *im = malloc((size_t)h * W);
    if (!im || fread(im, W, (size_t)h, f) != (size_t)h) { fprintf(stderr, "read failed\n"); return 1; }
    fclose(f);
    static struct sg_linedet d;
    if (sg_linedet_init(&d, bin, k)) return 1;
    const int groups = (int)(h / bin), chunk = 2000 / bin;
    size_t cap = (size_t)groups * (SG_LD_BEATS + 1);
    uint32_t *words = malloc(cap * 4);
    size_t *start = calloc((size_t)groups / chunk + 2, sizeof *start), nw = 0;
    int nchunks = 0;
    for (int g = 0; g < groups; g += chunk, ++nchunks) {
        int n = groups - g < chunk ? groups - g : chunk;
        start[nchunks] = nw;
        nw += sg_linedet_run(&d, im + (size_t)g * bin * W, W, n, words + nw, cap - nw);
    }
    start[nchunks] = nw;
    printf("rows %ld groups %d words %lu chunks %d\n", h, groups, (unsigned long)nw, nchunks);

    struct sg_particles *ps;
    if (sg_particles_open(&ps, bin, 1u << 20)) return 1;
    const uint32_t pcap = 1u << 18;
    struct sg_particle *done = malloc(pcap * sizeof *done), *all = malloc(pcap * sizeof *all);
    struct rows_ctx rc = {im, bin, (uint64_t)groups};
    uint32_t nall = 0;
    for (int measure = 1; measure >= 0; --measure) {
        double best = 1e9;
        for (int rep = 0; rep < reps; ++rep) {
            sg_particles_reset(ps, 0);
            uint32_t total = 0, nd;
            double t0 = now_s();
            for (int c = 0; c < nchunks; ++c) {
                int ret = sg_particles_feed(ps, words + start[c], start[c + 1] - start[c], (uint64_t)c * chunk,
                                            measure ? rows_fn : NULL, &rc, done, pcap, &nd);
                if (ret) { fprintf(stderr, "feed %d\n", ret); return 1; }
                if (measure && rep == 0) for (uint32_t i = 0; i < nd && nall < pcap; ++i) all[nall++] = done[i];
                total += nd;
            }
            sg_particles_flush(ps, done, pcap, &nd);
            if (measure && rep == 0) for (uint32_t i = 0; i < nd && nall < pcap; ++i) all[nall++] = done[i];
            total += nd;
            double t = now_s() - t0;
            if (t < best) best = t;
            if (rep == 0) printf("%s particles %u\n", measure ? "measure" : "plain", total);
        }
        printf("%s best %.2f ms\n", measure ? "measure" : "plain", best * 1e3);
    }
    if (argc > 5 && strcmp(argv[5], "-")) {
        FILE *o = fopen(argv[5], "w");
        for (uint32_t i = 0; i < nall; ++i) {
            const struct sg_particle *p = &all[i];
            fprintf(o, "%u,%u,%llu,%llu,%u,%u,%.4f,%.4f,%.3f,%.3f,%.3f\n", p->x0, p->x1, (unsigned long long)p->y0,
                    (unsigned long long)p->y1, p->pixels, p->polarity, p->cx, p->cy, p->peak, p->blocked_px, p->background);
        }
        fclose(o);
    }
    sg_particles_close(ps);
    return 0;
}
