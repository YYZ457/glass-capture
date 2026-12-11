/* 电脑上跑板上标定 sg_calib，供 host/tests/test_calib_c.py 与 calib.calibrate_points 比对。
 * 用法：calib_pc 点文件 行频 > 结果.json   点文件每行 "x y"。 */
#include "sg_calib.h"
#include <stdio.h>
#include <stdlib.h>

int main(int argc, char **argv)
{
    if (argc != 3) { fprintf(stderr, "usage: calib_pc points.txt line_rate\n"); return 2; }
    FILE *f = fopen(argv[1], "r");
    if (!f) return 1;
    int cap = 1024, n = 0;
    double *x = malloc(cap * sizeof *x), *y = malloc(cap * sizeof *y);
    while (fscanf(f, "%lf %lf", &x[n], &y[n]) == 2) {
        if (++n == cap) { cap *= 2; x = realloc(x, cap * sizeof *x); y = realloc(y, cap * sizeof *y); }
    }
    fclose(f);
    struct sg_calib_result r;
    sg_calib_points(x, y, n, atof(argv[2]), 16384, &r);
    sg_calib_write_json(stdout, &r, x, y, n, 1);
    printf("\n");
    sg_calib_free(&r);
    return r.ok ? 0 : 1;
}
