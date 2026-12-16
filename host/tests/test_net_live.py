"""网口实时看图（只放内存）与实时对焦异常收尾的离线测试。不开真实串口和真实板子。"""
import io
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'console'))
sys.path.insert(0, str(ROOT / 'receiver'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rx_tcp  # noqa: E402
import transport  # noqa: E402
from test_console import FakeSerial  # noqa: E402


def frame_message(seq, block_id, width, height, pixels):
    payload = struct.pack('<II', width, height) + pixels
    header = rx_tcp.HEADER.pack(rx_tcp.MAGIC, rx_tcp.VERSION, rx_tcp.TYPE_FRAME, seq, block_id,
                                len(payload), zlib.crc32(payload), 0)
    return header + payload


class DropRestoreSerial(FakeSerial):
    """恢复 CameraHeight 那条命令发出去时串口"掉线"。"""
    def write(self, data):
        if b'CameraHeight 2000' in self.pending + data:   # 命令按 32 字节分片写，拼起来再判断
            raise OSError('serial port vanished')
        return super().write(data)


class FakeReceiver:
    running = True


class ReceiverHookTests(unittest.TestCase):
    def test_hooked_frames_stay_in_memory_and_others_are_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = rx_tcp.Layout.under(tmp)
            got, accept = [], [True]

            def hook(seq, block_id, w, h, pixels):
                got.append((seq, block_id, w, h, bytes(pixels)))
                return accept[0]

            rx = rx_tcp.Receiver(layout, lambda *a: None, frame_hook=hook)
            rx.server = socket.create_server(('127.0.0.1', 0))
            rx.server.settimeout(0.2)
            port = rx.server.getsockname()[1]
            rx.thread = threading.Thread(target=rx._loop, daemon=True)
            rx.thread.start()
            try:
                with socket.create_connection(('127.0.0.1', port)) as s:
                    s.sendall(frame_message(1, 7, 4, 2, bytes(range(8))))
                deadline = time.monotonic() + 2
                while not got and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(got[0][:4], (1, 7, 4, 2))
                self.assertEqual(list(layout.frames.glob('*.pgm')), [])      # 没落盘

                accept[0] = False                                             # 不在实时：照常落盘
                with socket.create_connection(('127.0.0.1', port)) as s:
                    s.sendall(frame_message(1, 8, 4, 2, bytes(8)))
                deadline = time.monotonic() + 2
                while not list(layout.frames.glob('*.pgm')) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(len(list(layout.frames.glob('*.pgm'))), 1)
            finally:
                rx.stop()


class ConsoleNetLiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.saved_captures = transport.CAPTURES
        transport.CAPTURES = Path(self.temp.name) / 'captures'

        self.consoles = []

    def tearDown(self):
        for c in self.consoles:
            deadline = time.monotonic() + 3
            while c.busy and time.monotonic() < deadline:
                time.sleep(.02)
            if c.connected and not c.busy:
                c.disconnect()
            if c.reader:
                c.reader.join(1)
        transport.CAPTURES = self.saved_captures
        self.temp.cleanup()

    def make(self, serial_class=FakeSerial):
        c = transport.Console(self.temp.name, serial_class)
        self.consoles.append(c)
        return c

    def test_hook_only_accepts_during_live_and_images_render(self):
        from PIL import Image
        c = self.make()
        w, h = 16384, 200
        pixels = bytes((x // 2) % 2 * 200 for x in range(w)) * h      # 2 px 一周期的线对
        self.assertFalse(c._net_live_hook(1, 5, w, h, pixels))         # 没在实时：交给落盘
        c.net_live_accept = True
        self.assertTrue(c._net_live_hook(2, 6, w, h, pixels))
        self.assertEqual(c.state()['net_live']['block_id'], 6)
        self.assertNotIn('_times', c.state()['net_live'])

        ov = Image.open(io.BytesIO(c.net_live_image('overview')))
        self.assertEqual(ov.size, (2048, 200))
        roi = Image.open(io.BytesIO(c.net_live_image('roi', 100, 64)))
        self.assertEqual(roi.size, (64, 200))
        self.assertEqual(list(roi.getdata())[:4], [0, 0, 200, 200])      # 原始分辨率，没有平均
        roi_edge = Image.open(io.BytesIO(c.net_live_image('roi', 999999, 512)))
        self.assertEqual(roi_edge.size, (512, 200))                      # 越界自动夹到最右
        with self.assertRaises(ValueError):
            c.net_live_image('bad')

        path = Path(c.net_live_save())
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_size, len(b'P5\n16384 200\n255\n') + w * h)

    def test_live_with_network_adds_tcp_and_frame_interval(self):
        c = self.make()
        c.connect('COM99'); c.wake()
        deadline = time.monotonic() + 1
        while not c.shell_ready and time.monotonic() < deadline:
            time.sleep(.01)
        c.start('probe')
        while c.busy:
            time.sleep(.01)
        c.net = dict(pc_ip='192.168.1.10', board_ip='192.168.1.20', port=8770)
        c.receiver = FakeReceiver()
        c.camera = {'params': {'LineRate': {'value': 10000.0}}}
        c.start('live', {'count': 2})
        deadline = time.monotonic() + 4
        while c.busy and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(c.job['status'], 'success')
        cmds = '\n'.join(c.port.commands)
        self.assertIn('--tcp 192.168.1.10:8770 --tcp-frame-every 10', cmds)   # 10 kHz / 200 行 = 50 块/秒 → 5 张/秒
        self.assertFalse(c.net_live_accept)
        self.assertFalse(c.net_live['active'])

    def test_live_without_network_has_no_tcp(self):
        c = self.make()
        self.assertEqual(c._net_live_every(), 0)

    def test_restore_failure_still_clears_running(self):
        c = self.make(DropRestoreSerial)
        c.connect('COM99'); c.wake()
        deadline = time.monotonic() + 1
        while not c.shell_ready and time.monotonic() < deadline:
            time.sleep(.01)
        c.start('probe')
        while c.busy:
            time.sleep(.01)
        c.start('live', {'count': 2})
        deadline = time.monotonic() + 4
        while c.busy and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(c.busy)
        self.assertFalse(c.live.get('running'))
        texts = [e['text'] for e in c.events]
        self.assertTrue(any('没能恢复 CameraHeight=2000' in t for t in texts))


if __name__ == '__main__':
    unittest.main()


class WrapCheckTests(unittest.TestCase):
    """_wrap_check 的判定：用替身代替串口交互，只测解析和通过 / 不通过的判断。"""

    def make(self, wrapped_mismatch, pattern=3, with_wrap=True):
        c = transport.Console(tempfile.mkdtemp(), FakeSerial)
        c.camera = {'params': {'LineRate': {'value': 10000.0}, 'TestPattern': {'raw': pattern}}}
        c.checks['caps'] = dict(stream='sg3000-stream 0.2 ABI 1', stream_opts=['--wrap-check'])   # 加载程序时读过一次
        lines = ['WRAPCHECK kind=baseline block=2 prev=1 bytes=3276800 mismatched=0 mad=0.0000 src=0x00320000']
        if with_wrap:
            lines += [f'WRAPCHECK kind=wrapped block=1311 prev=1310 bytes=3276800 mismatched={wrapped_mismatch} mad=0.0000 src=0xffdc0000',
                      'WRAPCHECK kind=after block=1312 prev=1311 bytes=3276800 mismatched=0 mad=0.0000 src=0x000e0000']
        lines.append('SGJSON {"event":"ended","error":0,"addr_wraps":"1"}')
        sent = []

        def exchange(cmd, timeout=12, allow_cancel=False):
            sent.append(cmd)
            if '--help' in cmd:
                return 0, '--wrap-check\n'
            if 'CameraHeight 200' in cmd:
                return 0, 'CardSet CameraHeight 0x1020300c: 2000 -> 200, readback 200\n'
            if '--wrap-check' in cmd:
                return 0, '\r\n'.join(lines)
            return 0, 'CardSet CameraHeight 0x1020300c: 200 -> 2000, readback 2000\n'
        c.exchange = exchange
        return c, sent

    def test_pass_when_wrapped_block_matches(self):
        c, sent = self.make(0)
        msg = c._wrap_check()
        self.assertIn('通过', msg)
        self.assertIn('addr_wraps=1', msg)
        self.assertTrue(any('--max-blocks 1330' in s and '--wrap-check' in s for s in sent))
        self.assertTrue(any('CameraHeight 2000' in s for s in sent))          # 恢复块高

    def test_fail_when_wrapped_block_differs(self):
        c, _ = self.make(917504)
        with self.assertRaisesRegex(RuntimeError, '不通过'):
            c._wrap_check()

    def test_fail_when_boundary_not_reached(self):
        c, _ = self.make(0, with_wrap=False)
        with self.assertRaisesRegex(RuntimeError, '没有采到跨 4 GiB'):
            c._wrap_check()


class NetworkSetupTests(unittest.TestCase):
    def test_blank_board_ip_after_reboot_is_auto_assigned(self):
        c = transport.Console(tempfile.mkdtemp(), FakeSerial)
        c.receiver = FakeReceiver()
        c.net_options = c._check_net_options({'pc_ip': '192.168.1.10', 'board_ip': ''})
        state = {'ip': None}
        sent = []

        def exchange(cmd, timeout=12, allow_cancel=False):
            sent.append(cmd)
            if cmd.endswith(' version'):
                return 0, transport.APP_VERSION + '\n'
            if 'ip addr add' in cmd:
                state['ip'] = cmd.split('ip addr add ')[1].split('/')[0]
                return 0, ''
            if 'addr show dev eth0' in cmd:
                return 0, f"inet {state['ip']}/24 scope global eth0\n" if state['ip'] else ''
            if ' send ' in cmd:
                return 1, 'Failed: Network is unreachable (-101)\n'
            return 0, ''
        c.exchange = exchange
        with self.assertRaisesRegex(RuntimeError, '没有路由'):
            c._network()
        self.assertEqual(state['ip'], '192.168.1.20')
        self.assertTrue(any('自动设为 192.168.1.20' in e['text'] for e in c.events))


class SetsidWrapTests(unittest.TestCase):
    def test_commands_wrapped_after_probe_and_quotes_survive(self):
        import shutil
        import subprocess
        BS = chr(92)
        c = transport.Console(tempfile.mkdtemp(), FakeSerial)
        c.use_setsid = True
        captured = {}

        def fake_write(data):
            captured['wire'] = data.decode('ascii')
            raise OSError('stop here')          # 只看拼出来的命令行，不真的等回复
        c._write = fake_write
        c.connected = True
        cmd = "printf 'P5" + BS + "n4 1' > /tmp/x.pgm && echo \"it's ok\""
        with self.assertRaises(OSError):
            c.exchange(cmd)
        wire = captured['wire']
        self.assertIn("setsid -c sh -c 'printf '" + BS + "''P5", wire)
        sh = shutil.which('sh')
        if sh:   # 本机有 sh 时，确认转义后再执行，结果和原命令一致
            probe = "printf 'A" + BS + "n' && echo \"it's ok\""
            q = "'" + probe.replace("'", "'" + BS + "''") + "'"
            a = subprocess.run([sh, '-c', probe], capture_output=True, text=True).stdout
            b = subprocess.run([sh, '-c', 'sh -c ' + q], capture_output=True, text=True).stdout
            self.assertEqual(a, b)
            self.assertEqual(a, "A" + chr(10) + "it's ok" + chr(10))


class UpdateSdTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        self.tmp = Path(tempfile.mkdtemp())
        self.bundle = self.tmp / 'glass-capture'
        self.bundle.mkdir()
        lines = []
        for name in ('sg3000-capture', 'sg3000-stream', 'sg_status', 'board_session.sh'):
            data = (name * 50).encode()
            (self.bundle / name).write_bytes(data)
            lines.append(f'{hashlib.sha256(data).hexdigest()}  {name}')
        (self.bundle / 'SHA256SUMS').write_text('\n'.join(lines) + '\n', encoding='ascii')
        (self.bundle / 'BUILD-INFO.txt').write_text('test bundle\n', encoding='ascii')
        (self.bundle / 'secret.txt').write_text('not for the board\n', encoding='ascii')
        self.saved = (transport.BUNDLE_DIR, transport.UPDATE_PORT)
        transport.BUNDLE_DIR = self.bundle
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0)); transport.UPDATE_PORT = s.getsockname()[1]

    def tearDown(self):
        transport.BUNDLE_DIR, transport.UPDATE_PORT = self.saved

    def console(self, fail_on=None):
        import re as _re
        import urllib.request as ur
        c = transport.Console(tempfile.mkdtemp(), FakeSerial)
        c.net = dict(pc_ip='127.0.0.1', board_ip='', port=8770)
        sent, fetched = [], {}

        def exchange(cmd, timeout=12, allow_cancel=False):
            sent.append(cmd)
            if fail_on and fail_on in cmd:
                return 1, 'sha256sum: WARNING: 1 computed checksum did NOT match\n'
            if 'wget' in cmd:                       # 模拟板子真的去下载
                url = _re.search(r'"(http://[^"$]+)/\$f"', cmd).group(1)
                names = _re.search(r'for f in ([^;]+); do', cmd).group(1).split()
                for n in names:
                    fetched[n] = ur.urlopen(f'{url}/{n}', timeout=5).read()
                fetched['__secret_status'] = None
                try:
                    ur.urlopen(f'{url}/secret.txt', timeout=5)
                except Exception as e:
                    fetched['__secret_status'] = getattr(e, 'code', str(e))
            return 0, ''
        c.exchange = exchange
        c._prepare = lambda force=False: '已从 SD 卡校验并加载新程序。' if force else '没有重拷'   # 更新完必须强制重拷
        return c, sent, fetched

    def test_update_flow_order_and_whitelist(self):
        c, sent, fetched = self.console()
        msg = c._update_sd()
        self.assertIn('glass-capture.prev', msg)
        self.assertIn('已从 SD 卡校验并加载新程序', msg)
        self.assertEqual(fetched['sg3000-stream'], (self.bundle / 'sg3000-stream').read_bytes())
        self.assertIn('SHA256SUMS', fetched)
        self.assertEqual(fetched['__secret_status'], 404)          # 白名单外的文件不给
        joined = '\n'.join(sent)
        order = [joined.index(k) for k in ('wget', 'mount -t vfat /dev/mmcblk0p1', 'drop_caches',
                                           'mv /mnt/sg3000-console/glass-capture /mnt/sg3000-console/glass-capture.prev',
                                           'sync; umount /mnt/sg3000-console')]
        self.assertEqual(order, sorted(order))
        with self.assertRaises(OSError):                            # 下载服务用完就关了
            urllib_open_quick(transport.UPDATE_PORT)

    def test_verify_failure_on_card_keeps_old_dir_and_unmounts(self):
        c, sent, _ = self.console(fail_on='drop_caches')
        with self.assertRaises(RuntimeError):
            c._update_sd()
        joined = '\n'.join(sent)
        self.assertNotIn('glass-capture.prev &&', joined.split('drop_caches')[1].split('umount')[0])
        self.assertIn('sync; umount /mnt/sg3000-console', joined.split('drop_caches')[1])

    def test_refuses_without_network_or_with_bad_local_bundle(self):
        c, _, _ = self.console()
        c.net = {}
        with self.assertRaisesRegex(RuntimeError, '网口'):
            c._update_sd()
        c.net = dict(pc_ip='127.0.0.1', board_ip='', port=8770)
        (self.bundle / 'sg3000-stream').write_bytes(b'tampered')
        with self.assertRaisesRegex(RuntimeError, '对不上'):
            c._update_sd()


def urllib_open_quick(port):
    with socket.create_connection(('127.0.0.1', port), timeout=1):
        pass
