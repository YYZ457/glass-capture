"""玻璃范围（ROI）：只回答"哪些列是玻璃"，不碰缺陷检测本身。电脑参考版，和 board/processing/sg_glass.c 逐位一致。

用法（板上和电脑一样）：
  每块（默认 2000 行）里隔几行喂一行 → 块结束时算一次 → 得到这块的玻璃左右边和 ROI。
  检测出来的颗粒再按 ROI 分成"玻璃外 / 靠边 / 玻璃内"，并换算成以玻璃边为原点的坐标。

只用逐列和（整数），全部整数运算，所以 C 和 Python 结果完全相同。

一块的判断（列和 p，参考亮度 L = 中间一半列的中位数，跨块跟踪）：
  E1 亮线：一段饱和列（宽 <= glint_max），往里 glint_reach 列内能连续 clear 列回到玻璃亮度
           —— 玻璃倒角把光折进相机，形成很窄的饱和亮线（12-11 那张两侧都是这样）
  E2 台阶：x 两侧各留 g 列过渡；内窗像玻璃、平；外窗不饱和、不太暗、平；两窗差 >= step% L
           —— 玻璃外直接看光源，亮度和玻璃内不同（12-05 那几张左边是这样）
          平 = 窗口分四段、四段均值的极差 <= flat% 台阶（一条黑带落进窗口就不平）；
          物理边 = 从外窗内端往里，第一个偏离外侧亮度超过半个台阶的列；台阶分"玻璃外亮 / 暗"两种
  同一侧有 E1 就用最外的 E1，否则用最外的 E2。
  宽的饱和区、很暗的大物体（黑条）、平滑的暗角 / 渐亮都不算边：它们不窄、或外窗不平、或太暗。
ROI 内边：从边往里走到连续 clear 列都回到玻璃亮度，再加 margin。

跨块（边是一条贯穿整片玻璃的线，图案只占一段）：
  流式：连续 confirm 块、位置差 <= radius 才确认；确认后偏离的块沿用上次值（held），
        连续 confirm 块一致地跳到新位置才换（两片玻璃接缝），而且新位置的台阶方向要和已确认的一致
        （同一台机器上玻璃外要么一直比玻璃亮、要么一直暗；贴着玻璃的灰色图案方向相反，不会被当成边跳过去）；
        丢 lost 块以上回到搜索。
        流式结果是临时的：测试玻璃上贴边的图案能连续几块像边。
  收尾（一片玻璃结束）：某侧找到边的块 >= present_pct% 才算"这侧有边"，否则这侧边不在视野里，
        ROI 到图像边；有边的一侧再跑一遍跟踪，并把开头还没确认的块补成确认后的值。
        给缺陷做最终判断用收尾结果。

命令行：python -I host/detect/glass_roi.py SCAN.pgm [--block-rows 2000 --step 8] > roi.json
"""
import argparse
import json
import sys
from dataclasses import dataclass, asdict, replace

import numpy as np

SEARCH, PRESENT = 0, 1
KIND_NONE, KIND_GLINT, KIND_STEP_BRIGHT, KIND_STEP_DARK = 0, 1, 2, 3   # 台阶：玻璃外比玻璃内亮 / 暗
OUTSIDE, NEAR_EDGE, INSIDE = 0, 1, 2


@dataclass(frozen=True)
class Params:
    sat: int = 250            # 灰度 >= 这个算饱和
    dark_pct: int = 35        # 外窗 <= L 的这么多 % 算太暗（黑条），不当边
    tol_pct: int = 8          # 玻璃亮度容差 ±%
    step_pct: int = 12        # 台阶至少 L 的这么多 %
    flat_pct: int = 35        # 窗口两半之差 <= 台阶的这么多 % 才算平
    gap: int = 24             # 台阶两侧留的过渡列数
    win: int = 128            # 台阶两侧窗口宽
    win_min: int = 48         # 外窗靠近图像边时至少要有这么多列
    glint_max: int = 160      # 亮线最宽
    glint_reach: int = 400    # 亮线往里多少列内要回到玻璃亮度
    band_pct: int = 25        # 只在两侧各这么多 % 宽度内找边
    clear: int = 64           # 连续多少列回到玻璃亮度算"进玻璃"
    margin: int = 100         # ROI 再往里留的列数（≈ 0.5 mm）
    level_jump_pct: int = 15  # 参考亮度一块内变化超过这么多 % 就沿用上一块（大物体挡住中间）
    confirm: int = 3          # 连续多少块一致才确认 / 才换位置
    radius: int = 120         # 一致 = 和当前值差不超过这么多列
    lost: int = 5             # 确认后连续丢这么多块回到搜索
    present_pct: int = 60     # 收尾：找到边的块占比 >= 这个才算这侧有边


def _median_low(values):
    """偶数个取下中位数（C 版同样）。"""
    v = np.sort(np.asarray(values, dtype=np.int64))
    return int(v[(v.size - 1) // 2])


def glass_level(colsum, n, prev, P=Params()):
    """玻璃参考亮度（列和单位，即 n 行之和）。"""
    w = colsum.size
    mid = colsum[w // 4: 3 * w // 4]
    ok = mid[mid < P.sat * n]
    if ok.size >= mid.size // 4:
        lv = _median_low(ok)
    elif prev:
        lv = prev
    else:
        lv = _median_low(mid)
    if prev and abs(lv - prev) * 100 > P.level_jump_pct * prev:
        return prev
    return lv


class _Profile:
    def __init__(self, colsum, n, P):
        self.p = colsum.astype(np.int64)
        self.w = self.p.size
        self.c = np.concatenate(([0], np.cumsum(self.p)))
        self.satc = np.concatenate(([0], np.cumsum(self.p >= P.sat * n)))

    def mean(self, a, b):
        a, b = max(0, a), min(self.w, b)
        return (int(self.c[b]) - int(self.c[a])) // (b - a)

    def nsat(self, a, b):
        return int(self.satc[b]) - int(self.satc[a])

    def spread4(self, a, b):
        """[a, b) 分四段，四段均值的极差（判断窗口平不平；比两半之差更不容易被窗口里的一条黑带骗过）。"""
        q = [self.mean(a + (b - a) * k // 4, a + (b - a) * (k + 1) // 4) for k in range(4)]
        return max(q) - min(q)


def _glassy(v, L, P):
    return abs(v - L) * 100 <= P.tol_pct * L


def _inner(prof, L, edge, s, P):
    """从 edge 往玻璃内走，找第一段连续 clear 列像玻璃的起点 q；返回 ROI 边界（左：x0 含；右：x1 不含），找不到返回 None。"""
    w, p = prof.w, prof.p
    x, quiet = edge, 0
    while 0 <= x < w:
        quiet = quiet + 1 if _glassy(int(p[x]), L, P) else 0
        if quiet == P.clear:
            q = x - s * (P.clear - 1)
            return q + P.margin if s > 0 else q + 1 - P.margin
        x += s
    return None


def _find_side(prof, L, n, s, P):
    """s = +1 左侧（从列 0 往右扫），-1 右侧。返回 (edge, kind, inner) 或 None。"""
    w, p = prof.w, prof.p
    sat_thr = P.sat * n
    band = w * P.band_pct // 100
    first_e1 = first_e2 = None
    e2_kind = KIND_NONE
    run = 0
    for k in range(band):
        x = k if s > 0 else w - 1 - k
        if p[x] >= sat_thr:
            run += 1
            continue
        if first_e1 is None and 0 < run <= P.glint_max:
            # 往里 glint_reach 列内有连续 clear 列像玻璃
            quiet = 0
            for j in range(P.glint_reach):
                xx = x + s * j
                if not 0 <= xx < w:
                    break
                quiet = quiet + 1 if _glassy(int(p[xx]), L, P) else 0
                if quiet == P.clear:
                    first_e1 = x - s * run
                    break
        run = 0
        if first_e2 is not None:
            continue
        if s > 0:
            oa, ob, ia, ib = x - P.gap - P.win, x - P.gap, x + P.gap, x + P.gap + P.win
        else:
            oa, ob, ia, ib = x + P.gap + 1, x + P.gap + 1 + P.win, x - P.gap - P.win + 1, x - P.gap + 1
        oa, ob = max(oa, 0), min(ob, w)
        if ob - oa < P.win_min or ia < 0 or ib > w:
            continue
        i = prof.mean(ia, ib)
        if not _glassy(i, L, P):
            continue
        o = prof.mean(oa, ob)
        step = abs(o - i)
        if step * 100 < P.step_pct * L or o >= (P.sat - 5) * n or o * 100 <= P.dark_pct * L:
            continue
        if prof.nsat(oa, ob):
            continue
        if prof.spread4(ia, ib) * 100 <= P.flat_pct * step and prof.spread4(oa, ob) * 100 <= P.flat_pct * step:
            # 物理边：从外窗内端往里，第一个偏离外侧亮度超过半个台阶的列
            k = ob - 1 if s > 0 else oa
            first_e2 = x
            e2_kind = KIND_STEP_BRIGHT if o > i else KIND_STEP_DARK
            for _ in range(2 * P.gap + P.win):
                if not 0 <= k < w:
                    break
                if abs(int(p[k]) - o) * 2 > step:
                    first_e2 = k
                    break
                k += s
    for edge, kind in ((first_e1, KIND_GLINT), (first_e2, e2_kind)):
        if edge is not None:
            inner = _inner(prof, L, edge, s, P)
            if inner is not None and 0 <= inner <= w:
                return edge, kind, inner
    return None


def analyse_block(colsum, n, prev_level=None, P=Params()):
    """一块的逐列和（n 行）→ {'level', 'left', 'right'}，左右各为 (edge, kind, inner) 或 None。level 是列和单位。"""
    colsum = np.asarray(colsum)
    if n <= 0 or colsum.ndim != 1 or colsum.size < 4 * P.win:
        raise ValueError("need n > 0 and a 1-D column-sum profile at least 4×win wide")
    L = glass_level(colsum, n, prev_level, P)
    if L <= 0:
        return dict(level=L, left=None, right=None)
    prof = _Profile(colsum, n, P)
    return dict(level=L, left=_find_side(prof, L, n, +1, P), right=_find_side(prof, L, n, -1, P))


def _polarity(kind):
    return 1 if kind == KIND_STEP_BRIGHT else -1 if kind == KIND_STEP_DARK else 0


@dataclass
class SideState:
    state: int = SEARCH
    edge: int = -1
    inner: int = -1
    kind: int = KIND_NONE
    held: int = 0          # 这块沿用上次值
    jumped: int = 0        # 这块换到了新位置


class _Tracker:
    def __init__(self, P):
        self.P = P
        self.reset()

    def reset(self):
        self.state, self.edge, self.inner, self.kind = SEARCH, -1, -1, KIND_NONE
        self.pol = 0          # 已确认的台阶方向：+1 玻璃外亮，-1 玻璃外暗，0 还不知道（只见过亮线）
        self.streak, self.recent, self.pending, self.misses = [], [], [], 0

    @staticmethod
    def _consistent(chain, edge, radius):
        return not chain or abs(edge - _median_low([c[0] for c in chain])) <= radius

    def update(self, det):
        P = self.P
        held = jumped = 0
        if self.state == SEARCH:
            if det is None:
                self.streak = []
            elif self._consistent(self.streak, det[0], P.radius):
                self.streak.append(det)
            else:
                self.streak = [det]
            if len(self.streak) >= P.confirm:
                self.state = PRESENT
                self.recent = self.streak[-P.confirm:]
                self.streak, self.pending, self.misses = [], [], 0
                self._set_from(self.recent)
        else:
            if det is not None and abs(det[0] - self.edge) <= P.radius:
                self.recent = (self.recent + [det])[-P.confirm:]
                self.pending, self.misses = [], 0
                self._set_from(self.recent)
            else:
                held = 1
                self.misses += 1
                # 换位置的候选必须和已确认的台阶方向一致：同一台机器上玻璃外不会一会儿比玻璃亮、一会儿比玻璃暗
                ok = det is not None and (self.pol == 0 or _polarity(det[1]) in (0, self.pol))
                if ok and self._consistent(self.pending, det[0], P.radius):
                    self.pending.append(det)
                elif ok:
                    self.pending = [det]
                if len(self.pending) >= P.confirm:
                    self.recent, self.pending, self.misses = self.pending[-P.confirm:], [], 0
                    self._set_from(self.recent)
                    held, jumped = 0, 1
                elif self.misses > P.lost:
                    self.reset()
                    if det is not None:
                        self.streak = [det]
                    held = 0
        return SideState(self.state, self.edge, self.inner, self.kind, held, jumped)

    def _set_from(self, chain):
        self.edge = _median_low([c[0] for c in chain])
        self.inner = _median_low([c[2] for c in chain])
        self.kind = chain[-1][1]
        for c in chain:
            if _polarity(c[1]):
                self.pol = _polarity(c[1])


def _roi(width, left, right):
    x0 = left.inner if left.state == PRESENT else 0
    x1 = right.inner if right.state == PRESENT else width
    if x1 <= x0:                       # 两边矛盾：不裁
        x0, x1 = 0, width
    return x0, x1


class GlassRoi:
    """流式：add_rows() 喂行（调用方自己隔行抽样），end_block() 出这块的结果。"""

    def __init__(self, width, P=Params()):
        if width < 4 * P.win:
            raise ValueError("width too small")
        self.width, self.P = width, P
        self.colsum = np.zeros(width, np.int64)
        self.n = 0
        self.level_norm = 0          # 参考亮度 × 256 / 行数；0 = 还没有（块的行数可能不同，所以按每行存）
        self.trk = (_Tracker(P), _Tracker(P))
        self.index = 0

    def reset(self):
        self.colsum[:] = 0
        self.n = 0
        self.level_norm = 0
        for t in self.trk:
            t.reset()
        self.index = 0

    def add_rows(self, rows):
        rows = np.asarray(rows)
        if rows.ndim == 1:
            rows = rows[None, :]
        if rows.dtype != np.uint8 or rows.shape[1] != self.width:
            raise ValueError("Mono8 rows of the configured width required")
        self.colsum += rows.sum(axis=0, dtype=np.int64)
        self.n += rows.shape[0]

    def end_block(self, row0, row1):
        if self.n == 0:
            raise ValueError("no rows in block")
        a = analyse_block(self.colsum, self.n, self.level_norm * self.n // 256, self.P)
        self.level_norm = a["level"] * 256 // self.n
        out = dict(index=self.index, row0=int(row0), row1=int(row1), rows_used=self.n,
                   level=a["level"] // self.n, det_left=a["left"], det_right=a["right"])
        left, right = self.trk[0].update(a["left"]), self.trk[1].update(a["right"])
        out["left"], out["right"] = asdict(left), asdict(right)
        out["roi_x0"], out["roi_x1"] = _roi(self.width, left, right)
        self.colsum[:] = 0
        self.n = 0
        self.index += 1
        return out


def finalize(blocks, width, P=Params()):
    """一片玻璃结束：按整片决定每侧有没有边，返回新的块列表（不改输入）。"""
    out = [dict(b) for b in blocks]
    nb = len(out)
    for key, det_key in (("left", "det_left"), ("right", "det_right")):
        dets = [b[det_key] for b in out]
        found = sum(d is not None for d in dets)
        if nb == 0 or found * 100 < P.present_pct * nb:
            for b in out:
                b[key] = asdict(SideState())
            continue
        trk = _Tracker(P)
        states = [trk.update(None if d is None else tuple(d)) for d in dets]
        first = next((i for i, s in enumerate(states) if s.state == PRESENT), None)
        if first is None:
            for b in out:
                b[key] = asdict(SideState())
            continue
        for i in range(first):                          # 开头还没确认的块补成第一次确认的值
            states[i] = replace(states[first], held=1, jumped=0)
        last = None                                     # 中途丢失的块沿用上一个确认值
        for i, s in enumerate(states):
            if s.state == PRESENT:
                last = s
            elif last is not None:
                states[i] = replace(last, held=1, jumped=0)
        for b, s in zip(out, states):
            b[key] = asdict(s)
    for b in out:
        b["roi_x0"], b["roi_x1"] = _roi(width, SideState(**b["left"]), SideState(**b["right"]))
    return out


def classify(block, cx, near):
    """颗粒质心列 cx → OUTSIDE / NEAR_EDGE（ROI 内、离边界 < near 列）/ INSIDE。"""
    x0, x1 = block["roi_x0"], block["roi_x1"]
    if cx < x0 or cx >= x1:
        return OUTSIDE
    left_edge = block["left"]["state"] == PRESENT
    right_edge = block["right"]["state"] == PRESENT
    if (left_edge and cx < x0 + near) or (right_edge and cx >= x1 - near):
        return NEAR_EDGE
    return INSIDE


def glass_x_um(block, cx, um_per_px):
    """以玻璃左边（没有左边就用右边，结果为负）为原点的横向位置，µm；两侧都没边返回 None。"""
    if block["left"]["state"] == PRESENT:
        return (cx - block["left"]["edge"]) * um_per_px
    if block["right"]["state"] == PRESENT:
        return (cx - block["right"]["edge"]) * um_per_px
    return None


def scan_pgm(path, block_rows=2000, step=8, P=Params()):
    """离线分析整张 PGM：返回 (流式块列表, 收尾块列表, 宽, 高)。"""
    with open(path, "rb") as f:
        if f.readline().strip() != b"P5":
            raise ValueError("not a binary PGM")
        line = f.readline()
        while line.startswith(b"#"):
            line = f.readline()
        w, h = map(int, line.split())
        if int(f.readline()) != 255:
            raise ValueError("Mono8 PGM required")
        off = f.tell()
        roi = GlassRoi(w, P)
        blocks = []
        for y0 in range(0, h, block_rows):
            y1 = min(h, y0 + block_rows)
            for y in range(y0, y1, step):
                f.seek(off + y * w)
                roi.add_rows(np.frombuffer(f.read(w), np.uint8))
            blocks.append(roi.end_block(y0, y1))
    return blocks, finalize(blocks, w, P), w, h


def main(argv=None):
    ap = argparse.ArgumentParser(description="玻璃范围（ROI）离线分析")
    ap.add_argument("pgm")
    ap.add_argument("--block-rows", type=int, default=2000)
    ap.add_argument("--step", type=int, default=8, help="块内每隔几行取一行")
    a = ap.parse_args(argv)
    stream, final, w, h = scan_pgm(a.pgm, a.block_rows, a.step)
    json.dump(dict(schema="glass-roi-v1", source=a.pgm, width=w, height=h, block_rows=a.block_rows, step=a.step,
                   params=asdict(Params()), blocks=final, stream=stream), sys.stdout, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
