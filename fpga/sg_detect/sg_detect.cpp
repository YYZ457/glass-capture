// sg_detect —— 挂在内存旁边的逐像素检测核：DDR 读像素 → line_detect（../line_detect_v3）→ 命中字写回 DDR。
// ARM 用 AXI-Lite 写参数、启动、读完成和输出字数（寄存器偏移见 HLS 生成的 xsg_detect_hw.h）。
//
// src：groups × bin 行，每行 16384 字节（8 像素一拍，64 位）。行要连续。
// dst：命中字，格式同 line_detect.h；每组结束有一个 [31:30]=2 的结束字。最多写 cap 个，
//      *nout 永远是真实总数——nout > cap 说明有字没写进去，ARM 必须报错，不能当没事（不静默丢数据）。
// reset=1：背景从这一组重新锁定（新一次扫描）；reset=0：接着上一次调用的状态（跨块连续）。
#include "line_detect.h"
#include "sg_detect.h"

static void rd(const pix_t *src, hls::stream<pix_t> &s, int groups, ap_uint<2> bin) {
    const int n = groups * (bin == 3 ? 3 : 1) * BEATS;
RD: for (int i = 0; i < n; ++i) {
#pragma HLS PIPELINE II=1
#pragma HLS LOOP_TRIPCOUNT min=6144 max=6144000
        s.write(src[i]);
    }
}

static void wr(hls::stream<hit_t> &s, hit_t *dst, int groups, int cap, int *nout) {
    int n = 0, ends = 0;
WR: while (ends < groups) {
#pragma HLS PIPELINE II=1
#pragma HLS LOOP_TRIPCOUNT min=8 max=2000
        hit_t h = s.read();
        if (n < cap) dst[n] = h;
        ++n;
        if (h.range(31, 30) == 2) ++ends;
    }
    *nout = n;
}

void sg_detect(const pix_t *src, hit_t *dst, int groups, ap_uint<2> bin, ap_uint<12> k, bool reset, int cap, int *nout) {
#pragma HLS INTERFACE m_axi port=src offset=slave bundle=gmem0 depth=49152 max_read_burst_length=256 num_read_outstanding=16 max_widen_bitwidth=64
#pragma HLS INTERFACE m_axi port=dst offset=slave bundle=gmem1 depth=65536 max_write_burst_length=16 num_write_outstanding=8
#pragma HLS INTERFACE s_axilite port=src bundle=control
#pragma HLS INTERFACE s_axilite port=dst bundle=control
#pragma HLS INTERFACE s_axilite port=groups bundle=control
#pragma HLS INTERFACE s_axilite port=bin bundle=control
#pragma HLS INTERFACE s_axilite port=k bundle=control
#pragma HLS INTERFACE s_axilite port=reset bundle=control
#pragma HLS INTERFACE s_axilite port=cap bundle=control
#pragma HLS INTERFACE s_axilite port=nout bundle=control
#pragma HLS INTERFACE s_axilite port=return bundle=control
#pragma HLS DATAFLOW
    hls::stream<pix_t> s("pixels");
    hls::stream<hit_t> h("hits");
#pragma HLS STREAM variable=s depth=64
#pragma HLS STREAM variable=h depth=512
    rd(src, s, groups, bin);
    line_detect(s, h, groups, bin, k, reset);
    wr(h, dst, groups, cap, nout);
}
