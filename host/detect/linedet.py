"""逐像素检测（行合并 → 逐列背景 → 3×3 → 相对门限）的电脑版，和 PL 核、板上 ARM 版逐位一致。

三份实现、同一套规则，改一处三处一起改：
  PL      fpga/line_detect_v3/line_detect.cpp（HLS）
  ARM     board/processing/sg_linedet.c
  电脑    本文件
用途：在电脑上核对板子传回来的 PL 输出字；离线研究门限。

输出字（uint32）：
  [31:30]=1 命中：[26:16] 第几拍（8 列一拍），[15:8] 偏亮掩码，[7:0] 偏暗掩码；命中中心在"上一组"。
  [31:30]=2 一组结束：[29:0] 背景正在重新锁定的拍数。
"""
import numpy as np

WIDTH, LANES = 16384, 8
BEATS = WIDTH // LANES
DARK, HOLD = 24, 160
K_DEFAULT = {3: 428, 1: 173}          # 3 行合并、门限 6.2%；不合并、7.5%（k = 门限 × 9 × bin × 256）


class LineDet:
    def __init__(self, bin=3, k=None):
        if bin not in (1, 3):
            raise ValueError('bin 只能是 1 或 3')
        self.bin = bin
        self.k = K_DEFAULT[bin] if k is None else int(k)
        if not 0 <= self.k <= 4095:
            raise ValueError('k 是 12 位')
        z = lambda: np.zeros(WIDTH, np.int64)
        self.bg, self.c, self.d1, self.d2 = z(), z(), z(), z()
        self.seen = 0

    def reset(self):
        self.seen = 0

    def run(self, rows):
        """rows：groups × bin 行、每行 16384 的 uint8。返回这批行的输出字（np.uint32）。"""
        rows = np.asarray(rows)
        if rows.ndim != 2 or rows.shape[1] != WIDTH or rows.shape[0] % self.bin:
            raise ValueError(f'需要 (组数×{self.bin}, {WIDTH}) 的数组')
        three, dead = self.bin == 3, 24 if self.bin == 3 else 8
        weights = 1 << np.arange(LANES, dtype=np.int64)
        out = []
        for g in range(rows.shape[0] // self.bin):
            s = rows[g * self.bin:(g + 1) * self.bin].astype(np.int64).sum(0)
            bg, c = self.bg, self.c
            if self.seen == 0:
                bg = ((s * 5461 + 512) >> 10) & 0xFFF if three else (s << 4) & 0xFFF
                c = np.zeros(WIDTH, np.int64)
            bb = bg * 3 if three else bg
            dv = ((bb + 8) >> 4) - s
            e = (s << 4) - bb
            far = (np.abs(e) << 4) > bb
            cn = np.where(far, np.minimum(c + 1, 255), np.where(c < 4, 0, c - 4))
            st = np.where(cn >= HOLD, 16, np.where(far, 1 if (self.seen & 7) == 0 else 0, 2))
            nb = np.where(e > dead, (bg + st) & 0xFFF, np.where(e < -dead, (bg - st) & 0xFFF, bg))
            ok, lk = c < HOLD, c >= HOLD
            v = np.zeros(WIDTH, np.int64) if self.seen < 2 else dv + self.d1 + self.d2
            b8 = bg >> 4
            t = (np.where(b8 < DARK + 20, 20, b8 - DARK) * self.k) & 0x3FFFF
            self.bg, self.c, self.d2, self.d1 = nb, cn, self.d1, dv
            f = v.copy()
            f[1:] += v[:-1]
            f[:-1] += v[1:]
            f *= 256
            dk = ((ok & (f > t)).reshape(BEATS, LANES) * weights).sum(1)
            br = ((ok & (-f > t)).reshape(BEATS, LANES) * weights).sum(1)
            beats = np.nonzero(dk | br)[0]
            out.append((1 << 30) | (beats << 16) | (br[beats] << 8) | dk[beats])
            out.append(np.array([(2 << 30) | int(lk.reshape(BEATS, LANES).any(1).sum())], np.int64))
            if self.seen < (1 << 30):
                self.seen += 1
        return np.concatenate(out).astype(np.uint32) if out else np.zeros(0, np.uint32)


def decode(words, first_group=0):
    """输出字 → 命中像素列表 (组号, 列, 极性)，极性 1 偏暗、2 偏亮；组号是命中中心所在组（= 出现组 − 1）。
    另返回每组重新锁定的拍数。"""
    words = np.asarray(words, np.uint32)
    kind = words >> 30
    ends = np.nonzero(kind == 2)[0]
    group = np.searchsorted(ends, np.arange(len(words))) + first_group      # 每个字属于第几组
    hits = []
    for i in np.nonzero(kind == 1)[0]:
        w = int(words[i])
        b = (w >> 16) & 0x7FF
        for l in range(LANES):
            if (w >> l) & 1:
                hits.append((int(group[i]) - 1, b * LANES + l, 1))
            if (w >> (8 + l)) & 1:
                hits.append((int(group[i]) - 1, b * LANES + l, 2))
    locked = (words[ends] & 0x3FFFFFFF).astype(np.int64)
    return hits, locked
