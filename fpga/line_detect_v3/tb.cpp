// Real scan rows in, hardware core vs an independent plain-array model written from the same rules.
#include "line_detect.h"
#include <cstdio>
#include <vector>
#include <cstdlib>
using namespace std;
static int run(const vector<unsigned char> &im, int rows, int bin, int k) {
    int G = rows / bin; hls::stream<pix_t> in("in"); hls::stream<hit_t> out("out");
    for (int r = 0; r < G * bin; ++r) for (int b = 0; b < BEATS; ++b) { pix_t p; for (int l = 0; l < LANES; ++l) p.range(8 * l + 7, 8 * l) = im[(size_t)r * WIDTH + b * LANES + l]; in.write(p); }
    line_detect(in, out, G / 2, bin, k, true); line_detect(in, out, G - G / 2, bin, k, false);      // two calls: state must carry over
    vector<int> bg(WIDTH), c(WIDTH, 0); vector<vector<int>> D; int err = 0; long hits = 0, words = 0;
    for (int g = 0; g < G; ++g) {
        vector<int> d(WIDTH), T(WIDTH), ok(WIDTH);
        for (int x = 0; x < WIDTH; ++x) {
            int s = 0; for (int j = 0; j < bin; ++j) s += im[(size_t)(g * bin + j) * WIDTH + x];
            if (g == 0) { bg[x] = bin == 3 ? (s * 5461 + 512) >> 10 : s * 16; c[x] = 0; }
            d[x] = ((bg[x] * bin + 8) >> 4) - s; int m = (bg[x] >> 4) - DARK; if (m < 20) m = 20; T[x] = m * k; ok[x] = c[x] < HOLD;
            int e = s * 16 - bg[x] * bin; bool far = abs(e) * 16 > bg[x] * bin; c[x] = far ? min(c[x] + 1, 255) : max(c[x] - 4, 0); int st = c[x] >= HOLD ? 16 : far ? ((g & 7) == 0) : 2;
            if (e > 8 * bin) bg[x] += st; else if (e < -8 * bin) bg[x] -= st;
        }
        D.push_back(d); vector<unsigned char> mask(WIDTH, 0);
        for (int x = 0; x < WIDTH && g >= 2; ++x) { int f = 0; for (int y = g - 2; y <= g; ++y) for (int q = x - 1; q <= x + 1; ++q) if (q >= 0 && q < WIDTH) f += D[y][q]; if (ok[x] && f * 256 > T[x]) mask[x] = 1; if (ok[x] && -f * 256 > T[x]) mask[x] = 2; }
        vector<unsigned char> hw(WIDTH, 0);
        for (;;) { if (out.empty()) { printf("missing end of row %d\n", g); return 1; } hit_t h = out.read(); if (h.range(31, 30) == 2) break; ++words; int b = h.range(26, 16); for (int l = 0; l < LANES; ++l) { if (h[l]) hw[b * LANES + l] = 1; if (h[8 + l]) hw[b * LANES + l] = 2; } }
        for (int x = 0; x < WIDTH; ++x) { hits += mask[x] != 0; if (mask[x] != hw[x] && ++err < 5) printf("diff row %d x %d model %d hw %d\n", g, x, mask[x], hw[x]); }
    }
    if (!out.empty() || !in.empty()) ++err;
    printf("RESULT bin=%d groups=%d pixels=%ld hit_pixels=%ld hit_words=%ld errors=%d\n", bin, G, (long)rows * WIDTH, hits, words, err); return err;
}
int main() {
    const char *p = getenv("ROWS_BIN") ? getenv("ROWS_BIN") : "rows.bin"; FILE *f = fopen(p, "rb"); if (!f) { printf("no rows.bin\n"); return 1; }
    vector<unsigned char> im; int rows = getenv("ROWS") ? atoi(getenv("ROWS")) : 300; im.resize((size_t)rows * WIDTH); if (fread(im.data(), 1, im.size(), f) != im.size()) return 1; fclose(f);
    int e = run(im, rows, 3, 428); e += run(im, rows, 1, 173); return e;
}
