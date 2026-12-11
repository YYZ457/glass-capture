"""逐像素检测三份实现的一致性：Python（host/detect/linedet.py）、ARM C（board/processing/sg_linedet.c）、HLS 模型。

- 合成图：有暗点、亮点、整片暗带（触发背景重新锁定）、全黑（背景减到 0 以下要按 12 位回绕，和硬件一样）。
- 有 MinGW gcc（Vitis HLS 自带）时，把 C 版在电脑上编出来和 Python 逐字比对，分两次调用检查跨块状态。
- 有 D:/SG3000_Captures/fpga_build/rows.bin 时，和 HLS C 仿真记下的字数核对（7676 / 31053）。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'host' / 'detect'))
import linedet  # noqa: E402

GCC = shutil.which('gcc') or r'D:\Xilinx\Vitis_HLS\2022.1\tps\win64\msys64\mingw64\bin\gcc.exe'
ROWS_BIN = Path('D:/SG3000_Captures/fpga_build/rows.bin')


def synthetic(rows=60, seed=1):
    rng = np.random.default_rng(seed)
    im = np.clip(rng.normal(170, 3, (rows, linedet.WIDTH)), 0, 255)
    im[:, :2000] = np.linspace(120, 200, 2000)                    # 横向亮度不均
    for r, x, d in ((20, 3000, 60), (31, 5000, 25), (40, 9000, 90), (12, 100, 40)):
        im[r - 1:r + 2, x - 1:x + 2] -= d                         # 暗点
    im[25:28, 7000:7003] += 50                                    # 亮点
    im[10:, 12000:12400] = 40                                     # 大片暗区：背景要重新锁定
    im[5:, 15000:15100] = 0                                       # 全黑：背景往下走，验证 12 位回绕和硬件一致
    return np.clip(im, 0, 255).astype(np.uint8)


def python_words(im, bin, k, split=True):
    d = linedet.LineDet(bin, k)
    g = im.shape[0] // bin
    g1 = g // 2 if split else g
    a = d.run(im[:g1 * bin])
    b = d.run(im[g1 * bin:g * bin])
    return np.concatenate([a, b])


def test_split_calls_equal_one_call():
    im = synthetic()
    for bin in (1, 3):
        assert np.array_equal(python_words(im, bin, None, True), python_words(im, bin, None, False))


def test_detects_planted_dots_and_relock():
    im = synthetic(90)
    words = linedet.LineDet(3).run(im[:90])
    hits, locked = linedet.decode(words)
    dark = {(g, x) for g, x, p in hits if p == 1}
    cols = {x for _, x in dark}
    assert any(abs(x - 3000) <= 1 for x in cols) and any(abs(x - 9000) <= 1 for x in cols)
    assert any(abs(x - 7000) <= 2 for _, x, p in hits if p == 2)
    # 暗区连续偏离背景 160 组以上，背景进入重新锁定，这些拍要报出来（计入不可信面积）
    _, locked = linedet.decode(linedet.LineDet(1).run(synthetic(220)))
    assert locked.max() >= 50


@pytest.mark.skipif(not Path(GCC).exists(), reason='没有 x86 gcc')
def test_c_matches_python(tmp_path):
    exe = tmp_path / 'linedet_pc.exe'
    env = dict(os.environ, PATH=str(Path(GCC).parent) + os.pathsep + os.environ.get('PATH', ''))
    subprocess.run([GCC, '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-I', str(REPO / 'include'),
                    '-I', str(REPO / 'board' / 'processing'), str(REPO / 'board' / 'tests' / 'linedet_pc.c'),
                    str(REPO / 'board' / 'processing' / 'sg_linedet.c'), '-o', str(exe)], check=True, env=env)
    im = synthetic(60)
    rows = tmp_path / 'rows.bin'
    rows.write_bytes(im.tobytes())
    for bin, k in ((3, 428), (1, 173), (3, 0), (1, 4095)):
        out = tmp_path / f'w{bin}_{k}.bin'
        subprocess.run([str(exe), str(rows), '60', str(bin), str(k), str(out)], check=True, env=env, capture_output=True)
        c = np.fromfile(out, np.uint32)
        p = python_words(im, bin, k)
        assert len(c) == len(p) and np.array_equal(c, p), f'bin={bin} k={k}'


@pytest.mark.skipif(not ROWS_BIN.exists(), reason='没有实拍行 rows.bin')
def test_matches_hls_csim_counts():
    im = np.fromfile(ROWS_BIN, np.uint8).reshape(-1, linedet.WIDTH)[:300]
    assert len(python_words(im, 3, 428)) == 7676
    assert len(python_words(im, 1, 173)) == 31053
