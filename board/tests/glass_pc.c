/* SPDX-License-Identifier: MIT
 *
 * glass_pc.c —— 在电脑上跑 sg_glass，给 host/tests/test_glass_roi.py 对比 Python 版用。
 * 用法：glass_pc SCAN.pgm BLOCK_ROWS STEP
 * 每块一行 "S ..."（流式），最后每块一行 "F ..."（收尾）；字段顺序见 print_block()。
 */
#define _FILE_OFFSET_BITS 64
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../processing/sg_glass.h"

#ifdef _WIN32
#define seek64 _fseeki64
#define tell64 _ftelli64
#else
#include <sys/types.h>
#define seek64 fseeko
#define tell64 ftello
#endif

static void print_block(char tag, const struct sg_glass_block *b)
{
    printf("%c %u %llu %llu %u %u %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d\n",
           tag, b->index, (unsigned long long)b->row0, (unsigned long long)b->row1, b->rows_used, b->level,
           b->det_left.found, b->det_left.edge, b->det_left.kind, b->det_left.inner,
           b->det_right.found, b->det_right.edge, b->det_right.kind, b->det_right.inner,
           b->left.state, b->left.edge, b->left.inner, b->left.kind, b->left.held, b->left.jumped,
           b->right.state, b->right.edge, b->right.inner, b->right.kind, b->right.held, b->right.jumped,
           b->roi_x0, b->roi_x1);
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: glass_pc SCAN.pgm BLOCK_ROWS STEP\n");
        return 2;
    }
    long block_rows = strtol(argv[2], NULL, 10), step = strtol(argv[3], NULL, 10);
    FILE *f = fopen(argv[1], "rb");
    char magic[3] = { 0 };
    unsigned w, h, maxv;
    if (!f || block_rows <= 0 || step <= 0 || fscanf(f, "%2s %u %u %u", magic, &w, &h, &maxv) != 4 ||
        strcmp(magic, "P5") || maxv != 255 || fgetc(f) == EOF) {
        fprintf(stderr, "bad input\n");
        return 2;
    }
    long long off = (long long)tell64(f);
    uint8_t *row = malloc(w);
    struct sg_glass *g;
    size_t nb = (h + (size_t)block_rows - 1) / (size_t)block_rows;
    struct sg_glass_block *blocks = calloc(nb ? nb : 1, sizeof *blocks);
    if (!row || !blocks || sg_glass_open(&g, w, NULL)) {
        fprintf(stderr, "open failed\n");
        return 1;
    }
    for (size_t i = 0; i < nb; i++) {
        unsigned y0 = (unsigned)(i * (size_t)block_rows), y1 = y0 + (unsigned)block_rows;
        if (y1 > h) y1 = h;
        for (unsigned y = y0; y < y1; y += (unsigned)step) {
            if (seek64(f, off + (long long)y * (long long)w, SEEK_SET) || fread(row, 1, w, f) != w) {
                fprintf(stderr, "short read\n");
                return 1;
            }
            sg_glass_add_row(g, row);
        }
        if (sg_glass_end_block(g, y0, y1, &blocks[i])) return 1;
        print_block('S', &blocks[i]);
    }
    if (sg_glass_finalize(NULL, w, blocks, nb)) return 1;
    for (size_t i = 0; i < nb; i++) print_block('F', &blocks[i]);
    sg_glass_close(g);
    free(blocks);
    free(row);
    fclose(f);
    return 0;
}
