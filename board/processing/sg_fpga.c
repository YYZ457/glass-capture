/* SPDX-License-Identifier: MIT
 * sg_fpga.c —— 见 sg_fpga.h。 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "sg_fpga.h"
#include "sg_err.h"
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* 寄存器偏移：取自 HLS 生成的 xsg_detect_hw.h（fpga/sg_detect，2026-12-11 导出）。改了 HLS 接口要同步。 */
#define R_AP_CTRL 0x00
#define R_SRC_LO 0x10
#define R_SRC_HI 0x14
#define R_DST_LO 0x1c
#define R_DST_HI 0x20
#define R_GROUPS 0x28
#define R_BIN 0x30
#define R_K 0x38
#define R_RESET 0x40
#define R_CAP 0x48
#define R_NOUT 0x50
#define R_NOUT_CTRL 0x54

/* linux/dma-heap.h（交叉编译器自带的内核头太旧，没有这个文件） */
struct sg_dma_heap_alloc {
    uint64_t len;
    uint32_t fd, fd_flags;
    uint64_t heap_flags;
};
#define SG_DMA_HEAP_IOCTL_ALLOC _IOWR('H', 0x0, struct sg_dma_heap_alloc)

#define FW_NAME "sg_pl.bit.bin"
#define MGR "/sys/class/fpga_manager/fpga0/"
#define LOADED_MARK "/run/sg_pl.loaded"      /* 本次开机已加载过我们的比特流（/run 在内存里，重启即清） */

static int fail(char *err, size_t n, int code, const char *what)
{
    if (err && n) snprintf(err, n, "%s: %s", what, strerror(code));
    return -code;
}

static int write_text(const char *path, const char *text)
{
    int fd = open(path, O_WRONLY);
    if (fd < 0) return -errno;
    ssize_t w = write(fd, text, strlen(text));
    int e = w < 0 ? errno : 0;
    close(fd);
    return w < 0 ? -e : 0;
}

int sg_fpga_state(char *state, size_t n)
{
    int fd = open(MGR "state", O_RDONLY);
    if (fd < 0) return -errno;
    ssize_t r = read(fd, state, n - 1);
    close(fd);
    if (r < 0) return -EIO;
    state[r] = 0;
    for (ssize_t i = r - 1; i >= 0 && (state[i] == '\n' || state[i] == ' '); --i) state[i] = 0;
    return 0;
}

int sg_fpga_load(const char *bin_path, char *err, size_t errlen)
{
    char buf[1 << 16], state[64];
    if (mkdir("/lib/firmware", 0755) && errno != EEXIST) return fail(err, errlen, errno, "mkdir /lib/firmware");
    int in = open(bin_path, O_RDONLY);
    if (in < 0) return fail(err, errlen, errno, bin_path);
    int out = open("/lib/firmware/" FW_NAME, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (out < 0) { close(in); return fail(err, errlen, errno, "/lib/firmware/" FW_NAME); }
    ssize_t r;
    size_t total = 0;
    while ((r = read(in, buf, sizeof buf)) > 0) {
        if (write(out, buf, (size_t)r) != r) { close(in); close(out); return fail(err, errlen, EIO, "copy bitstream"); }
        total += (size_t)r;
    }
    close(in);
    close(out);
    if (r < 0 || total < 1024) return fail(err, errlen, EIO, "bitstream file too small or unreadable");
    unlink(LOADED_MARK);
    int ret = write_text(MGR "flags", "0");
    if (ret) return fail(err, errlen, -ret, MGR "flags");
    ret = write_text(MGR "firmware", FW_NAME);
    if (ret) return fail(err, errlen, -ret, "fpga_manager firmware load");
    if ((ret = sg_fpga_state(state, sizeof state))) return fail(err, errlen, -ret, MGR "state");
    if (strcmp(state, "operating")) {
        if (err) snprintf(err, errlen, "fpga_manager state after load: %s", state);
        return -EIO;
    }
    mkdir("/run", 0755);
    int mk = open(LOADED_MARK, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (mk < 0) return fail(err, errlen, errno, LOADED_MARK);
    close(mk);
    return 0;
}

static volatile uint32_t *map_regs(int mem_fd, uint32_t base)
{
    void *p = mmap(NULL, 0x10000, PROT_READ | PROT_WRITE, MAP_SHARED, mem_fd, base);
    return p == MAP_FAILED ? NULL : (volatile uint32_t *)p;
}

int sg_fpga_open(struct sg_fpga *f, size_t bytes, char *err, size_t errlen)
{
    char state[64];
    memset(f, 0, sizeof *f);
    f->heap_fd = f->buf_fd = f->mem_fd = -1;
    bytes = (bytes + 0xFFFFF) & ~(size_t)0xFFFFF;
    /* 先确认 PL 已配置、而且是本次开机由 sg_fpga_load 加载的我们的设计：
     * 开机时 PL 里是 BOOT.BIN 带的旧设计（状态同样是 operating），那里 0xA0000000 没有从设备，读它会把总线挂死。 */
    if (sg_fpga_state(state, sizeof state) || strcmp(state, "operating")) {
        if (err) snprintf(err, errlen, "PL not configured (fpga_manager state: %s)", state);
        return -ENODEV;
    }
    if (access(LOADED_MARK, F_OK)) {
        if (err) snprintf(err, errlen, "PL detector not loaded since boot (run: sg3000-pl load sg_pl.bit.bin)");
        return -ENODEV;
    }
    f->mem_fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (f->mem_fd < 0) return fail(err, errlen, errno, "/dev/mem");
    f->id = map_regs(f->mem_fd, SG_FPGA_ID_BASE);
    f->ctrl = map_regs(f->mem_fd, SG_FPGA_CTRL_BASE);
    if (!f->id || !f->ctrl) { sg_fpga_close(f); return fail(err, errlen, errno, "map PL registers"); }
    if (f->id[0] != SG_FPGA_ID_VALUE) {
        if (err) snprintf(err, errlen, "PL ID 0x%08x, expected 0x%08x: wrong bitstream loaded", f->id[0], SG_FPGA_ID_VALUE);
        sg_fpga_close(f);
        return -ENODEV;
    }
    /* 连续物理内存：CMA dma-heap */
    f->heap_fd = open("/dev/dma_heap/reserved", O_RDWR | O_CLOEXEC);
    if (f->heap_fd < 0) { int e = errno; sg_fpga_close(f); return fail(err, errlen, e, "/dev/dma_heap/reserved"); }
    struct sg_dma_heap_alloc a = {.len = bytes, .fd_flags = O_RDWR | O_CLOEXEC};
    if (ioctl(f->heap_fd, SG_DMA_HEAP_IOCTL_ALLOC, &a) < 0) { int e = errno; sg_fpga_close(f); return fail(err, errlen, e, "CMA alloc"); }
    f->buf_fd = (int)a.fd;
    uint8_t *cached = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, f->buf_fd, 0);
    if (cached == MAP_FAILED) { int e = errno; sg_fpga_close(f); return fail(err, errlen, e, "mmap dma-buf"); }
    for (size_t i = 0; i < bytes; i += 4096) (void)*(volatile uint8_t *)(cached + i);   /* 让页表项都建好 */
    int pm = open("/proc/self/pagemap", O_RDONLY);
    if (pm < 0) { int e = errno; munmap(cached, bytes); sg_fpga_close(f); return fail(err, errlen, e, "pagemap"); }
    uint64_t first = 0;
    int bad = 0;
    for (size_t i = 0; i < bytes / 4096 && !bad; ++i) {
        uint64_t ent = 0;
        if (pread(pm, &ent, 8, (off_t)(((uintptr_t)cached / 4096 + i) * 8)) != 8 || !(ent >> 63)) bad = 1;
        uint64_t pfn = ent & ((1ull << 55) - 1);
        if (i == 0) first = pfn;
        else if (pfn != first + i) bad = 2;
    }
    close(pm);
    if (bad || first == 0) {
        munmap(cached, bytes);
        sg_fpga_close(f);
        if (err) snprintf(err, errlen, bad == 2 ? "CMA buffer not physically contiguous" : "cannot read physical address (need root)");
        return -EFAULT;
    }
    f->phys = first * 4096;
    /* 内核清零时留在缓存里的脏行先写回并作废，之后只走非缓存映射 */
    for (size_t i = 0; i < bytes; i += 64) __asm__ volatile("dc civac, %0" ::"r"(cached + i) : "memory");
    __asm__ volatile("dsb sy" ::: "memory");
    munmap(cached, bytes);
    void *nc = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, f->mem_fd, (off_t)f->phys);
    if (nc == MAP_FAILED) { int e = errno; sg_fpga_close(f); return fail(err, errlen, e, "mmap /dev/mem buffer"); }
    f->buf = nc;
    f->size = bytes;
    return 0;
}

void sg_fpga_close(struct sg_fpga *f)
{
    if (f->buf) munmap(f->buf, f->size);
    if (f->ctrl) munmap((void *)f->ctrl, 0x10000);
    if (f->id) munmap((void *)f->id, 0x10000);
    if (f->buf_fd >= 0) close(f->buf_fd);
    if (f->heap_fd >= 0) close(f->heap_fd);
    if (f->mem_fd >= 0) close(f->mem_fd);
    memset(f, 0, sizeof *f);
    f->heap_fd = f->buf_fd = f->mem_fd = -1;
}

static uint64_t now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000u + (uint64_t)t.tv_nsec / 1000000u;
}

int sg_fpga_start(struct sg_fpga *f, size_t src_off, size_t dst_off, int groups, int bin, int k, int reset, uint32_t cap)
{
    if (!f->buf || (bin != 1 && bin != 3) || groups <= 0 || k < 0 || k > 4095) return -EINVAL;
    const size_t src_bytes = (size_t)groups * bin * 16384u;
    if ((src_off & 7) || (dst_off & 3) || src_off + src_bytes > f->size || dst_off + (size_t)cap * 4 > f->size ||
        (src_off < dst_off + (size_t)cap * 4 && dst_off < src_off + src_bytes))
        return -ERANGE;
    volatile uint32_t *r = f->ctrl;
    if (!(r[R_AP_CTRL / 4] & 4)) return -EBUSY;          /* ap_idle */
    const uint64_t src = f->phys + src_off, dst = f->phys + dst_off;
    r[R_SRC_LO / 4] = (uint32_t)src;
    r[R_SRC_HI / 4] = (uint32_t)(src >> 32);
    r[R_DST_LO / 4] = (uint32_t)dst;
    r[R_DST_HI / 4] = (uint32_t)(dst >> 32);
    r[R_GROUPS / 4] = (uint32_t)groups;
    r[R_BIN / 4] = (uint32_t)bin;
    r[R_K / 4] = (uint32_t)k;
    r[R_RESET / 4] = reset ? 1u : 0u;
    r[R_CAP / 4] = cap;
    __asm__ volatile("dsb sy" ::: "memory");             /* 非缓存写的像素先落到 DDR，再启动 */
    r[R_AP_CTRL / 4] = 1;                                /* ap_start */
    f->running_groups = groups;
    return 0;
}

int sg_fpga_wait(struct sg_fpga *f, uint32_t *nout, uint32_t timeout_ms)
{
    volatile uint32_t *r = f->ctrl;
    const uint64_t t0 = now_ms();
    for (;;) {
        uint32_t c = r[R_AP_CTRL / 4];
        if (c & 2) break;                                /* ap_done（读后清零） */
        if (now_ms() - t0 > timeout_ms) return -ETIMEDOUT;
        if (f->running_groups > 64) usleep(200);
    }
    __asm__ volatile("dsb sy" ::: "memory");
    *nout = r[R_NOUT / 4];
    f->running_groups = 0;
    return 0;
}

int sg_fpga_run(struct sg_fpga *f, size_t src_off, size_t dst_off, int groups, int bin, int k, int reset,
                uint32_t cap, uint32_t *nout, uint32_t timeout_ms)
{
    int ret = sg_fpga_start(f, src_off, dst_off, groups, bin, k, reset, cap);
    return ret ? ret : sg_fpga_wait(f, nout, timeout_ms);
}
