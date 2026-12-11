#include "line_detect.h"
typedef ap_int<11> d_t;
void line_detect(hls::stream<pix_t> &in, hls::stream<hit_t> &out, int groups, ap_uint<2> bin, ap_uint<12> k, bool reset) {
#pragma HLS INTERFACE axis port=in
#pragma HLS INTERFACE axis port=out
#pragma HLS INTERFACE s_axilite port=groups
#pragma HLS INTERFACE s_axilite port=bin
#pragma HLS INTERFACE s_axilite port=k
#pragma HLS INTERFACE s_axilite port=reset
#pragma HLS INTERFACE s_axilite port=return
    static ap_uint<20 * LANES> bgm[BEATS];        // per column: 12-bit Q4 background + 8-bit far counter
    static ap_uint<10 * LANES> rs[BEATS];         // running sum of the rows in this group
    static ap_uint<11 * LANES> l1[BEATS], l2[BEATS];
#pragma HLS BIND_STORAGE variable=bgm type=ram_s2p impl=bram
#pragma HLS BIND_STORAGE variable=rs type=ram_s2p impl=bram
#pragma HLS BIND_STORAGE variable=l1 type=ram_s2p impl=bram
#pragma HLS BIND_STORAGE variable=l2 type=ram_s2p impl=bram
    static int seen = 0;
    if (reset) seen = 0;
    const bool three = bin == 3;
GROUP: for (int g = 0; g < groups; ++g) {
#pragma HLS LOOP_TRIPCOUNT min=5000 max=5000
        if (three) {
ACC: for (int i = 0; i < 2 * BEATS; ++i) {
#pragma HLS PIPELINE II=1
#pragma HLS DEPENDENCE variable=rs type=inter false
                ap_uint<11> b = i & (BEATS - 1); pix_t p = in.read(); ap_uint<10 * LANES> o = rs[b], w;
                for (int l = 0; l < LANES; ++l) w.range(10 * l + 9, 10 * l) = (i < BEATS ? ap_uint<10>(0) : ap_uint<10>(o.range(10 * l + 9, 10 * l))) + p.range(8 * l + 7, 8 * l);
                rs[b] = w;
            }
        }
        ap_int<13> v0[LANES], v1[LANES], vlast = 0; ap_uint<18> t1[LANES]; ap_uint<LANES> ok1 = 0; ap_uint<30> locked = 0;
#pragma HLS ARRAY_PARTITION variable=v0 complete
#pragma HLS ARRAY_PARTITION variable=v1 complete
#pragma HLS ARRAY_PARTITION variable=t1 complete
        for (int l = 0; l < LANES; ++l) {
#pragma HLS UNROLL
            v0[l] = 0; v1[l] = 0; t1[l] = 0;
        }
DET: for (int i = 0; i < BEATS + 2; ++i) {
#pragma HLS PIPELINE II=1
#pragma HLS DEPENDENCE variable=bgm type=inter false
#pragma HLS DEPENDENCE variable=l1 type=inter false
#pragma HLS DEPENDENCE variable=l2 type=inter false
            if (i == BEATS + 1) { hit_t e = 0; e.range(31, 30) = 2; e.range(29, 0) = locked; out.write(e); break; }
            ap_int<13> v[LANES]; ap_uint<18> t[LANES]; ap_uint<LANES> ok = 0, lk = 0;
#pragma HLS ARRAY_PARTITION variable=v complete
#pragma HLS ARRAY_PARTITION variable=t complete
            if (i < BEATS) {
                ap_uint<11> b = i; pix_t p = in.read(); ap_uint<10 * LANES> o = rs[b]; ap_uint<20 * LANES> bw = bgm[b], bn; ap_uint<11 * LANES> a1 = l1[b], a2 = l2[b], dn;
                for (int l = 0; l < LANES; ++l) {
#pragma HLS UNROLL
                    ap_uint<10> s = three ? ap_uint<10>(ap_uint<10>(o.range(10 * l + 9, 10 * l)) + p.range(8 * l + 7, 8 * l)) : ap_uint<10>(p.range(8 * l + 7, 8 * l));
                    ap_uint<12> bg = bw.range(20 * l + 11, 20 * l); ap_uint<8> c = bw.range(20 * l + 19, 20 * l + 12);
                    if (seen == 0) { bg = three ? ap_uint<12>((ap_uint<24>(s) * 5461 + 512) >> 10) : ap_uint<12>(ap_uint<14>(s) << 4); c = 0; }
                    ap_uint<14> bb = three ? ap_uint<14>(bg * 3) : ap_uint<14>(bg);
                    d_t d = d_t((bb + 8) >> 4) - d_t(s);
                    ap_int<16> e = ap_int<16>(ap_uint<14>(s) << 4) - ap_int<16>(bb); ap_uint<15> ae = e < 0 ? ap_uint<15>(-e) : ap_uint<15>(e);
                    bool far = (ap_uint<19>(ae) << 4) > bb; ap_uint<8> cn = far ? (c == 255 ? ap_uint<8>(255) : ap_uint<8>(c + 1)) : (c < 4 ? ap_uint<8>(0) : ap_uint<8>(c - 4));
                    bool rl = cn >= HOLD; ap_uint<5> st = rl ? 16 : (far ? ((seen & 7) == 0 ? 1 : 0) : 2); ap_uint<6> dead = three ? 24 : 8;
                    ap_uint<12> nb = bg; if (e > ap_int<16>(dead)) nb = bg + st; else if (e < -ap_int<16>(dead)) nb = bg - st;
                    bn.range(20 * l + 11, 20 * l) = nb; bn.range(20 * l + 19, 20 * l + 12) = cn; ok[l] = c < HOLD; lk[l] = c >= HOLD;
                    d_t x1, x2; x1.range() = a1.range(11 * l + 10, 11 * l); x2.range() = a2.range(11 * l + 10, 11 * l);
                    v[l] = seen < 2 ? ap_int<13>(0) : ap_int<13>(d + x1 + x2); dn.range(11 * l + 10, 11 * l) = d.range();
                    ap_uint<8> b8 = bg >> 4; ap_uint<8> m = b8 < DARK + 20 ? ap_uint<8>(20) : ap_uint<8>(b8 - DARK); t[l] = m * k;
                }
                bgm[b] = bn; l2[b] = a1; l1[b] = dn; if (lk != 0) ++locked;
            } else for (int l = 0; l < LANES; ++l) { v[l] = 0; t[l] = 0; }
            if (i > 0) {
                ap_uint<8> dk = 0, br = 0;
                for (int l = 0; l < LANES; ++l) {
#pragma HLS UNROLL
                    ap_int<13> a = l == 0 ? vlast : v1[l - 1], z = l == LANES - 1 ? v[0] : v1[l + 1]; ap_int<24> f = ap_int<24>(a + v1[l] + z) << 8;
                    if (ok1[l] && f > ap_int<24>(t1[l])) dk[l] = 1; if (ok1[l] && -f > ap_int<24>(t1[l])) br[l] = 1;
                }
                if (dk != 0 || br != 0) { hit_t h = 0; h.range(31, 30) = 1; h.range(26, 16) = i - 1; h.range(15, 8) = br; h.range(7, 0) = dk; out.write(h); }
            }
            vlast = i == 0 ? ap_int<13>(0) : v1[LANES - 1];
            for (int l = 0; l < LANES; ++l) {
#pragma HLS UNROLL
                v1[l] = v[l]; t1[l] = t[l];
            }
            ok1 = ok;
        }
        if (seen < (1 << 30)) ++seen;
    }
}
