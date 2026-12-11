/* SPDX-License-Identifier: MIT
 * sg_linedet.c —— 见 sg_linedet.h。逐行对照 fpga/line_detect_v3/line_detect.cpp 写，截位处都照硬件做。 */
#include "sg_linedet.h"
#include "sg_err.h"
#include <string.h>

int sg_linedet_init(struct sg_linedet *d, int bin, int k)
{
    if (!d || (bin != 1 && bin != 3) || k < 0 || k > 4095) return -EINVAL;
    memset(d, 0, sizeof *d);
    d->bin = bin;
    d->k = k;
    return 0;
}

void sg_linedet_reset(struct sg_linedet *d) { d->seen = 0; }

static void emit(uint32_t *out, size_t cap, size_t *n, uint32_t w)
{
    if (*n < cap) out[*n] = w;
    ++*n;
}

size_t sg_linedet_run(struct sg_linedet *d, const uint8_t *rows, size_t stride, int groups, uint32_t *out, size_t cap)
{
    const int three = d->bin == 3;
    const int dead = three ? 24 : 8;
    size_t n = 0;
    for (int g = 0; g < groups; ++g) {
        const uint8_t *r0 = rows + (size_t)g * d->bin * stride;
        uint32_t locked = 0;
        for (int b = 0; b < SG_LD_BEATS; ++b) {
            int lk = 0;
            for (int l = 0; l < SG_LD_LANES; ++l) {
                const int x = b * SG_LD_LANES + l;
                int s = r0[x];
                if (three) s += r0[stride + x] + r0[2 * stride + x];
                int bg = d->bg[x], c = d->c[x];
                if (d->seen == 0) {
                    bg = three ? (int)(((uint32_t)s * 5461u + 512u) >> 10) & 0xFFF : (s << 4) & 0xFFF;
                    c = 0;
                }
                const int bb = three ? bg * 3 : bg;
                const int dv = ((bb + 8) >> 4) - s;                     /* 暗量：背景 − 像素 */
                const int e = (s << 4) - bb;
                const int ae = e < 0 ? -e : e;
                const int far = (ae << 4) > bb;
                const int cn = far ? (c == 255 ? 255 : c + 1) : (c < 4 ? 0 : c - 4);
                const int st = cn >= SG_LD_HOLD ? 16 : (far ? ((d->seen & 7) == 0 ? 1 : 0) : 2);
                int nb = bg;
                if (e > dead) nb = (bg + st) & 0xFFF;
                else if (e < -dead) nb = (bg - st) & 0xFFF;
                d->ok[x] = c < SG_LD_HOLD;
                if (c >= SG_LD_HOLD) lk = 1;
                d->v[x] = d->seen < 2 ? 0 : (int16_t)(dv + d->d1[x] + d->d2[x]);
                const int b8 = bg >> 4;
                const int m = b8 < SG_LD_DARK + 20 ? 20 : b8 - SG_LD_DARK;
                d->t[x] = (uint32_t)(m * d->k) & 0x3FFFFu;
                d->bg[x] = (uint16_t)nb;
                d->c[x] = (uint8_t)cn;
                d->d2[x] = d->d1[x];
                d->d1[x] = (int16_t)dv;
            }
            locked += lk;
        }
        /* 3×3 和 → 门限 → 命中字（与硬件一样，按拍输出，左右边界外当 0） */
        for (int b = 0; b < SG_LD_BEATS; ++b) {
            uint32_t dk = 0, br = 0;
            for (int l = 0; l < SG_LD_LANES; ++l) {
                const int x = b * SG_LD_LANES + l;
                const int a = x > 0 ? d->v[x - 1] : 0, z = x < SG_LD_WIDTH - 1 ? d->v[x + 1] : 0;
                const int32_t f = (int32_t)(a + d->v[x] + z) * 256;
                if (d->ok[x] && f > (int32_t)d->t[x]) dk |= 1u << l;
                if (d->ok[x] && -f > (int32_t)d->t[x]) br |= 1u << l;
            }
            if (dk || br) emit(out, cap, &n, (1u << 30) | ((uint32_t)b << 16) | (br << 8) | dk);
        }
        emit(out, cap, &n, (2u << 30) | (locked & 0x3FFFFFFFu));
        if (d->seen < (1u << 30)) ++d->seen;
    }
    return n;
}
