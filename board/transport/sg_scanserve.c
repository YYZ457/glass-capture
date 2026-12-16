/* SPDX-License-Identifier: MIT
 * sg_scanserve.c —— 见 sg_scanserve.h。只用 stdio / dirent，电脑上（MinGW）也能编来测。 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "sg_scanserve.h"
#include "sg_scanres.h"
#include "sg_err.h"
#include <dirent.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#if defined(__aarch64__)
#include <arm_neon.h>
#endif

#ifdef _WIN32
#define seek64(f, off, wh) _fseeki64((f), (__int64)(off), (wh))
#define tell64(f) ((int64_t)_ftelli64(f))
#else
#define seek64(f, off, wh) fseeko((f), (off_t)(off), (wh))
#define tell64(f) ((int64_t)ftello(f))
#endif

enum { K_MIN = 0, K_MEAN = 1, K_MAX = 2 };

/* ---------------------------------------------------------------- 小工具 */

struct buf { uint8_t *p; size_t n, cap; int oom; };

static int buf_reserve(struct buf *b, size_t extra)
{
    if (b->oom) return -ENOMEM;
    if (b->n + extra <= b->cap) return 0;
    size_t cap = b->cap ? b->cap : 4096;
    while (cap < b->n + extra) cap *= 2;
    uint8_t *p = realloc(b->p, cap);
    if (!p) { b->oom = 1; return -ENOMEM; }
    b->p = p;
    b->cap = cap;
    return 0;
}

static void buf_add(struct buf *b, const void *d, size_t n)
{
    if (buf_reserve(b, n)) return;
    memcpy(b->p + b->n, d, n);
    b->n += n;
}

static void buf_printf(struct buf *b, const char *fmt, ...)
{
    char tmp[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(tmp, sizeof tmp, fmt, ap);
    va_end(ap);
    if (n < 0) { b->oom = 1; return; }
    if ((size_t)n >= sizeof tmp) { b->oom = 1; return; }    /* 这里只拼短字段 */
    buf_add(b, tmp, (size_t)n);
}

static void put_u32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }
static void put_u16(uint8_t *p, uint16_t v) { memcpy(p, &v, 2); }

static double ms_now(void)
{
#ifdef _WIN32
    return (double)clock() * 1e3 / CLOCKS_PER_SEC;
#else
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec * 1e-6;
#endif
}

int sgs_name_ok(const char *name)
{
    size_t n = strlen(name);
    if (n < 21 || n > 40 || strncmp(name, "glass-", 6)) return 0;
    for (size_t i = 6; i < n; ++i)
        if (!((name[i] >= '0' && name[i] <= '9') || name[i] == '-')) return 0;
    return name[n - 1] != '-';
}

void sgs_crop_box(double cx, double cy, uint32_t size, uint32_t width, uint64_t height,
                  uint32_t *x0, uint64_t *y0, uint32_t *w, uint32_t *h)
{
    *w = size < width ? size : width;
    *h = (uint32_t)(size < height ? size : height);
    double xs = floor(cx + 0.5) - (double)(*w / 2), ys = floor(cy + 0.5) - (double)(*h / 2);
    if (xs < 0) xs = 0;
    if (ys < 0) ys = 0;
    if (xs > (double)(width - *w)) xs = (double)(width - *w);
    if (ys > (double)(height - *h)) ys = (double)(height - *h);
    *x0 = (uint32_t)xs;
    *y0 = (uint64_t)ys;
}

/* ---------------------------------------------------------------- PGM */

struct pgm { FILE *f; uint32_t w; uint64_t h, off, bytes; };

static int parse_pgm_header(const uint8_t *b, size_t n, uint32_t *w, uint64_t *h, uint64_t *off)
{
    uint64_t v[3];
    size_t i = 2;
    if (n < 8 || b[0] != 'P' || b[1] != '5') return -EPROTO;
    for (int k = 0; k < 3; ++k) {
        while (i < n && (b[i] == ' ' || b[i] == '\t' || b[i] == '\n' || b[i] == '\r' || b[i] == '#')) {
            if (b[i] == '#') { while (i < n && b[i] != '\n') ++i; } else ++i;
        }
        if (i >= n || b[i] < '0' || b[i] > '9') return -EPROTO;
        uint64_t x = 0;
        int digits = 0;
        while (i < n && b[i] >= '0' && b[i] <= '9' && digits < 15) { x = x * 10 + (uint64_t)(b[i] - '0'); ++i; ++digits; }
        v[k] = x;
    }
    if (i >= n || !(b[i] == ' ' || b[i] == '\n' || b[i] == '\r' || b[i] == '\t')) return -EPROTO;
    if (v[2] != 255 || v[0] == 0 || v[0] > 65535 || v[1] == 0) return -EPROTO;
    *w = (uint32_t)v[0];
    *h = v[1];
    *off = i + 1;
    return 0;
}

static int pgm_open(const char *path, struct pgm *p)
{
    uint8_t head[64];
    memset(p, 0, sizeof *p);
    p->f = fopen(path, "rb");
    if (!p->f) return -ENOENT;
    size_t n = fread(head, 1, sizeof head, p->f);
    int ret = parse_pgm_header(head, n, &p->w, &p->h, &p->off);
    if (!ret && (seek64(p->f, 0, SEEK_END) || tell64(p->f) < 0)) ret = -EIO;
    if (!ret) {
        p->bytes = (uint64_t)tell64(p->f);
        if (p->off + (uint64_t)p->w * p->h != p->bytes) ret = -EPROTO;
    }
    if (ret) { fclose(p->f); p->f = NULL; }
    return ret;
}

static void pgm_close(struct pgm *p) { if (p->f) fclose(p->f); p->f = NULL; }

/* 第 y 行起 n 行、列 [x, x+w) → out（行距 w）。 */
static int read_rows(struct pgm *p, uint64_t y, uint32_t x, uint32_t w, uint32_t n, uint8_t *out)
{
    if (x == 0 && w == p->w) {
        if (seek64(p->f, p->off + y * p->w, SEEK_SET)) return -EIO;
        return fread(out, (size_t)w, n, p->f) == n ? 0 : -EIO;
    }
    for (uint32_t i = 0; i < n; ++i) {
        if (seek64(p->f, p->off + (y + i) * p->w + x, SEEK_SET) || fread(out + (size_t)i * w, 1, w, p->f) != w) return -EIO;
    }
    return 0;
}

/* ---------------------------------------------------------------- 池化 */

/* 一行里每 f 列一格：更新每格的最小、最大、和。 */
static void tile_row(const uint8_t *row, uint32_t f, uint32_t ow, uint8_t *mn, uint8_t *mx, uint32_t *sum)
{
#if defined(__aarch64__)
    if (f == 16) {
        for (uint32_t t = 0; t < ow; ++t) {
            const uint8x16_t v = vld1q_u8(row + (size_t)t * 16);
            const uint8_t a = vminvq_u8(v), b = vmaxvq_u8(v);
            if (a < mn[t]) mn[t] = a;
            if (b > mx[t]) mx[t] = b;
            sum[t] += vaddlvq_u8(v);
        }
        return;
    }
#endif
    for (uint32_t t = 0; t < ow; ++t) {
        const uint8_t *q = row + (size_t)t * f;
        uint8_t a = mn[t], b = mx[t];
        uint32_t s = 0;
        for (uint32_t j = 0; j < f; ++j) {
            const uint8_t v = q[j];
            if (v < a) a = v;
            if (v > b) b = v;
            s += v;
        }
        mn[t] = a;
        mx[t] = b;
        sum[t] += s;
    }
}

/* rows 行 × (ow·f) 列 → 一行输出（三种池化）。 */
static void pool_rows(const uint8_t *rows, size_t stride, uint32_t nrows, uint32_t f, uint32_t ow,
                      uint8_t *mn, uint8_t *mean, uint8_t *mx, uint32_t *sum)
{
    memset(mn, 255, ow);
    memset(mx, 0, ow);
    memset(sum, 0, (size_t)ow * sizeof *sum);
    for (uint32_t r = 0; r < nrows; ++r) tile_row(rows + (size_t)r * stride, f, ow, mn, mx, sum);
    const uint32_t cnt = nrows * f;
    for (uint32_t t = 0; t < ow; ++t) mean[t] = (uint8_t)((sum[t] + cnt / 2) / cnt);
}

static void free_cache(struct sgs_ctx *s)
{
    for (int k = 0; k < 3; ++k) { free(s->cache[k]); s->cache[k] = NULL; }
    s->cache_name[0] = 0;
}

static int compute_preview(struct sgs_ctx *s, const char *name, struct pgm *p, uint32_t f)
{
    if (s->cache[0] && !strcmp(s->cache_name, name) && s->cache_bytes == p->bytes && s->cache_factor == f) return 0;
    free_cache(s);
    const uint32_t ow = p->w / f;
    const uint64_t oh64 = (p->h + f - 1) / f;
    if (!ow || oh64 > (SGS_MAX_BODY / ow)) return -EFBIG;
    const uint32_t oh = (uint32_t)oh64;
    uint8_t *rows = malloc((size_t)f * p->w);
    uint32_t *sum = malloc((size_t)ow * sizeof *sum);
    for (int k = 0; k < 3; ++k) s->cache[k] = malloc((size_t)ow * oh);
    int ret = (!rows || !sum || !s->cache[0] || !s->cache[1] || !s->cache[2]) ? -ENOMEM : 0;
    const double t0 = ms_now();
    for (uint32_t g = 0; g < oh && !ret; ++g) {
        const uint64_t y = (uint64_t)g * f;
        const uint32_t n = (uint32_t)(p->h - y < f ? p->h - y : f);
        ret = read_rows(p, y, 0, p->w, n, rows);
        if (!ret) pool_rows(rows, p->w, n, f, ow, s->cache[0] + (size_t)g * ow, s->cache[1] + (size_t)g * ow,
                            s->cache[2] + (size_t)g * ow, sum);
    }
    s->last_preview_ms = ms_now() - t0;
    free(rows);
    free(sum);
    if (ret) { free_cache(s); return ret; }
    snprintf(s->cache_name, sizeof s->cache_name, "%s", name);
    s->cache_bytes = p->bytes;
    s->cache_factor = f;
    s->cache_w = ow;
    s->cache_h = oh;
    return 0;
}

/* ---------------------------------------------------------------- 图像编码 */

static void image_body(struct buf *b, const uint8_t *px, uint32_t w, uint32_t h, int bmp)
{
    if (!bmp) {
        buf_printf(b, "P5\n%u %u\n255\n", w, h);
        buf_add(b, px, (size_t)w * h);
        return;
    }
    /* 8 位灰度 BMP（自上而下）：浏览器能直接显示，板上不用 zlib */
    const uint32_t stride = (w + 3u) & ~3u, offbits = 14 + 40 + 1024;
    uint8_t head[14 + 40];
    memset(head, 0, sizeof head);
    head[0] = 'B'; head[1] = 'M';
    put_u32(head + 2, offbits + stride * h);
    put_u32(head + 10, offbits);
    put_u32(head + 14, 40);
    put_u32(head + 18, w);
    put_u32(head + 22, (uint32_t)(-(int32_t)h));
    put_u16(head + 26, 1);
    put_u16(head + 28, 8);
    put_u32(head + 34, stride * h);
    put_u32(head + 38, 2835);
    put_u32(head + 42, 2835);
    put_u32(head + 46, 256);
    buf_add(b, head, sizeof head);
    for (int i = 0; i < 256; ++i) { uint8_t q[4] = { (uint8_t)i, (uint8_t)i, (uint8_t)i, 0 }; buf_add(b, q, 4); }
    const uint8_t pad[3] = { 0, 0, 0 };
    for (uint32_t y = 0; y < h; ++y) {
        buf_add(b, px + (size_t)y * w, w);
        buf_add(b, pad, stride - w);
    }
}

/* ---------------------------------------------------------------- HTTP 输出 */

static const char *reason(int code)
{
    switch (code) {
    case 200: return "OK";
    case 400: return "Bad Request";
    case 404: return "Not Found";
    case 405: return "Method Not Allowed";
    case 413: return "Payload Too Large";
    default: return "Internal Server Error";
    }
}

static int send_head(sgs_write_fn w, void *c, int code, const char *type, uint64_t len)
{
    char h[320];
    int n = snprintf(h, sizeof h, "HTTP/1.0 %d %s\r\nContent-Type: %s\r\nContent-Length: %llu\r\n"
                     "Cache-Control: no-store\r\nConnection: close\r\nServer: " SGS_VERSION "\r\n\r\n",
                     code, reason(code), type, (unsigned long long)len);
    return w(c, h, (size_t)n);
}

static int send_buf(sgs_write_fn w, void *c, int code, const char *type, struct buf *b)
{
    if (b->oom) {
        static const char msg[] = "{\"error\":\"out of memory\"}";
        int e = send_head(w, c, 500, "application/json", sizeof msg - 1);
        return e ? e : w(c, msg, sizeof msg - 1) ? -EIO : 500;
    }
    int e = send_head(w, c, code, type, b->n);
    if (!e && b->n) e = w(c, b->p, b->n);
    return e ? e : code;
}

static int send_error(sgs_write_fn w, void *c, int code, const char *msg)
{
    struct buf b = { 0 };
    buf_printf(&b, "{\"error\":\"%s\"}", msg);
    int r = send_buf(w, c, code, "application/json", &b);
    free(b.p);
    return r;
}

static int send_file(sgs_write_fn w, void *c, const char *path, const char *type)
{
    FILE *f = fopen(path, "rb");
    if (!f) return send_error(w, c, 404, "not found");
    if (seek64(f, 0, SEEK_END)) { fclose(f); return send_error(w, c, 500, "seek"); }
    const int64_t size = tell64(f);
    if (size < 0 || seek64(f, 0, SEEK_SET)) { fclose(f); return send_error(w, c, 500, "seek"); }
    int e = send_head(w, c, 200, type, (uint64_t)size);
    uint8_t *chunk = malloc(1 << 20);
    int64_t left = size;
    if (!chunk) e = e ? e : -ENOMEM;
    while (!e && left > 0) {
        size_t n = fread(chunk, 1, left < (1 << 20) ? (size_t)left : (size_t)(1 << 20), f);
        if (!n) { e = -EIO; break; }
        e = w(c, chunk, n);
        left -= (int64_t)n;
    }
    free(chunk);
    fclose(f);
    return e ? e : 200;
}

/* ---------------------------------------------------------------- 查询串 */

static int hexval(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* key 的值（%XX 解码）写进 out；没有返回 0，有返回 1，太长返回 -1。 */
static int qget(const char *q, const char *key, char *out, size_t len)
{
    const size_t kl = strlen(key);
    while (q && *q) {
        const char *amp = strchr(q, '&'), *end = amp ? amp : q + strlen(q);
        if ((size_t)(end - q) > kl && !strncmp(q, key, kl) && q[kl] == '=') {
            size_t o = 0;
            for (const char *p = q + kl + 1; p < end; ++p) {
                char ch = *p;
                if (ch == '%' && end - p > 2 && hexval(p[1]) >= 0 && hexval(p[2]) >= 0) { ch = (char)(hexval(p[1]) * 16 + hexval(p[2])); p += 2; }
                else if (ch == '+') ch = ' ';
                if (o + 1 >= len) return -1;
                out[o++] = ch;
            }
            out[o] = 0;
            return 1;
        }
        q = amp ? amp + 1 : NULL;
    }
    return 0;
}

/* 整数参数：没给用 def；给了但不是 [lo, hi] 内的整数返回 -EINVAL。 */
static int qint(const char *q, const char *key, long long def, long long lo, long long hi, long long *out)
{
    char v[32], *end;
    int r = qget(q, key, v, sizeof v);
    if (r < 0) return -EINVAL;
    if (r == 0) { *out = def; return 0; }
    long long x = strtoll(v, &end, 10);
    if (end == v || *end || x < lo || x > hi) return -EINVAL;
    *out = x;
    return 0;
}

static int qkind(const char *q, int def)
{
    char v[8];
    int r = qget(q, "kind", v, sizeof v);
    if (r == 0) return def;
    if (r < 0) return -1;
    return !strcmp(v, "min") ? K_MIN : !strcmp(v, "mean") ? K_MEAN : !strcmp(v, "max") ? K_MAX : -1;
}

/* 0 = pgm，1 = bmp，-1 = 不认识 */
static int qfmt(const char *q, int def)
{
    char v[8];
    int r = qget(q, "fmt", v, sizeof v);
    if (r == 0) return def;
    if (r < 0) return -1;
    return !strcmp(v, "pgm") ? 0 : !strcmp(v, "bmp") ? 1 : -1;
}

/* ---------------------------------------------------------------- 各入口 */

static void scan_path(const struct sgs_ctx *s, const char *name, const char *suffix, char *out, size_t len)
{
    snprintf(out, len, "%s/%s%s", s->dir, name, suffix);
}

static int read_particles_header(const char *path, struct sg_scanres_header *h, FILE **keep)
{
    uint8_t head[SG_SCANRES_HEADER_BYTES];
    FILE *f = fopen(path, "rb");
    if (!f) return -ENOENT;
    int ret = fread(head, 1, sizeof head, f) == sizeof head ? sg_scanres_parse_header(head, sizeof head, h) : -EPROTO;
    if (ret || !keep) fclose(f); else *keep = f;
    return ret;
}

static int h_scans(struct sgs_ctx *s, sgs_write_fn w, void *c)
{
    struct buf b = { 0 };
    DIR *d = opendir(s->dir);
    buf_printf(&b, "{\"server\":\"" SGS_VERSION "\",\"api\":%d,\"scans\":[", SGS_API);
    int first = 1;
    if (d) {
        struct dirent *e;
        while ((e = readdir(d))) {
            char name[64], path[512];
            size_t n = strlen(e->d_name);
            if (n < 5 || n - 4 >= sizeof name || strcmp(e->d_name + n - 4, ".pgm")) continue;
            memcpy(name, e->d_name, n - 4);
            name[n - 4] = 0;
            if (!sgs_name_ok(name)) continue;
            struct pgm p;
            scan_path(s, name, ".pgm", path, sizeof path);
            if (pgm_open(path, &p)) continue;
            struct sg_scanres_header h;
            char sp[512];
            scan_path(s, name, "-particles.bin", path, sizeof path);
            scan_path(s, name, "-summary.json", sp, sizeof sp);
            int have = !read_particles_header(path, &h, NULL);
            FILE *sf = fopen(sp, "rb");
            if (sf) fclose(sf);
            buf_printf(&b, "%s{\"name\":\"%s\",\"width\":%u,\"height\":%llu,\"bytes\":%llu,\"particles\":%lld,\"summary\":%s}",
                       first ? "" : ",", name, p.w, (unsigned long long)p.h, (unsigned long long)p.bytes,
                       have ? (long long)h.count : -1LL, sf ? "true" : "false");
            first = 0;
            pgm_close(&p);
        }
        closedir(d);
    }
    buf_printf(&b, "]}");
    int r = send_buf(w, c, 200, "application/json", &b);
    free(b.p);
    return r;
}

static int h_preview(struct sgs_ctx *s, const char *name, const char *q, sgs_write_fn w, void *c)
{
    long long f;
    const int kind = qkind(q, K_MIN), fmt = qfmt(q, 0);
    if (qint(q, "factor", 16, 2, 64, &f) || kind < 0 || fmt < 0) return send_error(w, c, 400, "bad factor/kind/fmt");
    char path[512];
    struct pgm p;
    scan_path(s, name, ".pgm", path, sizeof path);
    if (pgm_open(path, &p)) return send_error(w, c, 404, "no such scan");
    int ret = compute_preview(s, name, &p, (uint32_t)f);
    pgm_close(&p);
    if (ret) return send_error(w, c, ret == -EFBIG ? 413 : 500, "preview failed");
    struct buf b = { 0 };
    image_body(&b, s->cache[kind], s->cache_w, s->cache_h, fmt);
    int r = send_buf(w, c, 200, fmt ? "image/bmp" : "image/x-portable-graymap", &b);
    free(b.p);
    return r;
}

static int h_roi(struct sgs_ctx *s, const char *name, const char *q, sgs_write_fn w, void *c)
{
    long long x, y, ww, hh, step;
    const int kind = qkind(q, K_MEAN), fmt = qfmt(q, 0);
    char path[512];
    struct pgm p;
    scan_path(s, name, ".pgm", path, sizeof path);
    if (pgm_open(path, &p)) return send_error(w, c, 404, "no such scan");
    int bad = qint(q, "x", 0, 0, (long long)p.w - 1, &x) || qint(q, "y", 0, 0, (long long)p.h - 1, &y) ||
              qint(q, "w", 1024, 1, 65535, &ww) || qint(q, "h", 1024, 1, 1LL << 40, &hh) ||
              qint(q, "step", 1, 1, 256, &step) || kind < 0 || fmt < 0;
    if (bad) { pgm_close(&p); return send_error(w, c, 400, "bad x/y/w/h/step/kind/fmt"); }
    if (x + ww > (long long)p.w) ww = (long long)p.w - x;               /* 超出图的部分裁掉 */
    if (y + hh > (long long)p.h) hh = (long long)p.h - y;
    if (ww < step || hh < step) { pgm_close(&p); return send_error(w, c, 400, "region smaller than step"); }
    const uint32_t ow = (uint32_t)(ww / step);
    const uint64_t oh = (uint64_t)(hh / step);
    if ((uint64_t)ow * oh > SGS_MAX_BODY) { pgm_close(&p); return send_error(w, c, 413, "region too large: raise step or split"); }
    uint8_t *out = malloc((size_t)ow * oh), *rows = NULL;
    uint32_t *sum = NULL;
    uint8_t *tmp[3] = { NULL, NULL, NULL };
    int ret = out ? 0 : -ENOMEM;
    if (!ret && step == 1) {
        ret = read_rows(&p, (uint64_t)y, (uint32_t)x, ow, (uint32_t)oh, out);
    } else if (!ret) {
        rows = malloc((size_t)step * (size_t)ww);
        sum = malloc((size_t)ow * sizeof *sum);
        for (int k = 0; k < 3; ++k) tmp[k] = malloc(ow);
        if (!rows || !sum || !tmp[0] || !tmp[1] || !tmp[2]) ret = -ENOMEM;
        for (uint64_t r = 0; r < oh && !ret; ++r) {
            ret = read_rows(&p, (uint64_t)y + r * (uint64_t)step, (uint32_t)x, (uint32_t)ww, (uint32_t)step, rows);
            if (!ret) {
                pool_rows(rows, (size_t)ww, (uint32_t)step, (uint32_t)step, ow, tmp[0], tmp[1], tmp[2], sum);
                memcpy(out + r * ow, tmp[kind], ow);
            }
        }
    }
    pgm_close(&p);
    free(rows); free(sum);
    for (int k = 0; k < 3; ++k) free(tmp[k]);
    if (ret) { free(out); return send_error(w, c, 500, "read failed"); }
    struct buf b = { 0 };
    image_body(&b, out, ow, (uint32_t)oh, fmt);
    free(out);
    int r = send_buf(w, c, 200, fmt ? "image/bmp" : "image/x-portable-graymap", &b);
    free(b.p);
    return r;
}

/* ids：逗号分隔的颗粒序号 → crops（SGCROP01）或单张图 */
static int h_crops(struct sgs_ctx *s, const char *name, const char *q, int single, sgs_write_fn w, void *c)
{
    static uint32_t ids[SGS_MAX_IDS];
    char list[SGS_MAX_IDS * 11 + 1], path[512];
    long long size;
    uint32_t n = 0;
    const int fmt = qfmt(q, 1);
    if (qint(q, "size", 64, 8, 512, &size) || fmt < 0) return send_error(w, c, 400, "bad size/fmt");
    if (single) {
        long long id;
        if (qint(q, "id", -1, 0, UINT32_MAX, &id) || id < 0) return send_error(w, c, 400, "bad id");
        ids[n++] = (uint32_t)id;
    } else {
        int r = qget(q, "ids", list, sizeof list);
        if (r <= 0) return send_error(w, c, 400, r < 0 ? "too many ids" : "ids missing");
        for (char *t = list; *t;) {
            char *end;
            unsigned long long v = strtoull(t, &end, 10);
            if (end == t || v > UINT32_MAX || n >= SGS_MAX_IDS || (*end && *end != ',')) return send_error(w, c, 400, "bad ids");
            ids[n++] = (uint32_t)v;
            t = *end ? end + 1 : end;
        }
    }
    struct sg_scanres_header h;
    FILE *pf = NULL;
    struct pgm p;
    scan_path(s, name, "-particles.bin", path, sizeof path);
    if (read_particles_header(path, &h, &pf)) return send_error(w, c, 404, "no particles for this scan");
    scan_path(s, name, ".pgm", path, sizeof path);
    if (pgm_open(path, &p)) { fclose(pf); return send_error(w, c, 404, "no such scan"); }
    if ((uint64_t)n * (uint64_t)size * (uint64_t)size > SGS_MAX_BODY) { fclose(pf); pgm_close(&p); return send_error(w, c, 413, "too many crops"); }
    struct buf b = { 0 };
    uint8_t *px = malloc((size_t)size * (size_t)size);
    int ret = px ? 0 : -ENOMEM, code = 200;
    if (!single) {
        uint8_t head[16];
        memcpy(head, "SGCROP01", 8);
        put_u32(head + 8, n);
        put_u32(head + 12, 0);
        buf_add(&b, head, sizeof head);
    }
    for (uint32_t i = 0; i < n && !ret; ++i) {
        uint8_t raw[SG_SCANRES_RECORD_BYTES];
        struct sg_scanres_record rec;
        if (ids[i] >= h.count) { code = 404; ret = -ENOENT; break; }
        if (seek64(pf, SG_SCANRES_HEADER_BYTES + (uint64_t)ids[i] * SG_SCANRES_RECORD_BYTES, SEEK_SET) ||
            fread(raw, 1, sizeof raw, pf) != sizeof raw) { ret = -EIO; break; }
        sg_scanres_decode(raw, &rec);
        uint32_t x0, cw, ch;
        uint64_t y0;
        sgs_crop_box(rec.cx, rec.cy, (uint32_t)size, p.w, p.h, &x0, &y0, &cw, &ch);
        ret = read_rows(&p, y0, x0, cw, ch, px);
        if (ret) break;
        if (single) {
            image_body(&b, px, cw, ch, fmt);
        } else {
            uint8_t e[20];
            put_u32(e, ids[i]);
            put_u32(e + 4, x0);
            put_u32(e + 8, (uint32_t)y0);
            put_u32(e + 12, cw);
            put_u32(e + 16, ch);
            buf_add(&b, e, sizeof e);
            buf_add(&b, px, (size_t)cw * ch);
        }
    }
    free(px);
    fclose(pf);
    pgm_close(&p);
    int r;
    if (ret) r = send_error(w, c, code == 404 ? 404 : 500, code == 404 ? "particle id out of range" : "read failed");
    else r = send_buf(w, c, 200, single ? (fmt ? "image/bmp" : "image/x-portable-graymap") : "application/octet-stream", &b);
    free(b.p);
    return r;
}

/* ---------------------------------------------------------------- 分发 */

void sgs_init(struct sgs_ctx *s, const char *dir)
{
    memset(s, 0, sizeof *s);
    snprintf(s->dir, sizeof s->dir, "%s", dir);
}

void sgs_free(struct sgs_ctx *s) { free_cache(s); }

int sgs_handle(struct sgs_ctx *s, const char *method, const char *target, sgs_write_fn w, void *c)
{
    char path[256];
    const char *q = strchr(target, '?');
    size_t pl = q ? (size_t)(q - target) : strlen(target);
    q = q ? q + 1 : "";
    if (strcmp(method, "GET")) return send_error(w, c, 405, "only GET");
    if (pl >= sizeof path) return send_error(w, c, 404, "not found");
    memcpy(path, target, pl);
    path[pl] = 0;
    if (!strcmp(path, "/api/v1/ping")) {
        struct buf b = { 0 };
        buf_printf(&b, "{\"ok\":true,\"server\":\"" SGS_VERSION "\",\"api\":%d}", SGS_API);
        int r = send_buf(w, c, 200, "application/json", &b);
        free(b.p);
        return r;
    }
    if (!strcmp(path, "/api/v1/scans")) return h_scans(s, w, c);
    static const char pre[] = "/api/v1/scans/";
    if (strncmp(path, pre, sizeof pre - 1)) return send_error(w, c, 404, "not found");
    char name[64];
    const char *rest = path + sizeof pre - 1, *slash = strchr(rest, '/');
    if (!slash || (size_t)(slash - rest) >= sizeof name) return send_error(w, c, 404, "not found");
    memcpy(name, rest, (size_t)(slash - rest));
    name[slash - rest] = 0;
    if (!sgs_name_ok(name)) return send_error(w, c, 400, "bad scan name");
    const char *what = slash + 1;
    char file[512];
    if (!strcmp(what, "summary")) {
        scan_path(s, name, "-summary.json", file, sizeof file);
        return send_file(w, c, file, "application/json");
    }
    if (!strcmp(what, "particles")) {
        scan_path(s, name, "-particles.bin", file, sizeof file);
        return send_file(w, c, file, "application/octet-stream");
    }
    if (!strcmp(what, "preview")) return h_preview(s, name, q, w, c);
    if (!strcmp(what, "roi")) return h_roi(s, name, q, w, c);
    if (!strcmp(what, "crops")) return h_crops(s, name, q, 0, w, c);
    if (!strcmp(what, "crop")) return h_crops(s, name, q, 1, w, c);
    return send_error(w, c, 404, "not found");
}

int sgs_handle_request(struct sgs_ctx *s, const char *req, sgs_write_fn w, void *c)
{
    char method[8], target[8192];
    const char *sp1 = strchr(req, ' ');
    if (!sp1 || (size_t)(sp1 - req) >= sizeof method) return send_error(w, c, 400, "bad request");
    memcpy(method, req, (size_t)(sp1 - req));
    method[sp1 - req] = 0;
    const char *t = sp1 + 1, *sp2 = t;
    while (*sp2 && *sp2 != ' ' && *sp2 != '\r' && *sp2 != '\n') ++sp2;
    if (sp2 == t || (size_t)(sp2 - t) >= sizeof target) return send_error(w, c, 400, "bad request");
    memcpy(target, t, (size_t)(sp2 - t));
    target[sp2 - t] = 0;
    return sgs_handle(s, method, target, w, c);
}
