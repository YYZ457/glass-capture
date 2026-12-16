/* SPDX-License-Identifier: MIT
 * sg_scanres.c —— 见 sg_scanres.h。只用 stdio，电脑上（MinGW）也能编来测。 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "sg_scanres.h"
#include "sg_err.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "sg_scanres writes little-endian records by memcpy"
#endif

#ifdef _WIN32
#define seek64(f, off) _fseeki64((f), (__int64)(off), SEEK_SET)
#else
#define seek64(f, off) fseeko((f), (off_t)(off), SEEK_SET)
#endif

#define TRUNC_LIST 64                       /* summary 里最多列出多少个被截断的块号（总数另给） */
#define CHUNK 4096                          /* close 时一次回读 / 回写多少条记录 */

struct sg_scanres {
    char *ppath, *ptmp, *spath, *stmp;
    FILE *f;
    uint32_t width;
    int bin;
    struct sg_scanres_counts c;
    uint64_t tail;
    struct sg_glass_block *gb;
    size_t ngb, capgb;
    uint32_t trunc[TRUNC_LIST];
    int failed;                             /* 写失败过：close 时不能发布 */
};

static void put_u32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }
static void put_u64(uint8_t *p, uint64_t v) { memcpy(p, &v, 8); }
static void put_f32(uint8_t *p, float v) { memcpy(p, &v, 4); }
static uint32_t get_u32(const uint8_t *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static uint64_t get_u64(const uint8_t *p) { uint64_t v; memcpy(&v, p, 8); return v; }
static float get_f32(const uint8_t *p) { float v; memcpy(&v, p, 4); return v; }

void sg_scanres_encode(const struct sg_scanres_record *r, uint8_t *b)
{
    memset(b, 0, SG_SCANRES_RECORD_BYTES);
    put_u32(b + 0, r->x0);
    put_u32(b + 4, r->x1);
    put_u32(b + 8, r->y0);
    put_u32(b + 12, r->y1);
    put_f32(b + 16, r->cx);
    put_f32(b + 20, r->cy);
    put_u32(b + 24, r->area);
    put_f32(b + 28, r->peak);
    put_f32(b + 32, r->blocked_px);
    put_f32(b + 36, r->background);
    b[40] = r->polarity;
    b[41] = r->glass;
    memcpy(b + 42, &r->flags, 2);
    put_u32(b + 44, r->block);
}

void sg_scanres_decode(const uint8_t *b, struct sg_scanres_record *r)
{
    r->x0 = get_u32(b + 0);
    r->x1 = get_u32(b + 4);
    r->y0 = get_u32(b + 8);
    r->y1 = get_u32(b + 12);
    r->cx = get_f32(b + 16);
    r->cy = get_f32(b + 20);
    r->area = get_u32(b + 24);
    r->peak = get_f32(b + 28);
    r->blocked_px = get_f32(b + 32);
    r->background = get_f32(b + 36);
    r->polarity = b[40];
    r->glass = b[41];
    memcpy(&r->flags, b + 42, 2);
    r->block = get_u32(b + 44);
}

static void encode_header(const struct sg_scanres *r, uint32_t flags, uint8_t *b)
{
    memset(b, 0, SG_SCANRES_HEADER_BYTES);
    memcpy(b, SG_SCANRES_MAGIC, 8);
    put_u32(b + 8, SG_SCANRES_HEADER_BYTES);
    put_u32(b + 12, SG_SCANRES_RECORD_BYTES);
    put_u64(b + 16, r ? r->c.total : 0);
    put_u32(b + 24, r ? r->width : 0);
    put_u32(b + 28, r ? (uint32_t)r->bin : 0);
    put_u32(b + 32, flags);
    put_u32(b + 36, (uint32_t)SG_SCANRES_NEAR_COLUMNS);
    put_u64(b + 40, r ? r->c.rows : 0);
    put_u32(b + 48, r ? r->c.blocks : 0);
}

int sg_scanres_parse_header(const uint8_t *b, size_t len, struct sg_scanres_header *h)
{
    if (len < SG_SCANRES_HEADER_BYTES || memcmp(b, SG_SCANRES_MAGIC, 8) ||
        get_u32(b + 8) != SG_SCANRES_HEADER_BYTES || get_u32(b + 12) != SG_SCANRES_RECORD_BYTES)
        return -EPROTO;
    h->count = get_u64(b + 16);
    h->width = get_u32(b + 24);
    h->bin = get_u32(b + 28);
    h->flags = get_u32(b + 32);
    h->near_columns = (int32_t)get_u32(b + 36);
    h->rows = get_u64(b + 40);
    h->blocks = get_u32(b + 48);
    return 0;
}

static char *join(const char *a, const char *b)
{
    size_t la = strlen(a), lb = strlen(b);
    char *s = malloc(la + lb + 1);
    if (s) { memcpy(s, a, la); memcpy(s + la, b, lb + 1); }
    return s;
}

static int exists(const char *path)
{
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    fclose(f);
    return 1;
}

int sg_scanres_paths(const char *prefix, char *particles, size_t plen, char *summary, size_t slen)
{
    int a = snprintf(particles, plen, "%s-particles.bin", prefix);
    int b = snprintf(summary, slen, "%s-summary.json", prefix);
    return (a < 0 || (size_t)a >= plen || b < 0 || (size_t)b >= slen) ? -ENAMETOOLONG : 0;
}

static void free_res(struct sg_scanres *r)
{
    if (!r) return;
    if (r->f) fclose(r->f);
    free(r->ppath); free(r->ptmp); free(r->spath); free(r->stmp);
    free(r->gb);
    free(r);
}

int sg_scanres_open(struct sg_scanres **out, const char *prefix, uint32_t width, int bin)
{
    uint8_t head[SG_SCANRES_HEADER_BYTES];
    if (!out || !prefix || !*prefix || !width || (bin != 1 && bin != 3)) return -EINVAL;
    struct sg_scanres *r = calloc(1, sizeof *r);
    if (!r) return -ENOMEM;
    r->width = width;
    r->bin = bin;
    r->ppath = join(prefix, "-particles.bin");
    r->spath = join(prefix, "-summary.json");
    r->ptmp = r->ppath ? join(r->ppath, ".tmp") : NULL;
    r->stmp = r->spath ? join(r->spath, ".tmp") : NULL;
    if (!r->ppath || !r->spath || !r->ptmp || !r->stmp) { free_res(r); return -ENOMEM; }
    if (exists(r->ppath) || exists(r->spath)) { free_res(r); return -EEXIST; }
    r->f = fopen(r->ptmp, "w+b");
    if (!r->f) { int e = -errno; free_res(r); return e ? e : -EIO; }
    setvbuf(r->f, NULL, _IOFBF, 1 << 20);
    encode_header(NULL, 0, head);
    if (fwrite(head, 1, sizeof head, r->f) != sizeof head) {
        fclose(r->f); r->f = NULL; remove(r->ptmp); free_res(r); return -EIO;
    }
    *out = r;
    return 0;
}

static int write_particles(struct sg_scanres *r, const struct sg_particle *q, uint32_t n, uint16_t rflags, uint32_t block)
{
    uint8_t buf[SG_SCANRES_RECORD_BYTES];
    for (uint32_t i = 0; i < n; ++i) {
        const struct sg_particle *p = &q[i];
        if (p->y1 > UINT32_MAX) { r->failed = 1; return -EOVERFLOW; }
        struct sg_scanres_record rec = {
            .x0 = p->x0, .x1 = p->x1, .y0 = (uint32_t)p->y0, .y1 = (uint32_t)p->y1,
            .cx = (float)p->cx, .cy = (float)p->cy, .area = p->pixels * (uint32_t)r->bin,
            .peak = p->peak, .blocked_px = p->blocked_px, .background = p->background,
            .polarity = (uint8_t)p->polarity, .glass = SG_SCANRES_GLASS_UNKNOWN, .flags = rflags, .block = block };
        sg_scanres_encode(&rec, buf);
        if (fwrite(buf, 1, sizeof buf, r->f) != sizeof buf) { r->failed = 1; return -EIO; }
        r->c.total++;
        if (p->polarity == 1) r->c.dark++; else if (p->polarity == 2) r->c.bright++;
    }
    return 0;
}

static void note_truncated(struct sg_scanres *r, uint32_t flags, uint32_t block)
{
    if (!(flags & 1u)) return;              /* SG_CAND_FLAG_TRUNCATED */
    if (r->c.truncated_blocks < TRUNC_LIST) r->trunc[r->c.truncated_blocks] = block;
    r->c.truncated_blocks++;
}

int sg_scanres_block(struct sg_scanres *r, uint64_t row0, uint64_t row1, const struct sg_particle *q, uint32_t n,
                     uint32_t block_flags, const struct sg_glass_block *glass)
{
    if (!r || row1 < row0 || (n && !q)) return -EINVAL;
    if (r->failed) return -EIO;
    const uint32_t block = r->c.blocks++;
    if (row1 > r->c.rows) r->c.rows = row1;
    note_truncated(r, block_flags, block);
    if (glass) {
        if (r->ngb == r->capgb) {
            size_t cap = r->capgb ? r->capgb * 2 : 256;
            struct sg_glass_block *g = realloc(r->gb, cap * sizeof *g);
            if (!g) { r->failed = 1; return -ENOMEM; }
            r->gb = g;
            r->capgb = cap;
        }
        r->gb[r->ngb++] = *glass;
    }
    return write_particles(r, q, n, 0, block);
}

int sg_scanres_tail(struct sg_scanres *r, const struct sg_particle *q, uint32_t n, uint32_t block_flags)
{
    if (!r || (n && !q)) return -EINVAL;
    if (r->failed) return -EIO;
    const uint32_t block = r->c.blocks ? r->c.blocks - 1 : 0;
    note_truncated(r, block_flags, block);
    uint64_t before = r->c.total;
    int ret = write_particles(r, q, n, SG_SCANRES_R_TAIL, block);
    r->tail += r->c.total - before;
    return ret;
}

void sg_scanres_counts(const struct sg_scanres *r, struct sg_scanres_counts *c)
{
    *c = r->c;
    if (!r->c.glass_final) c->unknown = r->c.total;
}

/* 质心行 cy 所在的玻璃块；块按行排好且连续。超出范围取最近的一块。 */
static const struct sg_glass_block *block_of(const struct sg_scanres *r, double cy)
{
    size_t lo = 0, hi = r->ngb;
    while (hi - lo > 1) {
        size_t mid = (lo + hi) / 2;
        if ((double)r->gb[mid].row0 <= cy) lo = mid; else hi = mid;
    }
    return &r->gb[lo];
}

static int classify_all(struct sg_scanres *r)
{
    uint8_t *buf = malloc((size_t)CHUNK * SG_SCANRES_RECORD_BYTES);
    if (!buf) return -ENOMEM;
    int ret = 0;
    for (uint64_t i = 0; i < r->c.total && !ret; i += CHUNK) {
        const size_t n = (size_t)(r->c.total - i < CHUNK ? r->c.total - i : CHUNK);
        const uint64_t off = SG_SCANRES_HEADER_BYTES + i * SG_SCANRES_RECORD_BYTES;
        if (fflush(r->f) || seek64(r->f, off) || fread(buf, SG_SCANRES_RECORD_BYTES, n, r->f) != n) { ret = -EIO; break; }
        for (size_t k = 0; k < n; ++k) {
            uint8_t *b = buf + k * SG_SCANRES_RECORD_BYTES;
            struct sg_scanres_record rec;
            sg_scanres_decode(b, &rec);
            if (r->ngb) {
                int g = sg_glass_classify(block_of(r, rec.cy), rec.cx, SG_SCANRES_NEAR_COLUMNS);
                rec.glass = (uint8_t)g;
                if (g == SG_GLASS_INSIDE) r->c.inside++;
                else if (g == SG_GLASS_NEAR_EDGE) r->c.near_edge++;
                else r->c.outside++;
            } else {
                rec.glass = SG_SCANRES_GLASS_UNKNOWN;
                r->c.unknown++;
            }
            b[41] = rec.glass;
        }
        if (seek64(r->f, off) || fwrite(buf, SG_SCANRES_RECORD_BYTES, n, r->f) != n) ret = -EIO;
    }
    free(buf);
    return ret;
}

static const char *base_name(const char *path)
{
    const char *a = strrchr(path, '/'), *b = strrchr(path, '\\');
    const char *s = a > b ? a : b;
    return s ? s + 1 : path;
}

static int write_summary(const struct sg_scanres *r, const char *extra)
{
    FILE *f = fopen(r->stmp, "wb");
    if (!f) return -EIO;
    fprintf(f, "{\"schema\":\"sg-scan-summary-1\",\"particles_file\":\"%s\",\"header_bytes\":%u,\"record_bytes\":%u,"
               "\"width\":%u,\"rows\":%llu,\"blocks\":%u,\"bin\":%d,"
               "\"particles\":%llu,\"dark\":%llu,\"bright\":%llu,\"inside\":%llu,\"near_edge\":%llu,\"outside\":%llu,\"unknown\":%llu,"
               "\"tail_particles\":%llu,\"near_columns\":%d,\"glass_final\":%s,\"truncated_blocks\":%u,\"truncated_list\":[",
            base_name(r->ppath), SG_SCANRES_HEADER_BYTES, SG_SCANRES_RECORD_BYTES, r->width,
            (unsigned long long)r->c.rows, r->c.blocks, r->bin,
            (unsigned long long)r->c.total, (unsigned long long)r->c.dark, (unsigned long long)r->c.bright,
            (unsigned long long)r->c.inside, (unsigned long long)r->c.near_edge, (unsigned long long)r->c.outside,
            (unsigned long long)r->c.unknown, (unsigned long long)r->tail, SG_SCANRES_NEAR_COLUMNS,
            r->c.glass_final ? "true" : "false", r->c.truncated_blocks);
    for (uint32_t i = 0; i < r->c.truncated_blocks && i < TRUNC_LIST; ++i) fprintf(f, "%s%u", i ? "," : "", r->trunc[i]);
    /* 每块玻璃范围：[row0,row1,roi_x0,roi_x1,左状态,左边,右状态,右边,玻璃灰度] */
    fprintf(f, "],\"glass_fields\":[\"row0\",\"row1\",\"roi_x0\",\"roi_x1\",\"left_state\",\"left_edge\",\"right_state\",\"right_edge\",\"level\"],\"glass\":[");
    for (size_t i = 0; i < r->ngb; ++i) {
        const struct sg_glass_block *g = &r->gb[i];
        fprintf(f, "%s[%llu,%llu,%d,%d,%d,%d,%d,%d,%u]", i ? "," : "", (unsigned long long)g->row0, (unsigned long long)g->row1,
                g->roi_x0, g->roi_x1, g->left.state, g->left.edge, g->right.state, g->right.edge, g->level);
    }
    fprintf(f, "]%s%s}\n", extra && *extra ? "," : "", extra && *extra ? extra : "");
    int ret = ferror(f) ? -EIO : 0;
    if (fclose(f) && !ret) ret = -EIO;
    return ret;
}

int sg_scanres_close(struct sg_scanres *r, int commit, const char *extra_json, struct sg_scanres_counts *out)
{
    uint8_t head[SG_SCANRES_HEADER_BYTES];
    int ret = 0;
    if (!r) return -EINVAL;
    if (out) sg_scanres_counts(r, out);
    if (!commit || r->failed) {
        ret = r->failed && commit ? -EIO : 0;
        fclose(r->f); r->f = NULL;
        remove(r->ptmp);
        free_res(r);
        return ret;
    }
    if (r->ngb) {
        ret = sg_glass_finalize(NULL, r->width, r->gb, r->ngb);
        if (!ret) r->c.glass_final = 1;
    }
    if (!ret) ret = classify_all(r);
    if (!ret) {
        uint32_t flags = (r->c.truncated_blocks ? SG_SCANRES_F_TRUNCATED : 0) |
                         (r->ngb ? SG_SCANRES_F_GLASS | SG_SCANRES_F_GLASS_FINAL : 0);
        encode_header(r, flags, head);
        if (fflush(r->f) || seek64(r->f, 0) || fwrite(head, 1, sizeof head, r->f) != sizeof head || fflush(r->f)) ret = -EIO;
    }
    if (fclose(r->f) && !ret) ret = -EIO;
    r->f = NULL;
    if (!ret && (exists(r->ppath) || exists(r->spath))) ret = -EEXIST;
    if (!ret) ret = write_summary(r, extra_json);
    if (!ret && rename(r->ptmp, r->ppath)) ret = -errno ? -errno : -EIO;
    if (!ret && rename(r->stmp, r->spath)) {
        ret = -errno ? -errno : -EIO;
        remove(r->ppath);
    }
    if (ret) { remove(r->ptmp); remove(r->stmp); }
    if (out) sg_scanres_counts(r, out);
    free_res(r);
    return ret;
}
