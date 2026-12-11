/* SPDX-License-Identifier: MIT
 *
 * sg3000-pl —— PL 检测核的加载、自检和离线检测。
 *
 *   sg3000-pl load <sg_pl.bit.bin>          在线加载比特流，确认 ID
 *   sg3000-pl status                        fpga_manager 状态、ID
 *   sg3000-pl selftest <图.pgm> [选项]      同一批行 PL 和 ARM 参考实现各跑一遍，输出字逐个比对
 *       --start R  --rows N  --bin 1|3  --k K  --no-arm（只跑 PL，测速度）  --hits 文件（存 PL 输出字给电脑核对）
 *
 * 机器可读结果一行：SGPL {...}（中控台解析）。成功退出码 0；比对不一致、超时、装不下都非 0。
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "sg_err.h"
#include "sg_calib.h"
#include "sg_fpga.h"
#include "sg_linedet.h"
#include "sg_particles.h"
#include "sg_plproc.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define W 16384
#define BUF_BYTES (64u << 20)
#define DST_OFF (40u << 20)

static double now_s(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec * 1e-9;
}

static int pgm_header(FILE *f, long *w, long *h, long *off)
{
    char tok[4][32];
    int n = 0, c;
    while (n < 4) {
        c = fgetc(f);
        if (c == EOF) return -EPROTO;
        if (c == '#') { while ((c = fgetc(f)) != EOF && c != '\n') {} continue; }
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') continue;
        int i = 0;
        tok[n][i++] = (char)c;
        while ((c = fgetc(f)) != EOF && c != ' ' && c != '\t' && c != '\r' && c != '\n' && i < 31) tok[n][i++] = (char)c;
        tok[n][i] = 0;
        ++n;
    }
    if (strcmp(tok[0], "P5") || atol(tok[3]) != 255) return -ENOTSUP;
    *w = atol(tok[1]);
    *h = atol(tok[2]);
    *off = ftell(f);
    return 0;
}

static int cmd_load(const char *path)
{
    char err[256] = "";
    int ret = sg_fpga_load(path, err, sizeof err);
    if (ret) {
        printf("SGPL {\"event\":\"load\",\"ok\":false,\"error\":\"%s\"}\n", err);
        return 1;
    }
    struct sg_fpga f;
    ret = sg_fpga_open(&f, 1u << 20, err, sizeof err);
    if (ret) {
        printf("SGPL {\"event\":\"load\",\"ok\":false,\"error\":\"%s\"}\n", err);
        return 1;
    }
    printf("SGPL {\"event\":\"load\",\"ok\":true,\"id\":\"0x%08x\",\"phys\":\"0x%llx\"}\n", f.id[0], (unsigned long long)f.phys);
    sg_fpga_close(&f);
    return 0;
}

static int cmd_status(void)
{
    char state[64] = "?", err[256] = "";
    sg_fpga_state(state, sizeof state);
    struct sg_fpga f;
    int ret = sg_fpga_open(&f, 1u << 20, err, sizeof err);
    printf("SGPL {\"event\":\"status\",\"state\":\"%s\",\"ours\":%s,\"error\":\"%s\"}\n", state, ret ? "false" : "true", err);
    if (!ret) sg_fpga_close(&f);
    return ret ? 1 : 0;
}

static int cmd_selftest(int argc, char **argv)
{
    const char *path = argv[0], *hits_path = NULL;
    long start = 0, rows = -1;
    int bin = 3, k = -1, arm = 1;
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--start") && i + 1 < argc) start = atol(argv[++i]);
        else if (!strcmp(argv[i], "--rows") && i + 1 < argc) rows = atol(argv[++i]);
        else if (!strcmp(argv[i], "--bin") && i + 1 < argc) bin = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--k") && i + 1 < argc) k = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--no-arm")) arm = 0;
        else if (!strcmp(argv[i], "--hits") && i + 1 < argc) hits_path = argv[++i];
        else { fprintf(stderr, "unknown option %s\n", argv[i]); return 2; }
    }
    if (bin != 1 && bin != 3) { fprintf(stderr, "--bin must be 1 or 3\n"); return 2; }
    if (k < 0) k = bin == 3 ? 428 : 173;
    FILE *in = fopen(path, "rb");
    if (!in) { perror(path); return 1; }
    long w, h, off;
    if (pgm_header(in, &w, &h, &off) || w != W) { fprintf(stderr, "%s: need 8-bit P5, width 16384\n", path); fclose(in); return 1; }
    if (rows < 0 || start + rows > h) rows = h - start;
    if (start < 0 || rows < 3 * bin) { fprintf(stderr, "bad --start/--rows\n"); fclose(in); return 1; }
    FILE *hf = hits_path ? fopen(hits_path, "wb") : NULL;
    if (hits_path && !hf) { perror(hits_path); fclose(in); return 1; }

    char err[256] = "";
    struct sg_fpga f;
    if (sg_fpga_open(&f, BUF_BYTES, err, sizeof err)) {
        printf("SGPL {\"event\":\"selftest\",\"ok\":false,\"error\":\"%s\"}\n", err);
        fclose(in);
        if (hf) fclose(hf);
        return 1;
    }
    const long chunk = (2000 / bin) * bin;                      /* 每次 2000 行左右，正好是 bin 的整数倍 */
    const uint32_t cap = (uint32_t)((f.size - DST_OFF) / 4);
    uint8_t *rowsbuf = malloc((size_t)chunk * W);
    uint32_t *pw = malloc((size_t)cap * 4), *aw = arm ? malloc((size_t)cap * 4) : NULL;
    struct sg_linedet *ld = arm ? malloc(sizeof *ld) : NULL;
    if (!rowsbuf || !pw || (arm && (!aw || !ld))) { fprintf(stderr, "out of memory\n"); return 1; }
    if (ld) sg_linedet_init(ld, bin, k);
    fseeko(in, (off_t)off + (off_t)start * W, SEEK_SET);

    long done = 0, groups_total = 0;
    unsigned long long words = 0, hit_words = 0, mismatches = 0, locked_beats = 0;
    double t_pl = 0, t_arm = 0, t_copy = 0;
    long first_bad_group = -1;
    int ret = 0;
    while (done + bin <= rows && !ret) {
        long n = rows - done < chunk ? (rows - done) / bin * bin : chunk;
        int groups = (int)(n / bin);
        if (fread(rowsbuf, 1, (size_t)n * W, in) != (size_t)n * W) { fprintf(stderr, "short read\n"); ret = 1; break; }
        double t0 = now_s();
        memcpy(f.buf, rowsbuf, (size_t)n * W);                  /* 写进 PL 的缓冲区（非缓存，写合并） */
        double t1 = now_s();
        uint32_t nout = 0;
        int r = sg_fpga_run(&f, 0, DST_OFF, groups, bin, k, done == 0, cap, &nout, 5000);
        double t2 = now_s();
        t_copy += t1 - t0;
        t_pl += t2 - t1;
        if (r) { snprintf(err, sizeof err, "PL run failed: %s", strerror(-r)); ret = 1; break; }
        if (nout > cap) { snprintf(err, sizeof err, "PL output %u words > capacity %u", nout, cap); ret = 1; break; }
        memcpy(pw, f.buf + DST_OFF, (size_t)nout * 4);
        for (uint32_t i = 0; i < nout; ++i) {
            if ((pw[i] >> 30) == 1) ++hit_words;
            else if ((pw[i] >> 30) == 2) locked_beats += pw[i] & 0x3FFFFFFFu;
        }
        if (hf && fwrite(pw, 4, nout, hf) != nout) { snprintf(err, sizeof err, "write hits file failed"); ret = 1; break; }
        if (arm) {
            double t3 = now_s();
            size_t an = sg_linedet_run(ld, rowsbuf, W, groups, aw, cap);
            t_arm += now_s() - t3;
            if (an != nout) {
                ++mismatches;
                if (first_bad_group < 0) first_bad_group = groups_total;
                fprintf(stderr, "chunk at group %ld: PL %u words, ARM %zu words\n", groups_total, nout, an);
            } else {
                long g = groups_total;
                for (uint32_t i = 0; i < nout; ++i) {
                    if (pw[i] != aw[i]) {
                        if (++mismatches <= 5)
                            fprintf(stderr, "group %ld word %u: PL 0x%08x ARM 0x%08x\n", g, i, pw[i], aw[i]);
                        if (first_bad_group < 0) first_bad_group = g;
                    }
                    if ((aw[i] >> 30) == 2) ++g;
                }
            }
        }
        words += nout;
        done += n;
        groups_total += groups;
    }
    const double px = (double)groups_total * bin * W;
    printf("SGPL {\"event\":\"selftest\",\"ok\":%s,\"file\":\"%s\",\"start\":%ld,\"rows\":%ld,\"bin\":%d,\"k\":%d,"
           "\"groups\":%ld,\"words\":%llu,\"hit_words\":%llu,\"locked_beats\":%llu,\"arm_checked\":%s,\"mismatches\":%llu,"
           "\"first_bad_group\":%ld,\"pl_s\":%.3f,\"copy_s\":%.3f,\"arm_s\":%.3f,\"pl_mpx_s\":%.1f,\"arm_mpx_s\":%.1f,"
           "\"phys\":\"0x%llx\",\"error\":\"%s\"}\n",
           (!ret && !mismatches) ? "true" : "false", path, start, done, bin, k, groups_total, words, hit_words, locked_beats,
           arm ? "true" : "false", mismatches, first_bad_group, t_pl, t_copy, t_arm,
           t_pl > 0 ? px / t_pl / 1e6 : 0, t_arm > 0 ? px / t_arm / 1e6 : 0, (unsigned long long)f.phys, err);
    if (hf) fclose(hf);
    fclose(in);
    free(rowsbuf);
    free(pw);
    free(aw);
    free(ld);
    sg_fpga_close(&f);
    return (ret || mismatches) ? 1 : 0;
}

/* ---------------------------------------------------------------- 整片扫描：PL 检测 → 颗粒 */
struct scan_rows {
    const uint8_t *buf;         /* 本次调用的行（缓存内存） */
    uint64_t first_group;
    int groups, bin;
    uint8_t *last;              /* 上一次调用最后一组的行 */
    uint64_t last_group;
    int have_last;
};

static const uint8_t *scan_group_rows(void *ctx, uint64_t g, size_t *stride)
{
    struct scan_rows *s = ctx;
    *stride = W;
    if (g >= s->first_group && g < s->first_group + (uint64_t)s->groups)
        return s->buf + (size_t)(g - s->first_group) * s->bin * W;
    if (s->have_last && g == s->last_group) return s->last;
    return NULL;
}

typedef void (*particle_fn)(void *ctx, const struct sg_particle *p);

/* 整个文件（或其中一段）过一遍 PL，颗粒逐个交给 fn。返回 0 或非 0；统计写进 summary。 */
static int scan_particles(const char *path, long start, long rows, int bin, int k, particle_fn fn, void *fctx,
                          char *summary, size_t slen)
{
    FILE *in = fopen(path, "rb");
    if (!in) { snprintf(summary, slen, "\"error\":\"cannot open %s\"", path); return 1; }
    long w, h, off;
    if (pgm_header(in, &w, &h, &off) || w != W) { fclose(in); snprintf(summary, slen, "\"error\":\"need 8-bit P5 width 16384\""); return 1; }
    if (rows < 0 || start + rows > h) rows = h - start;
    char err[256] = "";
    struct sg_fpga f;
    if (sg_fpga_open(&f, BUF_BYTES, err, sizeof err)) { fclose(in); snprintf(summary, slen, "\"error\":\"%s\"", err); return 1; }
    struct sg_particles *ps = NULL;
    const long chunk = (2000 / bin) * bin;
    const uint32_t cap = (uint32_t)((f.size - DST_OFF) / 4), pcap = 1u << 16;
    uint8_t *rowsbuf = malloc((size_t)chunk * W), *last = malloc((size_t)bin * W);
    uint32_t *pw = malloc((size_t)cap * 4);
    struct sg_particle *done = malloc((size_t)pcap * sizeof *done);
    int ret = 0;
    if (!rowsbuf || !last || !pw || !done || sg_particles_open(&ps, bin, 1u << 20)) { snprintf(err, sizeof err, "out of memory"); ret = 1; goto out; }
    sg_particles_reset(ps, (uint64_t)start);
    fseeko(in, (off_t)off + (off_t)start * W, SEEK_SET);
    struct scan_rows sr = {rowsbuf, 0, 0, bin, last, 0, 0};
    long done_rows = 0;
    uint64_t group = 0, nparticles = 0, words = 0;
    double t_pl = 0, t_out = 0, t_feed = 0, t0 = now_s();
    while (done_rows + bin <= rows) {
        long n = rows - done_rows < chunk ? (rows - done_rows) / bin * bin : chunk;
        int groups = (int)(n / bin);
        if (fread(rowsbuf, 1, (size_t)n * W, in) != (size_t)n * W) { snprintf(err, sizeof err, "short read"); ret = 1; break; }
        memcpy(f.buf, rowsbuf, (size_t)n * W);
        uint32_t nout = 0;
        double t1 = now_s();
        int r = sg_fpga_run(&f, 0, DST_OFF, groups, bin, k, done_rows == 0, cap, &nout, 5000);
        t_pl += now_s() - t1;
        if (r) { snprintf(err, sizeof err, "PL run failed: %s", strerror(-r)); ret = 1; break; }
        if (nout > cap) { snprintf(err, sizeof err, "PL output %u words > capacity %u", nout, cap); ret = 1; break; }
        double t2 = now_s();
        memcpy(pw, f.buf + DST_OFF, (size_t)nout * 4);
        double t3 = now_s();
        t_out += t3 - t2;
        words += nout;
        sr.first_group = group;
        sr.groups = groups;
        uint32_t nd = 0;
        r = sg_particles_feed(ps, pw, nout, group, scan_group_rows, &sr, done, pcap, &nd);
        t_feed += now_s() - t3;
        if (r) { snprintf(err, sizeof err, "particles: %s", strerror(-r)); ret = 1; break; }
        if (nd > pcap) { snprintf(err, sizeof err, "%u particles finished in one chunk > %u", nd, pcap); ret = 1; break; }
        for (uint32_t i = 0; i < nd; ++i) fn(fctx, &done[i]);
        nparticles += nd;
        memcpy(last, rowsbuf + (size_t)(groups - 1) * bin * W, (size_t)bin * W);
        sr.last_group = group + (uint64_t)groups - 1;
        sr.have_last = 1;
        group += (uint64_t)groups;
        done_rows += n;
    }
    if (!ret) {
        uint32_t nd = 0;
        sg_particles_flush(ps, done, pcap, &nd);
        for (uint32_t i = 0; i < nd && i < pcap; ++i) fn(fctx, &done[i]);
        nparticles += nd;
    }
    const double px = (double)done_rows * W;
    snprintf(summary, slen, "\"rows\":%ld,\"start\":%ld,\"bin\":%d,\"k\":%d,\"words\":%llu,\"particles\":%llu,\"pl_s\":%.3f,"
             "\"out_s\":%.3f,\"feed_s\":%.3f,\"total_s\":%.3f,\"pl_mpx_s\":%.1f,\"total_mpx_s\":%.1f,\"error\":\"%s\"",
             done_rows, start, bin, k, (unsigned long long)words, (unsigned long long)nparticles, t_pl, t_out, t_feed, now_s() - t0,
             t_pl > 0 ? px / t_pl / 1e6 : 0, px / (now_s() - t0) / 1e6, err);
out:
    if (ret && !summary[0]) snprintf(summary, slen, "\"error\":\"%s\"", err);
    sg_particles_close(ps);
    free(rowsbuf); free(last); free(pw); free(done);
    sg_fpga_close(&f);
    fclose(in);
    return ret;
}

struct detect_out { FILE *f; unsigned long long dark, bright; };

static void detect_cb(void *ctx, const struct sg_particle *p)
{
    struct detect_out *o = ctx;
    if (p->polarity == 1) ++o->dark; else ++o->bright;
    if (o->f)
        fprintf(o->f, "%.2f,%.2f,%u,%llu,%u,%llu,%u,%s,%.1f,%.2f,%.1f\n", p->cx, p->cy, p->x0, (unsigned long long)p->y0,
                p->x1 - p->x0, (unsigned long long)(p->y1 - p->y0), p->pixels, p->polarity == 1 ? "dark" : "bright",
                p->peak, p->blocked_px, p->background);
}

static int parse_common(int argc, char **argv, long *start, long *rows, int *bin, int *k, const char **out, double *line_rate)
{
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--start") && i + 1 < argc) *start = atol(argv[++i]);
        else if (!strcmp(argv[i], "--rows") && i + 1 < argc) *rows = atol(argv[++i]);
        else if (!strcmp(argv[i], "--bin") && i + 1 < argc) *bin = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--k") && i + 1 < argc) *k = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--out") && i + 1 < argc) *out = argv[++i];
        else if (!strcmp(argv[i], "--line-rate") && i + 1 < argc && line_rate) *line_rate = atof(argv[++i]);
        else { fprintf(stderr, "unknown option %s\n", argv[i]); return 2; }
    }
    if (*bin != 1 && *bin != 3) return 2;
    if (*k < 0) *k = *bin == 3 ? 428 : 173;
    return 0;
}

static int cmd_detect(int argc, char **argv)
{
    long start = 0, rows = -1;
    int bin = 3, k = -1;
    const char *out = NULL;
    if (parse_common(argc, argv, &start, &rows, &bin, &k, &out, NULL)) return 2;
    struct detect_out o = {NULL, 0, 0};
    if (out && !(o.f = fopen(out, "w"))) { perror(out); return 1; }
    if (o.f) fprintf(o.f, "cx,cy,x,y,w,h,hit_pixels,polarity,peak_gray,blocked_px,background\n");
    char summary[512] = "";
    int ret = scan_particles(argv[0], start, rows, bin, k, detect_cb, &o, summary, sizeof summary);
    if (o.f) fclose(o.f);
    printf("SGPL {\"event\":\"detect\",\"ok\":%s,\"file\":\"%s\",\"out\":\"%s\",\"dark\":%llu,\"bright\":%llu,%s}\n",
           ret ? "false" : "true", argv[0], out ? out : "", o.dark, o.bright, summary);
    return ret;
}

struct calib_pts { double *x, *y; int n, cap; int overflow; };

static void calib_cb(void *ctx, const struct sg_particle *p)
{
    struct calib_pts *c = ctx;
    /* 同电脑版 calib.find_dots：只要暗点，面积 2..6000（降噪图像素，这里是命中像素） */
    if (p->polarity != 1 || p->pixels < 2 || p->pixels > 6000) return;
    if (c->n == c->cap) {
        int ncap = c->cap ? c->cap * 2 : 4096;
        double *nx = realloc(c->x, (size_t)ncap * sizeof *nx), *ny = realloc(c->y, (size_t)ncap * sizeof *ny);
        if (!nx || !ny) { c->overflow = 1; if (nx) c->x = nx; if (ny) c->y = ny; return; }
        c->x = nx; c->y = ny; c->cap = ncap;
    }
    c->x[c->n] = p->cx;
    c->y[c->n] = p->cy;
    ++c->n;
}

static int cmd_calib(int argc, char **argv)
{
    long start = 0, rows = -1;
    int bin = 3, k = -1;
    const char *out = NULL;
    double line_rate = 0;
    if (parse_common(argc, argv, &start, &rows, &bin, &k, &out, &line_rate)) return 2;
    struct calib_pts c = {NULL, NULL, 0, 0, 0};
    char summary[512] = "";
    double t0 = now_s();
    int ret = scan_particles(argv[0], start, rows, bin, k, calib_cb, &c, summary, sizeof summary);
    if (!ret && c.overflow) { ret = 1; snprintf(summary, sizeof summary, "\"error\":\"out of memory for dots\""); }
    struct sg_calib_result r;
    memset(&r, 0, sizeof r);
    double t_fit = 0;
    if (!ret) {
        double t1 = now_s();
        sg_calib_points(c.x, c.y, c.n, line_rate, W, &r);
        t_fit = now_s() - t1;
        if (out) {
            FILE *f = fopen(out, "w");
            if (f) { sg_calib_write_json(f, &r, c.x, c.y, c.n, 1); fputc('\n', f); fclose(f); }
            else { perror(out); ret = 1; }
        }
    }
    printf("SGPL {\"event\":\"calib\",\"ok\":%s,\"file\":\"%s\",\"out\":\"%s\",\"dots\":%d,\"fit_s\":%.3f,\"all_s\":%.3f,%s,\"result\":",
           (!ret && r.ok) ? "true" : "false", argv[0], out ? out : "", c.n, t_fit, now_s() - t0, summary);
    if (!ret) sg_calib_write_json(stdout, &r, c.x, c.y, c.n, 0);
    else printf("null");
    printf("}\n");
    sg_calib_free(&r);
    free(c.x);
    free(c.y);
    return (!ret && r.ok) ? 0 : 1;
}

/* ---------------------------------------------------------------- 回放：文件当作连续流，走实时用的同一个处理器 */
/* 按 2000 行一块交给 sg_plproc（--processor pl 用的就是它），颗粒写 CSV（行号换回流的绝对行）。
 * 用途：核对实时路径（分段流水）和 detect（整段一次）结果一致；测每块各环节耗时。流末尾还开着的颗粒不输出。 */
static int cmd_replay(int argc, char **argv)
{
    long start = 0, rows = -1;
    int bin = 3, k = -1;
    const char *out = NULL;
    if (parse_common(argc, argv, &start, &rows, &bin, &k, &out, NULL)) return 2;
    const long block = 2000;
    FILE *in = fopen(argv[0], "rb");
    long w, h, off;
    if (!in || pgm_header(in, &w, &h, &off) || w != W) { printf("SGPL {\"event\":\"replay\",\"ok\":false,\"error\":\"need 8-bit P5 width 16384\"}\n"); if (in) fclose(in); return 1; }
    if (rows < 0 || start + rows > h) rows = h - start;
    FILE *o = out ? fopen(out, "w") : NULL;
    if (o) fprintf(o, "x0,x1,y0,y1,area,peak,cx,cy\n");
    uint8_t *buf = malloc((size_t)block * W);
    struct sg_processor proc = {0};
    struct sg_plproc_params prm = {bin, k, 1u << 16, (uint64_t)block * W, 1};
    char err[256] = "";
    int ret = buf ? sg_plproc_open(&proc, &prm, err, sizeof err) : -ENOMEM;
    uint64_t total = 0;
    long done = 0, blocks = 0;
    unsigned truncated = 0;
    int roi_x0 = -1, roi_x1 = -1, left = -1, right = -1;      /* 最后一块的玻璃范围（流式） */
    fseeko(in, (off_t)off + (off_t)start * W, SEEK_SET);
    const double t0 = now_s();
    while (!ret && done < rows) {
        const long n = rows - done < block ? rows - done : block;
        if (fread(buf, 1, (size_t)n * W, in) != (size_t)n * W) { snprintf(err, sizeof err, "short read"); ret = -EIO; break; }
        struct sg_image_view v = {buf, (uint64_t)blocks, (uint64_t)(start + done), 0, (uint64_t)n * W, W, (uint32_t)n, W, SG_PIXEL_MONO8, 0, 0};
        struct sg_processing_result res;
        ret = proc.process(proc.context, &v, 5000, &res);
        if (ret) { snprintf(err, sizeof err, "process: %s", strerror(-ret)); break; }
        const struct sg_candidate *c;
        uint32_t cnt, flags;
        sg_plproc_last(&proc, &c, &cnt, &flags);
        if (flags & SG_CAND_FLAG_TRUNCATED) ++truncated;
        for (uint32_t i = 0; i < cnt && o; ++i)
            fprintf(o, "%u,%u,%lld,%lld,%u,%u,%.3f,%.3f\n", c[i].x0, c[i].x1, (long long)v.first_line + (int32_t)c[i].y0,
                    (long long)v.first_line + (int32_t)c[i].y1, c[i].area, c[i].peak, c[i].cx, (double)v.first_line + c[i].cy);
        total += cnt;
        done += n;
        ++blocks;
        const struct sg_glass_block *gb;
        if (!sg_plproc_glass(&proc, &gb)) { roi_x0 = gb->roi_x0; roi_x1 = gb->roi_x1; left = gb->left.edge; right = gb->right.edge; }
    }
    const double t_all = now_s() - t0;
    struct sg_plproc_stats st = {0};
    if (proc.context) sg_plproc_stats(&proc, &st);
    const double b = st.blocks ? (double)st.blocks : 1;
    printf("SGPL {\"event\":\"replay\",\"ok\":%s,\"file\":\"%s\",\"out\":\"%s\",\"rows\":%ld,\"blocks\":%ld,\"particles\":%llu,"
           "\"truncated_blocks\":%u,\"copy_ms\":%.1f,\"pl_wait_ms\":%.1f,\"out_ms\":%.1f,\"feed_ms\":%.1f,\"process_ms\":%.1f,"
           "\"process_ms_max\":%.1f,\"glass_ms\":%.1f,\"glass_roi\":[%d,%d],\"glass_edges\":[%d,%d],\"all_s\":%.3f,\"error\":\"%s\"}\n",
           ret ? "false" : "true", argv[0], out ? out : "", done, blocks, (unsigned long long)total, truncated, st.copy_ms / b,
           st.pl_ms / b, st.out_ms / b, st.feed_ms / b, st.total_ms / b, st.max_ms, st.glass_ms / b, roi_x0, roi_x1, left, right, t_all, err);
    if (proc.close) proc.close(proc.context);
    if (o) fclose(o);
    fclose(in);
    free(buf);
    return ret ? 1 : 0;
}

int main(int argc, char **argv)
{
    if (argc >= 3 && !strcmp(argv[1], "load")) return cmd_load(argv[2]);
    if (argc >= 2 && !strcmp(argv[1], "status")) return cmd_status();
    if (argc >= 3 && !strcmp(argv[1], "selftest")) return cmd_selftest(argc - 2, argv + 2);
    if (argc >= 3 && !strcmp(argv[1], "detect")) return cmd_detect(argc - 2, argv + 2);
    if (argc >= 3 && !strcmp(argv[1], "calib")) return cmd_calib(argc - 2, argv + 2);
    if (argc >= 3 && !strcmp(argv[1], "replay")) return cmd_replay(argc - 2, argv + 2);
    if (argc >= 2 && !strcmp(argv[1], "--version")) { printf("sg3000-pl 0.2\n"); return 0; }
    fprintf(stderr, "usage: sg3000-pl load <bit.bin> | status\n"
                    "       selftest <pgm> [--start R --rows N --bin 1|3 --k K --no-arm --hits FILE]\n"
                    "       detect <pgm> [--start R --rows N --bin 1|3 --k K --out particles.csv]\n"
                    "       calib <pgm> [--line-rate HZ --out calib.json]\n"
                    "       replay <pgm> [--start R --rows N --bin 1|3 --k K --out particles.csv]\n");
    return 2;
}
