/* 电脑上的"假 PL"：接口同 sg_fpga.h，内部用 ARM 参考 sg_linedet（和 PL 逐字一致，见 test_linedet / 板上 selftest）。
 * 只给电脑测试用：让 sg_plproc（实时路径，含分段流水）不上板也能跑、能和整段一次的结果逐项比对。 */
#include "sg_fpga.h"
#include "sg_err.h"
#include "sg_linedet.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static struct sg_linedet ld;
static int ld_bin = -1, ld_k = -1;
static uint32_t pending_nout;

int sg_fpga_load(const char *bin_path, char *err, size_t errlen) { (void)bin_path; snprintf(err, errlen, "fake"); return -ENOTSUP; }
int sg_fpga_state(char *state, size_t n) { snprintf(state, n, "fake"); return 0; }

int sg_fpga_open(struct sg_fpga *f, size_t bytes, char *err, size_t errlen)
{
    memset(f, 0, sizeof *f);
    f->buf = malloc(bytes);
    if (!f->buf) { snprintf(err, errlen, "out of memory"); return -ENOMEM; }
    f->size = bytes;
    f->phys = 0x6b600000u;
    return 0;
}

void sg_fpga_close(struct sg_fpga *f)
{
    free(f->buf);
    memset(f, 0, sizeof *f);
}

int sg_fpga_start(struct sg_fpga *f, size_t src_off, size_t dst_off, int groups, int bin, int k, int reset, uint32_t cap)
{
    if (!f->buf || (bin != 1 && bin != 3) || groups <= 0 || k < 0 || k > 4095) return -EINVAL;
    if (f->running_groups) return -EBUSY;
    const size_t src_bytes = (size_t)groups * bin * 16384u;
    if (src_off + src_bytes > f->size || dst_off + (size_t)cap * 4 > f->size) return -ERANGE;
    if (reset || bin != ld_bin || k != ld_k) {
        if (sg_linedet_init(&ld, bin, k)) return -EINVAL;
        ld_bin = bin;
        ld_k = k;
    }
    pending_nout = (uint32_t)sg_linedet_run(&ld, f->buf + src_off, 16384, groups, (uint32_t *)(void *)(f->buf + dst_off), cap);
    f->running_groups = groups;
    return 0;
}

int sg_fpga_wait(struct sg_fpga *f, uint32_t *nout, uint32_t timeout_ms)
{
    (void)timeout_ms;
    if (!f->running_groups) return -EINVAL;
    f->running_groups = 0;
    *nout = pending_nout;
    return 0;
}

int sg_fpga_run(struct sg_fpga *f, size_t src_off, size_t dst_off, int groups, int bin, int k, int reset,
                uint32_t cap, uint32_t *nout, uint32_t timeout_ms)
{
    int ret = sg_fpga_start(f, src_off, dst_off, groups, bin, k, reset, cap);
    return ret ? ret : sg_fpga_wait(f, nout, timeout_ms);
}
