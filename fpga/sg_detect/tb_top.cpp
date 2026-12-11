// 真实扫描行 → sg_detect（经内存接口，分两次调用，状态要接上）→ 与独立的普通数组模型逐像素比对。
// 模型与 ../line_detect_v3/tb.cpp 是同一套规则；板上 ARM 的 C 版、电脑上的 Python 版也照这个写。
#include "sg_detect.h"
#include <cstdio>
#include <cstdlib>
#include <vector>
using namespace std;

static vector<vector<unsigned char>> model(const vector<unsigned char> &im, int G, int bin, int k) {
    vector<int> bg(WIDTH), c(WIDTH, 0);
    vector<vector<int>> D;
    vector<vector<unsigned char>> M;
    for (int g = 0; g < G; ++g) {
        vector<int> d(WIDTH), T(WIDTH), ok(WIDTH);
        for (int x = 0; x < WIDTH; ++x) {
            int s = 0;
            for (int j = 0; j < bin; ++j) s += im[(size_t)(g * bin + j) * WIDTH + x];
            if (g == 0) { bg[x] = bin == 3 ? (s * 5461 + 512) >> 10 : s * 16; c[x] = 0; }
            d[x] = ((bg[x] * bin + 8) >> 4) - s;
            int m = (bg[x] >> 4) - DARK; if (m < 20) m = 20;
            T[x] = m * k; ok[x] = c[x] < HOLD;
            int e = s * 16 - bg[x] * bin; bool far = abs(e) * 16 > bg[x] * bin;
            c[x] = far ? min(c[x] + 1, 255) : max(c[x] - 4, 0);
            int st = c[x] >= HOLD ? 16 : far ? ((g & 7) == 0) : 2;
            if (e > 8 * bin) bg[x] += st; else if (e < -8 * bin) bg[x] -= st;
        }
        D.push_back(d);
        vector<unsigned char> mask(WIDTH, 0);
        for (int x = 0; x < WIDTH && g >= 2; ++x) {
            int f = 0;
            for (int y = g - 2; y <= g; ++y) for (int q = x - 1; q <= x + 1; ++q) if (q >= 0 && q < WIDTH) f += D[y][q];
            if (ok[x] && f * 256 > T[x]) mask[x] = 1;
            if (ok[x] && -f * 256 > T[x]) mask[x] = 2;
        }
        M.push_back(mask);
    }
    return M;
}

// 解码一次调用的输出字，追加到 masks；返回错误数
static int decode(const vector<hit_t> &w, int n, int groups, vector<vector<unsigned char>> &masks) {
    int ends = 0;
    vector<unsigned char> cur(WIDTH, 0);
    for (int i = 0; i < n; ++i) {
        hit_t h = w[i];
        if (h.range(31, 30) == 2) { masks.push_back(cur); cur.assign(WIDTH, 0); ++ends; continue; }
        if (h.range(31, 30) != 1) { printf("bad word %d\n", i); return 1; }
        int b = h.range(26, 16);
        for (int l = 0; l < LANES; ++l) { if (h[l]) cur[b * LANES + l] = 1; if (h[8 + l]) cur[b * LANES + l] = 2; }
    }
    if (ends != groups) { printf("ends %d != groups %d\n", ends, groups); return 1; }
    return 0;
}

static int run(const vector<unsigned char> &im, int rows, int bin, int k) {
    const int G = rows / bin, cap = 1 << 16;
    // 协同仿真会从传入指针起读满 depth 个元素：第二次调用的指针有偏移，所以后面留一倍余量
    vector<pix_t> src((size_t)G * bin * BEATS * 2);
    for (size_t i = 0; i < (size_t)G * bin * BEATS; ++i) {
        pix_t p;
        for (int l = 0; l < LANES; ++l) p.range(8 * l + 7, 8 * l) = im[i * LANES + l];
        src[i] = p;
    }
    vector<hit_t> dst(cap);
    vector<vector<unsigned char>> hw;
    int err = 0, n1 = 0, n2 = 0, g1 = G / 2;
    sg_detect(src.data(), dst.data(), g1, bin, k, true, cap, &n1);
    err += decode(dst, n1, g1, hw);
    sg_detect(src.data() + (size_t)g1 * bin * BEATS, dst.data(), G - g1, bin, k, false, cap, &n2);
    err += decode(dst, n2, G - g1, hw);
    vector<vector<unsigned char>> M = model(im, G, bin, k);
    long hits = 0;
    for (int g = 0; g < G; ++g)
        for (int x = 0; x < WIDTH; ++x) {
            hits += M[g][x] != 0;
            if (M[g][x] != hw[g][x] && ++err < 5) printf("diff group %d x %d model %d hw %d\n", g, x, M[g][x], hw[g][x]);
        }
    // 容量不够时：nout 仍是真实总数，只写 cap 个
    int n3 = 0;
    sg_detect(src.data(), dst.data(), G, bin, k, true, 3, &n3);
    if (n3 != n1 + n2) { printf("overflow count %d != %d\n", n3, n1 + n2); ++err; }
    printf("RESULT bin=%d groups=%d words=%d hit_pixels=%ld errors=%d\n", bin, G, n1 + n2, hits, err);
    return err;
}

int main() {
    const char *p = getenv("ROWS_BIN") ? getenv("ROWS_BIN") : "rows.bin";
    FILE *f = fopen(p, "rb");
    if (!f) { printf("no rows.bin\n"); return 1; }
    int rows = getenv("ROWS") ? atoi(getenv("ROWS")) : 300;
    vector<unsigned char> im((size_t)rows * WIDTH);
    if (fread(im.data(), 1, im.size(), f) != im.size()) return 1;
    fclose(f);
    int e = run(im, rows, 3, 428);
    e += run(im, rows, 1, 173);
    return e;
}
