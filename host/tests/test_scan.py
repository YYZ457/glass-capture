"""整片扫描的离线测试：长图分块落盘、缩略图、原图裁切、分块候选检测，以及中控台 _scan 流程。
不开真实串口、不连板子：板上命令用替身 exchange 回答，send-long 由替身直接把分块交给接收钩子。"""
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'console'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan  # noqa: E402
import transport  # noqa: E402
from test_console import FakeSerial  # noqa: E402

NAME = 'glass-20261205-120000'


def glass(height=5003, width=256, seed=1):
    rng = np.random.default_rng(seed)
    img = rng.integers(100, 140, (height, width), dtype=np.uint8)
    img[1995:2003, 50:56] = 10        # 跨第 1/2 块边界（2000 行）的暗颗粒
    img[3100:3104, 200:204] = 250     # 亮颗粒
    return img


def write_all(directory, img, name=NAME, rows=2000):
    h, w = img.shape
    writer = scan.LongWriter(directory, name, w, h)
    for i, y in enumerate(range(0, h, rows)):
        writer.frame(i + 1, w, min(rows, h - y), img[y:y + rows].tobytes())
    return writer.finish()


class ScanFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_long_image_round_trip_and_overviews(self):
        from PIL import Image
        img = glass()
        path = write_all(self.d, img)
        self.assertEqual(scan.read_header(path)[:2], (256, 5003))
        raw = path.read_bytes()
        self.assertEqual(raw[-256 * 5003:], img.tobytes())
        self.assertFalse(list(self.d.glob('*.partial')))
        mean = np.array(Image.open(self.d / f'{NAME}-ov-mean.png'))
        lo = np.array(Image.open(self.d / f'{NAME}-ov-min.png'))
        hi = np.array(Image.open(self.d / f'{NAME}-ov-max.png'))
        self.assertEqual(mean.shape, (626, 32))                     # 5003 行 → 625 组 + 余 3 行
        ref = np.round(img[:5000].reshape(625, 8, 32, 8).astype(np.float32).mean(axis=(1, 3))).astype(np.uint8)
        self.assertTrue((mean[:625] == ref).all())
        self.assertEqual(lo[1995 // 8, 50 // 8], 10)                # 最暗池化保住了小暗颗粒
        self.assertEqual(hi[3100 // 8, 200 // 8], 250)
        self.assertEqual(scan.overview_png(self.d, NAME, 'min'), (self.d / f'{NAME}-ov-min.png').read_bytes())
        with self.assertRaises(ValueError):
            scan.overview_png(self.d, NAME, 'other')

    def test_block_jump_width_change_and_short_transfer_are_errors(self):
        img = glass()
        w = scan.LongWriter(self.d, NAME, 256, 5003)
        w.frame(1, 256, 2000, img[:2000].tobytes())
        with self.assertRaises(ValueError):
            w.frame(3, 256, 2000, img[2000:4000].tobytes())         # 跳过第 2 块
        w.abort()
        self.assertFalse(list(self.d.iterdir()))                    # 半截文件已删
        w = scan.LongWriter(self.d, NAME, 256, 5003)
        with self.assertRaises(ValueError):
            w.frame(1, 128, 10, bytes(1280))
        w.abort()
        w = scan.LongWriter(self.d, NAME, 256, 5003)
        w.frame(1, 256, 2000, img[:2000].tobytes())
        with self.assertRaises(RuntimeError):
            w.finish()                                              # 只收到 2000 / 5003 行
        w.abort()
        self.assertFalse(list(self.d.iterdir()))

    def test_roi_is_raw_pixels_and_clamped(self):
        from PIL import Image
        img = glass()
        write_all(self.d, img)
        png, x0, y0, w, h = scan.roi(self.d, NAME, 40, 1990, 32, 16)
        self.assertEqual((x0, y0, w, h), (40, 1990, 32, 16))
        self.assertTrue((np.array(Image.open(io.BytesIO(png))) == img[1990:2006, 40:72]).all())
        png, x0, y0, w, h = scan.roi(self.d, NAME, 10 ** 6, 10 ** 9, 128, 64)
        self.assertEqual((x0, y0, w, h), (128, 5003 - 64, 128, 64))
        for bad in ('../x', 'glass-1', 'glass-20261205-12000', 'glass-20261205-120000.pgm/..'):
            with self.assertRaises(ValueError):
                scan.roi(self.d, bad, 0, 0, 16, 16)

    def test_detection_uses_global_coordinates_and_splits_at_block_edge(self):
        img = glass()
        write_all(self.d, img)
        det = scan.Detector(self.d)
        det.start(NAME, threshold=25, min_area=4)
        det.thread.join(20)
        self.assertEqual(det.snapshot()['status'], 'done')
        doc = scan.candidates(self.d, NAME)
        boxes = sorted((c['x0'], c['y0'], c['x1'], c['y1']) for c in doc['candidates'])
        # 暗颗粒跨 2000 行边界被切成两个；亮颗粒在第 2 块里，坐标是整片坐标
        self.assertEqual(boxes, [(50, 1995, 56, 2000), (50, 2000, 56, 2003), (200, 3100, 204, 3104)])
        self.assertEqual(doc['truncated_blocks'], [])
        with self.assertRaises(ValueError):
            det.start(NAME, threshold=0)

    def test_list_scans_reads_meta(self):
        write_all(self.d, glass())
        scan.write_meta(self.d, NAME, dict(width=256, height=5003, line_rate=10000.0))
        items = scan.list_scans(self.d)
        self.assertEqual([(i['name'], i['height'], i['line_rate']) for i in items], [(NAME, 5003, 10000.0)])


class ConsoleScanTests(unittest.TestCase):
    """_scan / _scan_fetch / _scan_discard 的流程，板上命令用替身回答。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = transport.SCAN_DIR
        transport.SCAN_DIR = Path(self.tmp.name) / 'scans'
        self.img = glass(height=4100, width=256)

    def tearDown(self):
        transport.SCAN_DIR = self.saved
        self.tmp.cleanup()

    def make(self, mode='ok', storage='pc', pending=False):
        c = transport.Console(self.tmp.name, FakeSerial)
        c.net = dict(pc_ip='192.168.1.10', board_ip='192.168.1.20', port=8770)
        c.camera = {'params': {'LineRate': {'value': 10000.0}, 'ExposureTime': {'value': 50.0}}}
        c.checks = {'card': {'CameraWidth': 256},       # 版本和选项在「加载程序与驱动」时读过一次，这里直接给
                    'caps': dict(capture='sg3000-capture 1.0 ABI 1', stream='sg3000-stream 0.2 ABI 1', pl='', scan='',
                                 stream_opts=['--save-pgm'], capture_cmds=['send-long'])}
        c.scan_options = dict(seconds=0, storage=storage, replace=False)
        c.job = dict(action='scan', status='running', message='')
        c._ensure_receiver = lambda: None
        sent, state = [], dict(mode=mode, pending=pending, sends=0)
        img = self.img

        def exchange(cmd, timeout=12, allow_cancel=False):
            sent.append(cmd)
            if 'PENDING' in cmd:
                if state['pending']:
                    return 0, f'PENDING /tmp/sg3000-scan/{NAME}.pgm 1049627  256         4100\n'
                return 0, ''
            if 'MEM_AVAIL=' in cmd:
                return 0, 'MEM_AVAIL=3800000\nMOUNTED=0\nFILES=0\n'
            if 'stat -f' in cmd:
                return 0, 'STATFS 4096 786432\n'                 # 3 GiB 空闲
            if '--save-pgm' in cmd:
                path = cmd.split('--save-pgm ')[1].split()[0]
                limit = state['mode'] == 'limit'
                c.stream = {'status': 'ended', 'ended': {k: 0 for k in ('error', 'source_error', 'processing_error', 'output_error', 'stop_error')}}
                c.stream['ended'].update(cancelled=not limit, limit_reached=limit, id_discontinuities='0', queue_full_events='0',
                                         queue_peak=1, elapsed_ms='410')
                return 0, f'^CSAVED_PGM width=256 height=4100 bytes={27 + 256 * 4100} path={path}\n'   # 实板：^C 回显粘在行首
            if 'send-long' in cmd:
                state['sends'] += 1
                if state['mode'] == 'net-fail' and state['sends'] == 1:
                    c._net_live_hook(1, 1, 256, 2000, img[:2000].tobytes())
                    return 1, 'Failed: send-long stopped at chunk 2/3: Connection reset by peer (-104)\n'
                for i, y in enumerate(range(0, 4100, 2000)):
                    c._net_live_hook(i + 1, i + 1, 256, min(2000, 4100 - y), img[y:y + 2000].tobytes())
                return 0, 'Sent long: 256 x 4100, 1049600 bytes in 3 chunks to 192.168.1.10:8770\n'
            if 'SAVED_SD_BYTES' in cmd:
                return 0, f'SAVED_SD_BYTES={27 + 256 * 4100}\n'
            if 'df -k' in cmd:
                return 0, '16777216\n'
            return 0, ''
        c.exchange = exchange
        return c, sent

    def test_scan_to_pc_writes_file_meta_and_frees_board(self):
        c, sent = self.make()
        msg = c._scan()
        self.assertIn('整张原图已传到电脑', msg)
        cmds = '\n'.join(sent)
        self.assertIn('--block-policy strict', cmds)
        self.assertIn('mount -t tmpfs -o size=3144640k,mode=0700 sg3000-scan /tmp/sg3000-scan', cmds)   # 3800000 KiB − 640 MiB
        self.assertIn(f'--max-bytes {3 * 1024 ** 3 - 256 * 1024 ** 2} ', cmds)    # 留 256 MiB 给检测结果文件
        self.assertIn('--processor stats', cmds)                                       # 整张传电脑：录的时候不检测
        self.assertIn('--seconds 0 ', cmds)
        self.assertRegex(cmds, r"send-long '/tmp/sg3000-scan/glass-\d{8}-\d{6}\.pgm' --to 192\.168\.1\.10:8770 --rows 2000")
        self.assertRegex(sent[-1], r"rm -f /tmp/sg3000-scan/glass-\d{8}-\d{6}\.pgm ")      # 传完才删板上文件
        name = c.scan['name']
        path = transport.SCAN_DIR / (name + '.pgm')
        self.assertEqual(path.read_bytes()[-256 * 4100:], self.img.tobytes())
        meta = json.loads((transport.SCAN_DIR / (name + '.json')).read_text(encoding='utf-8'))
        self.assertEqual((meta['width'], meta['height'], meta['line_rate'], meta['exposure']), (256, 4100, 10000.0, 50.0))
        self.assertEqual(c.scan['phase'], 'done')
        self.assertIsNone(c.scan_rx)
        self.assertIsNone(c.state()['scan']['board_path'])

    def test_network_failure_keeps_board_file_and_refetch_completes(self):
        c, sent = self.make(mode='net-fail')
        with self.assertRaises(RuntimeError):
            c._scan()
        self.assertEqual(c.scan['phase'], 'pending')
        self.assertTrue(c.scan['board_path'].startswith('/tmp/sg3000-scan/glass-'))
        self.assertFalse(any(f"rm -f /tmp/sg3000-scan/{c.scan['name']}.pgm" in s for s in sent))   # 板上原图没删
        self.assertFalse(list(transport.SCAN_DIR.glob('*.partial')))         # 电脑上的半截文件删了
        self.assertIsNone(c.scan_rx)
        msg = c._scan_fetch()
        self.assertIn('整张原图已传到电脑', msg)
        self.assertEqual(c.scan['phase'], 'done')

    def test_leftover_board_scan_blocks_new_recording(self):
        c, sent = self.make(pending=True)
        with self.assertRaises(RuntimeError) as ctx:
            c._scan()
        self.assertIn('上一片', str(ctx.exception))
        self.assertFalse(any('--save-pgm' in s for s in sent))
        self.assertEqual((c.scan['phase'], c.scan['name'], c.scan['height']), ('pending', NAME, 4100))
        self.assertIn('已删掉', c._scan_discard())
        self.assertIn(f"rm -f /tmp/sg3000-scan/{NAME}.pgm /tmp/sg3000-scan/{NAME}-particles.bin", sent[-1])

    def test_replace_deletes_previous_board_scan_then_records(self):
        c, sent = self.make(pending=True)
        c.scan_options['replace'] = True               # 页面上确认过「删掉上一片」
        c._scan()
        i = next(k for k, s in enumerate(sent) if f'rm -f /tmp/sg3000-scan/{NAME}.pgm' in s)
        j = next(k for k, s in enumerate(sent) if '--save-pgm' in s)
        self.assertLess(i, j)

    def test_limit_reached_is_reported(self):
        c, sent = self.make(mode='limit')
        msg = c._scan()
        self.assertIn('录满内存上限', msg)
        self.assertTrue(c.scan['limit_reached'])

    def test_scan_to_sd_copies_syncs_unmounts(self):
        c, sent = self.make(storage='sd')
        msg = c._scan()
        cmds = '\n'.join(sent)
        self.assertIn('mount -t vfat /dev/mmcblk0p1', cmds)
        self.assertIn('sync; umount /mnt/sg3000-console', cmds)
        self.assertNotIn('send-long', cmds)
        self.assertIn('已存 SD 卡', msg)

    def test_start_validation(self):
        c = transport.Console(self.tmp.name, FakeSerial)
        c.connected = c.shell_ready = c.identity_ok = True
        with self.assertRaises(ValueError):
            c.start('scan', {'storage': 'usb'})
        with self.assertRaises(ValueError):
            c.start('scan', {'storage': 'pc'})          # 没配网口
        with self.assertRaises(ValueError):
            c.start('scan_fetch')                       # 板上没有待传文件
        self.assertFalse(c.busy)


if __name__ == '__main__':
    unittest.main()
