"""整片扫描：电脑端的长图落盘、缩略图、原始像素裁切与分块候选检测。

一片玻璃 = 一张很长的 Mono8 PGM（16384 × 几万~几十万行，GB 级）。原则：
  * 不整张读进内存：接收时一块一块写盘；看图时按行 seek 读；检测按块做。
  * 不静默丢数据：块号不连续、宽度不一致、总行数不对都直接报错并删掉半截文件。
  * 缩略图同时保存平均 / 最暗 / 最亮三种 8×8 池化：平均看整体，最暗 / 最亮让小颗粒
    在缩小 64 倍后仍然看得见（平均池化会把 6 px 的颗粒冲淡到几乎看不出）。

文件布局（SCAN_DIR = 采集目录/scans）：
  glass-YYYYmmdd-HHMMSS.pgm          原图（头 "P5\\n<w> <h>\\n255\\n"）——只有选了「整张传到电脑」才有
  glass-...-ov-mean.png / -ov-min.png / -ov-max.png   8×8 池化缩略图
  glass-....json                     元数据（宽高、行频、录制统计）
  glass-...-cands.json               电脑端候选检测结果（第一版算法，论文对比用）
板上检测（默认，原图留在板上，见 docs/interfaces/I8_board_results.md）取回的结果：
  glass-....result.json              汇总（板内 / 靠边 / 板外计数、每块玻璃范围）+ 元数据 + 小图索引
  glass-...-particles.bin            颗粒表（SGPART01：64 字节头 + 每颗 48 字节，板上原样）
  glass-...-p16-min.png / -mean / -max   板上算的 16×16 池化预览
  glass-...-crops.bin                缺陷周围的原分辨率小图（像素首尾相接，位置见 result.json 的 crops.index）
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from detect.candidates import find_candidates   # noqa: E402  与板上 sg_candidates.c 同一算法

FACTOR = 8
RESULT_FACTOR = 16            # 板上预览：长宽各缩 16 倍
NAME = re.compile(r'glass-\d{8}-\d{6}(?:-\d+)?\Z')
# 板上颗粒表一条记录（sg_scanres.h，48 字节小端）
PARTICLE = np.dtype([('x0', '<u4'), ('x1', '<u4'), ('y0', '<u4'), ('y1', '<u4'), ('cx', '<f4'), ('cy', '<f4'),
                     ('area', '<u4'), ('peak', '<f4'), ('blocked_px', '<f4'), ('background', '<f4'),
                     ('polarity', 'u1'), ('glass', 'u1'), ('flags', '<u2'), ('block', '<u4')])
assert PARTICLE.itemsize == 48
GLASS_NAMES = {0: 'outside', 1: 'near_edge', 2: 'inside', 255: 'unknown'}
OVERVIEW_KINDS = ('mean', 'min', 'max')
DETECT_ROWS = 2000           # 和板上默认块高一致：逐块用本块逐列均值做背景
MAX_ROI_W, MAX_ROI_H = 4096, 2048


def new_name(directory: Path) -> str:
    base = 'glass-' + datetime.now().strftime('%Y%m%d-%H%M%S')
    name, k = base, 1
    while any((directory / (name + suffix)).exists() for suffix in ('.pgm', '.pgm.partial', '.result.json')):
        k += 1
        name = f'{base}-{k}'
    return name


def check_name(name: str) -> str:
    name = Path(str(name)).name
    if name.endswith('.pgm'):
        name = name[:-4]
    if not NAME.fullmatch(name):
        raise ValueError('扫描名称不合法。')
    return name


def read_header(path: Path):
    """返回 (宽, 高, 像素起点)，并核对文件长度。"""
    with open(path, 'rb') as f:
        head = f.read(64)
    m = re.match(rb'P5\s+(\d+)\s+(\d+)\s+255\s', head)
    if not m:
        raise ValueError('不是 8 位 P5 PGM。')
    w, h, off = int(m.group(1)), int(m.group(2)), m.end()
    if w < 1 or h < 1 or path.stat().st_size != off + w * h:
        raise ValueError(f'PGM 不完整：头标称 {w} × {h}，文件 {path.stat().st_size} 字节。')
    return w, h, off


class Pooler:
    """把逐块到来的行做 8×8 池化（平均 / 最小 / 最大）。跨块不足 8 行的余数留到下一块；
    宽度不是 8 的整数倍时，最右不足 8 列不进缩略图（原图不受影响）。"""

    def __init__(self, width: int):
        if width < FACTOR:
            raise ValueError('图太窄，无法生成缩略图。')
        self.width = width
        self.cols = width // FACTOR
        self.carry = np.zeros((0, width), np.uint8)
        self.parts = {k: [] for k in OVERVIEW_KINDS}

    def _add(self, rows: np.ndarray, group: int):
        n = rows.shape[0] // group
        b = rows[:n * group, :self.cols * FACTOR].reshape(n, group, self.cols, FACTOR)
        self.parts['mean'].append(np.round(b.mean(axis=(1, 3), dtype=np.float32)).astype(np.uint8))
        self.parts['min'].append(b.min(axis=(1, 3)))
        self.parts['max'].append(b.max(axis=(1, 3)))

    def feed(self, rows: np.ndarray):
        if self.carry.shape[0]:
            rows = np.concatenate((self.carry, rows))
        full = rows.shape[0] // FACTOR * FACTOR
        if full:
            self._add(rows[:full], FACTOR)
        self.carry = rows[full:].copy()

    def finish(self):
        if self.carry.shape[0]:
            self._add(self.carry, self.carry.shape[0])
            self.carry = self.carry[:0]
        return {k: np.concatenate(v) if v else np.zeros((1, self.cols), np.uint8) for k, v in self.parts.items()}


def save_overviews(directory: Path, name: str, pooled: dict):
    from PIL import Image
    for kind, arr in pooled.items():
        Image.fromarray(arr, 'L').save(directory / f'{name}-ov-{kind}.png')


class LongWriter:
    """接 sg3000-capture send-long 发来的分块：块号从 1 连续、宽度一致、总行数 = 预期高度。
    边收边写 .partial，收全后 fsync、改名，再存缩略图。任何不一致都抛 ValueError（连接随之断开）。"""

    def __init__(self, directory: Path, name: str, width: int, height: int):
        self.directory, self.name = Path(directory), name
        self.width, self.height = width, height
        self.directory.mkdir(parents=True, exist_ok=True)
        self.final = self.directory / (name + '.pgm')
        self.partial = self.directory / (name + '.pgm.partial')
        self.file = open(self.partial, 'xb')
        self.file.write(f'P5\n{width} {height}\n255\n'.encode('ascii'))
        self.pooler = Pooler(width)
        self.lines = 0
        self.next_block = 1
        self.error = None
        self.started = time.monotonic()
        self.done = threading.Event()
        self.lock = threading.Lock()

    def frame(self, block_id, width, height, pixels) -> bool:
        with self.lock:
            try:
                if self.file is None:
                    raise ValueError('长图接收已结束，又收到数据。')
                if block_id != self.next_block:
                    raise ValueError(f'长图块号不连续：期望 {self.next_block}，收到 {block_id}。')
                if width != self.width:
                    raise ValueError(f'长图宽度不一致：期望 {self.width}，收到 {width}。')
                if self.lines + height > self.height:
                    raise ValueError(f'长图行数超出：已收 {self.lines} 行，再来 {height} 行超过 {self.height}。')
                self.file.write(pixels)
                self.pooler.feed(np.frombuffer(pixels, np.uint8).reshape(height, width))
                self.lines += height
                self.next_block += 1
                if self.lines == self.height:
                    self.done.set()
            except Exception as exc:
                self.error = str(exc)
                self.done.set()
                raise
        return True

    def progress(self):
        elapsed = max(1e-6, time.monotonic() - self.started)
        return dict(lines=self.lines, height=self.height,
                    mbps=round(self.lines * self.width / 1e6 / elapsed, 1), error=self.error)

    def finish(self) -> Path:
        with self.lock:
            if self.error:
                raise RuntimeError(self.error)
            if self.lines != self.height:
                raise RuntimeError(f'长图未收全：{self.lines} / {self.height} 行。')
            self.file.flush()
            os.fsync(self.file.fileno())
            self.file.close()
            self.file = None
            os.replace(self.partial, self.final)
            save_overviews(self.directory, self.name, self.pooler.finish())
            return self.final

    def abort(self):
        with self.lock:
            if self.file is not None:
                self.file.close()
                self.file = None
            try:
                self.partial.unlink()
            except OSError:
                pass


def import_pgm(directory: Path, path: Path) -> str:
    """把 SD 卡上拷来的长图归档进 scans（复制 + 生成缩略图）。返回新名字。"""
    w, h, off = read_header(path)
    name = new_name(directory)
    writer = LongWriter(directory, name, w, h)
    try:
        rows = max(1, (32 << 20) // w)
        with open(path, 'rb') as f:
            f.seek(off)
            block = 1
            for y in range(0, h, rows):
                n = min(rows, h - y)
                writer.frame(block, w, n, f.read(n * w))
                block += 1
        writer.finish()
    except BaseException:
        writer.abort()
        raise
    write_meta(directory, name, dict(width=w, height=h, source=str(path)))
    return name


def write_meta(directory: Path, name: str, meta: dict):
    path = Path(directory) / (name + '.json')
    old = {}
    if path.exists():
        old = json.loads(path.read_text(encoding='utf-8'))
    old.update(meta)
    path.write_text(json.dumps(old, ensure_ascii=False, indent=1), encoding='utf-8')


def read_meta(directory: Path, name: str) -> dict:
    path = Path(directory) / (check_name(name) + '.json')
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        return {}


def read_result(directory: Path, name: str) -> dict:
    path = Path(directory) / (check_name(name) + '.result.json')
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        return {}


def list_scans(directory: Path):
    """电脑上的扫描：整张原图（.pgm）和 / 或板上检测结果（.result.json）。factor = 缩略图缩小倍数。"""
    out = {}
    if not Path(directory).is_dir():
        return []
    for p in Path(directory).glob('glass-*.pgm'):
        name = p.stem
        if not NAME.fullmatch(name):
            continue
        meta = {}
        mp = p.with_suffix('.json')
        if mp.exists():
            try:
                meta = json.loads(mp.read_text(encoding='utf-8'))
            except ValueError:
                meta = {}
        out[name] = dict(name=name, bytes=p.stat().st_size, mtime=p.stat().st_mtime, width=meta.get('width'), height=meta.get('height'),
                         line_rate=meta.get('line_rate'), has_pgm=True, factor=FACTOR,
                         has_candidates=p.with_name(name + '-cands.json').exists(), has_calib=p.with_name(name + '-calib.json').exists())
    for p in Path(directory).glob('glass-*.result.json'):
        name = p.name[:-len('.result.json')]
        if not NAME.fullmatch(name):
            continue
        try:
            doc = json.loads(p.read_text(encoding='utf-8'))
        except ValueError:
            continue
        meta, summ = doc.get('meta') or {}, doc.get('summary') or {}
        item = out.setdefault(name, dict(name=name, bytes=None, mtime=p.stat().st_mtime, width=meta.get('width'), height=meta.get('height'),
                                          line_rate=meta.get('line_rate'), has_pgm=False, factor=RESULT_FACTOR,
                                          has_candidates=False, has_calib=False))
        item.update(has_result=True, particles=summ.get('particles'),
                    counts={k: summ.get(k) for k in ('inside', 'near_edge', 'outside', 'unknown', 'dark', 'bright')},
                    width=item['width'] or meta.get('width'), height=item['height'] or meta.get('height'),
                    line_rate=item['line_rate'] or meta.get('line_rate'))
    items = sorted(out.values(), key=lambda x: x['mtime'], reverse=True)
    for x in items:
        x['time'] = datetime.fromtimestamp(x.pop('mtime')).isoformat(timespec='seconds')
        x.setdefault('has_result', False)
    return items


def ensure_overviews(directory: Path, name: str):
    directory = Path(directory)
    if all((directory / f'{name}-ov-{k}.png').exists() for k in OVERVIEW_KINDS):
        return
    path = directory / (name + '.pgm')
    w, h, off = read_header(path)
    pooler = Pooler(w)
    rows = max(FACTOR, (32 << 20) // w // FACTOR * FACTOR)
    with open(path, 'rb') as f:
        f.seek(off)
        for y in range(0, h, rows):
            n = min(rows, h - y)
            pooler.feed(np.frombuffer(f.read(n * w), np.uint8).reshape(n, w))
    save_overviews(directory, name, pooler.finish())


def overview_png(directory: Path, name: str, kind: str) -> bytes:
    """整张原图在电脑上：8×8 缩略图；只有板上检测结果：板上算的 16×16 预览。"""
    name = check_name(name)
    if kind not in OVERVIEW_KINDS:
        raise ValueError('缩略图类型只能是 mean / min / max。')
    if (Path(directory) / (name + '.pgm')).exists():
        ensure_overviews(directory, name)
        return (Path(directory) / f'{name}-ov-{kind}.png').read_bytes()
    path = Path(directory) / f'{name}-p{RESULT_FACTOR}-{kind}.png'
    if not path.exists():
        raise ValueError('这片在电脑上既没有原图也没有板上预览。')
    return path.read_bytes()


def has_pgm(directory: Path, name: str) -> bool:
    return (Path(directory) / (check_name(name) + '.pgm')).exists()


def roi(directory: Path, name: str, x0: int, y0: int, width: int, height: int, step: int = 1, kind: str = 'mean'):
    """读原图一块，返回 (PNG 字节, 实际 x0, y0, w, h)。step = 1 不缩放；step > 1 按 kind 每 step×step 池化
    （框选大区域时用，最暗池化让小暗点缩小后仍看得见）。输出最多 4096 × 2048。"""
    name = check_name(name)
    step = int(step)
    if not 1 <= step <= 256 or kind not in OVERVIEW_KINDS:
        raise ValueError('step 1..256，kind 只能是 min / mean / max。')
    path = Path(directory) / (name + '.pgm')
    w, h, off = read_header(path)
    width = max(16, min(MAX_ROI_W * step, int(width), w)) // step * step
    height = max(16, min(MAX_ROI_H * step, int(height), h)) // step * step
    x0 = max(0, min(int(x0), w - width))
    y0 = max(0, min(int(y0), h - height))
    out = np.empty((height // step, width // step), np.uint8)
    with open(path, 'rb') as f:
        for i in range(height // step):
            rows = np.empty((step, width), np.uint8)
            for k in range(step):
                f.seek(off + (y0 + i * step + k) * w + x0)
                rows[k] = np.frombuffer(f.read(width), np.uint8)
            out[i] = rows[0] if step == 1 else pool(rows.reshape(step, width // step, step), kind, axis=(0, 2))
    return png_bytes(out), x0, y0, width, height


def pool(a, kind, axis):
    if kind == 'min':
        return a.min(axis=axis)
    if kind == 'max':
        return a.max(axis=axis)
    n = int(np.prod([a.shape[i] for i in axis]))
    return ((a.sum(axis=axis, dtype=np.uint32) + n // 2) // n).astype(np.uint8)


def png_bytes(img: np.ndarray) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(img, dtype=np.uint8), 'L').save(buf, format='PNG', compress_level=1)
    return buf.getvalue()


# ---------------------------------------------------------------- 板上检测结果（I8）

def parse_pgm(data: bytes) -> np.ndarray:
    m = re.match(rb'P5\s+(\d+)\s+(\d+)\s+255\s', data)
    if not m:
        raise ValueError('板上回的不是 8 位 P5 PGM。')
    w, h = int(m.group(1)), int(m.group(2))
    if len(data) != m.end() + w * h:
        raise ValueError(f'板上回的 PGM 不完整：{w} × {h}，{len(data)} 字节。')
    return np.frombuffer(data, np.uint8, offset=m.end()).reshape(h, w)


def parse_particles(data: bytes) -> np.ndarray:
    """SGPART01 颗粒表 → numpy 结构数组（字段见 PARTICLE）。头不对、长度不对都报错。"""
    if len(data) < 64 or data[:8] != b'SGPART01':
        raise ValueError('不是板上颗粒表（SGPART01）。')
    hb, rb, count = np.frombuffer(data, '<u4', 2, 8).tolist() + [int(np.frombuffer(data, '<u8', 1, 16)[0])]
    if hb != 64 or rb != 48 or len(data) != 64 + 48 * count:
        raise ValueError(f'颗粒表长度不对：头 {hb}、每条 {rb}、{count} 条，文件 {len(data)} 字节。')
    return np.frombuffer(data, PARTICLE, count, 64)


def particles_header(data: bytes) -> dict:
    count, = np.frombuffer(data, '<u8', 1, 16)
    width, bin_, flags, near = np.frombuffer(data, '<u4', 4, 24).tolist()
    rows, = np.frombuffer(data, '<u8', 1, 40)
    blocks, = np.frombuffer(data, '<u4', 1, 48)
    return dict(count=int(count), width=width, bin=bin_, flags=flags, near_columns=near, rows=int(rows), blocks=int(blocks),
                truncated=bool(flags & 1), glass_final=bool(flags & 2))


def crop_order(recs: np.ndarray, n: int) -> list:
    """先取小图的颗粒：玻璃上的（板内、靠边、没有玻璃范围的）在前，板外的在后；同类按挡光面积从大到小。"""
    outside = (recs['glass'] == 0).astype(np.int8)
    order = np.lexsort((-recs['blocked_px'].astype(np.float64), outside))
    return [int(i) for i in order[:n]]


def parse_crops(data: bytes):
    """SGCROP01 → [(id, x0, y0, w, h, 像素字节)]。"""
    if len(data) < 16 or data[:8] != b'SGCROP01':
        raise ValueError('不是板上缺陷小图（SGCROP01）。')
    count = int(np.frombuffer(data, '<u4', 1, 8)[0])
    out, off = [], 16
    for _ in range(count):
        pid, x0, y0, w, h = np.frombuffer(data, '<u4', 5, off).tolist()
        off += 20
        out.append((pid, x0, y0, w, h, data[off:off + w * h]))
        off += w * h
    if off != len(data):
        raise ValueError('缺陷小图数据长度不对。')
    return out


def _write_atomic(path: Path, data: bytes):
    tmp = path.with_name(path.name + '.partial')
    tmp.write_bytes(data)
    os.replace(tmp, path)


def save_board_results(directory: Path, name: str, meta: dict, summary: dict, particles: bytes, previews: dict, crop_blobs: list) -> Path:
    """把从板上取回的结果存进 SCAN_DIR，返回 result.json 的路径。最后才写 result.json（它在 = 这片结果完整）。"""
    directory = Path(directory)
    name = check_name(name)
    directory.mkdir(parents=True, exist_ok=True)
    parse_particles(particles)
    _write_atomic(directory / f'{name}-particles.bin', particles)
    for kind, img in previews.items():
        _write_atomic(directory / f'{name}-p{RESULT_FACTOR}-{kind}.png', png_bytes(img))
    index, pixels, off = [], [], 0
    for blob in crop_blobs:
        for pid, x0, y0, w, h, px in parse_crops(blob):
            index.append([pid, x0, y0, w, h, off])
            pixels.append(px)
            off += len(px)
    _write_atomic(directory / f'{name}-crops.bin', b''.join(pixels))
    doc = dict(schema='scan-result-v1', kind='board', name=name, factor=RESULT_FACTOR, meta=meta, summary=summary,
               particles=particles_header(particles), crops=dict(file=f'{name}-crops.bin', size=max((e[3] for e in index), default=0), index=index),
               at=datetime.now().isoformat(timespec='seconds'))
    path = directory / f'{name}.result.json'
    _write_atomic(path, json.dumps(doc, ensure_ascii=False).encode('utf-8'))
    return path


def read_particles(directory: Path, name: str) -> np.ndarray:
    path = Path(directory) / f'{check_name(name)}-particles.bin'
    if not path.exists():
        raise ValueError('这片在电脑上没有板上检测结果。')
    return parse_particles(path.read_bytes())


def particles_view(directory: Path, name: str, top: int = 300, max_points: int = 60000) -> dict:
    """给页面：计数、画在缩略图上的点（太多时均匀抽样）、按挡光面积排的前 top 颗（带有没有缓存小图）。"""
    doc = read_result(directory, name)
    if not doc:
        return dict(count=None)
    recs = read_particles(directory, name)
    cached = {int(e[0]) for e in (doc.get('crops') or {}).get('index', [])}
    step = max(1, -(-len(recs) // max_points))
    pts = recs[::step]
    order = np.argsort(-recs['blocked_px'], kind='stable')[:top]
    rows = [dict(id=int(i), x0=int(recs['x0'][i]), y0=int(recs['y0'][i]), x1=int(recs['x1'][i]), y1=int(recs['y1'][i]),
                 cx=round(float(recs['cx'][i]), 1), cy=round(float(recs['cy'][i]), 1), area=int(recs['area'][i]),
                 blocked_px=round(float(recs['blocked_px'][i]), 1), peak=round(float(recs['peak'][i]), 1),
                 polarity=int(recs['polarity'][i]), glass=GLASS_NAMES.get(int(recs['glass'][i]), 'unknown'),
                 crop=int(i) in cached) for i in order]
    return dict(count=int(len(recs)), summary=doc.get('summary') or {}, header=doc.get('particles') or {},
                factor=doc.get('factor', RESULT_FACTOR), sample_step=step,
                points=np.stack([np.round(pts['cx']).astype(np.int64), np.round(pts['cy']).astype(np.int64),
                                 pts['glass'].astype(np.int64)], axis=1).tolist() if len(pts) else [],
                top=rows, crops_cached=len(cached), crop_size=(doc.get('crops') or {}).get('size'))


def crop_png(directory: Path, name: str, pid: int):
    """缓存里的缺陷小图 → (PNG 字节, x0, y0, w, h)；没缓存返回 None。"""
    doc = read_result(directory, name)
    for e in (doc.get('crops') or {}).get('index', []):
        if int(e[0]) == int(pid):
            _, x0, y0, w, h, off = (int(v) for v in e)
            with open(Path(directory) / f'{check_name(name)}-crops.bin', 'rb') as f:
                f.seek(off)
                px = np.frombuffer(f.read(w * h), np.uint8).reshape(h, w)
            return png_bytes(px), x0, y0, w, h
    return None


class Detector:
    """后台线程逐块（DETECT_ROWS 行）跑 find_candidates，坐标换成整片坐标。
    每块用本块逐列均值做背景（与板上处理每块的方式相同）；跨块边界的颗粒会被切成两个候选。"""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.lock = threading.Lock()
        self.thread = None
        self.cancel = threading.Event()
        self.state = dict(status='idle')

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self, name, threshold=25, min_area=4, max_area=0, max_per_block=2000):
        name = check_name(name)
        for key, v, lo, hi in (('threshold', threshold, 1, 255), ('min_area', min_area, 1, 1_000_000),
                               ('max_area', max_area, 0, 100_000_000), ('max_per_block', max_per_block, 1, 100_000)):
            if type(v) is not int or not lo <= v <= hi:
                raise ValueError(f'{key} 必须是 {lo}..{hi} 的整数。')
        if max_area and max_area < min_area:
            raise ValueError('max_area 不能小于 min_area。')
        path = self.directory / (name + '.pgm')
        w, h, off = read_header(path)
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                raise ValueError('上一次检测还在运行。')
            self.cancel.clear()
            self.state = dict(status='running', name=name, done_rows=0, height=h, count=0, started=time.time())
            params = dict(threshold=threshold, min_area=min_area, max_area=max_area, max_per_block=max_per_block, block_rows=DETECT_ROWS)
            self.thread = threading.Thread(target=self._run, args=(name, path, w, h, off, params), daemon=True)
            self.thread.start()

    def stop(self):
        self.cancel.set()

    def _run(self, name, path, w, h, off, params):
        cands, truncated_blocks = [], []
        try:
            with open(path, 'rb') as f:
                f.seek(off)
                for y0 in range(0, h, DETECT_ROWS):
                    if self.cancel.is_set():
                        raise InterruptedError('检测已停止。')
                    n = min(DETECT_ROWS, h - y0)
                    img = np.frombuffer(f.read(n * w), np.uint8).reshape(n, w)
                    found, truncated = find_candidates(img, params['threshold'], params['min_area'],
                                                       params['max_area'], params['max_per_block'])
                    if truncated:
                        truncated_blocks.append(y0 // DETECT_ROWS + 1)
                    for c in found:
                        x0, by0, x1, by1 = c['bbox']
                        cands.append(dict(x0=x0, y0=by0 + y0, x1=x1, y1=by1 + y0, area=c['area'],
                                          peak=c['peak'], cx=round(c['cx'], 2), cy=round(c['cy'] + y0, 2)))
                    with self.lock:
                        self.state.update(done_rows=y0 + n, count=len(cands), truncated_blocks=len(truncated_blocks))
            doc = dict(schema='scan-candidates-v1', name=name, width=w, height=h, params=params,
                       note='第一版候选算法（未对真值）；逐块自背景，跨块边界的颗粒会被切开。',
                       truncated_blocks=truncated_blocks, count=len(cands), candidates=cands,
                       at=datetime.now().isoformat(timespec='seconds'))
            out = self.directory / f'{name}-cands.json'
            tmp = out.with_suffix('.json.partial')
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, out)
            with self.lock:
                self.state.update(status='done', count=len(cands), truncated_blocks=len(truncated_blocks))
        except Exception as exc:
            with self.lock:
                self.state.update(status='error' if not isinstance(exc, InterruptedError) else 'stopped', error=str(exc))


def candidates(directory: Path, name: str):
    name = check_name(name)
    path = Path(directory) / f'{name}-cands.json'
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding='utf-8'))
