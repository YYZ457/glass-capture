"""整片扫描：电脑端的长图落盘、缩略图、原始像素裁切与分块候选检测。

一片玻璃 = 一张很长的 Mono8 PGM（16384 × 几万~几十万行，GB 级）。原则：
  * 不整张读进内存：接收时一块一块写盘；看图时按行 seek 读；检测按块做。
  * 不静默丢数据：块号不连续、宽度不一致、总行数不对都直接报错并删掉半截文件。
  * 缩略图同时保存平均 / 最暗 / 最亮三种 8×8 池化：平均看整体，最暗 / 最亮让小颗粒
    在缩小 64 倍后仍然看得见（平均池化会把 6 px 的颗粒冲淡到几乎看不出）。

文件布局（SCAN_DIR = 采集目录/scans）：
  glass-YYYYmmdd-HHMMSS.pgm          原图（头 "P5\\n<w> <h>\\n255\\n"）
  glass-...-ov-mean.png / -ov-min.png / -ov-max.png   8×8 池化缩略图
  glass-....json                     元数据（宽高、行频、录制统计）
  glass-...-cands.json               候选检测结果（参数、候选、每块是否截断）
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
NAME = re.compile(r'glass-\d{8}-\d{6}(?:-\d+)?\Z')
OVERVIEW_KINDS = ('mean', 'min', 'max')
DETECT_ROWS = 2000           # 和板上默认块高一致：逐块用本块逐列均值做背景
MAX_ROI_W, MAX_ROI_H = 4096, 2048


def new_name(directory: Path) -> str:
    base = 'glass-' + datetime.now().strftime('%Y%m%d-%H%M%S')
    name, k = base, 1
    while (directory / (name + '.pgm')).exists() or (directory / (name + '.pgm.partial')).exists():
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


def list_scans(directory: Path):
    out = []
    if not Path(directory).is_dir():
        return out
    for p in sorted(Path(directory).glob('glass-*.pgm'), key=lambda x: x.stat().st_mtime, reverse=True):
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
        cands = p.with_name(name + '-cands.json')
        out.append(dict(name=name, bytes=p.stat().st_size, time=datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec='seconds'),
                        width=meta.get('width'), height=meta.get('height'), line_rate=meta.get('line_rate'),
                        has_candidates=cands.exists(), has_calib=p.with_name(name + '-calib.json').exists()))
    return out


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
    name = check_name(name)
    if kind not in OVERVIEW_KINDS:
        raise ValueError('缩略图类型只能是 mean / min / max。')
    ensure_overviews(directory, name)
    return (Path(directory) / f'{name}-ov-{kind}.png').read_bytes()


def roi(directory: Path, name: str, x0: int, y0: int, width: int, height: int):
    """读原图一块（不缩放），返回 (PNG 字节, 实际 x0, y0, w, h)。"""
    from PIL import Image
    name = check_name(name)
    path = Path(directory) / (name + '.pgm')
    w, h, off = read_header(path)
    width = max(16, min(MAX_ROI_W, int(width), w))
    height = max(16, min(MAX_ROI_H, int(height), h))
    x0 = max(0, min(int(x0), w - width))
    y0 = max(0, min(int(y0), h - height))
    out = np.empty((height, width), np.uint8)
    with open(path, 'rb') as f:
        for i in range(height):
            f.seek(off + (y0 + i) * w + x0)
            out[i] = np.frombuffer(f.read(width), np.uint8)
    buf = io.BytesIO()
    Image.fromarray(out, 'L').save(buf, format='PNG', compress_level=1)
    return buf.getvalue(), x0, y0, width, height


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
