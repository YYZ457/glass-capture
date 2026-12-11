/* 电脑上跑 ARM 参考实现 sg_linedet，供 host/tests/test_linedet.py 和 Python 版逐字比对。
 * 用法：linedet_pc 行文件 行数 bin k 输出文件
 * 行文件是连续的 16384 字节行；分两次调用（前一半 reset、后一半接着），检查跨块状态。 */
#include "sg_linedet.h"
#include <stdio.h>
#include <stdlib.h>

int main(int argc, char **argv)
{
    if (argc != 6) { fprintf(stderr, "usage: linedet_pc rows.bin nrows bin k out.bin\n"); return 2; }
    long rows = atol(argv[2]);
    int bin = atoi(argv[3]), k = atoi(argv[4]);
    unsigned char *im = malloc((size_t)rows * SG_LD_WIDTH);
    FILE *f = fopen(argv[1], "rb");
    if (!im || !f || fread(im, SG_LD_WIDTH, (size_t)rows, f) != (size_t)rows) { fprintf(stderr, "read failed\n"); return 1; }
    fclose(f);
    static struct sg_linedet d;
    if (sg_linedet_init(&d, bin, k)) return 1;
    int groups = (int)(rows / bin), g1 = groups / 2;
    size_t cap = (size_t)groups * (SG_LD_BEATS + 1);
    unsigned int *w = malloc(cap * 4);
    size_t n1 = sg_linedet_run(&d, im, SG_LD_WIDTH, g1, w, cap);
    size_t n2 = sg_linedet_run(&d, im + (size_t)g1 * bin * SG_LD_WIDTH, SG_LD_WIDTH, groups - g1, w + n1, cap - n1);
    FILE *o = fopen(argv[5], "wb");
    if (!o || fwrite(w, 4, n1 + n2, o) != n1 + n2) return 1;
    fclose(o);
    printf("words %lu\n", (unsigned long)(n1 + n2));
    return 0;
}
