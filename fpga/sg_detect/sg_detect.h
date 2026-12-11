#pragma once
#include "line_detect.h"
#ifndef SG_SRC_DEPTH
#define SG_SRC_DEPTH 49152     // 仅供 C/RTL 协同仿真：24 行 × 2048 拍
#endif
#ifndef SG_DST_DEPTH
#define SG_DST_DEPTH 65536
#endif
void sg_detect(const pix_t *src, hit_t *dst, int groups, ap_uint<2> bin, ap_uint<12> k, bool reset, int cap, int *nout);
