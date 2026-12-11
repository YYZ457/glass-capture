"""标定板自动标定：从一张整片扫描里的 1 mm 点阵算出像素尺寸、倾斜和台速。

原理（几何）：
  相机一行沿横向排 16384 个像素，台子带着样品沿纵向走，一行一行拼成长图。
  * 横向：相邻两列点相隔 1 mm，数它们之间隔了几个像素 → 每像素多少 µm。这只跟镜头和相机有关，标一次就够。
  * 纵向：相邻两排点相隔 1 mm，数隔了几行 → 每行走了多少 µm。这取决于台速 ÷ 行频，
    台速变了就不对，所以存的是"台速 = 每行 µm × 行频"，换行频时自动换算；台速本身变了要重标。
  * 标定板摆歪（角度 α）：点阵的列在图上斜过去。
  * 相机线阵没和运动方向垂直（角度 β）：只让点阵的"排"斜，"列"不斜。两者合起来可以分开算。
  * 镜头畸变：看视场左、中、右三段的横向点距是否一样。

公式（m、n 为点阵的列号、排号，i 为像素列，r 为行号）：
  i = a11·m + a12·n + i0
  r = a21·m + c(n)                           c(n) 是第 n 排的行号，逐排单独拟合，吸收台速波动
  α = atan(−a12 / a11)
  β = α − atan(a21 / a22)                    a22 = c(n) 的平均排距
  横向 µm/像素 = 1000·cos α / (a11·cos β)
  纵向 µm/行 = 1000·(cos α + sin α·tan β) / a22

步骤：分块找暗点（与候选检测同一套连通域代码）→ 用最近邻位移的众数估出点阵两个基向量
→ 从中心附近的点出发，一格一格往外认点阵编号（每步只走 1 mm，台速慢慢变也跟得上）
→ 最小二乘拟合，3 倍 MAD 以外的点（灰尘、缺点）剔除后再拟合。
"""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from detect.candidates import find_candidates   # noqa: E402

SCHEMA = 'calibration-v1'
PITCH_UM = 1000.0          # 标定板点阵间距
BLOCK = 2000
OVERLAP = 256              # 块之间重叠，跨块的点（φ0.2 定位点约 134 行高）也能完整找到
ACTIVE = 'calibration.json'


# ---------------------------------------------------------------- 找点
BIN = 3                    # 找点前 3 行合 1，再 3×3 平均：噪声降约 5 倍，10 µm 以上的点都还在


def _smooth(img):
    """3 行合 1 + 3×3 平均，返回 uint8（行数 = 原来的 1/3）。"""
    n = img.shape[0] // BIN * BIN
    s = img[:n].reshape(-1, BIN, img.shape[1]).astype(np.uint16).sum(axis=1)
    c = np.pad(s, 1, mode='edge').astype(np.uint32)
    box = (c[:-2, :-2] + c[:-2, 1:-1] + c[:-2, 2:] + c[1:-1, :-2] + c[1:-1, 1:-1] + c[1:-1, 2:]
           + c[2:, :-2] + c[2:, 1:-1] + c[2:, 2:])
    return ((box + (9 * BIN) // 2) // (9 * BIN)).astype(np.uint8)


def find_dots(path, read_header, rel=0.15, min_area=2, max_area=6000, progress=None, cancel=None):
    """返回 N×5 数组：cx, cy（原图像素 / 行）, 面积, 外接框宽, 外接框高（后三个在降噪图上）。
    只要暗点；背景用本块逐列中位数（不怕笔迹拉偏）；太大的连通块（笔迹、条纹）不要。"""
    path = Path(path)
    w, h, off = read_header(path)
    out = []
    with open(path, 'rb') as f:
        for y0 in range(0, h, BLOCK):
            if cancel is not None and cancel.is_set():
                raise InterruptedError('标定已停止。')
            a, b = max(0, y0 - OVERLAP), min(h, y0 + BLOCK + OVERLAP)
            f.seek(off + a * w)
            img = _smooth(np.frombuffer(f.read((b - a) * w), np.uint8).reshape(b - a, w))
            hb = img.shape[0]
            bg = np.median(img[::2], axis=0).astype(np.float32)
            thr = max(8.0, rel * float(np.median(bg)))
            found, _ = find_candidates(img, int(round(thr)), min_area, max_area, 0, mean=bg)
            for c in found:
                x0, by0, x1, by1 = c['bbox']
                cy = c['cy'] * BIN + (BIN - 1) / 2 + a
                if not (y0 <= cy < y0 + BLOCK):
                    continue                       # 归属重叠区的另一块
                if (by0 == 0 and a > 0) or (by1 == hb and b < h):
                    continue                       # 被块边切开，另一块里是完整的
                xi, yi = min(int(round(c['cx'])), w - 1), min(int(round(c['cy'])), hb - 1)
                if img[yi, xi] >= bg[xi]:
                    continue                       # 亮点不是铬点
                out.append((c['cx'], cy, c['area'], x1 - x0, by1 - by0))
            if progress:
                progress(min(h, y0 + BLOCK), h, len(out))
    return np.array(out, np.float64).reshape(-1, 5)


# ---------------------------------------------------------------- 认点阵
def _nearest(p, queries, mask_fn, value_fn, chunk=256):
    """对每个查询点，在满足 mask_fn(dx, dy) 的点里取 value_fn(dx, dy) 最小者，返回 (最小值, 对应位移)。"""
    vals, vecs = [], []
    for s in range(0, len(queries), chunk):
        q = queries[s:s + chunk]
        dx = p[None, :, 0] - q[:, None, 0]
        dy = p[None, :, 1] - q[:, None, 1]
        v = np.where(mask_fn(dx, dy), value_fn(dx, dy), np.inf)
        k = np.argmin(v, axis=1)
        r = np.arange(len(q))
        vals.append(v[r, k])
        vecs.append(np.c_[dx[r, k], dy[r, k]])
    return np.concatenate(vals), np.concatenate(vecs)


def isolated(p, rx=20.0, ry=50.0, chunk=256):
    """身边 ±rx 像素、±ry 行内没有别的点的那些点。笔迹边缘、碎屑会碎成一堆挤在一起的小块，点阵点是孤立的。"""
    keep = np.zeros(len(p), bool)
    for s in range(0, len(p), chunk):
        q = p[s:s + chunk]
        close = (np.abs(p[None, :, 0] - q[:, None, 0]) < rx) & (np.abs(p[None, :, 1] - q[:, None, 1]) < ry)
        keep[s:s + chunk] = close.sum(axis=1) == 1          # 只有自己
    return keep


def _mode(values, lo, hi, bins=400):
    """最"突出"的峰：柱高减去左右各 20 个柱的中位数。杂点会在小距离上堆出一片宽的高台，真点距是窄峰。"""
    v = values[(values >= lo) & (values <= hi)]
    if v.size < 5:
        return None
    hist, edges = np.histogram(v, bins=bins, range=(lo, hi))
    sm = np.convolve(hist, np.ones(3), 'same')
    pad = np.pad(sm, 20, mode='edge')
    base = np.array([np.median(np.r_[pad[k:k + 17], pad[k + 24:k + 41]]) for k in range(bins)])
    k = int(np.argmax(sm - base))
    c = 0.5 * (edges[k] + edges[k + 1])
    near = v[np.abs(v - c) < 0.05 * c + (hi - lo) / bins * 2]
    return float(np.median(near)) if near.size else c


def estimate_basis(p):
    """点阵两个基向量 a1（横向一格）、a2（纵向一格），用最近邻位移的众数。"""
    # 点多时等间隔抽 4000 个当查询点（确定性的整数公式，板上 C 版 sg_calib.c 用同一个，结果才能逐步一致）
    queries = p if len(p) <= 4000 else p[(np.arange(4000) * (len(p) - 1)) // 3999]
    # 横向：同一排（|dy| 小）右边最近的点。每个点只取最近的，免得 2 格、3 格的距离抢众数
    v, d1 = _nearest(p, queries, lambda dx, dy: (np.abs(dy) < 60) & (dx > 20) & (dx < 1500), lambda dx, dy: dx)
    px = _mode(v[np.isfinite(v)], 20, 1500)
    if px is None:
        raise ValueError('找不到横向点距：图里点太少，或不是 1 mm 点阵。')
    a1 = np.median(d1[np.abs(v - px) < 0.1 * px], axis=0)
    # 纵向：|dx| 小、在下方最近的点
    v, d2 = _nearest(p, queries, lambda dx, dy: (np.abs(dx) < 0.3 * px) & (dy > 40) & (dy < 3000), lambda dx, dy: dy)
    py = _mode(v[np.isfinite(v)], 40, 3000)
    if py is None:
        raise ValueError('找不到纵向点距：点阵至少要有两排。')
    a2 = np.median(d2[np.abs(v - py) < 0.12 * py], axis=0)
    return a1, a2


def index_lattice(p, a1, a2):
    """从中心附近点数最多的地方出发，一格一格给点编 (m, n)。返回 idx（N×2，未认出的为 -999999）。"""
    n_pts = len(p)
    NONE = -999999
    idx = np.full((n_pts, 2), NONE, np.int64)
    # 网格哈希加速近邻查找
    cell = max(abs(a1[0]), 30.0)
    cellv = max(abs(a2[1]), 30.0)
    keys = {}
    for k, (x, y) in enumerate(p[:, :2]):
        keys.setdefault((int(x // cell), int(y // cellv)), []).append(k)

    def near(x, y, tx, ty):
        best, bd = -1, 1e18
        cx, cy = int(x // cell), int(y // cellv)
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for k in keys.get((gx, gy), ()):
                    ex, ey = abs(p[k, 0] - x), abs(p[k, 1] - y)
                    if ex <= tx and ey <= ty:
                        dd = (ex / tx) ** 2 + (ey / ty) ** 2
                        if dd < bd:
                            best, bd = k, dd
        return best

    tol1 = (0.2 * abs(a1[0]), max(12.0, 0.06 * abs(a2[1])))
    tol2 = (0.2 * abs(a1[0]), 0.15 * abs(a2[1]))
    # 每一步都从已认出的邻点的实际位置出发，只走 1 mm，台速慢慢变也跟得上
    def grow(seed, label):
        lab[seed] = label
        idx[seed] = (0, 0)
        queue, taken, members = [seed], {(0, 0): seed}, [seed]
        while queue:
            k = queue.pop()
            m, n = idx[k]
            x, y = p[k, :2]
            for dm, dn, v, t in ((1, 0, a1, tol1), (-1, 0, -a1, tol1), (0, 1, a2, tol2), (0, -1, -a2, tol2)):
                key = (m + dm, n + dn)
                if key in taken:
                    continue
                j = near(x + v[0], y + v[1], *t)
                if j < 0 or lab[j] >= 0:
                    continue
                lab[j] = label
                idx[j] = key
                taken[key] = j
                queue.append(j)
                members.append(j)
        return members

    # 种子：上下左右都有邻点的点。每个还没被认领的种子长出一片，取最大的一片（灰尘偶尔凑成的小片丢掉）
    lab = np.full(n_pts, -1)
    best = []
    for k in range(n_pts):
        if lab[k] >= 0:
            continue
        x, y = p[k, :2]
        if not all(near(x + s * v[0], y + s * v[1], *t) >= 0 for v, t in ((a1, tol1), (a2, tol2)) for s in (1, -1)):
            continue
        members = grow(k, k)
        if len(members) > len(best):
            best = members
    if len(best) < 12:
        raise ValueError('没有找到成片的 1 mm 点阵，认不出点阵。')
    out = np.full((n_pts, 2), NONE, np.int64)
    out[best] = idx[best]
    return out


# ---------------------------------------------------------------- 拟合
def _robust_lstsq(A, b, rounds=4):
    keep = np.ones(len(b), bool)
    for _ in range(rounds):
        coef, *_ = np.linalg.lstsq(A[keep], b[keep], rcond=None)
        res = b - A @ coef
        mad = 1.4826 * np.median(np.abs(res[keep] - np.median(res[keep])))
        new = np.abs(res) <= max(3 * mad, 0.3)
        if (new == keep).all():
            break
        keep = new
    return coef, res, keep


def w_mm(px_um, width=16384):
    return width * px_um / 1000.0


def fit(p, idx, line_rate=None, width=16384):
    ok = idx[:, 0] > -999999
    if ok.sum() < 12:
        raise ValueError(f'认出的点阵点太少（{int(ok.sum())} 个），至少要 12 个。')
    x, y = p[ok, 0], p[ok, 1]
    m, n = idx[ok, 0].astype(float), idx[ok, 1].astype(float)
    ns = np.unique(n)
    if ns.size < 2 or np.unique(m).size < 2:
        raise ValueError('点阵至少要两排、两列。')
    # 横向：i = a11 m + a12 n + i0
    cx, resx, keepx = _robust_lstsq(np.c_[m, n, np.ones_like(m)], x)
    a11, a12 = cx[0], cx[1]
    # 纵向：r = a21 m + c(n)，每排一个常数
    N = np.searchsorted(ns, n)
    A = np.zeros((len(n), 1 + ns.size))
    A[:, 0] = m
    A[np.arange(len(n)), 1 + N] = 1.0
    cy, resy, keepy = _robust_lstsq(A, y)
    a21, c = cy[0], cy[1:]
    keep = keepx & keepy
    # 只用两排都有足够点的相邻排距
    counts = np.bincount(N[keep], minlength=ns.size)
    gaps = []
    for k in range(ns.size - 1):
        if ns[k + 1] - ns[k] == 1 and counts[k] >= 3 and counts[k + 1] >= 3:
            gaps.append((0.5 * (c[k] + c[k + 1]), c[k + 1] - c[k]))
    if not gaps:
        raise ValueError('没有两排相邻、各有 3 个以上点的点阵，算不出纵向尺寸。')
    gaps = np.array(gaps)
    a22 = float(np.median(gaps[:, 1]))
    alpha = math.atan2(-a12, a11)
    beta = alpha - math.atan(a21 / a22)
    px_um = PITCH_UM * math.cos(alpha) / (a11 * math.cos(beta))
    k_row = PITCH_UM * (math.cos(alpha) + math.sin(alpha) * math.tan(beta))
    row_um = k_row / a22
    rows_um = k_row / gaps[:, 1]
    # 横向点距随视场位置的变化（镜头畸变）：按列号把残差拟合成三次多项式，求导
    mk = m[keep]
    lens = None
    if np.unique(mk).size >= 8:
        poly = np.polyfit(mk, resx[keep], 3)
        dpoly = np.polyder(poly)
        q = np.quantile(mk, [0.05, 0.5, 0.95])
        local = [a11 + float(np.polyval(dpoly, v)) for v in q]       # 该处每格（1 mm）多少像素
        lens = dict(x_px=[float(a11 * v + cx[2]) for v in q],
                    um_per_px=[PITCH_UM * math.cos(alpha) / (L * math.cos(beta)) for L in local],
                    max_dev_px=float(np.max(np.abs(np.polyval(poly, np.linspace(mk.min(), mk.max(), 50))))))
    speed = None
    if line_rate:
        speed = row_um * line_rate / 1000.0      # mm/s
    rms_y = float(np.sqrt(np.mean(resy[keep] ** 2)))
    res = dict(rms_y_rows_note='同一排点纵向位置的离散，包含台速波动',
        um_per_px=px_um, um_per_row=row_um,
        um_per_row_min=float(rows_um.min()), um_per_row_max=float(rows_um.max()),
        um_per_row_std=float(rows_um.std()), row_profile=[[float(r), float(k_row / g)] for r, g in gaps],
        plate_angle_deg=math.degrees(alpha), camera_tilt_deg=math.degrees(beta),
        aspect=row_um / px_um, line_rate=line_rate, speed_mm_s=speed,
        dots_found=int(len(p)), dots_on_lattice=int(ok.sum()), dots_used=int(keep.sum()),
        lattice_cols=int(np.unique(m).size), lattice_rows=int(ns.size),
        rms_x_px=float(np.sqrt(np.mean(resx[keep] ** 2))), rms_y_rows=rms_y,
        a=[[float(a11), float(a12)], [float(a21), a22]], origin_px=[float(cx[2]), float(c[0])],
        lens=lens,
    )
    res['warnings'] = warnings_for(res, width)
    return res


def warnings_for(res, width=16384):
    """由数值生成告警文字。电脑版 fit() 和板上 C 版（sg3000-pl calib 只输出数值）共用这一份。"""
    warnings = []
    rows, beta, px_um = res['lattice_rows'], math.radians(res['camera_tilt_deg']), res['um_per_px']
    if rows < 4:
        warnings.append(f'点阵只有 {rows} 排，纵向尺寸和台速只是这几毫米内的平均。')
    if abs(math.degrees(beta)) > 0.5:
        warnings.append(f'相机线阵和运动方向不垂直，偏了 {math.degrees(beta):.2f}°：视场两端的纵向位置差约 '
                        f'{abs(math.tan(beta)) * w_mm(px_um, width):.2f} mm。转一下相机可以消掉；不转也可以按这个角度在软件里修正。')
    if res['rms_y_rows'] > 3:
        warnings.append(f"同一排点的纵向位置散了 {res['rms_y_rows']:.1f} 行：一排点斜着穿过线阵要好几百行，这期间台速有波动，排就弯了。"
                        '相机越斜越明显；没有编码器时这部分修不掉。')
    spread = (res['um_per_row_max'] - res['um_per_row_min']) / res['um_per_row']
    if spread > 0.04:
        warnings.append(f'这次扫描里台速变化 {100 * spread:.1f}%（每毫米一段算）。')
    return warnings


def calibrate_points(p, line_rate=None, width=16384):
    if len(p) < 12:
        raise ValueError(f'只找到 {len(p)} 个暗点，不够标定。')
    iso = isolated(p[:, :2])
    if iso.sum() < 12:
        raise ValueError(f'孤立的暗点只有 {int(iso.sum())} 个，不够标定。')
    a1, a2 = estimate_basis(p[iso, :2])
    idx = np.full((len(p), 2), -999999, np.int64)
    idx[iso] = index_lattice(p[iso, :2], a1, a2)
    res = fit(p[:, :2], idx, line_rate, width)
    res['basis'] = [a1.tolist(), a2.tolist()]
    return res, idx


# ---------------------------------------------------------------- 用标定
def row_um_for(cal: dict, line_rate=None):
    """别的扫描用这份标定时的纵向 µm/行：台速不变，按行频换算。没有行频就用标定时的值。"""
    if line_rate and cal.get('speed_mm_s'):
        return cal['speed_mm_s'] * 1000.0 / float(line_rate)
    return cal['um_per_row']


def load_active(directory: Path):
    path = Path(directory) / ACTIVE
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding='utf-8'))


def set_active(directory: Path, name: str):
    src = Path(directory) / f'{name}-calib.json'
    if not src.exists():
        raise ValueError('这张扫描还没有标定结果。')
    doc = json.loads(src.read_text(encoding='utf-8'))
    doc['activated'] = datetime.now().isoformat(timespec='seconds')
    tmp = Path(directory) / (ACTIVE + '.partial')
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, Path(directory) / ACTIVE)
    return doc


class Calibrator:
    """后台线程：找点 → 认点阵 → 拟合，结果写 <name>-calib.json。"""

    def __init__(self, directory: Path, read_header, check_name, read_meta):
        self.directory = Path(directory)
        self.read_header, self.check_name, self.read_meta = read_header, check_name, read_meta
        self.lock = threading.Lock()
        self.thread = None
        self.cancel = threading.Event()
        self.state = dict(status='idle')

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self, name):
        name = self.check_name(name)
        path = self.directory / (name + '.pgm')
        self.read_header(path)
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                raise ValueError('上一次标定还在运行。')
            self.cancel.clear()
            self.state = dict(status='running', name=name, done_rows=0, height=0, dots=0, started=time.time())
            self.thread = threading.Thread(target=self._run, args=(name, path), daemon=True)
            self.thread.start()

    def stop(self):
        self.cancel.set()

    def _progress(self, done, h, dots):
        with self.lock:
            self.state.update(done_rows=done, height=h, dots=dots)

    def _run(self, name, path):
        try:
            p = find_dots(path, self.read_header, progress=self._progress, cancel=self.cancel)
            with self.lock:
                self.state.update(status='fitting', dots=len(p))
            meta = self.read_meta(name)
            res, idx = calibrate_points(p, meta.get('line_rate'), self.read_header(path)[0])
            on = idx[:, 0] > -999999
            doc = dict(schema=SCHEMA, name=name, at=datetime.now().isoformat(timespec='seconds'),
                       pitch_um=PITCH_UM, **res,
                       lattice=[[round(float(x), 2), round(float(y), 2), int(m), int(n)]
                                for (x, y), (m, n) in zip(p[on, :2], idx[on])])
            out = self.directory / f'{name}-calib.json'
            tmp = out.with_suffix('.json.partial')
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, out)
            with self.lock:
                self.state.update(status='done')
        except Exception as exc:
            with self.lock:
                self.state.update(status='stopped' if isinstance(exc, InterruptedError) else 'error', error=str(exc))


def result(directory: Path, name: str):
    path = Path(directory) / f'{name}-calib.json'
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding='utf-8'))
