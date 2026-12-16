/* SPDX-License-Identifier: MIT
 *
 * sg3000-stream —— 连续采集 + 处理程序。
 *
 * 组装：
 *   数据源   sg_source      ← 硬件（sg_io_linux + sg_acq 的 begin/next/end）或 合成（--source synthetic）
 *   处理器   sg_processor   ← sg_stats，或 sg_candidates（--processor candidates）
 *   出口     sg_result_sink ← tx_jsonl（stdout），加 --tcp 时前面再串一个 tx_tcp_sink
 *   引擎     sg_pipeline_run
 *
 * 迁移来源：legacy sg_stream_main.c。命令行和输出的 SGJSON 行与 legacy 一致，
 *   区别：去掉 --processor pl（D001）；新增 --device、--processor candidates、--tcp 等。
 * 怎么验证：先 --source synthetic 跑通，再接硬件跑 100 块。
 * 状态：🟡 合成源电脑上跑过；硬件源从没在实机上跑过
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <inttypes.h>
#include <malloc.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#ifndef RENAME_NOREPLACE
#define RENAME_NOREPLACE (1u << 0)
#endif

#include "sg_io_linux.h"
#include "sg_acq.h"
#include "sg_pipeline.h"
#include "tx_jsonl.h"
#include "tx_tcp.h"
#include "sg_candidates.h"
#include "sg_plproc.h"
#include "sg_scanres.h"
#include "sg_pgmcheck.h"
#include "pgm_write.h"
#include "sg_err.h"

static volatile sig_atomic_t stopped;

static void on_signal(int number)
{
    (void)number;
    stopped = 1;
}

/* ==== 两种数据源 ======================================================= */

/* 硬件源：直接包一层 sg_stream_next / sg_stream_end */
struct hardware {
    struct sg_linux_dev dev;
    struct sg_capture_session session;
    struct sg_capture_stream stream;
    /* 诊断（只打印，不参与判断）：失败时的步骤和块头快照。
     * 必须在 sg_stream_end 之前拍下，否则停采会覆盖 session.stage。
     * good_hdr = 最后一个成功块的末包头，用来和失败包对比 src_addr 怎么走。 */
    int fail_error;
    const char *fail_stage;
    uint64_t good_blocks;
    __typeof__(((struct sg_capture_session *)0)->last_hdr) fail_hdr, good_hdr;
    /* --wrap-check：留一份上一块，跨 4 GiB 的那一块和紧随其后的一块各与上一块逐字节比；
     * 另在第 2 块比一次作基线。画面静止（测试图）时三者都应为 0。 */
    int wrap_check, after_wrap, baseline_done;
    unsigned char *prev;
    size_t prev_len;
    uint32_t prev_block;
};

static void wrap_compare(struct hardware *h, const struct sg_capture_frame *f, const char *kind)
{
    uint64_t mismatched = 0, sum = 0;
    size_t i;

    for (i = 0; i < f->length; ++i) {
        int d = (int)f->data[i] - (int)h->prev[i];
        if (d) {
            mismatched++;
            sum += (uint64_t)(d < 0 ? -d : d);
        }
    }
    fprintf(stderr, "WRAPCHECK kind=%s block=%u prev=%u bytes=%zu mismatched=%llu mad=%.4f src=0x%08x\n",
            kind, f->block_id, h->prev_block, f->length, (unsigned long long)mismatched,
            f->length ? (double)sum / (double)f->length : 0.0, h->session.last_hdr.src_addr);
}

static void wrap_check_block(struct hardware *h, const struct sg_capture_frame *f)
{
    int wrapped = h->session.block_wrapped;

    if (h->prev && h->prev_len == f->length) {
        if (wrapped) {
            wrap_compare(h, f, "wrapped");
        } else if (h->after_wrap) {
            wrap_compare(h, f, "after");
        } else if (!h->baseline_done) {
            wrap_compare(h, f, "baseline");
            h->baseline_done = 1;
        }
    }
    h->after_wrap = wrapped;
    if (h->prev_len != f->length) {
        unsigned char *p = realloc(h->prev, f->length);
        if (p == NULL) {
            free(h->prev);
            h->prev = NULL;
            h->prev_len = 0;
            return;
        }
        h->prev = p;
        h->prev_len = f->length;
    }
    memcpy(h->prev, f->data, f->length);
    h->prev_block = f->block_id;
}

static int hardware_next(void *context, struct sg_capture_frame *frame)
{
    struct hardware *h = context;
    int ret = sg_stream_next(&h->stream, frame);

    if (ret == -EINTR && stopped) {
        ret = -ECANCELED;               /* Ctrl+C 打断了正在进行的 DMA ioctl：这是取消，不是错误 */
    }

    if (ret == 0) {
        h->good_hdr = h->session.last_hdr;
        h->good_blocks++;
        if (h->wrap_check && frame->data) {
            wrap_check_block(h, frame);
        }
    } else if (h->fail_error == 0) {
        h->fail_error = ret;
        h->fail_stage = h->session.stage;
        h->fail_hdr = h->session.last_hdr;
    }
    return ret;
}

static void print_header(const char *tag, int valid, uint32_t block_id, uint32_t seq,
                         uint32_t width, uint32_t lines, uint32_t max_lines, uint32_t payload,
                         uint32_t dest_offset, uint32_t src)
{
    if (!valid) {
        fprintf(stderr, "%s none\n", tag);
        return;
    }
    fprintf(stderr, "%s block=%u seq=0x%08x width=%u lines=%u max_lines=%u "
            "payload=%u dest_offset=%u src=0x%08x src_end=0x%09llx\n",
            tag, block_id, seq, width, lines, max_lines, payload, dest_offset, src,
            (unsigned long long)src + payload);
}

/* 失败诊断：和 sg3000-capture 的 FailedStage / LastHeader 同格式，额外给出最后成功的块头。 */
static void hardware_report_failure(const struct hardware *h)
{
    if (h->fail_error == 0) {
        return;
    }
    fprintf(stderr, "FailedStage: %s (error %d) after %llu good blocks\n",
            h->fail_stage ? h->fail_stage : "unknown", h->fail_error,
            (unsigned long long)h->good_blocks);
    print_header("LastHeader", h->fail_hdr.valid, h->fail_hdr.block_id, h->fail_hdr.seq,
                 h->fail_hdr.width, h->fail_hdr.lines, h->fail_hdr.max_lines,
                 h->fail_hdr.payload_len, h->fail_hdr.dest_offset, h->fail_hdr.src_addr);
    print_header("LastGoodHeader", h->good_hdr.valid, h->good_hdr.block_id, h->good_hdr.seq,
                 h->good_hdr.width, h->good_hdr.lines, h->good_hdr.max_lines,
                 h->good_hdr.payload_len, h->good_hdr.dest_offset, h->good_hdr.src_addr);
}

static int hardware_stop(void *context)
{
    struct hardware *h = context;
    return sg_stream_end(&h->stream);
}

/* ==== 网口预览：独立线程发原图，不拖慢采集 ============================
 * 2026-12-05 实板：在处理线程里同步发 3.3 MB 原图，电脑端稍慢时处理线程被卡住，
 * 队列只有 4 块（10 kHz 下约 80 ms 余量），很快 queue_full → -ENOBUFS，采集被预览拖垮。
 * 预览只是给人看的：发送线程忙时这一张预览直接跳过（计数 skipped，结束时打印），
 * 采集数据本身一块不丢。网口出错（断开等）仍然报错结束，不静默。
 * 只在没有候选输出时使用（候选和原图共用一条 TCP 连接，不能两个线程同时写）。 */
struct preview {
    struct tx_tcp *tcp;
    uint32_t every;
    uint64_t seen, sent, skipped;
    uint64_t send_ns, send_ns_max;          /* 每张发送耗时：总和、最大（诊断网口吞吐）*/
    pthread_t thread;
    pthread_mutex_t mu;
    pthread_cond_t cv;
    unsigned char *buf;
    size_t cap;
    uint32_t width, height, block_id;
    int have, busy, stop, err, started;
    int owed;                               /* 轮到发时线程正忙：欠一张，线程一空出来就补发 */
    struct sg_result_sink next;
};

static void *preview_thread(void *arg)
{
    struct preview *p = arg;

    pthread_mutex_lock(&p->mu);
    for (;;) {
        struct sg_capture_frame f;
        int ret;

        while (!p->have && !p->stop) {
            pthread_cond_wait(&p->cv, &p->mu);
        }
        if (!p->have) {
            break;
        }
        p->have = 0;
        p->busy = 1;
        memset(&f, 0, sizeof(f));
        f.data = p->buf;
        f.width = p->width;
        f.height = p->height;
        f.length = (size_t)p->width * p->height;
        f.block_id = p->block_id;
        pthread_mutex_unlock(&p->mu);
        {
            uint64_t t0 = sg_monotonic_ns(), dt;

            ret = tx_tcp_send_frame(p->tcp, &f, 2000);
            dt = sg_monotonic_ns() - t0;
            pthread_mutex_lock(&p->mu);
            p->send_ns += dt;
            if (dt > p->send_ns_max) {
                p->send_ns_max = dt;
            }
        }
        p->busy = 0;
        if (ret) {
            p->err = ret;
            break;
        }
        p->sent++;
    }
    pthread_mutex_unlock(&p->mu);
    return NULL;
}

static int preview_publish(void *context, const struct sg_image_view *v,
                           const struct sg_processing_result *r, uint32_t timeout_ms)
{
    struct preview *p = context;
    int err = 0;

    int due;

    p->seen++;
    due = p->every && p->seen % p->every == 0;
    if (due || p->owed) {
        pthread_mutex_lock(&p->mu);
        err = p->err;
        if (!err) {
            size_t need = (size_t)v->width * v->height;

            if (p->have || p->busy) {
                if (due) {
                    p->skipped++;                   /* 上一张还没发完：这张预览跳过，记一笔欠账 */
                    p->owed = 1;
                }
            } else if (need > p->cap && (p->buf = realloc(p->buf, need)) == NULL) {
                p->cap = 0;
                err = -ENOMEM;
            } else {
                uint32_t y;

                if (need > p->cap) {
                    p->cap = need;
                }
                for (y = 0; y < v->height; ++y) {
                    memcpy(p->buf + (size_t)y * v->width, v->pixels + (size_t)y * v->stride, v->width);
                }
                p->width = v->width;
                p->height = v->height;
                p->block_id = v->card_block_id;
                p->have = 1;
                p->owed = 0;
                pthread_cond_signal(&p->cv);
            }
        }
        pthread_mutex_unlock(&p->mu);
        if (err) {
            return err;                             /* 网口断了要报出来，不静默 */
        }
    }
    if (p->next.publish != NULL) {
        return p->next.publish(p->next.context, v, r, timeout_ms);
    }
    return 0;
}

static int preview_open(struct preview *p, struct tx_tcp *tcp, uint32_t every, struct sg_result_sink next)
{
    memset(p, 0, sizeof(*p));
    p->tcp = tcp;
    p->every = every;
    p->next = next;
    if (pthread_mutex_init(&p->mu, NULL)) {
        return -ENOMEM;
    }
    if (pthread_cond_init(&p->cv, NULL)) {
        pthread_mutex_destroy(&p->mu);
        return -ENOMEM;
    }
    if (pthread_create(&p->thread, NULL, preview_thread, p)) {
        pthread_cond_destroy(&p->cv);
        pthread_mutex_destroy(&p->mu);
        return -EAGAIN;
    }
    p->started = 1;
    return 0;
}

/* 等最后一张发完再返回（之后主线程还要在同一连接上发状态），返回网口错误（若有）。 */
static int preview_close(struct preview *p)
{
    int err;

    if (!p->started) {
        return 0;
    }
    pthread_mutex_lock(&p->mu);
    p->stop = 1;
    pthread_cond_signal(&p->cv);
    pthread_mutex_unlock(&p->mu);
    pthread_join(p->thread, NULL);
    err = p->err;
    fprintf(stderr, "NetPreview every=%u sent=%llu skipped=%llu error=%d send_ms_avg=%.1f send_ms_max=%.1f\n",
            p->every, (unsigned long long)p->sent, (unsigned long long)p->skipped, err,
            p->sent ? (double)p->send_ns / 1e6 / (double)p->sent : 0.0, (double)p->send_ns_max / 1e6);
    pthread_cond_destroy(&p->cv);
    pthread_mutex_destroy(&p->mu);
    free(p->buf);
    p->started = 0;
    return err;
}

/* 合成源：每隔 delay 毫秒造一块 (i + 块号) 的渐变图，只用于测试 */
struct synthetic {
    uint32_t width, height, block, delay;
};

static int synthetic_next(void *context, struct sg_capture_frame *frame)
{
    struct synthetic *s = context;
    size_t n = (size_t)s->width * s->height, i;
    struct timespec pause = { s->delay / 1000u, (long)(s->delay % 1000u) * 1000000L };

    nanosleep(&pause, NULL);
    if (stopped) {
        return -ECANCELED;
    }
    memset(frame, 0, sizeof(*frame));
    frame->data = malloc(n);
    if (frame->data == NULL) {
        return -ENOMEM;
    }
    s->block++;
    for (i = 0; i < n; ++i) {
        frame->data[i] = (unsigned char)(i + s->block);
    }
    frame->width    = s->width;
    frame->height   = s->height;
    frame->length   = n;
    frame->block_id = s->block;
    frame->packets  = 1;
    return 0;
}

static int synthetic_stop(void *context)
{
    (void)context;
    return 0;
}

/* ==== 参数 ============================================================= */

/* 解析非负整数；不合法直接退出（退出码 2）。 */
static uint64_t number(const char *s, uint64_t max)
{
    unsigned long long value;
    char *end;

    if (!s || !*s || *s == '-' || *s == '+') {
        fprintf(stderr, "Invalid number\n");
        exit(2);
    }
    errno = 0;
    value = strtoull(s, &end, 10);
    if (errno || *end || value > max) {
        fprintf(stderr, "Number out of range\n");
        exit(2);
    }
    return value;
}

static void usage(void)
{
    puts("sg3000-stream 0.2 / interface ABI 1\n"
         "--source hardware|synthetic --processor stats|candidates|focus --seconds 30 (0=until stopped)\n"
         "--max-blocks 0 --max-bytes 0 --queue 4 --max-frame-mib 16 --block-policy observe|strict\n"
         "--process-timeout-ms 2000 --emit-ms 1000 --threshold 128 (candidates: 25) --device PATH\n"
         "--save-pgm PATH (stitch continuous blocks into one P5 PGM; fails if block IDs jump)\n"
         "Focus: --processor focus --focus-rows 200 --profile-bins 128 --save-last PATH\n"
         "Diagnose: --wrap-check (compare the block crossing the 4 GiB card address with the previous one)\n"
         "Candidates: --min-area 2 --max-area 0 --max-candidates 4096 --background FILE.csv\n"
         "PL detect: --processor pl --pl-bin 3|1 --pl-k 428 [--no-glass] (load the bitstream first: sg3000-pl load)\n"
         "Scan results: --results PREFIX (with --processor pl: PREFIX-particles.bin + PREFIX-summary.json, see I8)\n"
         "Network: --tcp IP[:PORT] (send candidates per block) --tcp-frame-every 0 (send raw block every N)\n"
         "Synthetic only: --width 256 --height 64 --synthetic-delay-ms 50\n"
         "Output: SGJSON/SGFOCUS lines to stdout; image file written only when --save-pgm or --save-last is given.");
}

/* ==== 实时流式对焦处理器 + 精简 SGFOCUS 出口 ============================= */

struct focus_ctx {
    uint32_t window_rows, bins;
    uint64_t emit_ns, last_emit_ns;
    int has_data;
    struct sg_pgm_check stats;
    struct sg_pgm_profile prof;
    const char *save_last_path;
    uint8_t *last_buf;
    size_t last_cap, last_len;
    uint32_t last_w, last_h;
};

static void hex_encode_profile(char *dst, const uint16_t *vals, uint32_t n)
{
    static const char hex[] = "0123456789abcdef";
    uint32_t i;

    for (i = 0; i < n; ++i) {
        unsigned v = (vals[i] + 5u) / 10u;
        if (v > 255u) v = 255u;
        dst[2u * i] = hex[(v >> 4) & 0xfu];
        dst[2u * i + 1u] = hex[v & 0xfu];
    }
    dst[2u * n] = '\0';
}

static int focus_process(void *context, const struct sg_image_view *v, uint32_t timeout_ms,
                         struct sg_processing_result *r)
{
    struct focus_ctx *c = context;
    uint64_t now;
    int ret;

    (void)timeout_ms;
    ret = sg_view_validate(v);
    if (ret) {
        return ret;
    }
    memset(r, 0, sizeof(*r));
    r->abi = SG_PROCESS_ABI;
    r->sequence = v->sequence;
    r->first_line = v->first_line;
    r->decision = SG_UNKNOWN;
    r->algorithm = 3;
    r->pixel_count = v->bytes;

    now = sg_monotonic_ns();
    if (c->last_emit_ns && now - c->last_emit_ns < c->emit_ns) {
        c->has_data = 0;
        return 0;
    }
    ret = sg_pgm_focus_window(v->pixels, v->width, v->height, c->window_rows, c->bins,
                              &c->stats, &c->prof);
    if (ret) {
        c->has_data = 0;
        return ret;
    }
    c->last_emit_ns = now;
    c->has_data = 1;
    r->minimum = c->stats.min;
    r->maximum = c->stats.max;
    r->sum = (uint64_t)(c->stats.mean * (double)v->bytes + 0.5);

    if (c->save_last_path) {
        if (v->bytes > c->last_cap) {
            uint8_t *grown = realloc(c->last_buf, (size_t)v->bytes);
            if (!grown) {
                return -ENOMEM;
            }
            c->last_buf = grown;
            c->last_cap = (size_t)v->bytes;
        }
        memcpy(c->last_buf, v->pixels, (size_t)v->bytes);
        c->last_len = (size_t)v->bytes;
        c->last_w = v->width;
        c->last_h = v->height;
    }
    return 0;
}

static int focus_sink_publish(void *context, const struct sg_image_view *v,
                              const struct sg_processing_result *r, uint32_t timeout_ms)
{
    struct focus_ctx *c = context;
    char pm[513], plo[513], phi[513], edge[96], buf[2400];
    int n;

    (void)r;
    if (!c->has_data) {
        return 0;
    }
    hex_encode_profile(pm, c->prof.mean, c->prof.bins);
    hex_encode_profile(plo, c->prof.min, c->prof.bins);
    hex_encode_profile(phi, c->prof.max, c->prof.bins);
    if (c->prof.edge_found) {
        snprintf(edge, sizeof(edge), "[%u,%.2f,%.1f]",
                 c->prof.edge_x, c->prof.edge_width_px, c->prof.edge_contrast);
    } else {
        strcpy(edge, "null");
    }
    n = snprintf(buf, sizeof(buf),
                 "SGFOCUS {\"w\":%u,\"h\":%u,\"rows\":%u,\"seq\":%" PRIu64 ","
                 "\"min\":%u,\"max\":%u,\"mean\":%.2f,\"p1\":%u,\"p50\":%u,\"p99\":%u,"
                 "\"sat\":%" PRIu64 ",\"or\":%u,\"sharp\":%.2f,\"contrast\":%.1f,"
                 "\"edge\":%s,\"seg\":[%.2f,%.2f,%.2f,%.2f,%.2f,%.2f,%.2f,%.2f],"
                 "\"bins\":%u,\"pm\":\"%s\",\"plo\":\"%s\",\"phi\":\"%s\"}\n",
                 v->width, v->height, c->stats.height, v->sequence,
                 c->stats.min, c->stats.max, c->stats.mean,
                 c->stats.p1, c->stats.p50, c->stats.p99,
                 c->stats.saturated, c->stats.or_all,
                 c->prof.sharpness, c->prof.contrast, edge,
                 c->prof.seg_sharpness[0], c->prof.seg_sharpness[1],
                 c->prof.seg_sharpness[2], c->prof.seg_sharpness[3],
                 c->prof.seg_sharpness[4], c->prof.seg_sharpness[5],
                 c->prof.seg_sharpness[6], c->prof.seg_sharpness[7],
                 c->prof.bins, pm, plo, phi);
    if (n < 0 || (size_t)n >= sizeof(buf)) {
        return -EOVERFLOW;
    }
    return tx_jsonl_emit(buf, timeout_ms);
}

/* ==== 整片扫描结果出口：每块结束的颗粒（完整字段）追加进结果文件（sg_scanres） ==== */

struct results_sink {
    struct sg_scanres *res;
    const struct sg_processor *proc;
    uint64_t next_emit_ns, interval_ns;
    struct sg_result_sink next;
};

static int results_publish(void *context, const struct sg_image_view *v,
                           const struct sg_processing_result *r, uint32_t timeout_ms)
{
    struct results_sink *rs = context;
    const struct sg_particle *q;
    const struct sg_glass_block *gb = NULL;
    uint32_t n, flags;
    int ret = sg_plproc_last_particles(rs->proc, &q, &n, &flags);

    if (!ret) {
        if (sg_plproc_glass(rs->proc, &gb)) {
            gb = NULL;
        }
        ret = sg_scanres_block(rs->res, v->first_line, v->first_line + v->height, q, n, flags, gb);
    }
    if (ret) {
        return ret;
    }
    const uint64_t now = sg_monotonic_ns();
    if (now >= rs->next_emit_ns) {
        /* 录制中每秒一行累计数（中控台 / 触控屏显示用）；串口慢写不出去不算错 */
        struct sg_scanres_counts c;
        char line[256];
        sg_scanres_counts(rs->res, &c);
        snprintf(line, sizeof(line),
                 "SGSCAN {\"event\":\"progress\",\"rows\":%" PRIu64 ",\"blocks\":%u,\"particles\":%" PRIu64
                 ",\"dark\":%" PRIu64 ",\"bright\":%" PRIu64 ",\"truncated_blocks\":%u}\n",
                 c.rows, c.blocks, c.total, c.dark, c.bright, c.truncated_blocks);
        (void)tx_jsonl_emit(line, 200);
        rs->next_emit_ns = now + rs->interval_ns;
    }
    return rs->next.publish ? rs->next.publish(rs->next.context, v, r, timeout_ms) : 0;
}

/* ==== 连续长图出口：按块无丢行拼接写单个 P5 Mono8 PGM ========================= */

#define PGM_STREAM_HDR_LEN 27

struct pgm_stream {
    int fd;
    const char *path;
    char *tmp_path;
    uint32_t width;
    uint64_t lines;
    uint64_t total_bytes;
    struct sg_result_sink next;
};

static int pgm_write_all(int fd, const void *data, size_t length)
{
    const unsigned char *p = data;

    while (length) {
        ssize_t n = write(fd, p, length);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -errno;
        }
        if (n == 0) {
            return -EIO;
        }
        p += n;
        length -= (size_t)n;
    }
    return 0;
}

static int pgm_publish_file(const char *tmp_path, const char *path)
{
#ifdef SYS_renameat2
    if (syscall(SYS_renameat2, AT_FDCWD, tmp_path, AT_FDCWD, path, RENAME_NOREPLACE) == 0) {
        return 0;
    }
    if (errno != ENOSYS && errno != EINVAL) {
        return -errno;
    }
#endif
    if (link(tmp_path, path) == 0) {
        (void)unlink(tmp_path);
        return 0;
    }
    if (errno != EPERM && errno != ENOSYS && errno != EINVAL) {
        return -errno;
    }
    if (access(path, F_OK) == 0) {
        return -EEXIST;
    }
    if (rename(tmp_path, path) == 0) {
        return 0;
    }
    return -errno;
}

static int pgm_stream_open(struct pgm_stream *ps, const char *path, struct sg_result_sink next)
{
    char header[PGM_STREAM_HDR_LEN + 1];
    size_t len = strlen(path);
    int n, ret;

    memset(ps, 0, sizeof(*ps));
    ps->fd = -1;
    ps->path = path;
    ps->next = next;

    if (!len || len > SIZE_MAX - 16) {
        return -EINVAL;
    }
    if (access(path, F_OK) == 0) {
        return -EEXIST;
    }
    ps->tmp_path = malloc(len + 16);
    if (!ps->tmp_path) {
        return -ENOMEM;
    }
    snprintf(ps->tmp_path, len + 16, "%s.tmp", path);
    ps->fd = open(ps->tmp_path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (ps->fd < 0) {
        ret = -errno;
        free(ps->tmp_path);
        ps->tmp_path = NULL;
        return ret;
    }
    n = snprintf(header, sizeof(header), "P5\n%6u %12" PRIu64 "\n255\n", 0u, UINT64_C(0));
    if (n != PGM_STREAM_HDR_LEN) {
        close(ps->fd);
        (void)unlink(ps->tmp_path);
        free(ps->tmp_path);
        ps->tmp_path = NULL;
        return -EOVERFLOW;
    }
    ret = pgm_write_all(ps->fd, header, PGM_STREAM_HDR_LEN);
    if (ret) {
        close(ps->fd);
        (void)unlink(ps->tmp_path);
        free(ps->tmp_path);
        ps->tmp_path = NULL;
        return ret;
    }
    return 0;
}

static int pgm_stream_publish(void *context, const struct sg_image_view *v,
                              const struct sg_processing_result *r, uint32_t timeout_ms)
{
    struct pgm_stream *ps = context;
    int ret;

    if (v->flags & SG_META_ID_DISCONTINUITY) {
        return -EPROTO;
    }
    if (v->width == 0 || v->width > 999999u || v->height == 0 ||
        ps->lines > UINT64_C(999999999999) - v->height) {
        return -EOVERFLOW;
    }
    if (ps->width == 0) {
        ps->width = v->width;
    } else if (ps->width != v->width) {
        return -EPROTO;
    }
    ret = pgm_write_all(ps->fd, v->pixels, v->bytes);
    if (ret) {
        return ret;
    }
    ps->lines += v->height;
    ps->total_bytes = PGM_STREAM_HDR_LEN + (uint64_t)ps->width * ps->lines;
    return ps->next.publish(ps->next.context, v, r, timeout_ms);
}

static int pgm_stream_close(struct pgm_stream *ps, int commit)
{
    char header[PGM_STREAM_HDR_LEN + 1];
    int ret = 0, n;

    if (!ps->tmp_path) {
        return 0;
    }
    if (commit && ps->fd >= 0 && ps->width > 0 && ps->lines > 0) {
        n = snprintf(header, sizeof(header), "P5\n%6u %12" PRIu64 "\n255\n", ps->width, ps->lines);
        if (n != PGM_STREAM_HDR_LEN) {
            ret = -EOVERFLOW;
        } else if (lseek(ps->fd, 0, SEEK_SET) != 0) {
            ret = -errno;
        } else {
            ret = pgm_write_all(ps->fd, header, PGM_STREAM_HDR_LEN);
        }
        if (!ret && fsync(ps->fd) != 0) {
            ret = -errno;
        }
        if (close(ps->fd) != 0 && !ret) {
            ret = -errno;
        }
        ps->fd = -1;
        if (!ret) {
            ret = pgm_publish_file(ps->tmp_path, ps->path);
        }
    } else {
        if (ps->fd >= 0) {
            close(ps->fd);
            ps->fd = -1;
        }
    }
    if (!commit || ret) {
        (void)unlink(ps->tmp_path);
    }
    free(ps->tmp_path);
    ps->tmp_path = NULL;
    return ret;
}

/* 读 verify/V3 --save-background 写出的 CSV（表头 x,mean,sigma，x 从 0 连续）。 */
static int load_background(const char *path, float **mean_out, uint32_t *width_out)
{
    FILE *f = fopen(path, "r");
    char line[128];
    float *mean = NULL;
    uint32_t n = 0, cap = 0;
    int ret = 0;

    if (f == NULL) {
        return -errno;
    }
    if (!fgets(line, sizeof(line), f) || strncmp(line, "x,mean,sigma", 12)) {
        fclose(f);
        return -EINVAL;
    }
    while (fgets(line, sizeof(line), f)) {
        unsigned x;
        float m, sd;

        if (sscanf(line, "%u,%f,%f", &x, &m, &sd) != 3 || x != n || x >= 65536) {
            ret = -EINVAL;
            break;
        }
        if (n == cap) {
            float *grown;
            cap = cap ? cap * 2 : 4096;
            grown = realloc(mean, cap * sizeof(*mean));
            if (grown == NULL) {
                ret = -ENOMEM;
                break;
            }
            mean = grown;
        }
        mean[n++] = m;
    }
    fclose(f);
    if (!ret && n == 0) {
        ret = -EINVAL;
    }
    if (ret) {
        free(mean);
        return ret;
    }
    *mean_out = mean;
    *width_out = n;
    return 0;
}

/* ==== 硬件源的准备：打开 → 会话 → begin → 打印 preflight 事件 =========== */

static int hardware_start(struct hardware *h, const char *device, uint64_t max_frame_bytes,
                          int *begin_attempted)
{
    struct sg_capture_options capture;
    struct sg_capture_io io;
    char line[400];
    int ret, e;

    ret = sg_linux_open(&h->dev, device, &stopped);
    if (ret) {
        return ret;
    }
    sg_linux_io(&h->dev, &io);
    sg_capture_default_options(&capture);
    capture.max_frame_bytes = (size_t)max_frame_bytes;
    ret = sg_capture_session_init(&h->session, &io);
    if (ret) {
        return ret;
    }

    *begin_attempted = 1;
    ret = sg_stream_begin(&h->stream, &h->session, &capture);
    snprintf(line, sizeof(line),
             "SGJSON {\"schema\":1,\"event\":\"preflight\",\"valid_mask\":%u,\"ddr\":%u,"
             "\"clocks\":%u,\"error\":%d}\n",
             h->stream.preflight.valid_mask, h->stream.preflight.ddr_status,
             h->stream.preflight.pixel_clocks, ret);
    e = tx_jsonl_emit(line, 2000);
    return ret ? ret : e;
}

int main(int argc, char **argv)
{
    static const struct option args[] = {
        {"source", 1, 0, 's'}, {"processor", 1, 0, 'p'}, {"seconds", 1, 0, 'd'},
        {"max-blocks", 1, 0, 'n'}, {"max-bytes", 1, 0, 'M'}, {"queue", 1, 0, 'q'},
        {"max-frame-mib", 1, 0, 'm'}, {"block-policy", 1, 0, 'b'},
        {"process-timeout-ms", 1, 0, 't'}, {"emit-ms", 1, 0, 'e'},
        {"threshold", 1, 0, 'r'}, {"width", 1, 0, 'w'}, {"height", 1, 0, 'h'},
        {"synthetic-delay-ms", 1, 0, 'i'}, {"device", 1, 0, 'D'},
        {"save-pgm", 1, 0, 'O'}, {"focus-rows", 1, 0, 'W'}, {"profile-bins", 1, 0, 'P'},
        {"save-last", 1, 0, 'L'}, {"wrap-check", 0, 0, 'X'},
        {"min-area", 1, 0, 'A'}, {"max-area", 1, 0, 'B'}, {"max-candidates", 1, 0, 'C'},
        {"background", 1, 0, 'G'}, {"tcp", 1, 0, 'T'}, {"tcp-frame-every", 1, 0, 'F'},
        {"pl-bin", 1, 0, 'H'}, {"pl-k", 1, 0, 'K'}, {"no-glass", 0, 0, 'N'}, {"results", 1, 0, 'R'},
        {"version", 0, 0, 'v'}, {"help", 0, 0, '?'}, {0, 0, 0, 0}};
    struct sg_plproc_params plp = { 3, -1, 4096, 0, 1 };   /* 玻璃范围默认开，--no-glass 关 */
    const char *source_name = "hardware", *processor_name = "stats";
    const char *device = SG_DEFAULT_DEVICE, *background_path = NULL, *tcp_target = NULL;
    const char *save_pgm_path = NULL, *save_last_path = NULL, *results_prefix = NULL;
    struct results_sink results = { 0 };
    struct sg_plproc_stats pl_stats = { 0 };
    struct sg_candidate_params cand = { 0, 2, 0, 4096 };
    struct tx_tcp tcp = { -1, 0 };
    struct tx_tcp_sink tcp_sink;
    static struct preview preview;     /* static：零初始化，goto done 时 preview_close 是空操作 */
    struct pgm_stream pgm;
    struct focus_ctx focus = { .window_rows = 200, .bins = 128 };
    float *bg_mean = NULL;
    uint32_t bg_width = 0, frame_every = 0;
    int threshold_given = 0, pgm_opened = 0;
    struct sg_pipeline_options o = {
        .queue_depth = 4, .processing_timeout_ms = 2000, .max_blocks = 0,
        .duration_ms = 30000, .max_frame_bytes = 16u * 1024u * 1024u, .cancel = &stopped };
    struct synthetic synthetic = { 256, 64, 0, 50 };
    struct hardware hardware;
    struct sg_processor processor = { 0 };
    struct sg_source source = { 0 };
    struct tx_jsonl output = { 0 };
    struct sg_result_sink sink;
    struct sg_pipeline_stats stats = { 0 };
    struct sigaction action;
    uint32_t threshold = 128;
    uint64_t emit_ms = 1000;
    int c, ret = 0, old_flags = -1, begin_attempted = 0, e;
    char line[1800];

    memset(&hardware, 0, sizeof(hardware));
    hardware.dev.fd = hardware.dev.lock_fd = -1;

    /* ---- 解析命令行 ---- */
    /* 每块 32 MB 的缓冲区默认走 mmap：每收一块都要重新缺页 + 清零约 8000 页，等于多写一遍内存。
     * 把 mmap 门槛提到 glibc 允许的上限（32 MiB，一块 16384 × 2000 = 32.77 MB 刚好在它之下），
     * 并且不把堆还给系统 → 缓冲区在堆里循环使用，第一轮之后不再缺页。失败也无妨（只是慢回原样）。 */
    (void)mallopt(M_MMAP_THRESHOLD, 32 * 1024 * 1024);
    (void)mallopt(M_TRIM_THRESHOLD, 512 * 1024 * 1024);

    while ((c = getopt_long(argc, argv, "", args, NULL)) != -1) {
        switch (c) {
        case 's': source_name = optarg; break;
        case 'p': processor_name = optarg; break;
        case 'd': o.duration_ms = number(optarg, 86400) * 1000; break;
        case 'n': o.max_blocks = number(optarg, UINT64_MAX); break;
        case 'M': o.max_bytes = number(optarg, UINT64_MAX); break;
        case 'q': o.queue_depth = (unsigned)number(optarg, 16); break;
        case 'm': o.max_frame_bytes = number(optarg, 256) * 1024u * 1024u; break;
        case 'b':
            if (strcmp(optarg, "observe") && strcmp(optarg, "strict")) {
                return 2;
            }
            o.strict_block_ids = !strcmp(optarg, "strict");
            break;
        case 't': o.processing_timeout_ms = (unsigned)number(optarg, 60000); break;
        case 'e': emit_ms = number(optarg, 60000); break;
        case 'r': threshold = (uint32_t)number(optarg, 255); threshold_given = 1; break;
        case 'A': cand.min_area = (uint32_t)number(optarg, 1u << 24); break;
        case 'B': cand.max_area = (uint32_t)number(optarg, 1u << 24); break;
        case 'C': cand.max_candidates = (uint32_t)number(optarg, SG_CANDIDATES_MAX_LABELS); break;
        case 'G': background_path = optarg; break;
        case 'T': tcp_target = optarg; break;
        case 'F': frame_every = (uint32_t)number(optarg, 1000000); break;
        case 'H': plp.bin = (int)number(optarg, 3); break;
        case 'K': plp.k = (int)number(optarg, 4095); break;
        case 'N': plp.glass_roi = 0; break;
        case 'R': results_prefix = optarg; break;
        case 'w': synthetic.width = (uint32_t)number(optarg, 32768); break;
        case 'h': synthetic.height = (uint32_t)number(optarg, 32768); break;
        case 'i': synthetic.delay = (uint32_t)number(optarg, 10000); break;
        case 'D': device = optarg; break;
        case 'O': save_pgm_path = optarg; break;
        case 'W': focus.window_rows = (uint32_t)number(optarg, 65535); break;
        case 'P': focus.bins = (uint32_t)number(optarg, 256); break;
        case 'L': save_last_path = optarg; break;
        case 'X': hardware.wrap_check = 1; break;
        case 'v': puts("sg3000-stream 0.2 ABI 1"); return 0;
        default:
            usage();
            return c == '?' && optind > 1 && !strcmp(argv[optind - 1], "--help") ? 0 : 2;
        }
    }
    if (optind != argc ||
        (strcmp(source_name, "hardware") && strcmp(source_name, "synthetic")) ||
        (strcmp(processor_name, "stats") && strcmp(processor_name, "candidates") &&
         strcmp(processor_name, "focus") && strcmp(processor_name, "pl")) ||
        (plp.bin != 1 && plp.bin != 3) ||
        (frame_every && !tcp_target) ||
        (results_prefix && strcmp(processor_name, "pl")) ||
        focus.bins < 8 || focus.bins > 256 ||
        !o.queue_depth || !o.max_frame_bytes || !o.processing_timeout_ms || !emit_ms ||
        o.max_frame_bytes * (o.queue_depth + 2u) > UINT64_C(512) * 1024 * 1024 ||
        !synthetic.width || !synthetic.height ||
        (uint64_t)synthetic.width * synthetic.height > o.max_frame_bytes) {
        usage();
        return 2;
    }
    o.synthetic = !strcmp(source_name, "synthetic");

    /* ---- 信号；stdout 设成非阻塞，写满时由 tx_jsonl 按超时处理 ---- */
    memset(&action, 0, sizeof(action));
    action.sa_handler = on_signal;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, NULL) || sigaction(SIGTERM, &action, NULL)) {
        return 1;
    }
    signal(SIGPIPE, SIG_IGN);
    old_flags = fcntl(STDOUT_FILENO, F_GETFL);
    if (old_flags < 0 || fcntl(STDOUT_FILENO, F_SETFL, old_flags | O_NONBLOCK)) {
        return 1;
    }

    output.source = source_name;
    output.processor = processor_name;
    output.interval_ns = emit_ms * 1000000u;
    tx_jsonl_sink(&output, &sink);

    /* ---- 组装：处理器 ---- */
    if (!strcmp(processor_name, "focus")) {
        focus.emit_ns = emit_ms * 1000000u;
        focus.save_last_path = save_last_path;
        processor = (struct sg_processor){ &focus, focus_process, NULL };
        sink = (struct sg_result_sink){ &focus, focus_sink_publish };
    } else if (!strcmp(processor_name, "candidates")) {
        struct sg_background bg = { 0, NULL, NULL };

        cand.threshold = threshold_given ? threshold : 25;
        if (background_path) {
            ret = load_background(background_path, &bg_mean, &bg_width);
            if (ret) {
                fprintf(stderr, "Cannot load background %s\n", background_path);
                goto done;
            }
            bg.width = bg_width;
            bg.column_mean = bg_mean;
        }
        ret = sg_candidates_open(&processor, &cand, background_path ? &bg : NULL);
    } else if (!strcmp(processor_name, "pl")) {
        /* PL 逐像素检测 + ARM 连颗粒；PL 要先用 sg3000-pl load 加载 */
        char err[256] = "";
        if (plp.k < 0) {
            plp.k = plp.bin == 3 ? 428 : 173;
        }
        plp.max_candidates = cand.max_candidates;
        plp.max_frame_bytes = o.max_frame_bytes;
        ret = sg_plproc_open(&processor, &plp, err, sizeof(err));
        if (ret) {
            snprintf(line, sizeof(line), "SGJSON {\"schema\":1,\"event\":\"error\",\"stage\":\"pl_open\",\"error\":%d,\"text\":\"%s\"}\n",
                     ret, err);
            (void)tx_jsonl_emit(line, 2000);
            goto done;
        }
    } else {
        ret = sg_stats_open(&processor, threshold);
    }
    if (ret) {
        goto done;
    }

    /* ---- 组装：网口出口串在 stdout 出口前面 ---- */
    if (tcp_target) {
        char ip[16];
        uint16_t port;

        ret = tx_tcp_parse_target(tcp_target, ip, &port);
        if (!ret) {
            ret = tx_tcp_connect(&tcp, ip, port, 3000);
        }
        if (ret) {
            fprintf(stderr, "Cannot connect to %s\n", tcp_target);
            goto done;
        }
        if (strcmp(processor_name, "candidates") && strcmp(processor_name, "pl") && frame_every) {
            /* 只发预览原图：放到独立线程，忙就跳过，不拖慢采集 */
            ret = preview_open(&preview, &tcp, frame_every, sink);
            if (ret) {
                goto done;
            }
            sink = (struct sg_result_sink){ &preview, preview_publish };
        } else {
            memset(&tcp_sink, 0, sizeof(tcp_sink));
            tcp_sink.tcp = &tcp;
            tcp_sink.candidates = (!strcmp(processor_name, "candidates") || !strcmp(processor_name, "pl")) ? &processor : NULL;
            tcp_sink.frame_every = frame_every;
            tcp_sink.next = sink;
            tx_tcp_sink(&tcp_sink, &sink);
        }
    }
    if (results_prefix) {
        ret = sg_scanres_open(&results.res, results_prefix, 16384u, plp.bin);
        if (ret) {
            fprintf(stderr, "Cannot open scan results %s: %s\n", results_prefix, strerror(-ret));
            goto done;
        }
        results.proc = &processor;
        results.interval_ns = 1000000000u;
        results.next = sink;
        sink = (struct sg_result_sink){ &results, results_publish };
    }
    if (save_pgm_path) {
        ret = pgm_stream_open(&pgm, save_pgm_path, sink);
        if (ret) {
            fprintf(stderr, "Cannot open output PGM %s: %s\n", save_pgm_path, strerror(-ret));
            goto done;
        }
        pgm_opened = 1;
        sink = (struct sg_result_sink){ &pgm, pgm_stream_publish };
    }
    if (o.synthetic) {
        source = (struct sg_source){ &synthetic, synthetic_next, synthetic_stop };
    } else {
        ret = hardware_start(&hardware, device, o.max_frame_bytes, &begin_attempted);
        if (ret) {
            goto done;
        }
        source = (struct sg_source){ &hardware, hardware_next, hardware_stop };
    }

    snprintf(line, sizeof(line),
             "SGJSON {\"schema\":1,\"event\":\"started\",\"source\":\"%s\",\"processor\":\"%s\","
             "\"queue_depth\":%u,\"max_frame_bytes\":\"%" PRIu64 "\",\"continuity_verified\":false}\n",
             source_name, processor_name, o.queue_depth, o.max_frame_bytes);
    ret = tx_jsonl_emit(line, 2000);
    if (ret) {
        goto done;
    }

    /* ---- 干活 ---- */
    ret = sg_pipeline_run(&source, &processor, &sink, &o, &stats);
    if (results.res && ret == 0) {
        /* 流结束时还开着的颗粒（录制终点切到的）也要进结果，不能悄悄丢 */
        const struct sg_particle *q;
        uint32_t n, flags;
        e = sg_plproc_flush(&processor);
        if (!e) {
            e = sg_plproc_last_particles(&processor, &q, &n, &flags);
        }
        if (!e) {
            e = sg_scanres_tail(results.res, q, n, flags);
        }
        if (e) {
            stats.output_error = e;
            ret = e;
        }
    }
    if (sg_plproc_is(&processor)) {
        struct sg_plproc_stats ps;
        if (!sg_plproc_stats(&processor, &ps) && ps.blocks) {
            pl_stats = ps;
            snprintf(line, sizeof(line),
                     "SGJSON {\"schema\":1,\"event\":\"pl_stats\",\"blocks\":%" PRIu64 ",\"words\":%" PRIu64 ",\"particles\":%" PRIu64 ","
                     "\"copy_ms_avg\":%.1f,\"pl_wait_ms_avg\":%.1f,\"out_ms_avg\":%.1f,\"feed_ms_avg\":%.1f,\"glass_ms_avg\":%.1f,"
                     "\"process_ms_avg\":%.1f,\"process_ms_max\":%.1f}\n",
                     ps.blocks, ps.words, ps.particles, ps.copy_ms / ps.blocks, ps.pl_ms / ps.blocks,
                     ps.out_ms / ps.blocks, ps.feed_ms / ps.blocks, ps.glass_ms / ps.blocks,
                     ps.total_ms / ps.blocks, ps.max_ms);
            (void)tx_jsonl_emit(line, 2000);
        }
    }

done:
    /* 先等预览线程发完最后一张（之后主线程还要在同一连接上发状态）；网口出错要报出来 */
    e = preview_close(&preview);
    if (e) {
        stats.output_error = stats.output_error ? stats.output_error : e;
        if (!ret) {
            ret = e;
        }
    }
    /* end 是幂等的：流水线里已经调过 stop 的话，这里什么都不做 */
    if (begin_attempted) {
        e = sg_stream_end(&hardware.stream);
        if (e) {
            stats.stop_error = e;
            if (!ret) {
                ret = e;
            }
        }
    }
    if (pgm_opened) {
        int commit = (ret == 0 && stats.id_discontinuities == 0 &&
                      stats.queue_full_events == 0 && pgm.lines > 0);
        e = pgm_stream_close(&pgm, commit);
        if (e) {
            stats.output_error = e;
            if (!ret) {
                ret = e;
            }
        } else if (commit) {
            snprintf(line, sizeof(line),
                     "SAVED_PGM width=%u height=%" PRIu64 " bytes=%" PRIu64 " path=%s\n",
                     pgm.width, pgm.lines, pgm.total_bytes, pgm.path);
            e = tx_jsonl_emit(line, 2000);
            if (!ret) {
                ret = e;
            }
        } else if (!ret) {
            ret = pgm.lines == 0 ? -ENODATA : -EPROTO;
        }
    }
    if (results.res) {
        /* 结果和长图同进同退：长图没发布（丢块、队列满、出错），结果也不留 */
        int commit = ret == 0 && stats.id_discontinuities == 0 && stats.queue_full_events == 0;
        struct sg_scanres_counts c;
        char extra[512];
        snprintf(extra, sizeof(extra),
                 "\"pgm\":\"%s\",\"elapsed_ms\":%" PRIu64 ",\"limit_reached\":%s,\"queue_peak\":%u,"
                 "\"pl_process_ms_avg\":%.1f,\"pl_process_ms_max\":%.1f",
                 save_pgm_path ? (strrchr(save_pgm_path, '/') ? strrchr(save_pgm_path, '/') + 1 : save_pgm_path) : "",
                 (stats.finished_ns - stats.started_ns) / 1000000u, stats.limit_reached ? "true" : "false",
                 stats.queue_peak, pl_stats.blocks ? pl_stats.total_ms / pl_stats.blocks : 0.0, pl_stats.max_ms);
        e = sg_scanres_close(results.res, commit, extra, &c);
        results.res = NULL;
        if (e) {
            stats.output_error = e;
            if (!ret) {
                ret = e;
            }
        } else if (commit) {
            snprintf(line, sizeof(line),
                     "SGSCAN {\"event\":\"summary\",\"prefix\":\"%s\",\"rows\":%" PRIu64 ",\"blocks\":%u,"
                     "\"particles\":%" PRIu64 ",\"dark\":%" PRIu64 ",\"bright\":%" PRIu64 ",\"inside\":%" PRIu64
                     ",\"near_edge\":%" PRIu64 ",\"outside\":%" PRIu64 ",\"unknown\":%" PRIu64
                     ",\"glass_final\":%s,\"truncated_blocks\":%u}\n",
                     results_prefix, c.rows, c.blocks, c.total, c.dark, c.bright, c.inside, c.near_edge,
                     c.outside, c.unknown, c.glass_final ? "true" : "false", c.truncated_blocks);
            e = tx_jsonl_emit(line, 2000);
            if (!ret) {
                ret = e;
            }
        }
    }
    if (save_last_path && focus.last_buf && focus.last_len > 0 && ret == 0) {
        struct sg_capture_frame lf;
        memset(&lf, 0, sizeof(lf));
        lf.data = focus.last_buf;
        lf.length = focus.last_len;
        lf.width = focus.last_w;
        lf.height = focus.last_h;
        (void)unlink(save_last_path);
        e = pgm_write(save_last_path, &lf);
        if (e) {
            stats.output_error = e;
            ret = e;
        } else {
            snprintf(line, sizeof(line),
                     "SAVED_LAST width=%u height=%u bytes=%zu path=%s\n",
                     lf.width, lf.height, lf.length, save_last_path);
            e = tx_jsonl_emit(line, 2000);
            if (!ret) {
                ret = e;
            }
        }
    }
    snprintf(line, sizeof(line),
             "SGJSON {\"schema\":1,\"event\":\"ended\",\"source\":\"%s\",\"processor\":\"%s\","
             "\"error\":%d,\"source_error\":%d,\"processing_error\":%d,\"output_error\":%d,"
             "\"stop_error\":%d,\"cancelled\":%s,\"received\":\"%" PRIu64 "\","
             "\"processed\":\"%" PRIu64 "\",\"bytes\":\"%" PRIu64 "\","
             "\"id_discontinuities\":\"%" PRIu64 "\",\"queue_full_events\":\"%" PRIu64 "\","
             "\"queue_peak\":%u,\"elapsed_ms\":\"%" PRIu64 "\","
             "\"dma_chunk\":%u,\"dma_bytes\":\"%" PRIu64 "\",\"dma_ms\":\"%" PRIu64 "\","
             "\"wait_ms\":\"%" PRIu64 "\",\"addr_wraps\":\"%" PRIu64 "\",\"limit_reached\":%s}\n",
             source_name, processor_name, ret, stats.source_error, stats.processing_error,
             stats.output_error, stats.stop_error, stats.cancelled ? "true" : "false",
             stats.received, stats.processed, stats.bytes, stats.id_discontinuities,
             stats.queue_full_events, stats.queue_peak,
             (stats.finished_ns - stats.started_ns) / 1000000u,
             hardware.session.dma_chunk, hardware.session.stats.dma_bytes,
             hardware.session.stats.dma_ms, hardware.session.stats.wait_ms,
             hardware.session.stats.addr_wraps, stats.limit_reached ? "true" : "false");
    e = tx_jsonl_emit(line, 2000);
    if (!ret) {
        ret = e;
    }
    if (tcp.fd >= 0) {
        line[strcspn(line, "\n")] = '\0';
        (void)tx_tcp_send_status(&tcp, 0, line + 7, 2000);   /* 去掉 "SGJSON " 前缀 */
        tx_tcp_close(&tcp);
    }
    free(focus.last_buf);
    free(hardware.prev);
    free(bg_mean);

    if (processor.close) {
        processor.close(processor.context);
    }
    sg_linux_close(&hardware.dev);
    if (old_flags >= 0) {
        fcntl(STDOUT_FILENO, F_SETFL, old_flags);
    }
    if (ret) {
        hardware_report_failure(&hardware);
        fprintf(stderr, "Stream failed: %s (%d)\n", strerror(-ret), ret);
    }
    return ret ? 1 : 0;
}
