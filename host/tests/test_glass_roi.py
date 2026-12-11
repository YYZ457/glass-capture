"""host/detect/glass_roi.py 的合成图用例 + 和 board/processing/sg_glass.c 逐位对比。

C 版用 Vitis HLS 自带的 MinGW gcc 编（和 test_calib_c.py 同一个），没有就跳过对比。
实图对比（可选，慢）：设环境变量 GLASS_ROI_REAL=某张扫描.pgm。
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "host" / "detect"))
import glass_roi as g  # noqa: E402

GCC = Path(r"D:\Xilinx\Vitis_HLS\2022.1\tps\win64\msys64\mingw64\bin\gcc.exe")
W, BLOCK, STEP, NBLK = 4096, 400, 4, 10


def _noise(rng, shape):
    return rng.normal(0, 6, shape)


def make(kind, seed=1):
    """合成一张 (NBLK×BLOCK, W) 的 Mono8 图，每行同一个剖面 + 噪声（个别用例按块变）。"""
    rng = np.random.default_rng(seed)
    x = np.arange(W, dtype=np.float64)
    rows = []
    for b in range(NBLK):
        p = np.full(W, 180.0)
        if kind == "glint":                      # 两侧亮线边（12-11 那张的样子）
            p[:260] = 50 + 70 * x[:260] / 260
            p[260:300] = 200
            p[300:340] = 255
            p[3760:3800] = 255
            p[3800:] = 225
        elif kind == "step_vignette":            # 左：台阶边；右：渐亮到饱和、没有边
            p[:] = 150
            p[:400] = 225
            p[400:440] = 100
            r = x >= 3000
            p[r] = np.minimum(255, 150 + 105 * ((x[r] - 3000) / 1096) ** 2)
        elif kind == "markers":                  # 没有边：玻璃上的细黑线和宽黑带
            p[:] = 160
            p[600:610] = 40
            p[900:960] = 40
            p[3500:3510] = 40
        elif kind == "border_bar":               # 没有边；第 3–5 块右边贴着一条灰条（像边）
            p[:] = 160
            if 3 <= b <= 5:
                p[3900:] = 90
        elif kind == "dark_patch":               # 左边台阶（玻璃外亮）；第 6–9 块贴着玻璃有一块灰图案（比玻璃暗）
            p[:] = 150
            p[:400] = 225
            p[400:440] = 100
            if b >= 6:
                p[440:1000] = 90
        elif kind == "jump":                     # 左边台阶，第 5 块起往里跳 300 列（两片玻璃接缝）
            p[:] = 150
            e = 400 if b < 5 else 700
            p[:e] = 225
            p[e:e + 40] = 100
        rows.append(np.clip(p[None, :] + _noise(rng, (BLOCK, W)), 0, 255))
    return np.rint(np.vstack(rows)).astype(np.uint8)


def run_python(img):
    roi = g.GlassRoi(img.shape[1])
    stream = []
    for b in range(0, img.shape[0], BLOCK):
        roi.add_rows(img[b:min(b + BLOCK, img.shape[0]):STEP])
        stream.append(roi.end_block(b, min(b + BLOCK, img.shape[0])))
    return stream, g.finalize(stream, img.shape[1])


def line(tag, b):
    def det(d):
        return (0, 0, 0, 0) if d is None else (1, d[0], d[1], d[2])
    s = lambda v: (v["state"], v["edge"], v["inner"], v["kind"], v["held"], v["jumped"])  # noqa: E731
    vals = [b["index"], b["row0"], b["row1"], b["rows_used"], b["level"], *det(b["det_left"]), *det(b["det_right"]),
            *s(b["left"]), *s(b["right"]), b["roi_x0"], b["roi_x1"]]
    return tag + " " + " ".join(str(int(v)) for v in vals)


class GlassRoiCases(unittest.TestCase):
    def test_glint_edges_both_sides(self):
        stream, final = run_python(make("glint"))
        for b in final:
            self.assertEqual(b["left"]["state"], g.PRESENT)
            self.assertEqual(b["right"]["state"], g.PRESENT)
            self.assertEqual((b["left"]["edge"], b["left"]["kind"]), (300, g.KIND_GLINT))
            self.assertEqual((b["right"]["edge"], b["right"]["kind"]), (3799, g.KIND_GLINT))
            self.assertEqual((b["roi_x0"], b["roi_x1"]), (440, 3660))
        self.assertTrue(all(b["det_left"] is not None for b in stream))

    def test_step_edge_and_vignetting_is_not_an_edge(self):
        _, final = run_python(make("step_vignette"))
        for b in final:
            self.assertEqual(b["left"]["state"], g.PRESENT)
            self.assertEqual(b["left"]["kind"], g.KIND_STEP_BRIGHT)
            self.assertLess(abs(b["left"]["edge"] - 420), 40)
            self.assertEqual(b["right"]["state"], g.SEARCH)
            self.assertEqual(b["roi_x1"], W)
            self.assertLess(abs(b["roi_x0"] - 540), 10)

    def test_marker_lines_are_not_edges(self):
        stream, final = run_python(make("markers"))
        self.assertTrue(all(b["det_left"] is None and b["det_right"] is None for b in stream))
        self.assertTrue(all((b["roi_x0"], b["roi_x1"]) == (0, W) for b in final))

    def test_short_border_object_rejected_at_finalize(self):
        stream, final = run_python(make("border_bar"))
        dets = [b["det_right"] is not None for b in stream]
        self.assertEqual(dets, [False, False, False, True, True, True, False, False, False, False])
        self.assertEqual(stream[5]["right"]["state"], g.PRESENT)      # 流式会临时确认……
        self.assertTrue(all(b["right"]["state"] == g.SEARCH for b in final))   # ……收尾否掉
        self.assertTrue(all(b["roi_x1"] == W for b in final))

    def test_edge_jump_is_followed(self):
        stream, final = run_python(make("jump"))
        self.assertEqual([b["left"]["jumped"] for b in stream].count(1), 1)
        edges = [b["left"]["edge"] for b in final]
        self.assertLess(abs(edges[0] - 420), 40)
        self.assertLess(abs(edges[-1] - 720), 40)
        self.assertTrue(all(b["left"]["state"] == g.PRESENT for b in final))

    def test_darker_patch_is_not_a_jump(self):
        stream, final = run_python(make("dark_patch"))
        self.assertTrue(all(b["det_left"][1] == g.KIND_STEP_DARK for b in stream[6:]))   # 每块都"像边"……
        self.assertEqual([b["left"]["jumped"] for b in stream].count(0), NBLK)          # ……但方向反了，不跳
        self.assertTrue(all(abs(b["left"]["edge"] - 400) <= 2 for b in final))
        self.assertEqual([b["left"]["held"] for b in stream[6:]], [1, 1, 1, 1])

    def test_classify_and_glass_x(self):
        _, final = run_python(make("glint"))
        b = final[0]
        self.assertEqual(g.classify(b, 100, 200), g.OUTSIDE)
        self.assertEqual(g.classify(b, 500, 200), g.NEAR_EDGE)
        self.assertEqual(g.classify(b, 2000, 200), g.INSIDE)
        self.assertEqual(g.classify(b, 3600, 200), g.NEAR_EDGE)
        self.assertEqual(g.classify(b, 3700, 200), g.OUTSIDE)
        self.assertAlmostEqual(g.glass_x_um(b, 1300, 5.0), 5000.0)
        _, none = run_python(make("markers"))
        self.assertIsNone(g.glass_x_um(none[0], 1300, 5.0))
        self.assertEqual(g.classify(none[0], 10, 200), g.INSIDE)   # 两侧都没边：全宽都算玻璃

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            g.GlassRoi(100)
        roi = g.GlassRoi(W)
        with self.assertRaises(ValueError):
            roi.end_block(0, 1)
        with self.assertRaises(ValueError):
            roi.add_rows(np.zeros((2, W), np.uint16))


@unittest.skipUnless(GCC.exists(), "没有 x86 gcc")
class GlassRoiMatchesC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.exe = Path(cls.tmp.name) / "glass_pc.exe"
        env = dict(os.environ, PATH=str(GCC.parent) + os.pathsep + os.environ.get("PATH", ""))
        cls.env = env
        subprocess.run([str(GCC), "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-D__USE_MINGW_ANSI_STDIO=1",
                        str(REPO / "board" / "tests" / "glass_pc.c"), str(REPO / "board" / "processing" / "sg_glass.c"),
                        "-o", str(cls.exe)], check=True, env=env)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _c_lines(self, pgm, block, step):
        r = subprocess.run([str(self.exe), str(pgm), str(block), str(step)], capture_output=True, text=True,
                           env=self.env, check=True)
        return r.stdout.split("\n")[:-1]

    def test_synthetic_cases_match(self):
        for kind in ("glint", "step_vignette", "markers", "border_bar", "dark_patch", "jump"):
            with self.subTest(kind=kind):
                img = make(kind, seed=7)
                pgm = Path(self.tmp.name) / f"{kind}.pgm"
                pgm.write_bytes(b"P5\n%d %d\n255\n" % (img.shape[1], img.shape[0]) + img.tobytes())
                stream, final = run_python(img)
                py = [line("S", b) for b in stream] + [line("F", b) for b in final]
                self.assertEqual(self._c_lines(pgm, BLOCK, STEP), py)

    def test_short_last_block_matches(self):
        img = make("glint", seed=3)[: BLOCK * 3 + 123]
        pgm = Path(self.tmp.name) / "short.pgm"
        pgm.write_bytes(b"P5\n%d %d\n255\n" % (img.shape[1], img.shape[0]) + img.tobytes())
        stream, final = run_python(img)
        self.assertEqual(stream[-1]["det_left"][0], 300)              # 行数少的最后一块照样找得到
        self.assertEqual(self._c_lines(pgm, BLOCK, STEP), [line("S", b) for b in stream] + [line("F", b) for b in final])

    @unittest.skipUnless(os.environ.get("GLASS_ROI_REAL"), "设 GLASS_ROI_REAL=扫描.pgm 才跑实图对比")
    def test_real_scan_matches(self):
        pgm = os.environ["GLASS_ROI_REAL"]
        stream, final, _, _ = g.scan_pgm(pgm, 2000, 8)
        self.assertEqual(self._c_lines(pgm, 2000, 8), [line("S", b) for b in stream] + [line("F", b) for b in final])


if __name__ == "__main__":
    unittest.main()
