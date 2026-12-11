"""实时路径 sg_plproc（分段流水 + 跨块 carry + 断流收尾）必须和"整段一次连颗粒"逐项相同。
PL 用 board/tests/fake_fpga.c（ARM 参考 sg_linedet，和 PL 逐字一致）代替；用 Vitis HLS 自带的 MinGW gcc 编，没有就跳过。
图是合成的：有噪声的背景 + 大小不一的暗点/亮点，部分颗粒故意跨块边界、跨分段边界。"""
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'host' / 'detect'))
import glass_roi  # noqa: E402

GCC = Path(r'D:\Xilinx\Vitis_HLS\2022.1\tps\win64\msys64\mingw64\bin\gcc.exe')
W = 16384


@pytest.fixture(scope='module')
def exe(tmp_path_factory):
    if not GCC.exists():
        pytest.skip('没有 x86 gcc')
    out = tmp_path_factory.mktemp('plproc') / 'plproc_pc.exe'
    env = dict(os.environ, PATH=str(GCC.parent) + os.pathsep + os.environ.get('PATH', ''))
    p = REPO / 'board' / 'processing'
    subprocess.run([str(GCC), '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-D__USE_MINGW_ANSI_STDIO=1',
                    '-I', str(REPO / 'include'), '-I', str(p), '-I', str(REPO / 'board' / 'capture'),
                    str(REPO / 'board' / 'tests' / 'plproc_pc.c'), str(REPO / 'board' / 'tests' / 'fake_fpga.c'),
                    *(str(p / f) for f in ('sg_plproc.c', 'sg_linedet.c', 'sg_particles.c', 'sg_view.c', 'sg_stats.c', 'sg_glass.c')),
                    '-lm', '-o', str(out)], check=True, env=env)
    return out, env


@pytest.fixture(scope='module')
def frame(tmp_path_factory):
    rng = np.random.default_rng(11)
    rows = 1500
    im = rng.normal(150, 3, (rows, W))
    yy, xx = np.mgrid[0:rows, 0:W]
    for _ in range(400):
        cy, cx, r = rng.uniform(0, rows), rng.uniform(10, W - 10), rng.uniform(1.5, 12)
        y0, y1, x0, x1 = int(max(0, cy - r - 2)), int(min(rows, cy + r + 3)), int(cx - r - 2), int(cx + r + 3)
        d = np.hypot(yy[y0:y1, x0:x1] - cy, xx[y0:y1, x0:x1] - cx)
        im[y0:y1, x0:x1] += np.where(d <= r, rng.choice([-90, -50, 60]), 0)
    path = tmp_path_factory.mktemp('plframe') / 'synth.pgm'
    with open(path, 'wb') as f:
        f.write(b'P5\n%d %d\n255\n' % (W, rows))
        f.write(np.clip(im, 0, 255).astype(np.uint8).tobytes())
    return path


@pytest.fixture(scope='module')
def glass_frame(tmp_path_factory):
    """玻璃在 1200..15200 列（亮度 150），两侧玻璃外更亮（200），带噪声和几个暗点。"""
    rng = np.random.default_rng(5)
    rows = 3000
    im = rng.normal(150, 3, (rows, W))
    im[:, :1200] += 50
    im[:, 15200:] += 50
    for _ in range(60):
        y, x = rng.integers(0, rows - 6), rng.integers(1300, 15000)
        im[y:y + 5, x:x + 5] -= 80
    path = tmp_path_factory.mktemp('glassframe') / 'glass.pgm'
    with open(path, 'wb') as f:
        f.write(b'P5\n%d %d\n255\n' % (W, rows))
        f.write(np.clip(im, 0, 255).astype(np.uint8).tobytes())
    return path


@pytest.mark.parametrize('bin_,block', [(3, 600), (3, 599), (3, 250), (1, 400), (1, 333)])
def test_realtime_path_matches_whole(exe, frame, bin_, block):
    path, env = exe
    r = subprocess.run([str(path), str(frame), str(bin_), str(block)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'mismatches 0' in r.stdout and ', whole 0' not in r.stdout
    # 每块的玻璃范围和电脑参考版（同样按块、每 8 行取 1 行）逐块相同
    stream, _, _, _ = glass_roi.scan_pgm(str(frame), block_rows=block, step=8)
    got = [list(map(int, l.split()[1:])) for l in r.stdout.splitlines() if l.startswith('GLASS ')]
    want = [[b['index'], b['row0'], b['row1'], b['roi_x0'], b['roi_x1'], b['left']['state'], b['left']['edge'],
             b['right']['state'], b['right']['edge']] for b in stream]
    assert got == want


def test_glass_edges_found_in_realtime_path(exe, glass_frame):
    """两侧有亮度台阶（玻璃外更亮）的合成图：实时路径要找到两侧边，ROI 在两边以内。"""
    path, env = exe
    r = subprocess.run([str(path), str(glass_frame), '3', '600'], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    got = [list(map(int, l.split()[1:])) for l in r.stdout.splitlines() if l.startswith('GLASS ')]
    stream, _, _, _ = glass_roi.scan_pgm(str(glass_frame), block_rows=600, step=8)
    assert got == [[b['index'], b['row0'], b['row1'], b['roi_x0'], b['roi_x1'], b['left']['state'], b['left']['edge'],
                    b['right']['state'], b['right']['edge']] for b in stream]
    last = got[-1]
    assert last[5] == 1 and last[7] == 1                     # 两侧都确认有边
    assert 1000 < last[3] < 1600 and 14800 < last[4] < 15400
