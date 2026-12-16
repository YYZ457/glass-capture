"""板上"边录边检 → 结果文件"（sg_scanres）和"扫描结果请求接口"（sg_scanserve，sg3000-scan）在电脑上的测试。
用 Vitis HLS 自带的 MinGW gcc 编（PL 用 board/tests/fake_fpga.c 代替），没有就跳过。
  * 结果文件里的颗粒数 = 整段一次连颗粒的颗粒数（块边界、流结束都不丢）；
  * 每颗的 板内 / 靠边 / 板外 = 电脑参考版 glass_roi（整片收尾 finalize + classify）；
  * 预览 / 任意区域 / 缺陷小图的像素 = numpy 直接算的；文件格式按 docs/interfaces/I8_board_results.md 解析。"""
import json
import os
import shutil
import struct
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
NAME = 'glass-20261216-101500'
HEADER = struct.Struct('<8sIIQIIIiQI12x')         # 64 字节文件头（I8）
RECORD = struct.Struct('<4I2fI3f2BHI')            # 48 字节一颗
assert HEADER.size == 64 and RECORD.size == 48
FIELDS = ('x0', 'x1', 'y0', 'y1', 'cx', 'cy', 'area', 'peak', 'blocked_px', 'background', 'polarity', 'glass', 'flags', 'block')


def read_particles(data):
    magic, hb, rb, count, width, bin_, flags, near, rows, blocks = HEADER.unpack_from(data)
    assert magic == b'SGPART01' and hb == 64 and rb == 48
    assert len(data) == 64 + 48 * count
    recs = [dict(zip(FIELDS, RECORD.unpack_from(data, 64 + 48 * i))) for i in range(count)]
    return dict(count=count, width=width, bin=bin_, flags=flags, near=near, rows=rows, blocks=blocks), recs


@pytest.fixture(scope='module')
def exes(tmp_path_factory):
    if not GCC.exists():
        pytest.skip('没有 x86 gcc')
    out = tmp_path_factory.mktemp('scanc')
    env = dict(os.environ, PATH=str(GCC.parent) + os.pathsep + os.environ.get('PATH', ''))
    p, t = REPO / 'board' / 'processing', REPO / 'board' / 'transport'
    flags = ['-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-D__USE_MINGW_ANSI_STDIO=1',
             '-I', str(REPO / 'include'), '-I', str(p), '-I', str(t), '-I', str(REPO / 'board' / 'capture')]
    res = out / 'scanres_pc.exe'
    subprocess.run([str(GCC), *flags, str(REPO / 'board' / 'tests' / 'scanres_pc.c'), str(REPO / 'board' / 'tests' / 'fake_fpga.c'),
                    *(str(p / f) for f in ('sg_plproc.c', 'sg_linedet.c', 'sg_particles.c', 'sg_view.c', 'sg_stats.c',
                                           'sg_glass.c', 'sg_scanres.c')), '-lm', '-o', str(res)], check=True, env=env)
    srv = out / 'sg3000-scan.exe'
    subprocess.run([str(GCC), *flags, str(REPO / 'board' / 'apps' / 'sg_scan_main.c'), str(t / 'sg_scanserve.c'),
                    str(p / 'sg_scanres.c'), str(p / 'sg_glass.c'), '-lm', '-o', str(srv)], check=True, env=env)
    return res, srv, env


@pytest.fixture(scope='module')
def scan_dir(exes, tmp_path_factory):
    """板上扫描目录的样子：玻璃在 1200..15200 列（玻璃外更亮），玻璃内、贴边、玻璃外都有暗点；
    PGM 头和 sg3000-stream --save-pgm 写的一样（定长 27 字节、数字前补空格）。"""
    res, _, env = exes
    rng = np.random.default_rng(7)
    rows = 3000
    im = rng.normal(150, 3, (rows, W))
    im[:, :1200] += 50
    im[:, 15200:] += 50
    spots = [(rng.integers(0, rows - 6), rng.integers(1400, 15000)) for _ in range(50)]
    spots += [(500, 1250), (900, 15150), (1500, 300), (2100, 16000), (2995, 8000)]   # 靠边、板外、最后几行（收尾）
    for y, x in spots:
        im[y:y + 5, x:x + 5] -= 80
    im = np.clip(im, 0, 255).astype(np.uint8)
    d = tmp_path_factory.mktemp('board-scan')
    plain = d / 'plain.pgm'
    plain.write_bytes(b'P5\n%d %d\n255\n' % (W, rows) + im.tobytes())
    (d / (NAME + '.pgm')).write_bytes(b'P5\n%6u %12u\n255\n' % (W, rows) + im.tobytes())
    r = subprocess.run([str(res), str(plain), '3', '600', str(d / NAME)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    plain.unlink()
    return d, im, r.stdout


def test_results_file_keeps_every_particle_and_tags_glass(scan_dir):
    d, im, out = scan_dir
    line = next(l for l in out.splitlines() if l.startswith('SCANRES '))
    kv = dict(x.split('=') for x in line.split()[1:])
    assert kv['particles'] == kv['whole'] and int(kv['particles']) >= 55 and kv['final'] == '1'
    assert int(kv['tail']) >= 1                                   # 最后几行的那颗是收尾时才结束的
    head, recs = read_particles((d / f'{NAME}-particles.bin').read_bytes())
    assert head['count'] == int(kv['particles']) and head['width'] == W and head['bin'] == 3 and head['rows'] == 3000
    assert head['flags'] == 2 | 4 and head['near'] == 200 and head['blocks'] == 5
    summary = json.loads((d / f'{NAME}-summary.json').read_text(encoding='utf-8'))
    assert summary['particles'] == head['count'] and summary['test'] is True and summary['glass_final'] is True
    assert summary['inside'] + summary['near_edge'] + summary['outside'] == head['count']
    assert summary['dark'] == head['count'] and summary['tail_particles'] == int(kv['tail'])
    # 板内 / 靠边 / 板外：和电脑参考版（按同样的块流式算 → 整片收尾 → 按质心所在块分类）逐颗相同
    stream, _, _, _ = glass_roi.scan_pgm(str(d / (NAME + '.pgm')), block_rows=600, step=8)
    final = glass_roi.finalize(stream, W)
    assert [g[:4] for g in summary['glass']] == [[b['row0'], b['row1'], b['roi_x0'], b['roi_x1']] for b in final]
    for rec in recs:
        block = [b for b in final if b['row0'] <= rec['cy']][-1] if rec['cy'] >= final[0]['row0'] else final[0]
        assert rec['glass'] == glass_roi.classify(block, rec['cx'], 200), rec
        assert rec['polarity'] == 1 and rec['x0'] <= rec['cx'] < rec['x1'] and rec['y0'] <= rec['cy'] < rec['y1']
    tags = {(r['y0'] // 100 * 100, r['x0'] // 50 * 50): r['glass'] for r in recs}
    kinds = {r['glass'] for r in recs}
    assert kinds == {0, 1, 2}, tags                                # 三类都出现
    assert sum(r['flags'] & 1 for r in recs) == int(kv['tail'])


def request(exes, d, target, method='GET'):
    _, srv, env = exes
    r = subprocess.run([str(srv), 'request', '--dir', str(d), f'{method} {target} HTTP/1.0'], capture_output=True, env=env)
    head, _, body = r.stdout.partition(b'\r\n\r\n')
    lines = head.decode('ascii').split('\r\n')
    code = int(lines[0].split()[1])
    headers = dict(l.split(': ', 1) for l in lines[1:])
    assert int(headers['Content-Length']) == len(body)
    return code, headers, body


def read_pgm(body):
    parts = body.split(b'\n', 3)
    w, h = map(int, parts[1].split())
    return np.frombuffer(parts[3], np.uint8).reshape(h, w)


def read_bmp(body):
    assert body[:2] == b'BM'
    off, w, h = struct.unpack_from('<I', body, 10)[0], *struct.unpack_from('<ii', body, 18)
    assert h < 0 and struct.unpack_from('<H', body, 28)[0] == 8      # 8 位、自上而下
    h, stride = -h, (w + 3) & ~3
    return np.frombuffer(body[off:off + stride * h], np.uint8).reshape(h, stride)[:, :w]


def crop_box(cx, cy, size, w, h):
    cw, ch = min(size, w), min(size, h)
    x0 = min(max(np.floor(cx + 0.5) - cw // 2, 0), w - cw)
    y0 = min(max(np.floor(cy + 0.5) - ch // 2, 0), h - ch)
    return int(x0), int(y0), cw, ch


def test_scan_list_and_summary(exes, scan_dir):
    d, im, _ = scan_dir
    code, _, body = request(exes, d, '/api/v1/ping')
    assert code == 200 and json.loads(body)['api'] == 1
    code, h, body = request(exes, d, '/api/v1/scans')
    scans = json.loads(body)['scans']
    assert code == 200 and h['Content-Type'] == 'application/json'
    assert scans == [dict(name=NAME, width=W, height=3000, bytes=27 + W * 3000, particles=scans[0]['particles'], summary=True)]
    code, _, body = request(exes, d, f'/api/v1/scans/{NAME}/summary')
    assert code == 200 and json.loads(body)['particles'] == scans[0]['particles']
    code, _, body = request(exes, d, f'/api/v1/scans/{NAME}/particles')
    assert code == 200 and body == (d / f'{NAME}-particles.bin').read_bytes()


def test_preview_is_16x_pooling(exes, scan_dir):
    d, im, _ = scan_dir
    oh = -(-im.shape[0] // 16)
    pad = np.full((oh * 16, W), -1, np.int32)
    pad[:im.shape[0]] = im
    tiles = pad.reshape(oh, 16, W // 16, 16).transpose(0, 2, 1, 3).reshape(oh, W // 16, 256)
    valid = tiles >= 0
    cnt = valid.sum(axis=2)
    want = dict(min=np.where(valid, tiles, 999).min(axis=2), max=tiles.max(axis=2),
                mean=(np.where(valid, tiles, 0).sum(axis=2) + cnt // 2) // cnt)
    for kind in ('min', 'mean', 'max'):
        code, h, body = request(exes, d, f'/api/v1/scans/{NAME}/preview?kind={kind}&factor=16')
        assert code == 200 and h['Content-Type'] == 'image/x-portable-graymap'
        assert np.array_equal(read_pgm(body), want[kind].astype(np.uint8)), kind
    code, h, body = request(exes, d, f'/api/v1/scans/{NAME}/preview?kind=min&fmt=bmp')
    assert code == 200 and h['Content-Type'] == 'image/bmp' and np.array_equal(read_bmp(body), want['min'])


def test_roi_raw_and_pooled(exes, scan_dir):
    d, im, _ = scan_dir
    code, _, body = request(exes, d, f'/api/v1/scans/{NAME}/roi?x=1000&y=100&w=300&h=50')
    assert code == 200 and np.array_equal(read_pgm(body), im[100:150, 1000:1300])
    code, _, body = request(exes, d, f'/api/v1/scans/{NAME}/roi?x=16300&y=2990&w=200&h=64')   # 超出图的部分裁掉
    assert code == 200 and np.array_equal(read_pgm(body), im[2990:3000, 16300:16384])
    code, _, body = request(exes, d, f'/api/v1/scans/{NAME}/roi?x=0&y=0&w=1000&h=40&step=4&kind=max')
    assert code == 200 and np.array_equal(read_pgm(body), im[:40, :1000].reshape(10, 4, 250, 4).max(axis=(1, 3)))
    code, _, body = request(exes, d, f'/api/v1/scans/{NAME}/roi?x=8&y=8&w=64&h=32&fmt=bmp')
    assert code == 200 and np.array_equal(read_bmp(body), im[8:40, 8:72])


def test_crops_around_particles(exes, scan_dir):
    d, im, _ = scan_dir
    _, recs = read_particles((d / f'{NAME}-particles.bin').read_bytes())
    ids = [0, 5, len(recs) - 1]
    code, h, body = request(exes, d, f'/api/v1/scans/{NAME}/crops?ids={",".join(map(str, ids))}&size=64')
    assert code == 200 and h['Content-Type'] == 'application/octet-stream'
    assert body[:8] == b'SGCROP01' and struct.unpack_from('<I', body, 8)[0] == len(ids)
    off = 16
    for i in ids:
        pid, x0, y0, cw, ch = struct.unpack_from('<5I', body, off)
        off += 20
        assert pid == i and (x0, y0, cw, ch) == crop_box(recs[i]['cx'], recs[i]['cy'], 64, W, 3000)
        px = np.frombuffer(body[off:off + cw * ch], np.uint8).reshape(ch, cw)
        off += cw * ch
        assert np.array_equal(px, im[y0:y0 + ch, x0:x0 + cw])
        assert recs[i]['x0'] >= x0 and recs[i]['x1'] <= x0 + cw     # 小颗粒整颗都在小图里
    assert off == len(body)
    code, h, body = request(exes, d, f'/api/v1/scans/{NAME}/crop?id=3&size=32')
    x0, y0, cw, ch = crop_box(recs[3]['cx'], recs[3]['cy'], 32, W, 3000)
    assert code == 200 and h['Content-Type'] == 'image/bmp' and np.array_equal(read_bmp(body), im[y0:y0 + ch, x0:x0 + cw])


def test_errors_are_explicit(exes, scan_dir):
    d, _, _ = scan_dir
    n = len(read_particles((d / f'{NAME}-particles.bin').read_bytes())[1])
    assert request(exes, d, '/api/v1/scans/../etc/summary')[0] == 400
    assert request(exes, d, '/api/v1/scans/glass-20990101-000000/roi?x=0&y=0')[0] == 404
    assert request(exes, d, f'/api/v1/scans/{NAME}/crops?ids=0,{n}')[0] == 404
    assert request(exes, d, f'/api/v1/scans/{NAME}/roi?x={W}&y=0')[0] == 400
    assert request(exes, d, f'/api/v1/scans/{NAME}/roi?x=0&y=0&w=4&h=4&step=8')[0] == 400
    assert request(exes, d, f'/api/v1/scans/{NAME}/preview?kind=avg')[0] == 400
    assert request(exes, d, '/api/v1/ping', method='POST')[0] == 405
    assert request(exes, d, '/nothing')[0] == 404


def test_unfinished_scan_is_not_listed(exes, scan_dir, tmp_path):
    """录到一半（.pgm.tmp）或头和文件长度对不上的图不出现在列表里，也不能请求。"""
    d, _, _ = scan_dir
    shutil.copy(d / (NAME + '.pgm'), tmp_path / 'glass-20261216-101501.pgm.tmp')
    (tmp_path / 'glass-20261216-101502.pgm').write_bytes(b'P5\n16384 10\n255\n' + bytes(100))
    code, _, body = request(exes, tmp_path, '/api/v1/scans')
    assert code == 200 and json.loads(body)['scans'] == []
    assert request(exes, tmp_path, '/api/v1/scans/glass-20261216-101502/preview')[0] == 404


# ---------------------------------------------------------------- 中控台 ↔ 板上接口（端到端）
# 板上的 HTTP 只是一层壳：这里用一个本机小服务器把每个 GET 原样交给 sg3000-scan request（同一份 C 处理逻辑），
# 中控台的取结果 / 看原图 / 框选存原图就和真板子一样走 HTTP。

@pytest.fixture()
def board_http(exes, scan_dir):
    import http.server
    import threading
    _, srv, env = exes
    d = scan_dir[0]

    class Shim(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            r = subprocess.run([str(srv), 'request', '--dir', str(d), f'GET {self.path} HTTP/1.0'], capture_output=True, env=env)
            self.wfile.write(r.stdout)

        def log_message(self, *a):
            pass

    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Shim)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    yield httpd.server_port
    httpd.shutdown()
    httpd.server_close()


def test_console_fetches_results_views_and_saves_region(exes, scan_dir, board_http, tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / 'host' / 'console'))
    import transport
    import scan as scanlib
    from PIL import Image
    import io
    d, im, _ = scan_dir
    monkeypatch.setattr(transport, 'SCAN_PORT', board_http)
    monkeypatch.setattr(transport, 'SCAN_DIR', tmp_path)
    c = transport.Console(tmp_path / 'runtime')
    c.net = dict(pc_ip='127.0.0.1', board_ip='127.0.0.1', port=8770)
    c.job = {}
    c.scan = dict(name=NAME, board_path=f'/tmp/sg3000-scan/{NAME}.pgm', width=W, height=3000, bytes=W * 3000,
                  has_results=True, phase='pending', line_rate=10000.0)
    c.cancel.set()                                   # 取到一半点「中断传输」：真的停下，什么都不落盘，可以再取
    with pytest.raises(InterruptedError):
        c._scan_results()
    assert c.scan['phase'] == 'pending' and not list(tmp_path.glob('glass-*'))
    c.cancel.clear()
    msg = c._scan_results()
    assert not any(isinstance(v, list) for v in c.scan['results'].values())     # 轮询状态里不带每块明细
    assert c.scan['phase'] == 'done' and c.scan['results_saved'] and '板内' in msg
    # 存到电脑的：颗粒表和板上逐字节相同；预览 = 16×16 池化；小图 = 原图那一块
    assert (tmp_path / f'{NAME}-particles.bin').read_bytes() == (d / f'{NAME}-particles.bin').read_bytes()
    pmin = np.array(Image.open(tmp_path / f'{NAME}-p16-min.png'))
    assert pmin.shape == (188, 1024) and pmin[0, 0] == im[:16, :16].min()
    view = scanlib.particles_view(tmp_path, NAME)
    recs = scanlib.read_particles(tmp_path, NAME)
    assert view['count'] == len(recs) and view['summary']['particles'] == len(recs)
    assert view['crops_cached'] == len(recs) and all(r['crop'] for r in view['top'])
    big = view['top'][0]
    assert big['blocked_px'] == max(r['blocked_px'] for r in view['top'])
    png, x0, y0, w, h = scanlib.crop_png(tmp_path, NAME, big['id'])
    assert np.array_equal(np.array(Image.open(io.BytesIO(png))), im[y0:y0 + h, x0:x0 + w]) and (w, h) == (64, 64)
    lst = scanlib.list_scans(tmp_path)
    assert lst[0]['name'] == NAME and lst[0]['has_result'] and not lst[0]['has_pgm'] and lst[0]['factor'] == 16
    assert lst[0]['counts']['inside'] == view['summary']['inside']
    # 页面看原图：电脑上没有原图，向板上要那一块
    roi = np.array(Image.open(io.BytesIO(c.board_roi_png(NAME, 2000, 500, 300, 100))))
    assert np.array_equal(roi, im[500:600, 2000:2300])
    pooled = np.array(Image.open(io.BytesIO(c.board_roi_png(NAME, 0, 0, 1024, 64, 8, 'min'))))
    assert np.array_equal(pooled, im[:64, :1024].reshape(8, 8, 128, 8).min(axis=(1, 3)))
    one = np.array(Image.open(io.BytesIO(c.board_crop_png(NAME, 1, 32))))
    assert one.shape == (32, 32)
    # 框选区域存原图：整行宽时分两条请求（每条 ≤ 32 MB），拼起来和原图一样
    c.region_options = dict(x0=0, y0=100, w=W, h=2900)
    c._scan_region()
    out = tmp_path / f'{NAME}-x0-y100-{W}x2900.pgm'
    assert scanlib.read_header(out)[:2] == (W, 2900)
    assert np.array_equal(np.fromfile(out, np.uint8, offset=scanlib.read_header(out)[2]).reshape(2900, W), im[100:3000])
