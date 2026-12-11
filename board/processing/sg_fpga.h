/* SPDX-License-Identifier: MIT
 *
 * sg_fpga.h —— 在 Linux 用户态使用 PL 检测核 sg_detect（fpga/sg_pl 工程）。
 *
 * 原理：
 *   - 加载：把 .bit.bin 拷到 /lib/firmware，写 /sys/class/fpga_manager/fpga0/firmware，由 PMU 固件在线配置 PL。
 *     不碰 BOOT.BIN。板上 rootfs 在内存里，重启后要重新加载。
 *   - 内存：从 /dev/dma_heap/reserved（CMA）申请一块物理连续的缓冲区，用 /proc/self/pagemap 查物理地址，
 *     再用 /dev/mem（O_SYNC → 非缓存可写合并）映射给 CPU 用。PL 直接读写 DDR，CPU 走非缓存映射，
 *     两边看到的都是 DDR 里的真实内容，不需要每次刷缓存。申请后先把缓存里的脏行清掉一次。
 *   - 控制：AXI-Lite 寄存器在 0xA000_0000（偏移取自 HLS 生成的 xsg_detect_hw.h），
 *     ID 寄存器 0xA001_0000 = 0x53474431。启动后轮询 ap_done。
 * 只有 root 能用（/dev/mem、pagemap）。
 */
#ifndef SG_FPGA_H
#define SG_FPGA_H
#include <stddef.h>
#include <stdint.h>

#define SG_FPGA_CTRL_BASE 0xA0000000u
#define SG_FPGA_ID_BASE 0xA0010000u
#define SG_FPGA_ID_VALUE 0x53474431u        /* "SGD1" */

struct sg_fpga {
    int heap_fd, buf_fd, mem_fd;
    volatile uint32_t *ctrl, *id;
    uint8_t *buf;                           /* 非缓存映射 */
    uint64_t phys;
    size_t size;
    int running_groups;                     /* start 后、wait 前：正在跑的组数（决定轮询间隔） */
};

/* 加载比特流（.bit.bin）。成功返回 0；失败返回负 errno，原因写进 err。 */
int sg_fpga_load(const char *bin_path, char *err, size_t errlen);
/* 读 fpga_manager 状态（"operating" 等），写进 state。 */
int sg_fpga_state(char *state, size_t n);
/* 映射寄存器、确认 ID、申请 bytes 字节连续缓冲区。 */
int sg_fpga_open(struct sg_fpga *f, size_t bytes, char *err, size_t errlen);
void sg_fpga_close(struct sg_fpga *f);
/* 跑一次：src_off 处 groups×bin 行 → dst_off 处命中字（最多 cap 个）。nout 为真实总字数。 */
int sg_fpga_run(struct sg_fpga *f, size_t src_off, size_t dst_off, int groups, int bin, int k, int reset,
                uint32_t cap, uint32_t *nout, uint32_t timeout_ms);
/* 同上，拆成两半：start 写寄存器并启动后立即返回（PL 在后台跑，ARM 可以同时干别的），wait 等它做完取输出字数。
 * start 成功后必须 wait（哪怕要出错返回），否则下一次 start 会因 PL 还忙而 -EBUSY。 */
int sg_fpga_start(struct sg_fpga *f, size_t src_off, size_t dst_off, int groups, int bin, int k, int reset, uint32_t cap);
int sg_fpga_wait(struct sg_fpga *f, uint32_t *nout, uint32_t timeout_ms);
#endif
