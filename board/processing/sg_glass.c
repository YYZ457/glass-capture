/* SPDX-License-Identifier: MIT
 *
 * sg_glass.c —— 玻璃范围（ROI）。和 host/detect/glass_roi.py 逐位一致：改一处，两处一起改，
 * 再跑 host/tests/test_glass_roi.py（含 C/Python 对比）。
 */
#include "sg_glass.h"

#include <errno.h>
#include <stdlib.h>
#include <string.h>

void sg_glass_default_params(struct sg_glass_params *p)
{
    p->sat = 250; p->dark_pct = 35; p->tol_pct = 8; p->step_pct = 12; p->flat_pct = 35;
    p->gap = 24; p->win = 128; p->win_min = 48; p->glint_max = 160; p->glint_reach = 400;
    p->band_pct = 25; p->clear = 64; p->margin = 100;
    p->level_jump_pct = 15; p->confirm = 3; p->radius = 120; p->lost = 5; p->present_pct = 60;
}

/* ---------- 跟踪 ---------- */

struct chain {
    int32_t n, cap;
    struct sg_glass_det *d;
};

struct tracker {
    const struct sg_glass_params *P;
    int32_t state, edge, inner, kind, misses;
    int32_t pol;                 /* 已确认的台阶方向：+1 玻璃外亮，-1 暗，0 不知道 */
    struct chain streak, recent, pending;
    int32_t *tmp;
};

static int32_t polarity(int32_t kind)
{
    return kind == SG_GLASS_KIND_STEP_BRIGHT ? 1 : kind == SG_GLASS_KIND_STEP_DARK ? -1 : 0;
}

static int32_t median_low_i32(int32_t *v, int32_t n)
{
    for (int32_t i = 1; i < n; i++) {           /* n 很小（confirm），插入排序 */
        int32_t x = v[i], j = i - 1;
        while (j >= 0 && v[j] > x) { v[j + 1] = v[j]; j--; }
        v[j + 1] = x;
    }
    return v[(n - 1) / 2];
}

static int32_t chain_median_edge(struct tracker *t, const struct chain *c)
{
    for (int32_t i = 0; i < c->n; i++) t->tmp[i] = c->d[i].edge;
    return median_low_i32(t->tmp, c->n);
}

static void chain_push(struct chain *c, const struct sg_glass_det *d)
{
    if (c->n == c->cap) {                       /* 只保留最后 cap 个 */
        memmove(c->d, c->d + 1, (size_t)(c->cap - 1) * sizeof *c->d);
        c->n--;
    }
    c->d[c->n++] = *d;
}

static int consistent(struct tracker *t, const struct chain *c, int32_t edge)
{
    if (c->n == 0) return 1;
    int32_t m = chain_median_edge(t, c);
    int32_t diff = edge > m ? edge - m : m - edge;
    return diff <= t->P->radius;
}

static void tracker_reset(struct tracker *t)
{
    t->state = SG_GLASS_SEARCH; t->edge = -1; t->inner = -1; t->kind = SG_GLASS_KIND_NONE; t->misses = 0;
    t->pol = 0;
    t->streak.n = t->recent.n = t->pending.n = 0;
}

static void set_from(struct tracker *t, const struct chain *c)
{
    t->edge = chain_median_edge(t, c);
    for (int32_t i = 0; i < c->n; i++) t->tmp[i] = c->d[i].inner;
    t->inner = median_low_i32(t->tmp, c->n);
    t->kind = c->d[c->n - 1].kind;
    for (int32_t i = 0; i < c->n; i++)
        if (polarity(c->d[i].kind)) t->pol = polarity(c->d[i].kind);
}

static void copy_chain(struct chain *dst, const struct chain *src)
{
    dst->n = 0;
    for (int32_t i = 0; i < src->n; i++) chain_push(dst, &src->d[i]);
}

static int tracker_init(struct tracker *t, const struct sg_glass_params *P)
{
    memset(t, 0, sizeof *t);
    t->P = P;
    int32_t cap = P->confirm;
    t->streak.d = calloc((size_t)cap, sizeof(struct sg_glass_det));
    t->recent.d = calloc((size_t)cap, sizeof(struct sg_glass_det));
    t->pending.d = calloc((size_t)cap, sizeof(struct sg_glass_det));
    t->tmp = calloc((size_t)cap, sizeof(int32_t));
    if (!t->streak.d || !t->recent.d || !t->pending.d || !t->tmp) return -ENOMEM;
    t->streak.cap = t->recent.cap = t->pending.cap = cap;
    tracker_reset(t);
    return 0;
}

static void tracker_free(struct tracker *t)
{
    free(t->streak.d); free(t->recent.d); free(t->pending.d); free(t->tmp);
}

static void tracker_update(struct tracker *t, const struct sg_glass_det *det, struct sg_glass_side *out)
{
    const struct sg_glass_params *P = t->P;
    int32_t held = 0, jumped = 0;
    int have = det && det->found;
    if (t->state == SG_GLASS_SEARCH) {
        if (!have) {
            t->streak.n = 0;
        } else if (consistent(t, &t->streak, det->edge)) {
            chain_push(&t->streak, det);
        } else {
            t->streak.n = 0;
            chain_push(&t->streak, det);
        }
        if (t->streak.n >= P->confirm) {
            t->state = SG_GLASS_PRESENT;
            copy_chain(&t->recent, &t->streak);
            t->streak.n = t->pending.n = 0;
            t->misses = 0;
            set_from(t, &t->recent);
        }
    } else {
        int32_t diff = have ? (det->edge > t->edge ? det->edge - t->edge : t->edge - det->edge) : 0;
        if (have && diff <= P->radius) {
            chain_push(&t->recent, det);
            t->pending.n = 0;
            t->misses = 0;
            set_from(t, &t->recent);
        } else {
            held = 1;
            t->misses++;
            /* 换位置的候选必须和已确认的台阶方向一致 */
            int ok = have && (t->pol == 0 || polarity(det->kind) == 0 || polarity(det->kind) == t->pol);
            if (ok && consistent(t, &t->pending, det->edge)) {
                chain_push(&t->pending, det);
            } else if (ok) {
                t->pending.n = 0;
                chain_push(&t->pending, det);
            }
            if (t->pending.n >= P->confirm) {
                copy_chain(&t->recent, &t->pending);
                t->pending.n = 0;
                t->misses = 0;
                set_from(t, &t->recent);
                held = 0; jumped = 1;
            } else if (t->misses > P->lost) {
                tracker_reset(t);
                if (have) chain_push(&t->streak, det);
                held = 0;
            }
        }
    }
    out->state = t->state; out->edge = t->edge; out->inner = t->inner; out->kind = t->kind;
    out->held = held; out->jumped = jumped;
}

/* ---------- 一块的分析 ---------- */

struct sg_glass {
    struct sg_glass_params P;
    uint32_t width;
    uint32_t *colsum;
    uint32_t n;
    int64_t level_norm;          /* 参考亮度 × 256 / 行数；0 = 还没有 */
    int64_t *prefix;             /* width + 1 */
    int32_t *satc;               /* width + 1 */
    int64_t *mid;                /* width / 2 + 1 */
    struct tracker trk[2];
    uint32_t index;
};

static int cmp_i64(const void *a, const void *b)
{
    int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;
    return (x > y) - (x < y);
}

static int64_t median_low_i64(int64_t *v, size_t n)
{
    qsort(v, n, sizeof *v, cmp_i64);
    return v[(n - 1) / 2];
}

static int64_t abs64(int64_t x) { return x < 0 ? -x : x; }

static int64_t glass_level(struct sg_glass *s, int64_t prev)
{
    const struct sg_glass_params *P = &s->P;
    uint32_t w = s->width, a = w / 4, b = 3 * w / 4;
    size_t nmid = b - a, nok = 0;
    int64_t sat_thr = (int64_t)P->sat * s->n, lv;
    for (uint32_t x = a; x < b; x++)
        if ((int64_t)s->colsum[x] < sat_thr) s->mid[nok++] = s->colsum[x];
    if (nok >= nmid / 4) {
        lv = median_low_i64(s->mid, nok);
    } else if (prev) {
        lv = prev;
    } else {
        for (uint32_t x = a; x < b; x++) s->mid[x - a] = s->colsum[x];
        lv = median_low_i64(s->mid, nmid);
    }
    if (prev && abs64(lv - prev) * 100 > (int64_t)P->level_jump_pct * prev) return prev;
    return lv;
}

static int64_t wmean(const struct sg_glass *s, int32_t a, int32_t b)
{
    if (a < 0) a = 0;
    if (b > (int32_t)s->width) b = (int32_t)s->width;
    return (s->prefix[b] - s->prefix[a]) / (b - a);
}

/* [a, b) 分四段，四段均值的极差 */
static int64_t spread4(const struct sg_glass *s, int32_t a, int32_t b)
{
    int64_t lo = 0, hi = 0;
    for (int32_t k = 0; k < 4; k++) {
        int64_t q = wmean(s, a + (int32_t)((int64_t)(b - a) * k / 4), a + (int32_t)((int64_t)(b - a) * (k + 1) / 4));
        if (k == 0 || q < lo) lo = q;
        if (k == 0 || q > hi) hi = q;
    }
    return hi - lo;
}

static int glassy(int64_t v, int64_t L, const struct sg_glass_params *P)
{
    return abs64(v - L) * 100 <= (int64_t)P->tol_pct * L;
}

/* 找不到返回 0；找到写 *inner 返回 1 */
static int inner_from(const struct sg_glass *s, int64_t L, int32_t edge, int32_t step, int32_t *inner)
{
    const struct sg_glass_params *P = &s->P;
    int32_t w = (int32_t)s->width, x = edge, quiet = 0;
    while (x >= 0 && x < w) {
        quiet = glassy(s->colsum[x], L, P) ? quiet + 1 : 0;
        if (quiet == P->clear) {
            int32_t q = x - step * (P->clear - 1);
            *inner = step > 0 ? q + P->margin : q + 1 - P->margin;
            return 1;
        }
        x += step;
    }
    return 0;
}

static void find_side(const struct sg_glass *s, int64_t L, int32_t step, struct sg_glass_det *out)
{
    const struct sg_glass_params *P = &s->P;
    int32_t w = (int32_t)s->width, band = (int32_t)((int64_t)w * P->band_pct / 100);
    int64_t n = s->n, sat_thr = (int64_t)P->sat * n;
    int32_t run = 0, have_e1 = 0, have_e2 = 0, e1 = 0, e2 = 0, e2_kind = SG_GLASS_KIND_NONE;
    memset(out, 0, sizeof *out);
    for (int32_t k = 0; k < band; k++) {
        int32_t x = step > 0 ? k : w - 1 - k;
        if ((int64_t)s->colsum[x] >= sat_thr) { run++; continue; }
        if (!have_e1 && run > 0 && run <= P->glint_max) {
            int32_t quiet = 0;
            for (int32_t j = 0; j < P->glint_reach; j++) {
                int32_t xx = x + step * j;
                if (xx < 0 || xx >= w) break;
                quiet = glassy(s->colsum[xx], L, P) ? quiet + 1 : 0;
                if (quiet == P->clear) { have_e1 = 1; e1 = x - step * run; break; }
            }
        }
        run = 0;
        if (have_e2) continue;
        int32_t oa, ob, ia, ib;
        if (step > 0) { oa = x - P->gap - P->win; ob = x - P->gap; ia = x + P->gap; ib = x + P->gap + P->win; }
        else { oa = x + P->gap + 1; ob = x + P->gap + 1 + P->win; ia = x - P->gap - P->win + 1; ib = x - P->gap + 1; }
        if (oa < 0) oa = 0;
        if (ob > w) ob = w;
        if (ob - oa < P->win_min || ia < 0 || ib > w) continue;
        int64_t i = wmean(s, ia, ib);
        if (!glassy(i, L, P)) continue;
        int64_t o = wmean(s, oa, ob), st = abs64(o - i);
        if (st * 100 < (int64_t)P->step_pct * L || o >= (int64_t)(P->sat - 5) * n || o * 100 <= (int64_t)P->dark_pct * L)
            continue;
        if (s->satc[ob] - s->satc[oa]) continue;
        if (spread4(s, ia, ib) * 100 <= (int64_t)P->flat_pct * st && spread4(s, oa, ob) * 100 <= (int64_t)P->flat_pct * st) {
            /* 物理边：从外窗内端往里，第一个偏离外侧亮度超过半个台阶的列 */
            int32_t kk = step > 0 ? ob - 1 : oa;
            have_e2 = 1;
            e2 = x;
            e2_kind = o > i ? SG_GLASS_KIND_STEP_BRIGHT : SG_GLASS_KIND_STEP_DARK;
            for (int32_t j = 0; j < 2 * P->gap + P->win; j++) {
                if (kk < 0 || kk >= w) break;
                if (abs64((int64_t)s->colsum[kk] - o) * 2 > st) { e2 = kk; break; }
                kk += step;
            }
        }
    }
    int32_t inner;
    if (have_e1 && inner_from(s, L, e1, step, &inner) && inner >= 0 && inner <= w) {
        out->found = 1; out->edge = e1; out->kind = SG_GLASS_KIND_GLINT; out->inner = inner;
    } else if (have_e2 && inner_from(s, L, e2, step, &inner) && inner >= 0 && inner <= w) {
        out->found = 1; out->edge = e2; out->kind = e2_kind; out->inner = inner;
    }
}

static void roi_of(uint32_t width, struct sg_glass_block *b)
{
    int32_t x0 = b->left.state == SG_GLASS_PRESENT ? b->left.inner : 0;
    int32_t x1 = b->right.state == SG_GLASS_PRESENT ? b->right.inner : (int32_t)width;
    if (x1 <= x0) { x0 = 0; x1 = (int32_t)width; }
    b->roi_x0 = x0; b->roi_x1 = x1;
}

/* ---------- 对外接口 ---------- */

int sg_glass_open(struct sg_glass **out, uint32_t width, const struct sg_glass_params *params)
{
    struct sg_glass *s;
    if (!out) return -EINVAL;
    *out = NULL;
    s = calloc(1, sizeof *s);
    if (!s) return -ENOMEM;
    if (params) s->P = *params; else sg_glass_default_params(&s->P);
    if (s->P.win <= 0 || width < 4u * (uint32_t)s->P.win || width > (1u << 30) || s->P.confirm <= 0 || s->P.clear <= 0) {
        free(s);
        return -EINVAL;
    }
    s->width = width;
    s->colsum = calloc(width, sizeof *s->colsum);
    s->prefix = calloc((size_t)width + 1, sizeof *s->prefix);
    s->satc = calloc((size_t)width + 1, sizeof *s->satc);
    s->mid = calloc((size_t)width / 2 + 1, sizeof *s->mid);
    if (!s->colsum || !s->prefix || !s->satc || !s->mid || tracker_init(&s->trk[0], &s->P) || tracker_init(&s->trk[1], &s->P)) {
        sg_glass_close(s);
        return -ENOMEM;
    }
    *out = s;
    return 0;
}

void sg_glass_close(struct sg_glass *s)
{
    if (!s) return;
    tracker_free(&s->trk[0]);
    tracker_free(&s->trk[1]);
    free(s->colsum); free(s->prefix); free(s->satc); free(s->mid);
    free(s);
}

void sg_glass_reset(struct sg_glass *s)
{
    memset(s->colsum, 0, s->width * sizeof *s->colsum);
    s->n = 0;
    s->level_norm = 0;
    tracker_reset(&s->trk[0]);
    tracker_reset(&s->trk[1]);
    s->index = 0;
}

void sg_glass_add_row(struct sg_glass *s, const uint8_t *row)
{
    uint32_t *c = s->colsum;
    for (uint32_t x = 0; x < s->width; x++) c[x] += row[x];
    s->n++;
}

int sg_glass_end_block(struct sg_glass *s, uint64_t row0, uint64_t row1, struct sg_glass_block *out)
{
    if (!s || !out || s->n == 0) return -EINVAL;
    const struct sg_glass_params *P = &s->P;
    uint32_t w = s->width;
    int64_t n = s->n, prev = s->level_norm * n / 256;
    memset(out, 0, sizeof *out);
    int64_t L = glass_level(s, prev);
    s->prefix[0] = 0;
    s->satc[0] = 0;
    for (uint32_t x = 0; x < w; x++) {
        s->prefix[x + 1] = s->prefix[x] + s->colsum[x];
        s->satc[x + 1] = s->satc[x] + ((int64_t)s->colsum[x] >= (int64_t)P->sat * n);
    }
    if (L > 0) {
        find_side(s, L, +1, &out->det_left);
        find_side(s, L, -1, &out->det_right);
    }
    s->level_norm = L * 256 / n;
    out->index = s->index++;
    out->row0 = row0; out->row1 = row1;
    out->rows_used = s->n;
    out->level = (uint32_t)(L / n);
    tracker_update(&s->trk[0], &out->det_left, &out->left);
    tracker_update(&s->trk[1], &out->det_right, &out->right);
    roi_of(w, out);
    memset(s->colsum, 0, w * sizeof *s->colsum);
    s->n = 0;
    return 0;
}

static void finalize_side(struct tracker *t, struct sg_glass_block *blocks, size_t nb, int right)
{
    const struct sg_glass_params *P = t->P;
    size_t found = 0;
    static const struct sg_glass_side none = { SG_GLASS_SEARCH, -1, -1, SG_GLASS_KIND_NONE, 0, 0 };
    for (size_t i = 0; i < nb; i++) found += (right ? blocks[i].det_right : blocks[i].det_left).found != 0;
    if (nb == 0 || (int64_t)found * 100 < (int64_t)P->present_pct * (int64_t)nb) {
        for (size_t i = 0; i < nb; i++) *(right ? &blocks[i].right : &blocks[i].left) = none;
        return;
    }
    tracker_reset(t);
    size_t first = nb;
    for (size_t i = 0; i < nb; i++) {
        struct sg_glass_side *side = right ? &blocks[i].right : &blocks[i].left;
        tracker_update(t, right ? &blocks[i].det_right : &blocks[i].det_left, side);
        if (first == nb && side->state == SG_GLASS_PRESENT) first = i;
    }
    if (first == nb) {
        for (size_t i = 0; i < nb; i++) *(right ? &blocks[i].right : &blocks[i].left) = none;
        return;
    }
    struct sg_glass_side base = right ? blocks[first].right : blocks[first].left;
    base.held = 1; base.jumped = 0;
    for (size_t i = 0; i < first; i++) *(right ? &blocks[i].right : &blocks[i].left) = base;
    struct sg_glass_side last;
    int have_last = 0;
    for (size_t i = 0; i < nb; i++) {
        struct sg_glass_side *side = right ? &blocks[i].right : &blocks[i].left;
        if (side->state == SG_GLASS_PRESENT) { last = *side; have_last = 1; }
        else if (have_last) { *side = last; side->held = 1; side->jumped = 0; }
    }
}

int sg_glass_finalize(const struct sg_glass_params *params, uint32_t width, struct sg_glass_block *blocks, size_t n)
{
    struct sg_glass_params P;
    struct tracker t;
    if (n && !blocks) return -EINVAL;
    if (params) P = *params; else sg_glass_default_params(&P);
    if (P.confirm <= 0) return -EINVAL;
    if (tracker_init(&t, &P)) { tracker_free(&t); return -ENOMEM; }
    finalize_side(&t, blocks, n, 0);
    finalize_side(&t, blocks, n, 1);
    tracker_free(&t);
    for (size_t i = 0; i < n; i++) roi_of(width, &blocks[i]);
    return 0;
}

int sg_glass_classify(const struct sg_glass_block *b, double cx, int32_t near)
{
    if (cx < b->roi_x0 || cx >= b->roi_x1) return SG_GLASS_OUTSIDE;
    if ((b->left.state == SG_GLASS_PRESENT && cx < (double)b->roi_x0 + near) ||
        (b->right.state == SG_GLASS_PRESENT && cx >= (double)b->roi_x1 - near))
        return SG_GLASS_NEAR_EDGE;
    return SG_GLASS_INSIDE;
}

int sg_glass_x_um(const struct sg_glass_block *b, double cx, double um_per_px, double *out_um)
{
    if (b->left.state == SG_GLASS_PRESENT) { *out_um = (cx - b->left.edge) * um_per_px; return 0; }
    if (b->right.state == SG_GLASS_PRESENT) { *out_um = (cx - b->right.edge) * um_per_px; return 0; }
    return -1;
}
