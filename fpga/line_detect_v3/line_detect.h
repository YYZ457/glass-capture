// Streaming per-pixel stage: row binning -> per-column background -> 3x3 sum -> relative threshold -> hit words.
#pragma once
#include <ap_int.h>
#include <hls_stream.h>
#define WIDTH 16384
#define LANES 8
#define BEATS (WIDTH / LANES)
#define DARK 24
#define HOLD 160
typedef ap_uint<8 * LANES> pix_t;
typedef ap_uint<32> hit_t;   // [31:30]=1: [26:16] beat, [15:8] bright mask, [7:0] dark mask. [31:30]=2: end of row group, [29:0] beats (8-column units) whose background is re-locking
void line_detect(hls::stream<pix_t> &in, hls::stream<hit_t> &out, int groups, ap_uint<2> bin, ap_uint<12> k, bool reset);
