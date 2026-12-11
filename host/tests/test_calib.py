"""标定板自动标定的离线测试：用已知像素尺寸、倾斜、台速波动合成点阵，看能否算回来。"""
import json
import math
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'console'))
import calib  # noqa: E402
import scan  # noqa: E402


def lattice(px=4.65, dy=1.48, alpha=-0.3, beta=0.4, cols=60, rows=8, wobble=0.0, dust=300, seed=0, x0=1500.0, y0=3000.0):
    """返回 (点 N×2, 真值)。物理坐标：P = R(α)(m, n)·1 mm；像素 i = Px/(px·cosβ)，行 r = (Py − Px·tanβ)/dy。
    wobble：台速按正弦波动的幅度（相对），让每排的 dy 不同。"""
    rng = np.random.default_rng(seed)
    a, b = math.radians(alpha), math.radians(beta)
    pts = []
    for n in range(rows):
        for m in range(cols):
            if rng.random() < 0.03:
                continue                                   # 缺点
            X = 1000 * (m * math.cos(a) - n * math.sin(a))
            Y = 1000 * (m * math.sin(a) + n * math.cos(a))
            i = X / (px * math.cos(b))
            # 台速随时间（≈ Y）变化：行号 = ∫ dY / (dy·(1+w·sin))
            yy = Y - X * math.tan(b)
            r = yy / dy - wobble * 2000 / dy * math.cos(yy / 2000)
            pts.append((x0 + i + rng.normal(0, .1), y0 + r + rng.normal(0, .3)))
    pts = np.array(pts)
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    junk = rng.uniform(lo, hi, (dust, 2))                  # 灰尘
    clump = np.array([5000, 3500]) + rng.normal(0, 6, (200, 2))   # 笔迹碎块挤成一团
    return np.r_[pts, junk, clump], dict(px=px, dy=dy, alpha=alpha, beta=beta)


class FitTests(unittest.TestCase):
    def test_recovers_pixel_size_angles_and_speed(self):
        p, t = lattice()
        res, idx = calib.calibrate_points(p, line_rate=10000.0)
        self.assertAlmostEqual(res['um_per_px'], t['px'], delta=0.002)
        self.assertAlmostEqual(res['um_per_row'], t['dy'], delta=0.002)
        self.assertAlmostEqual(res['plate_angle_deg'], t['alpha'], delta=0.02)
        self.assertAlmostEqual(res['camera_tilt_deg'], t['beta'], delta=0.02)
        self.assertAlmostEqual(res['speed_mm_s'], t['dy'] * 10, delta=0.02)
        self.assertEqual(res['lattice_cols'], 60)
        self.assertEqual(res['lattice_rows'], 8)
        self.assertGreater(res['dots_used'], 400)

    def test_speed_wobble_shows_in_row_profile_and_warning(self):
        p, t = lattice(rows=12, wobble=0.04, beta=0.1)
        res, _ = calib.calibrate_points(p, line_rate=10000.0)
        self.assertGreater(res['um_per_row_max'] - res['um_per_row_min'], 0.05)
        self.assertTrue(any('台速变化' in w for w in res['warnings']))

    def test_large_camera_tilt_warns(self):
        p, _ = lattice(beta=1.6)
        res, _ = calib.calibrate_points(p, line_rate=10000.0)
        self.assertAlmostEqual(res['camera_tilt_deg'], 1.6, delta=0.03)
        self.assertTrue(any('不垂直' in w for w in res['warnings']))

    def test_no_lattice_is_an_error(self):
        rng = np.random.default_rng(3)
        with self.assertRaises(ValueError):
            calib.calibrate_points(rng.uniform(0, 5000, (300, 2)))

    def test_row_um_for_other_line_rate_keeps_speed(self):
        cal = dict(um_per_row=1.5, speed_mm_s=15.0)
        self.assertAlmostEqual(calib.row_um_for(cal, 5000), 3.0)
        self.assertAlmostEqual(calib.row_um_for(cal, None), 1.5)


class ImageTests(unittest.TestCase):
    """合成一张小 PGM：1 mm 点阵（暗圆点）+ 噪声 + 一条笔迹，走完整的找点 → 拟合 → 存文件 → 设为当前。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, name, px=20.0, dy=10.0, w=1600, h=4500):
        rng = np.random.default_rng(5)
        img = rng.normal(160, 3, (h, w)).clip(0, 255).astype(np.uint8)
        yy, xx = np.mgrid[-12:13, -4:5]
        for n in range(int(h * dy / 1000) - 3):
            for m in range(int(w * px / 1000) - 3):
                cx, cy = 100 + m * 1000 / px, 200 + n * 1000 / dy
                disk = (xx * px / 30) ** 2 + (yy * dy / 30) ** 2 <= 1     # 直径 60 µm
                ys, xs = int(round(cy)) + yy[disk], int(round(cx)) + xx[disk]
                img[ys, xs] = 40
        img[:, 790:800] = 20                                  # 笔迹：太大，不是点
        path = self.dir / f'{name}.pgm'
        path.write_bytes(f'P5\n{w} {h}\n255\n'.encode() + img.tobytes())
        scan.write_meta(self.dir, name, dict(width=w, height=h, line_rate=2000.0))
        return path

    def test_end_to_end_job_and_activate(self):
        name = 'glass-20261210-100000'
        self.make(name)
        job = calib.Calibrator(self.dir, scan.read_header, scan.check_name, lambda n: scan.read_meta(self.dir, n))
        job.start(name)
        for _ in range(600):
            if job.snapshot()['status'] not in ('running', 'fitting'):
                break
            time.sleep(0.05)
        st = job.snapshot()
        self.assertEqual(st['status'], 'done', st)
        res = calib.result(self.dir, name)
        self.assertAlmostEqual(res['um_per_px'], 20.0, delta=0.05)
        self.assertAlmostEqual(res['um_per_row'], 10.0, delta=0.05)
        self.assertAlmostEqual(res['speed_mm_s'], 20.0, delta=0.1)
        self.assertGreater(len(res['lattice']), 100)
        self.assertIsNone(calib.load_active(self.dir))
        calib.set_active(self.dir, name)
        self.assertEqual(calib.load_active(self.dir)['name'], name)
        self.assertTrue(scan.list_scans(self.dir)[0]['has_calib'])

    def test_activate_without_result_is_error(self):
        with self.assertRaises(ValueError):
            calib.set_active(self.dir, 'glass-20261210-100001')


if __name__ == '__main__':
    unittest.main()
