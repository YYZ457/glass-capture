/* SPDX-License-Identifier: MIT
 *
 * sg_calib.h —— 标定板自动标定的板上版（纯计算）：一堆暗点 → 认出 1 mm 点阵 → 像素尺寸、倾斜、台速。
 * 逐函数照 host/console/calib.py 的 calibrate_points() 写（isolated / estimate_basis / index_lattice / fit），
 * 同一批点两边结果一致（host/tests/test_calib_c.py 在电脑上比对）。改一边要改另一边。
 * 告警文字由电脑端 calib.warnings_for() 按数值生成；板上只出数值（纯 ASCII）。
 */
#ifndef SG_CALIB_H
#define SG_CALIB_H
#include <stdint.h>
#include <stdio.h>

#define SG_CALIB_NONE (-999999)

struct sg_calib_result {
    int ok;
    char error[200];
    double um_per_px, um_per_row, um_per_row_min, um_per_row_max, um_per_row_std;
    double plate_angle_deg, camera_tilt_deg, aspect, line_rate, speed_mm_s;
    int dots_found, dots_on_lattice, dots_used, lattice_cols, lattice_rows;
    double rms_x_px, rms_y_rows;
    double a11, a12, a21, a22, origin_x, origin_y;
    double basis[2][2];
    int has_lens;
    double lens_x_px[3], lens_um_per_px[3], lens_max_dev_px;
    int nprofile;
    double (*profile)[2];           /* [排中心行, µm/行]，malloc */
    int64_t (*idx)[2];              /* 每个点的 (m, n)，不在点阵上为 SG_CALIB_NONE；malloc */
};

/* x、y：点的列、行（原图坐标）。line_rate 可为 0（不知道行频时不算台速）。 */
int sg_calib_points(const double *x, const double *y, int n, double line_rate, int width, struct sg_calib_result *r);
void sg_calib_free(struct sg_calib_result *r);
/* 写 calibration-v1 的 JSON（不含告警文字；lattice 为 [[x, y, m, n], ...]） */
void sg_calib_write_json(FILE *f, const struct sg_calib_result *r, const double *x, const double *y, int n, int with_lattice);
#endif
