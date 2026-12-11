"""板上标定（board/processing/sg_calib.c）和电脑版 calib.calibrate_points 对同一批点的结果必须一致。
用 Vitis HLS 自带的 MinGW gcc 在电脑上编 C 版；没有就跳过。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'host' / 'console'))
sys.path.insert(0, str(REPO / 'host' / 'tests'))
import calib  # noqa: E402
from test_calib import lattice  # noqa: E402

GCC = Path(r'D:\Xilinx\Vitis_HLS\2022.1\tps\win64\msys64\mingw64\bin\gcc.exe')


@pytest.fixture(scope='module')
def exe(tmp_path_factory):
    if not GCC.exists():
        pytest.skip('没有 x86 gcc')
    out = tmp_path_factory.mktemp('calib') / 'calib_pc.exe'
    env = dict(os.environ, PATH=str(GCC.parent) + os.pathsep + os.environ.get('PATH', ''))
    subprocess.run([str(GCC), '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-D__USE_MINGW_ANSI_STDIO=1', '-I', str(REPO / 'include'),
                    '-I', str(REPO / 'board' / 'processing'), str(REPO / 'board' / 'tests' / 'calib_pc.c'),
                    str(REPO / 'board' / 'processing' / 'sg_calib.c'), '-lm', '-o', str(out)], check=True, env=env)
    return out, env


def run_c(exe, pts, tmp_path, line_rate=10000):
    path, env = exe
    f = tmp_path / 'pts.txt'
    f.write_text('\n'.join(f'{x:.17g} {y:.17g}' for x, y in pts[:, :2]))
    r = subprocess.run([str(path), str(f), str(line_rate)], capture_output=True, text=True, env=env)
    return json.loads(r.stdout)


CASES = [dict(), dict(alpha=0.8, beta=-0.6, wobble=0.03, seed=3), dict(cols=70, rows=13, dust=2000, seed=5),
         dict(px=4.62, dy=1.51, alpha=-1.2, beta=1.6, cols=40, rows=5, seed=7)]


@pytest.mark.parametrize('case', CASES)
def test_c_matches_python(exe, tmp_path, case):
    pts, _ = lattice(**case)
    py, idx = calib.calibrate_points(pts, 10000)
    c = run_c(exe, pts, tmp_path)
    assert c['ok']
    for key in ('um_per_px', 'um_per_row', 'um_per_row_min', 'um_per_row_max', 'plate_angle_deg', 'camera_tilt_deg',
                'aspect', 'speed_mm_s', 'rms_x_px', 'rms_y_rows'):
        assert c[key] == pytest.approx(py[key], rel=1e-7, abs=1e-9), key
    for key in ('dots_found', 'dots_on_lattice', 'dots_used', 'lattice_cols', 'lattice_rows'):
        assert c[key] == py[key], key
    assert np.allclose(c['a'], py['a'], rtol=1e-8) and np.allclose(c['basis'], py['basis'], rtol=1e-9)
    assert np.allclose(c['row_profile'], py['row_profile'], rtol=1e-8)
    if py['lens']:
        for key in ('x_px', 'um_per_px'):
            assert np.allclose(c['lens'][key], py['lens'][key], rtol=1e-7), key
        assert c['lens']['max_dev_px'] == pytest.approx(py['lens']['max_dev_px'], rel=1e-5, abs=1e-6)
    # 每个点认成的 (m, n) 一个不差
    lat = {(round(x, 3), round(y, 3)): (m, n) for x, y, m, n in c['lattice']}
    on = idx[:, 0] > -999999
    assert len(lat) == int(on.sum())
    for (x, y), (m, n) in zip(pts[on, :2], idx[on]):
        assert lat[(round(float(x), 3), round(float(y), 3))] == (m, n)


def test_c_reports_no_lattice(exe, tmp_path):
    rng = np.random.default_rng(1)
    pts = np.c_[rng.uniform(0, 16000, 400), rng.uniform(0, 20000, 400)]
    c = run_c(exe, pts, tmp_path)
    assert not c['ok'] and c['error']
