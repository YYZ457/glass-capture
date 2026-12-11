/* SPDX-License-Identifier: MIT
 * sg_particles.c —— 见 sg_particles.h。 */
#include "sg_particles.h"
#include "sg_err.h"
#include <stdlib.h>
#include <string.h>

#define W 16384
#define DARK 24

struct comp {
    int32_t parent;
    uint32_t done_stamp, cont_stamp;    /* 防止同一组里重复结束 / 标记"本组还在" */
    uint32_t x0, x1;                    /* 含两端 */
    uint64_t g0, g1;                    /* 组号，含两端 */
    uint32_t pixels, polarity;
    double sx, sy, bgsum;
    uint32_t nbg;
    float peak, blocked;
};

struct run {
    uint32_t x0, x1, pol;               /* 含两端 */
    int32_t comp;
};

struct sg_particles {
    int bin;
    uint64_t row0;
    struct comp *pool;
    uint32_t npool, max_open;           /* npool：用到过的最高下标；回收的下标在 freel 里 */
    int32_t *freel, *dead;              /* 空闲下标；本组结束要回收的下标（被并掉的、已结束的颗粒） */
    uint32_t nfree, ndead;
    struct run *prev, *cur;
    uint32_t nprev, ncur, cap_runs;
    uint64_t prev_group;
    int have_prev;
    uint32_t stamp;
};

int sg_particles_open(struct sg_particles **out, int bin, uint32_t max_open)
{
    if (!out || (bin != 1 && bin != 3) || max_open < 16) return -EINVAL;
    struct sg_particles *s = calloc(1, sizeof *s);
    if (!s) return -ENOMEM;
    s->bin = bin;
    s->max_open = max_open;
    s->cap_runs = W / 2 + 1;
    s->pool = malloc((size_t)max_open * sizeof *s->pool);
    s->freel = malloc((size_t)max_open * sizeof *s->freel);
    s->dead = malloc((size_t)max_open * sizeof *s->dead);
    s->prev = malloc((size_t)s->cap_runs * sizeof *s->prev);
    s->cur = malloc((size_t)s->cap_runs * sizeof *s->cur);
    if (!s->pool || !s->freel || !s->dead || !s->prev || !s->cur) { sg_particles_close(s); return -ENOMEM; }
    *out = s;
    return 0;
}

void sg_particles_close(struct sg_particles *s)
{
    if (!s) return;
    free(s->pool);
    free(s->freel);
    free(s->dead);
    free(s->prev);
    free(s->cur);
    free(s);
}

static int32_t find(struct sg_particles *s, int32_t i)
{
    int32_t r = i;
    while (s->pool[r].parent != r) r = s->pool[r].parent;
    while (s->pool[i].parent != r) { int32_t n = s->pool[i].parent; s->pool[i].parent = r; i = n; }
    return r;
}

static void merge_into(struct comp *a, const struct comp *b)
{
    if (b->x0 < a->x0) a->x0 = b->x0;
    if (b->x1 > a->x1) a->x1 = b->x1;
    if (b->g0 < a->g0) a->g0 = b->g0;
    if (b->g1 > a->g1) a->g1 = b->g1;
    a->pixels += b->pixels;
    a->sx += b->sx;
    a->sy += b->sy;
    a->bgsum += b->bgsum;
    a->nbg += b->nbg;
    if (b->peak > a->peak) a->peak = b->peak;
    a->blocked += b->blocked;
}

static void to_particle(const struct sg_particles *s, const struct comp *c, struct sg_particle *p)
{
    memset(p, 0, sizeof *p);
    p->x0 = c->x0;
    p->x1 = c->x1 + 1;
    p->y0 = s->row0 + c->g0 * (uint64_t)s->bin;
    p->y1 = s->row0 + (c->g1 + 1) * (uint64_t)s->bin;
    p->pixels = c->pixels;
    p->polarity = c->polarity;
    p->cx = c->sx / c->pixels;
    p->cy = (double)s->row0 + c->sy / c->pixels * s->bin + (s->bin - 1) / 2.0;
    p->peak = c->peak;
    p->blocked_px = c->blocked;
    p->background = c->nbg ? (float)(c->bgsum / c->nbg) : 0.0f;
}

static void emit(struct sg_particles *s, const struct comp *c, struct sg_particle *done, uint32_t cap, uint32_t *ndone)
{
    if (*ndone < cap) to_particle(s, c, &done[*ndone]);
    ++*ndone;
}

static int median2_small(int *v, int n)          /* 返回 2×中位数（偶数个时是中间两个之和），保持整数 */
{
    for (int i = 1; i < n; ++i)
        for (int j = i; j > 0 && v[j - 1] > v[j]; --j) { int t = v[j]; v[j] = v[j - 1]; v[j - 1] = t; }
    return n % 2 ? 2 * v[n / 2] : v[n / 2 - 1] + v[n / 2];
}

static inline int colsum(const uint8_t *rows, size_t stride, int bin, long x)
{
    return bin == 1 ? rows[x] : rows[x] + rows[stride + x] + rows[2 * stride + x];
}

/* 段的暗量、挡光面积。rows 为该组 bin 行。全用 bin 行之和算，最后才换成平均灰度：每段只做一次除法。
 *   背景 bg = 两侧 2–4 列外（各列 bin 行平均）的中位数；peak = 段内 max(背景 − 像素)（偏亮反过来）；
 *   blocked += Σ_{段±1 列} max(0, 背景 − 像素) / max(背景 − 24, 20) × bin。 */
static void measure(const struct sg_particles *s, const uint8_t *rows, size_t stride, struct comp *c, const struct run *r)
{
    const int bin = s->bin;
    int samp[6];
    int n = 0;
    for (int dx = 2; dx <= 4; ++dx) {
        const long a = (long)r->x0 - dx, b = (long)r->x1 + dx;
        if (a >= 0) samp[n++] = colsum(rows, stride, bin, a);
        if (b < W) samp[n++] = colsum(rows, stride, bin, b);
    }
    if (!n) return;
    const int bg2 = median2_small(samp, n);              /* 2 × 背景 × bin */
    const float bg = (float)bg2 / (float)(2 * bin);
    const float span = bg - DARK > 20 ? bg - DARK : 20;
    long a = (long)r->x0 - 1, b = (long)r->x1 + 1;
    if (a < 0) a = 0;
    if (b > W - 1) b = W - 1;
    int maxd2 = INT32_MIN;                               /* 2 × 暗量 × bin */
    long blk2 = 0;
    const int dark = r->pol == 1;
    for (long x = a; x <= b; ++x) {
        const int t2 = 2 * colsum(rows, stride, bin, x), d2 = dark ? bg2 - t2 : t2 - bg2;
        if (x >= (long)r->x0 && x <= (long)r->x1 && d2 > maxd2) maxd2 = d2;
        if (dark && d2 > 0) blk2 += d2;
    }
    const float peak = (float)maxd2 / (float)(2 * bin);
    if (peak > c->peak) c->peak = peak;
    if (blk2) c->blocked += (float)blk2 / (2.0f * span);
    c->bgsum += bg;
    c->nbg += 1;
}

static int new_comp(struct sg_particles *s, const struct run *r, uint64_t g)
{
    int32_t i;
    if (s->nfree) i = s->freel[--s->nfree];
    else if (s->npool < s->max_open) i = (int32_t)s->npool++;
    else return -ENOSPC;                                 /* 同时开着的颗粒超过 max_open：报错，不丢 */
    struct comp *c = &s->pool[i];
    memset(c, 0, sizeof *c);
    c->parent = i;
    c->x0 = r->x0;
    c->x1 = r->x1;
    c->g0 = c->g1 = g;
    c->polarity = r->pol;
    return i;
}

/* 处理中心组 g 的段（s->cur），和上一组连接，结束不再延续的颗粒 */
static int close_group(struct sg_particles *s, uint64_t g, sg_group_rows_fn rows_fn, void *ctx,
                       struct sg_particle *done, uint32_t cap, uint32_t *ndone)
{
    const int linked = s->have_prev && s->prev_group + 1 == g;
    size_t stride = 0;
    const uint8_t *rows = (s->ncur && rows_fn) ? rows_fn(ctx, g, &stride) : NULL;
    ++s->stamp;
    if (!s->stamp) ++s->stamp;
    uint32_t j0 = 0;
    for (uint32_t i = 0; i < s->ncur; ++i) {
        struct run *r = &s->cur[i];
        int32_t root = -1;
        if (linked) {
            while (j0 < s->nprev && s->prev[j0].x1 + 1 < r->x0) ++j0;
            for (uint32_t j = j0; j < s->nprev && s->prev[j].x0 <= r->x1 + 1; ++j) {
                if (s->prev[j].pol != r->pol) continue;
                int32_t pr = find(s, s->prev[j].comp);
                if (root < 0) root = pr;
                else if (pr != root) {
                    merge_into(&s->pool[root], &s->pool[pr]);
                    s->pool[pr].parent = root;
                    s->dead[s->ndead++] = pr;           /* 本组结束时没有段再指向它，回收 */
                }
            }
        }
        if (root < 0) {
            int c = new_comp(s, r, g);
            if (c < 0) return c;
            root = c;
        }
        r->comp = root;
        struct comp *c = &s->pool[root];
        if (r->x0 < c->x0) c->x0 = r->x0;
        if (r->x1 > c->x1) c->x1 = r->x1;
        if (g > c->g1) c->g1 = g;
        const uint32_t len = r->x1 - r->x0 + 1;
        c->pixels += len;
        c->sx += (double)(r->x0 + r->x1) * len / 2.0;
        c->sy += (double)g * len;
        if (rows) measure(s, rows, stride, c, r);
    }
    /* 段改指到根：下一组起所有活着的下标都是根，被并掉的可以安全回收 */
    for (uint32_t i = 0; i < s->ncur; ++i) {
        const int32_t root = find(s, s->cur[i].comp);
        s->cur[i].comp = root;
        s->pool[root].cont_stamp = s->stamp;
    }
    if (s->have_prev) {
        for (uint32_t j = 0; j < s->nprev; ++j) {
            int32_t root = find(s, s->prev[j].comp);
            struct comp *c = &s->pool[root];
            if ((linked && c->cont_stamp == s->stamp) || c->done_stamp == s->stamp) continue;
            c->done_stamp = s->stamp;
            emit(s, c, done, cap, ndone);
            s->dead[s->ndead++] = root;
        }
    }
    for (uint32_t i = 0; i < s->ndead; ++i) s->freel[s->nfree++] = s->dead[i];
    s->ndead = 0;
    struct run *t = s->prev;
    s->prev = s->cur;
    s->cur = t;
    s->nprev = s->ncur;
    s->ncur = 0;
    s->prev_group = g;
    s->have_prev = 1;
    if (!s->nprev) s->npool = s->nfree = 0;
    return 0;
}

void sg_particles_reset(struct sg_particles *s, uint64_t row0)
{
    s->row0 = row0;
    s->nprev = s->ncur = s->npool = s->nfree = s->ndead = 0;
    s->have_prev = 0;
}

int sg_particles_flush(struct sg_particles *s, struct sg_particle *done, uint32_t cap, uint32_t *ndone)
{
    *ndone = 0;
    if (s->have_prev) {
        ++s->stamp;
        if (!s->stamp) ++s->stamp;
        for (uint32_t j = 0; j < s->nprev; ++j) {
            struct comp *c = &s->pool[find(s, s->prev[j].comp)];
            if (c->done_stamp == s->stamp) continue;
            c->done_stamp = s->stamp;
            emit(s, c, done, cap, ndone);
        }
    }
    s->nprev = s->ncur = s->npool = s->nfree = s->ndead = 0;
    s->have_prev = 0;
    return 0;
}

int sg_particles_feed(struct sg_particles *s, const uint32_t *words, size_t n, uint64_t first_group,
                      sg_group_rows_fn rows, void *ctx, struct sg_particle *done, uint32_t cap, uint32_t *ndone)
{
    uint64_t g = first_group;
    *ndone = 0;
    s->ncur = 0;
    for (size_t i = 0; i < n; ++i) {
        const uint32_t w = words[i], kind = w >> 30;
        if (kind == 1) {
            const uint32_t b = (w >> 16) & 0x7FF;
            for (int l = 0; l < 8; ++l) {
                const uint32_t pol = ((w >> l) & 1) ? 1 : (((w >> (8 + l)) & 1) ? 2 : 0);
                if (!pol) continue;
                const uint32_t x = b * 8 + (uint32_t)l;
                if (s->ncur && s->cur[s->ncur - 1].pol == pol && s->cur[s->ncur - 1].x1 + 1 == x) s->cur[s->ncur - 1].x1 = x;
                else {
                    if (s->ncur >= s->cap_runs) return -ENOSPC;
                    s->cur[s->ncur++] = (struct run){x, x, pol, -1};
                }
            }
        } else if (kind == 2) {
            if (g >= 1) {
                int ret = close_group(s, g - 1, rows, ctx, done, cap, ndone);
                if (ret) return ret;
            }
            s->ncur = 0;
            ++g;
        } else {
            return -EPROTO;
        }
    }
    return 0;
}
