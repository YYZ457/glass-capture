/* SPDX-License-Identifier: MIT
 *
 * sg_scanserve.h —— 板上"扫描结果请求接口"（HTTP/1.0，只读，GET），接口说明见 docs/interfaces/I8_board_results.md。
 *
 * 整片扫描录完后原图（GB 级）留在板上内存，电脑（以后是板上触控屏）只按需要请求：
 *   GET /api/v1/ping                                   服务在不在、版本
 *   GET /api/v1/scans                                  板上有哪些扫描（宽、高、颗粒数）
 *   GET /api/v1/scans/NAME/summary                     检测汇总 JSON（sg_scanres 写的）
 *   GET /api/v1/scans/NAME/particles                   颗粒表（定长二进制，SGPART01）
 *   GET /api/v1/scans/NAME/preview?kind=min&factor=16&fmt=pgm|bmp    长宽各缩 factor 倍的预览
 *   GET /api/v1/scans/NAME/roi?x=&y=&w=&h=&step=1&kind=mean&fmt=pgm|bmp  任意区域原图（step>1 时按 kind 池化缩小）
 *   GET /api/v1/scans/NAME/crops?ids=3,17,42&size=64   多颗缺陷周围的原分辨率小图（二进制 SGCROP01）
 *   GET /api/v1/scans/NAME/crop?id=3&size=64&fmt=bmp   一颗缺陷的小图（浏览器能直接显示）
 *
 * 这里只有"请求 → 响应字节"的逻辑（不碰 socket），电脑上也能编来测；监听端口在 apps/sg_scan_main.c。
 */
#ifndef SG_SCANSERVE_H
#define SG_SCANSERVE_H
#include <stddef.h>
#include <stdint.h>

#define SGS_VERSION "sg3000-scan 0.1"
#define SGS_API 1
#define SGS_DEFAULT_PORT 8772
#define SGS_MAX_BODY (64u << 20)       /* 一次响应最多 64 MiB（颗粒表、汇总按文件流式发，不受此限） */
#define SGS_MAX_IDS 1024

typedef int (*sgs_write_fn)(void *ctx, const void *data, size_t len);

struct sgs_ctx {
    char dir[256];
    /* 预览缓存：最近一次算过的那片（三种池化一起算） */
    char cache_name[64];
    uint64_t cache_bytes;
    uint32_t cache_factor, cache_w, cache_h;
    uint8_t *cache[3];                 /* min, mean, max */
    double last_preview_ms;
};

void sgs_init(struct sgs_ctx *s, const char *dir);
void sgs_free(struct sgs_ctx *s);
/* 处理一个请求（method 如 "GET"，target 如 "/api/v1/scans?x=1"），把完整 HTTP 响应交给 w。
 * 返回 HTTP 状态码；w 失败时返回负 errno。 */
int sgs_handle(struct sgs_ctx *s, const char *method, const char *target, sgs_write_fn w, void *wctx);
/* 从原始请求头（至少含请求行）解析并处理。 */
int sgs_handle_request(struct sgs_ctx *s, const char *request, sgs_write_fn w, void *wctx);

/* 扫描名：glass-YYYYmmdd-HHMMSS 或 glass-YYYYmmdd-HHMMSS-N。合法返回 1。 */
int sgs_name_ok(const char *name);
/* 以 (cx, cy) 为中心、size×size 的框，推进图内（图比 size 小时缩小）。 */
void sgs_crop_box(double cx, double cy, uint32_t size, uint32_t width, uint64_t height,
                  uint32_t *x0, uint64_t *y0, uint32_t *w, uint32_t *h);
#endif
