/* SPDX-License-Identifier: MIT
 *
 * sg3000-scan —— 板上"扫描结果请求接口"（docs/interfaces/I8_board_results.md）。
 *
 *   sg3000-scan serve [--dir /tmp/sg3000-scan] [--port 8772] [--bind 0.0.0.0]
 *       常驻 HTTP 服务（只读、只有 GET、一次一个请求）。电脑中控台和以后的板载触控屏都走它。
 *       开机自启脚本会在后台启动它；中控台发现没在跑也会自己起一个。
 *   sg3000-scan request [--dir DIR] "GET /api/v1/scans"
 *       不开端口，处理一个请求，把完整 HTTP 响应写到标准输出（没网线时经串口用，也给电脑上的测试用）。
 *
 * 请求逻辑全在 transport/sg_scanserve.c；这里只有命令行和 socket。
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "sg_scanserve.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#ifdef __linux__
#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>
#endif

static void usage(void)
{
    fputs(SGS_VERSION "\n"
          "  sg3000-scan serve [--dir /tmp/sg3000-scan] [--port 8772] [--bind 0.0.0.0]\n"
          "  sg3000-scan request [--dir /tmp/sg3000-scan] \"GET /api/v1/scans\"\n"
          "API (GET only): /api/v1/ping, /api/v1/scans, /api/v1/scans/NAME/{summary,particles,preview,roi,crops,crop}\n",
          stderr);
}

static int write_stdout(void *ctx, const void *data, size_t len)
{
    (void)ctx;
    return fwrite(data, 1, len, stdout) == len ? 0 : -EIO;
}

#ifdef __linux__
static volatile sig_atomic_t stop_flag;
static void on_stop(int sig) { (void)sig; stop_flag = 1; }

static int write_socket(void *ctx, const void *data, size_t len)
{
    const int fd = *(int *)ctx;
    const char *p = data;
    while (len) {
        ssize_t n = send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

static double ms_now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec * 1e-6;
}

static int serve(const char *dir, const char *bind_ip, unsigned port)
{
    static struct sgs_ctx ctx;
    struct sockaddr_in a;
    struct sigaction sa;
    int one = 1;

    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_stop;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGHUP, SIG_IGN);           /* 从串口会话里起的：会话结束不能把服务带走 */
    if (chdir("/")) return 1;          /* 不占着 /tmp/sg3000-scan（中控台要重挂内存盘） */

    const int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) { perror("socket"); return 1; }
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    memset(&a, 0, sizeof a);
    a.sin_family = AF_INET;
    a.sin_port = htons((uint16_t)port);
    if (inet_pton(AF_INET, bind_ip, &a.sin_addr) != 1) { fprintf(stderr, "bad --bind %s\n", bind_ip); return 2; }
    if (bind(fd, (struct sockaddr *)&a, sizeof a) || listen(fd, 8)) {
        fprintf(stderr, "Cannot listen on %s:%u: %s\n", bind_ip, port, strerror(errno));
        close(fd);
        return errno == EADDRINUSE ? 3 : 1;
    }
    sgs_init(&ctx, dir);
    printf("SGSCANSERVE listening %s:%u dir=%s version=\"%s\"\n", bind_ip, port, dir, SGS_VERSION);
    fflush(stdout);
    while (!stop_flag) {
        struct sockaddr_in peer;
        socklen_t pl = sizeof peer;
        int c = accept4(fd, (struct sockaddr *)&peer, &pl, SOCK_CLOEXEC);
        if (c < 0) {
            if (errno == EINTR) continue;
            perror("accept");
            break;
        }
        struct timeval rt = { 5, 0 }, st = { 60, 0 };
        setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &rt, sizeof rt);
        setsockopt(c, SOL_SOCKET, SO_SNDTIMEO, &st, sizeof st);
        setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        char req[16384];
        size_t n = 0;
        int complete = 0;
        while (n < sizeof req - 1) {
            ssize_t k = recv(c, req + n, sizeof req - 1 - n, 0);
            if (k < 0 && errno == EINTR) continue;
            if (k <= 0) break;
            n += (size_t)k;
            req[n] = 0;
            if (strstr(req, "\r\n\r\n") || strstr(req, "\n\n")) { complete = 1; break; }
        }
        if (complete) {
            const double t0 = ms_now();
            int code = sgs_handle_request(&ctx, req, write_socket, &c);
            char *eol = strpbrk(req, "\r\n");
            if (eol) *eol = 0;
            fprintf(stderr, "%s %s %d %.0f ms\n", inet_ntoa(peer.sin_addr), req, code, ms_now() - t0);
        }
        shutdown(c, SHUT_WR);
        close(c);
    }
    close(fd);
    sgs_free(&ctx);
    return 0;
}
#endif

int main(int argc, char **argv)
{
    const char *dir = "/tmp/sg3000-scan", *bind_ip = "0.0.0.0", *req = NULL;
    unsigned long port = SGS_DEFAULT_PORT;
    if (argc >= 2 && (!strcmp(argv[1], "--version") || !strcmp(argv[1], "version"))) { puts(SGS_VERSION); return 0; }
    if (argc < 2) { usage(); return 2; }
    for (int i = 2; i < argc; ++i) {
        if (!strcmp(argv[i], "--dir") && i + 1 < argc) dir = argv[++i];
        else if (!strcmp(argv[i], "--port") && i + 1 < argc) port = strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--bind") && i + 1 < argc) bind_ip = argv[++i];
        else if (argv[i][0] != '-' && !req) req = argv[i];
        else { usage(); return 2; }
    }
    if (strlen(dir) >= 200 || !port || port > 65535) { usage(); return 2; }
    if (!strcmp(argv[1], "request")) {
        static struct sgs_ctx ctx;
        if (!req) { usage(); return 2; }
#ifdef _WIN32
        _setmode(_fileno(stdout), _O_BINARY);
#endif
        sgs_init(&ctx, dir);
        int code = sgs_handle_request(&ctx, req, write_stdout, NULL);
        sgs_free(&ctx);
        fflush(stdout);
        return code == 200 ? 0 : 1;
    }
    if (!strcmp(argv[1], "serve")) {
#ifdef __linux__
        return serve(dir, bind_ip, (unsigned)port);
#else
        (void)bind_ip;
        fputs("serve needs Linux sockets\n", stderr);
        return 1;
#endif
    }
    usage();
    return 2;
}
