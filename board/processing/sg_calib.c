/* SPDX-License-Identifier: MIT
 * sg_calib.c —— 见 sg_calib.h。函数名、步骤、常数都和 host/console/calib.py 对应，改动要两边一起。 */
#include "sg_calib.h"
#include "sg_err.h"
#include <math.h>
#include <stdlib.h>
#include <string.h>

#define PITCH_UM 1000.0
#define PI_D 3.14159265358979323846

static int cmp_d(const void *a, const void *b)
{
    double x = *(const double *)a, y = *(const double *)b;
    return x < y ? -1 : x > y;
}

/* np.median：排序，偶数个取中间两个的平均。v 会被排序。 */
static double median_inplace(double *v, int n)
{
    if (n <= 0) return NAN;
    qsort(v, (size_t)n, sizeof *v, cmp_d);
    return n % 2 ? v[n / 2] : 0.5 * (v[n / 2 - 1] + v[n / 2]);
}

static int fail(struct sg_calib_result *r, const char *msg)
{
    r->ok = 0;
    snprintf(r->error, sizeof r->error, "%s", msg);
    return -EINVAL;
}

/* ---------------------------------------------------------------- isolated */
static const double *g_sort_x;
static int cmp_idx_x(const void *a, const void *b)
{
    double x = g_sort_x[*(const int *)a], y = g_sort_x[*(const int *)b];
    if (x != y) return x < y ? -1 : 1;
    return *(const int *)a - *(const int *)b;
}

static int isolated(const double *x, const double *y, int n, unsigned char *keep)
{
    int *o = malloc((size_t)n * sizeof *o);
    if (!o) return -ENOMEM;
    for (int i = 0; i < n; ++i) o[i] = i;
    g_sort_x = x;
    qsort(o, (size_t)n, sizeof *o, cmp_idx_x);
    int lo = 0;
    for (int a = 0; a < n; ++a) {
        const int i = o[a];
        while (x[o[lo]] <= x[i] - 20.0) ++lo;
        int cnt = 0;
        for (int b = lo; b < n && x[o[b]] < x[i] + 20.0; ++b)
            if (fabs(x[o[b]] - x[i]) < 20.0 && fabs(y[o[b]] - y[i]) < 50.0) ++cnt;
        keep[i] = cnt == 1;
    }
    free(o);
    return 0;
}

/* ---------------------------------------------------------------- 最近邻、众数 */
/* mode 1：|dy|<60、20<dx<1500，取 dx 最小；mode 2：|dx|<lim、40<dy<3000，取 dy 最小 */
static void nearest(const double *px, const double *py, int n, double qx, double qy, int mode, double lim,
                    double *val, double *vx, double *vy)
{
    double best = INFINITY;
    int bi = 0;
    for (int j = 0; j < n; ++j) {
        const double dx = px[j] - qx, dy = py[j] - qy;
        double v;
        if (mode == 1) { if (!(fabs(dy) < 60 && dx > 20 && dx < 1500)) continue; v = dx; }
        else { if (!(fabs(dx) < lim && dy > 40 && dy < 3000)) continue; v = dy; }
        if (v < best) { best = v; bi = j; }
    }
    *val = best;
    *vx = px[bi] - qx;
    *vy = py[bi] - qy;
}

/* calib._mode：直方图（与 numpy.histogram 同样的分箱规则）里"最突出"的峰 */
static int mode_peak(const double *vals, int nv, double lo, double hi, double *out)
{
    enum { BINS = 400 };
    double *v = malloc((size_t)(nv ? nv : 1) * sizeof *v);
    if (!v) return -ENOMEM;
    int m = 0;
    for (int i = 0; i < nv; ++i)
        if (vals[i] >= lo && vals[i] <= hi) v[m++] = vals[i];
    if (m < 5) { free(v); return 1; }
    double edges[BINS + 1], hist[BINS] = {0}, sm[BINS], pad[BINS + 40], base[BINS];
    const double step = (hi - lo) / BINS, norm = BINS / (hi - lo);
    for (int i = 0; i < BINS; ++i) edges[i] = i * step + lo;
    edges[BINS] = hi;
    for (int i = 0; i < m; ++i) {
        long k = (long)((v[i] - lo) * norm);
        if (k == BINS) --k;
        if (v[i] < edges[k]) --k;
        if (v[i] >= edges[k + 1] && k != BINS - 1) ++k;
        hist[k] += 1;
    }
    for (int i = 0; i < BINS; ++i) sm[i] = hist[i] + (i ? hist[i - 1] : 0) + (i < BINS - 1 ? hist[i + 1] : 0);
    for (int i = 0; i < BINS + 40; ++i) pad[i] = sm[i < 20 ? 0 : (i - 20 >= BINS ? BINS - 1 : i - 20)];
    for (int k = 0; k < BINS; ++k) {
        double w[34];
        for (int i = 0; i < 17; ++i) { w[i] = pad[k + i]; w[17 + i] = pad[k + 24 + i]; }
        base[k] = median_inplace(w, 34);
    }
    int k = 0;
    for (int i = 1; i < BINS; ++i)
        if (sm[i] - base[i] > sm[k] - base[k]) k = i;
    const double c = 0.5 * (edges[k] + edges[k + 1]), tol = 0.05 * c + (hi - lo) / BINS * 2;
    int nn = 0;
    for (int i = 0; i < m; ++i)
        if (fabs(v[i] - c) < tol) v[nn++] = v[i];
    *out = nn ? median_inplace(v, nn) : c;
    free(v);
    return 0;
}

static int estimate_basis(const double *px, const double *py, int n, double a1[2], double a2[2], struct sg_calib_result *r)
{
    const int nq = n <= 4000 ? n : 4000;
    double *qv = malloc((size_t)nq * 3 * sizeof *qv), *fin = malloc((size_t)nq * sizeof *fin), *tmp = malloc((size_t)nq * sizeof *tmp);
    int ret = 0;
    if (!qv || !fin || !tmp) { ret = -ENOMEM; goto out; }
    double pk, px_mode = 0;
    for (int pass = 0; pass < 2; ++pass) {
        const double lim = pass ? 0.3 * px_mode : 0;   /* 第二遍的 |dx| 限制用第一遍的众数（calib.py 里的 px） */
        int nf = 0;
        for (int i = 0; i < nq; ++i) {
            const int q = n <= 4000 ? i : (int)(((long long)i * (n - 1)) / 3999);
            nearest(px, py, n, px[q], py[q], pass ? 2 : 1, pass ? lim : 0, &qv[3 * i], &qv[3 * i + 1], &qv[3 * i + 2]);
            if (isfinite(qv[3 * i])) fin[nf++] = qv[3 * i];
        }
        const double lo = pass ? 40 : 20, hi = pass ? 3000 : 1500;
        int m = mode_peak(fin, nf, lo, hi, &pk);
        if (m < 0) { ret = m; goto out; }
        if (m > 0) { ret = fail(r, pass ? "no vertical pitch found: need at least two rows of dots" : "no horizontal pitch found: too few dots or not a 1 mm lattice"); goto out; }
        const double rel = pass ? 0.12 : 0.1;
        double *dst = pass ? a2 : a1;
        for (int comp = 0; comp < 2; ++comp) {
            int k = 0;
            for (int i = 0; i < nq; ++i)
                if (fabs(qv[3 * i] - pk) < rel * pk) tmp[k++] = qv[3 * i + 1 + comp];
            if (!k) { ret = fail(r, "lattice basis is empty"); goto out; }
            dst[comp] = median_inplace(tmp, k);
        }
        if (!pass) px_mode = pk;
    }
out:
    free(qv);
    free(fin);
    free(tmp);
    return ret;
}

/* ---------------------------------------------------------------- 认点阵 */
struct cellkey { int64_t gx, gy; int i; };
static int cmp_cell(const void *a, const void *b)
{
    const struct cellkey *p = a, *q = b;
    if (p->gx != q->gx) return p->gx < q->gx ? -1 : 1;
    if (p->gy != q->gy) return p->gy < q->gy ? -1 : 1;
    return p->i - q->i;
}

struct lattice {
    const double *x, *y;
    int n;
    double cell, cellv;
    struct cellkey *keys;
    /* (m, n) → 点 的哈希集合（每次 grow 用新的 stamp，不用清空） */
    int64_t *hm, *hn;
    uint32_t *hstamp, hmask, stamp;
};

static int find_cell(const struct lattice *L, int64_t gx, int64_t gy)
{
    int lo = 0, hi = L->n;
    while (lo < hi) {
        int mid = (lo + hi) / 2;
        const struct cellkey *k = &L->keys[mid];
        if (k->gx < gx || (k->gx == gx && k->gy < gy)) lo = mid + 1;
        else hi = mid;
    }
    return lo;
}

static int near_pt(const struct lattice *L, double x, double y, double tx, double ty)
{
    int best = -1;
    double bd = 1e18;
    const int64_t cx = (int64_t)floor(x / L->cell), cy = (int64_t)floor(y / L->cellv);
    for (int64_t gx = cx - 1; gx <= cx + 1; ++gx)
        for (int64_t gy = cy - 1; gy <= cy + 1; ++gy)
            for (int s = find_cell(L, gx, gy); s < L->n && L->keys[s].gx == gx && L->keys[s].gy == gy; ++s) {
                const int k = L->keys[s].i;
                const double ex = fabs(L->x[k] - x), ey = fabs(L->y[k] - y);
                if (ex <= tx && ey <= ty) {
                    const double dd = (ex / tx) * (ex / tx) + (ey / ty) * (ey / ty);
                    if (dd < bd) { best = k; bd = dd; }
                }
            }
    return best;
}

static uint32_t hslot(const struct lattice *L, int64_t m, int64_t n)
{
    uint64_t h = (uint64_t)(m * 1000003LL) ^ (uint64_t)(n * 999983LL);
    h ^= h >> 29;
    h *= 0xBF58476D1CE4E5B9ull;
    h ^= h >> 32;
    uint32_t s = (uint32_t)h & L->hmask;
    while (L->hstamp[s] == L->stamp && !(L->hm[s] == m && L->hn[s] == n)) s = (s + 1) & L->hmask;
    return s;
}

static int index_lattice(const double *x, const double *y, int n, const double a1[2], const double a2[2],
                         int64_t (*idx)[2], struct sg_calib_result *r)
{
    struct lattice L = {x, y, n, fmax(fabs(a1[0]), 30.0), fmax(fabs(a2[1]), 30.0), NULL, NULL, NULL, NULL, 0, 0};
    uint32_t hcap = 1;
    while (hcap < 4u * (uint32_t)n + 16) hcap <<= 1;
    L.hmask = hcap - 1;
    L.keys = malloc((size_t)n * sizeof *L.keys);
    L.hm = malloc((size_t)hcap * sizeof *L.hm);
    L.hn = malloc((size_t)hcap * sizeof *L.hn);
    L.hstamp = calloc(hcap, sizeof *L.hstamp);
    int *lab = malloc((size_t)n * sizeof *lab), *queue = malloc((size_t)n * sizeof *queue);
    int *members = malloc((size_t)n * sizeof *members), *best = malloc((size_t)n * sizeof *best);
    int64_t (*tidx)[2] = malloc((size_t)n * sizeof *tidx);
    int ret = 0, nbest = 0;
    if (!L.keys || !L.hm || !L.hn || !L.hstamp || !lab || !queue || !members || !best || !tidx) { ret = -ENOMEM; goto out; }
    for (int i = 0; i < n; ++i) {
        L.keys[i] = (struct cellkey){(int64_t)floor(x[i] / L.cell), (int64_t)floor(y[i] / L.cellv), i};
        lab[i] = -1;
        tidx[i][0] = tidx[i][1] = SG_CALIB_NONE;
    }
    qsort(L.keys, (size_t)n, sizeof *L.keys, cmp_cell);
    const double tol1x = 0.2 * fabs(a1[0]), tol1y = fmax(12.0, 0.06 * fabs(a2[1]));
    const double tol2x = 0.2 * fabs(a1[0]), tol2y = 0.15 * fabs(a2[1]);
    const double steps[4][4] = {{1, 0, a1[0], a1[1]}, {-1, 0, -a1[0], -a1[1]}, {0, 1, a2[0], a2[1]}, {0, -1, -a2[0], -a2[1]}};
    for (int k = 0; k < n; ++k) {
        if (lab[k] >= 0) continue;
        if (near_pt(&L, x[k] + a1[0], y[k] + a1[1], tol1x, tol1y) < 0 || near_pt(&L, x[k] - a1[0], y[k] - a1[1], tol1x, tol1y) < 0 ||
            near_pt(&L, x[k] + a2[0], y[k] + a2[1], tol2x, tol2y) < 0 || near_pt(&L, x[k] - a2[0], y[k] - a2[1], tol2x, tol2y) < 0)
            continue;
        /* grow(k, k) */
        ++L.stamp;
        int nq = 0, nm = 0;
        lab[k] = k;
        tidx[k][0] = tidx[k][1] = 0;
        uint32_t s0 = hslot(&L, 0, 0);
        L.hstamp[s0] = L.stamp; L.hm[s0] = 0; L.hn[s0] = 0;
        queue[nq++] = k;
        members[nm++] = k;
        while (nq) {
            const int cur = queue[--nq];
            const int64_t m = tidx[cur][0], nn = tidx[cur][1];
            for (int d = 0; d < 4; ++d) {
                const int64_t km = m + (int64_t)steps[d][0], kn = nn + (int64_t)steps[d][1];
                uint32_t s = hslot(&L, km, kn);
                if (L.hstamp[s] == L.stamp) continue;          /* key in taken */
                const int j = d < 2 ? near_pt(&L, x[cur] + steps[d][2], y[cur] + steps[d][3], tol1x, tol1y)
                                    : near_pt(&L, x[cur] + steps[d][2], y[cur] + steps[d][3], tol2x, tol2y);
                if (j < 0 || lab[j] >= 0) continue;
                lab[j] = k;
                tidx[j][0] = km;
                tidx[j][1] = kn;
                L.hstamp[s] = L.stamp; L.hm[s] = km; L.hn[s] = kn;
                queue[nq++] = j;
                members[nm++] = j;
            }
        }
        if (nm > nbest) { memcpy(best, members, (size_t)nm * sizeof *best); nbest = nm; }
    }
    if (nbest < 12) { ret = fail(r, "no connected 1 mm lattice found"); goto out; }
    for (int i = 0; i < n; ++i) idx[i][0] = idx[i][1] = SG_CALIB_NONE;
    for (int i = 0; i < nbest; ++i) { idx[best[i]][0] = tidx[best[i]][0]; idx[best[i]][1] = tidx[best[i]][1]; }
out:
    free(L.keys); free(L.hm); free(L.hn); free(L.hstamp);
    free(lab); free(queue); free(members); free(best); free(tidx);
    return ret;
}

/* ---------------------------------------------------------------- 拟合 */
/* 小方阵 Gauss 消元（部分选主元），long double */
static int solve(long double *A, long double *b, int k)
{
    for (int c = 0; c < k; ++c) {
        int p = c;
        for (int i = c + 1; i < k; ++i) if (fabsl(A[i * k + c]) > fabsl(A[p * k + c])) p = i;
        if (A[p * k + c] == 0) return -1;
        if (p != c) {
            for (int j = 0; j < k; ++j) { long double t = A[c * k + j]; A[c * k + j] = A[p * k + j]; A[p * k + j] = t; }
            long double t = b[c]; b[c] = b[p]; b[p] = t;
        }
        for (int i = c + 1; i < k; ++i) {
            long double f = A[i * k + c] / A[c * k + c];
            for (int j = c; j < k; ++j) A[i * k + j] -= f * A[c * k + j];
            b[i] -= f * b[c];
        }
    }
    for (int c = k - 1; c >= 0; --c) {
        for (int j = c + 1; j < k; ++j) b[c] -= A[c * k + j] * b[j];
        b[c] /= A[c * k + c];
    }
    return 0;
}

/* MAD 规则：本轮的 keep → new；返回是否与 keep 相同 */
static int mad_update(const double *res, const unsigned char *keep, unsigned char *nw, int n, double *tmp)
{
    int k = 0;
    for (int i = 0; i < n; ++i) if (keep[i]) tmp[k++] = res[i];
    const double med = median_inplace(tmp, k);
    k = 0;
    for (int i = 0; i < n; ++i) if (keep[i]) tmp[k++] = fabs(res[i] - med);
    const double mad = 1.4826 * median_inplace(tmp, k), lim = fmax(3 * mad, 0.3);
    int same = 1;
    for (int i = 0; i < n; ++i) { nw[i] = fabs(res[i]) <= lim; if (nw[i] != keep[i]) same = 0; }
    return same;
}

/* 横向：x = a11 m + a12 n + i0（calib._robust_lstsq，4 轮） */
static void robust_x(const double *m, const double *nn, const double *x, int n, double coef[3], double *res,
                     unsigned char *keep, unsigned char *nw, double *tmp)
{
    for (int i = 0; i < n; ++i) keep[i] = 1;
    for (int round = 0; round < 4; ++round) {
        long double A[9] = {0}, b[3] = {0};
        for (int i = 0; i < n; ++i) {
            if (!keep[i]) continue;
            const long double v[3] = {m[i], nn[i], 1};
            for (int r = 0; r < 3; ++r) { for (int c = 0; c < 3; ++c) A[r * 3 + c] += v[r] * v[c]; b[r] += v[r] * x[i]; }
        }
        solve(A, b, 3);
        for (int r = 0; r < 3; ++r) coef[r] = (double)b[r];
        for (int i = 0; i < n; ++i) res[i] = x[i] - (coef[0] * m[i] + coef[1] * nn[i] + coef[2]);
        int same = mad_update(res, keep, nw, n, tmp);
        if (same) break;
        memcpy(keep, nw, (size_t)n);
    }
}

/* 纵向：y = a21 m + c(排)。闭式解（排内回归），没有保留点的排 c = 0（与 lstsq 最小范数解一致） */
static void robust_y(const double *m, const int *row, int nrows, const double *y, int n, double *a21, double *c,
                     double *res, unsigned char *keep, unsigned char *nw, double *tmp)
{
    long double *sm = malloc((size_t)nrows * sizeof *sm), *sy = malloc((size_t)nrows * sizeof *sy);
    int *cnt = malloc((size_t)nrows * sizeof *cnt);
    for (int i = 0; i < n; ++i) keep[i] = 1;
    for (int round = 0; round < 4; ++round) {
        for (int k = 0; k < nrows; ++k) { sm[k] = sy[k] = 0; cnt[k] = 0; }
        for (int i = 0; i < n; ++i) if (keep[i]) { sm[row[i]] += m[i]; sy[row[i]] += y[i]; cnt[row[i]]++; }
        long double num = 0, den = 0;
        for (int i = 0; i < n; ++i) {
            if (!keep[i]) continue;
            const long double dm = m[i] - sm[row[i]] / cnt[row[i]], dy = y[i] - sy[row[i]] / cnt[row[i]];
            num += dm * dy;
            den += dm * dm;
        }
        *a21 = den > 0 ? (double)(num / den) : 0.0;
        for (int k = 0; k < nrows; ++k) c[k] = cnt[k] ? (double)(sy[k] / cnt[k] - (long double)*a21 * sm[k] / cnt[k]) : 0.0;
        for (int i = 0; i < n; ++i) res[i] = y[i] - (*a21 * m[i] + c[row[i]]);
        int same = mad_update(res, keep, nw, n, tmp);
        if (same) break;
        memcpy(keep, nw, (size_t)n);
    }
    free(sm); free(sy); free(cnt);
}

static double quantile_sorted(const double *s, int n, double p)
{
    const double pos = (n - 1) * p;
    const int lo = (int)floor(pos);
    const double f = pos - lo;
    return lo + 1 < n ? s[lo] + f * (s[lo + 1] - s[lo]) : s[lo];
}

static int fit(const double *X, const double *Y, int npts, int64_t (*idx)[2], double line_rate, int width,
               struct sg_calib_result *r)
{
    (void)width;
    int n = 0;
    for (int i = 0; i < npts; ++i) if (idx[i][0] > SG_CALIB_NONE) ++n;
    if (n < 12) return fail(r, "too few lattice dots (need 12)");
    double *x = malloc((size_t)n * sizeof *x), *y = malloc((size_t)n * sizeof *y), *m = malloc((size_t)n * sizeof *m);
    double *nn = malloc((size_t)n * sizeof *nn), *resx = malloc((size_t)n * sizeof *resx), *resy = malloc((size_t)n * sizeof *resy);
    double *tmp = malloc((size_t)n * sizeof *tmp), *rows = malloc((size_t)n * sizeof *rows), *c = NULL;
    unsigned char *kx = malloc((size_t)n), *ky = malloc((size_t)n), *nw = malloc((size_t)n), *keep = malloc((size_t)n);
    int *row = malloc((size_t)n * sizeof *row), ret = 0;
    double (*gaps)[2] = NULL;
    if (!x || !y || !m || !nn || !resx || !resy || !tmp || !rows || !kx || !ky || !nw || !keep || !row) { ret = -ENOMEM; goto out; }
    for (int i = 0, k = 0; i < npts; ++i)
        if (idx[i][0] > SG_CALIB_NONE) { x[k] = X[i]; y[k] = Y[i]; m[k] = (double)idx[i][0]; nn[k] = (double)idx[i][1]; ++k; }
    /* 排号去重排序（np.unique） */
    memcpy(rows, nn, (size_t)n * sizeof *rows);
    qsort(rows, (size_t)n, sizeof *rows, cmp_d);
    int nrows = 0;
    for (int i = 0; i < n; ++i) if (!nrows || rows[i] != rows[nrows - 1]) rows[nrows++] = rows[i];
    memcpy(tmp, m, (size_t)n * sizeof *tmp);
    qsort(tmp, (size_t)n, sizeof *tmp, cmp_d);
    int ncols = 0;
    for (int i = 0; i < n; ++i) if (!i || tmp[i] != tmp[i - 1]) ++ncols;
    if (nrows < 2 || ncols < 2) { ret = fail(r, "lattice needs at least two rows and two columns"); goto out; }
    for (int i = 0; i < n; ++i) {
        int lo = 0, hi = nrows;
        while (lo < hi) { int mid = (lo + hi) / 2; if (rows[mid] < nn[i]) lo = mid + 1; else hi = mid; }
        row[i] = lo;
    }
    double cx[3];
    robust_x(m, nn, x, n, cx, resx, kx, nw, tmp);
    const double a11 = cx[0], a12 = cx[1];
    c = malloc((size_t)nrows * sizeof *c);
    gaps = malloc((size_t)nrows * sizeof *gaps);
    if (!c || !gaps) { ret = -ENOMEM; goto out; }
    double a21;
    robust_y(m, row, nrows, y, n, &a21, c, resy, ky, nw, tmp);
    int used = 0;
    for (int i = 0; i < n; ++i) { keep[i] = kx[i] && ky[i]; used += keep[i]; }
    int *counts = calloc((size_t)nrows, sizeof *counts);
    if (!counts) { ret = -ENOMEM; goto out; }
    for (int i = 0; i < n; ++i) if (keep[i]) counts[row[i]]++;
    int ng = 0;
    for (int k = 0; k + 1 < nrows; ++k)
        if (rows[k + 1] - rows[k] == 1 && counts[k] >= 3 && counts[k + 1] >= 3) { gaps[ng][0] = 0.5 * (c[k] + c[k + 1]); gaps[ng][1] = c[k + 1] - c[k]; ++ng; }
    free(counts);
    if (!ng) { ret = fail(r, "no two adjacent rows with 3+ dots each: cannot measure vertical size"); goto out; }
    for (int k = 0; k < ng; ++k) tmp[k] = gaps[k][1];
    const double a22 = median_inplace(tmp, ng);
    const double alpha = atan2(-a12, a11), beta = alpha - atan(a21 / a22);
    const double px_um = PITCH_UM * cos(alpha) / (a11 * cos(beta));
    const double k_row = PITCH_UM * (cos(alpha) + sin(alpha) * tan(beta)), row_um = k_row / a22;
    double rmin = INFINITY, rmax = -INFINITY, rsum = 0, rsq = 0;
    r->profile = malloc((size_t)ng * sizeof *r->profile);
    if (!r->profile) { ret = -ENOMEM; goto out; }
    for (int k = 0; k < ng; ++k) {
        const double v = k_row / gaps[k][1];
        r->profile[k][0] = gaps[k][0];
        r->profile[k][1] = v;
        rmin = fmin(rmin, v); rmax = fmax(rmax, v); rsum += v;
    }
    const double rmean = rsum / ng;
    for (int k = 0; k < ng; ++k) rsq += (r->profile[k][1] - rmean) * (r->profile[k][1] - rmean);
    r->nprofile = ng;
    /* 镜头：按列号把横向残差拟合成三次多项式（与 np.polyfit 同一个最小二乘解；这里先把列号标准化） */
    int nk = 0;
    for (int i = 0; i < n; ++i) if (keep[i]) tmp[nk++] = m[i];
    qsort(tmp, (size_t)nk, sizeof *tmp, cmp_d);
    int uk = 0;
    for (int i = 0; i < nk; ++i) if (!i || tmp[i] != tmp[i - 1]) ++uk;
    r->has_lens = 0;
    if (uk >= 8) {
        long double mu = 0, sc = 0;
        for (int i = 0; i < nk; ++i) mu += tmp[i];
        mu /= nk;
        for (int i = 0; i < nk; ++i) sc = fmaxl(sc, fabsl(tmp[i] - mu));
        long double A[16] = {0}, b[4] = {0};
        for (int i = 0; i < n; ++i) {
            if (!keep[i]) continue;
            const long double t = (m[i] - mu) / sc, v[4] = {1, t, t * t, t * t * t};
            for (int p = 0; p < 4; ++p) { for (int q = 0; q < 4; ++q) A[p * 4 + q] += v[p] * v[q]; b[p] += v[p] * resx[i]; }
        }
        if (!solve(A, b, 4)) {
            const double qs[3] = {quantile_sorted(tmp, nk, 0.05), quantile_sorted(tmp, nk, 0.5), quantile_sorted(tmp, nk, 0.95)};
            for (int j = 0; j < 3; ++j) {
                const long double t = (qs[j] - mu) / sc;
                const double d = (double)((b[1] + 2 * b[2] * t + 3 * b[3] * t * t) / sc);
                r->lens_x_px[j] = a11 * qs[j] + cx[2];
                r->lens_um_per_px[j] = PITCH_UM * cos(alpha) / ((a11 + d) * cos(beta));
            }
            double dev = 0;
            for (int j = 0; j < 50; ++j) {
                const double mv = j == 49 ? tmp[nk - 1] : tmp[0] + j * (tmp[nk - 1] - tmp[0]) / 49.0;
                const long double t = (mv - mu) / sc;
                dev = fmax(dev, fabs((double)(b[0] + t * (b[1] + t * (b[2] + t * b[3])))));
            }
            r->lens_max_dev_px = dev;
            r->has_lens = 1;
        }
    }
    double sx2 = 0, sy2 = 0;
    for (int i = 0; i < n; ++i) if (keep[i]) { sx2 += resx[i] * resx[i]; sy2 += resy[i] * resy[i]; }
    r->um_per_px = px_um;
    r->um_per_row = row_um;
    r->um_per_row_min = rmin;
    r->um_per_row_max = rmax;
    r->um_per_row_std = sqrt(rsq / ng);
    r->plate_angle_deg = alpha * 180.0 / PI_D;
    r->camera_tilt_deg = beta * 180.0 / PI_D;
    r->aspect = row_um / px_um;
    r->line_rate = line_rate;
    r->speed_mm_s = line_rate > 0 ? row_um * line_rate / 1000.0 : 0;
    r->dots_found = npts;
    r->dots_on_lattice = n;
    r->dots_used = used;
    r->lattice_cols = ncols;
    r->lattice_rows = nrows;
    r->rms_x_px = sqrt(sx2 / used);
    r->rms_y_rows = sqrt(sy2 / used);
    r->a11 = a11; r->a12 = a12; r->a21 = a21; r->a22 = a22;
    r->origin_x = cx[2];
    r->origin_y = c[0];
    r->ok = 1;
out:
    free(x); free(y); free(m); free(nn); free(resx); free(resy); free(tmp); free(rows); free(c);
    free(kx); free(ky); free(nw); free(keep); free(row); free(gaps);
    return ret;
}

int sg_calib_points(const double *x, const double *y, int n, double line_rate, int width, struct sg_calib_result *r)
{
    memset(r, 0, sizeof *r);
    if (n < 12) return fail(r, "too few dark dots for calibration (need 12)");
    unsigned char *iso = malloc((size_t)n);
    int ni = 0, ret;
    double *ix = NULL, *iy = NULL;
    int64_t (*iidx)[2] = NULL;
    r->idx = malloc((size_t)n * sizeof *r->idx);
    if (!iso || !r->idx) { ret = -ENOMEM; goto out; }
    if ((ret = isolated(x, y, n, iso))) goto out;
    for (int i = 0; i < n; ++i) ni += iso[i];
    if (ni < 12) { ret = fail(r, "too few isolated dots for calibration (need 12)"); goto out; }
    ix = malloc((size_t)ni * sizeof *ix);
    iy = malloc((size_t)ni * sizeof *iy);
    iidx = malloc((size_t)ni * sizeof *iidx);
    if (!ix || !iy || !iidx) { ret = -ENOMEM; goto out; }
    for (int i = 0, k = 0; i < n; ++i) if (iso[i]) { ix[k] = x[i]; iy[k] = y[i]; ++k; }
    double a1[2], a2[2];
    if ((ret = estimate_basis(ix, iy, ni, a1, a2, r))) goto out;
    if ((ret = index_lattice(ix, iy, ni, a1, a2, iidx, r))) goto out;
    for (int i = 0, k = 0; i < n; ++i) {
        if (iso[i]) { r->idx[i][0] = iidx[k][0]; r->idx[i][1] = iidx[k][1]; ++k; }
        else r->idx[i][0] = r->idx[i][1] = SG_CALIB_NONE;
    }
    ret = fit(x, y, n, r->idx, line_rate, width, r);
    r->basis[0][0] = a1[0]; r->basis[0][1] = a1[1];
    r->basis[1][0] = a2[0]; r->basis[1][1] = a2[1];
out:
    free(iso); free(ix); free(iy); free(iidx);
    if (ret && !r->error[0]) snprintf(r->error, sizeof r->error, "error %d", ret);
    return ret;
}

void sg_calib_free(struct sg_calib_result *r)
{
    free(r->profile);
    free(r->idx);
    r->profile = NULL;
    r->idx = NULL;
}

void sg_calib_write_json(FILE *f, const struct sg_calib_result *r, const double *x, const double *y, int n, int with_lattice)
{
    if (!r->ok) {
        fprintf(f, "{\"ok\":false,\"error\":\"%s\"}", r->error);
        return;
    }
    fprintf(f, "{\"ok\":true,\"schema\":\"calibration-v1\",\"um_per_px\":%.10g,\"um_per_row\":%.10g,"
            "\"um_per_row_min\":%.10g,\"um_per_row_max\":%.10g,\"um_per_row_std\":%.10g,"
            "\"plate_angle_deg\":%.10g,\"camera_tilt_deg\":%.10g,\"aspect\":%.10g,",
            r->um_per_px, r->um_per_row, r->um_per_row_min, r->um_per_row_max, r->um_per_row_std,
            r->plate_angle_deg, r->camera_tilt_deg, r->aspect);
    if (r->line_rate > 0) fprintf(f, "\"line_rate\":%.10g,\"speed_mm_s\":%.10g,", r->line_rate, r->speed_mm_s);
    else fprintf(f, "\"line_rate\":null,\"speed_mm_s\":null,");
    fprintf(f, "\"dots_found\":%d,\"dots_on_lattice\":%d,\"dots_used\":%d,\"lattice_cols\":%d,\"lattice_rows\":%d,"
            "\"rms_x_px\":%.10g,\"rms_y_rows\":%.10g,\"a\":[[%.12g,%.12g],[%.12g,%.12g]],\"origin_px\":[%.12g,%.12g],"
            "\"basis\":[[%.12g,%.12g],[%.12g,%.12g]],",
            r->dots_found, r->dots_on_lattice, r->dots_used, r->lattice_cols, r->lattice_rows, r->rms_x_px, r->rms_y_rows,
            r->a11, r->a12, r->a21, r->a22, r->origin_x, r->origin_y,
            r->basis[0][0], r->basis[0][1], r->basis[1][0], r->basis[1][1]);
    if (r->has_lens)
        fprintf(f, "\"lens\":{\"x_px\":[%.10g,%.10g,%.10g],\"um_per_px\":[%.10g,%.10g,%.10g],\"max_dev_px\":%.10g},",
                r->lens_x_px[0], r->lens_x_px[1], r->lens_x_px[2], r->lens_um_per_px[0], r->lens_um_per_px[1],
                r->lens_um_per_px[2], r->lens_max_dev_px);
    else fprintf(f, "\"lens\":null,");
    fprintf(f, "\"row_profile\":[");
    for (int k = 0; k < r->nprofile; ++k) fprintf(f, "%s[%.10g,%.10g]", k ? "," : "", r->profile[k][0], r->profile[k][1]);
    fprintf(f, "]");
    if (with_lattice) {
        fprintf(f, ",\"lattice\":[");
        int first = 1;
        for (int i = 0; i < n; ++i)
            if (r->idx[i][0] > SG_CALIB_NONE) {
                fprintf(f, "%s[%.3f,%.3f,%lld,%lld]", first ? "" : ",", x[i], y[i], (long long)r->idx[i][0], (long long)r->idx[i][1]);
                first = 0;
            }
        fprintf(f, "]");
    }
    fprintf(f, "}");
}
