"""Offline tests only. Simulated serial device; no physical COM port opened."""
import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'console'))
import transport
from transport import Console
import server


class FakeSerial:
    def __init__(self, name):
        self.name = name
        self.queue = queue.Queue()
        self.pending = b''
        self.closed = False
        self.commands = []
        self.mode = 'ok'

    def read(self, size):
        try:
            return self.queue.get(timeout=.02)
        except queue.Empty:
            return b''

    def write(self, data):
        self.pending += data
        if b'\x03' in data:
            self.pending = b''
            self.queue.put(b'^C\r\n/ # ')
        while b'\r' in self.pending:
            line, self.pending = self.pending.split(b'\r', 1)
            if not line:
                self.queue.put(b'\r\n/ # ')
                continue
            wire = line.decode('ascii')
            self.commands.append(wire)
            begin = re.search(r'__SG_BEGIN_[0-9a-f]+__', wire).group()
            end = re.search(r'__SG_END_[0-9a-f]+__', wire).group()
            body, rc = '', 0
            if 'KERNEL=' in wire:
                body = 'KERNEL=5.15.19-xilinx-v2022.1\nARCH=aarch64\nMODEL=Xilinx ZCU102 Rev1.0\nVENDOR=0x4c54\nDEVICE=0x3000\nDRIVER=\nSD=present\n'
                if self.mode == 'wrong-board':
                    body = body.replace('ZCU102', 'Other')
            elif 'preflight' in wire:
                if self.mode == 'ready':
                    body = 'DDRInitialStatus=0, CameraLinkPixelClocks=0x00000001, CL=0, Color=0, Depth=8\nPreflight passed. Acquisition and DMA were not started.\n'
                else:
                    body = 'DDRInitialStatus=2, CameraLinkPixelClocks=0x00000000, CL=0, Color=0, Depth=0\nFailed: Link has been severed (-67)\n'
                    rc = 1
            elif 'VER_CAPTURE=' in wire:          # 加载程序时一次读全版本和选项
                opts = '--help --seconds' if self.mode == 'old-stream' else '--focus-rows --help --processor --results --save-pgm --seconds --wrap-check'
                body = ('VER_CAPTURE=sg3000-capture 1.0 ABI 1\nVER_STREAM=sg3000-stream 0.2 ABI 1\nVER_PL=sg3000-pl 0.2\nVER_SCAN=sg3000-scan 0.1\n'
                        f'OPT_STREAM={opts}\nOPT_CAPTURE=bench camera-set send-long\nHAVE_BIT\n')
            elif 'BOARD_FILES_OK' in wire:        # 板上已有程序？（开机自启拷过）
                if self.mode == 'autostarted':
                    body = 'started=4.1\nprograms=copied\ndriver=loaded\ndma=fast\npl=loaded\nserver=started\nresult=done\nfinished=9.8\nBOARD_FILES_OK\n'
                elif self.mode == 'bad-hash':
                    body, rc = 'sg3000-capture: FAILED\n', 1
            elif 'DRIVER_KEPT' in wire:           # 驱动只加载一次
                kept = self.mode == 'autostarted'
                how = 'coherent DMA, 65536' if self.mode == 'dma-fallback' else 'fast cached DMA, 1048576'
                body = ('DRIVER_KEPT\n' if kept else 'DRIVER_LOADED\n') + 'CAM_SERIAL=Y\nDMA_FAST=Y\n' \
                       f'ready at /dev/sg3000_rx_0000:01:00.0 (experimental, {how}-byte transfers)\n'
            elif 'PENDING' in wire:               # 板上内存盘里有没有留着的扫描
                if self.mode == 'board-scan':
                    body = 'PENDING /tmp/sg3000-scan/glass-20261216-090000.pgm 655360027  16384        40000 RESULTS\n'
            elif 'capture --timeout' in wire:
                body = 'DDRInitialStatus=0, CameraLinkPixelClocks=0x00000001, CL=0, Color=0, Depth=8\nSaved complete Mono8 frame: 16 x 8, 128 bytes, block 1, 1 packets: /tmp/fake.pgm\n'
            elif wire.count('version') and ('capture version' in wire or 'stream --version' in wire):
                body = 'sg3000-capture 1.0 ABI 1\n' if 'capture version' in wire else 'sg3000-stream 0.2 ABI 1\n'
            elif 'stream --help' in wire:
                body = 'sg3000-stream 0.2\n' if self.mode == 'old-stream' else 'sg3000-stream 0.2\n--save-pgm PATH --max-bytes 0\n--focus-rows 200 --profile-bins 128\n'
            elif 'card-set CameraHeight 200' in wire:
                body = 'CardSet CameraHeight 0x1020300c: 2000 -> 200, readback 200\n'
            elif 'card-set CameraHeight 2000' in wire:
                body = 'CardSet CameraHeight 0x1020300c: 200 -> 2000, readback 2000\n'
            elif '--processor focus' in wire:
                m = re.search(r'--save-last (\S+)', wire)
                path = m.group(1) if m else '/tmp/sg3000-console/live-last.pgm'
                pm = 'a0' * 128
                plo = '80' * 128
                phi = 'c0' * 128
                f1 = f'SGFOCUS {{"w":16384,"h":200,"rows":200,"seq":1,"min":10,"max":240,"mean":160.50,"p1":16,"p50":160,"p99":230,"sat":0,"or":255,"sharp":41.25,"contrast":180.0,"edge":[8192,1.85,172.0],"seg":[40.0,41.0,42.0,43.0,42.0,41.0,40.0,39.0],"bins":128,"pm":"{pm}","plo":"{plo}","phi":"{phi}"}}'
                f2 = f'SGFOCUS {{"w":16384,"h":200,"rows":200,"seq":2,"min":10,"max":240,"mean":161.00,"p1":16,"p50":161,"p99":230,"sat":0,"or":255,"sharp":43.50,"contrast":180.0,"edge":[8192,1.65,173.0],"seg":[41.0,42.0,43.0,44.0,43.0,42.0,41.0,40.0],"bins":128,"pm":"{pm}","plo":"{plo}","phi":"{phi}"}}'
                saved = f'SAVED_LAST width=16384 height=200 bytes=3276800 path={path}'
                ended = 'SGJSON {"schema":1,"event":"ended","source":"hardware","processor":"focus","error":0,"source_error":0,"processing_error":0,"output_error":0,"stop_error":0,"cancelled":false,"received":"2","processed":"2","bytes":"6553600","id_discontinuities":"0","queue_full_events":"0","queue_peak":1,"elapsed_ms":"400"}'
                body = f'{f1}\n{f2}\n{saved}\n{ended}\n'
            elif 'MEM_AVAIL=' in wire:
                if self.mode == 'low-tmp':
                    body = 'TMP_DF=102400\nMEM_AVAIL=3800000\n'
                elif self.mode == 'initramfs':
                    body = 'TMP_DF=0\nMEM_AVAIL=3800000\n'
                else:
                    body = 'TMP_DF=2097152\nMEM_AVAIL=3800000\nMOUNTED=0\nFILES=0\n'
            elif 'df -k /mnt/sg3000-console' in wire:
                body = '16777216\n'
            elif 'STATFS' in wire:
                body = 'STATFS 4096 800000\n'
            elif '--save-pgm' in wire:
                m = re.search(r'--save-pgm (\S+)', wire)
                path = m.group(1) if m else '/tmp/short.pgm'
                proc = 'pl' if '--processor pl' in wire else 'stats'
                disc = '1' if self.mode == 'bad-continuity' else '0'
                started = f'SGJSON {{"schema":1,"event":"started","source":"hardware","processor":"{proc}","queue_depth":4,"max_frame_bytes":"50331648","continuity_verified":false}}'
                progress = 'SGSCAN {"event":"progress","rows":4000,"blocks":2,"particles":17,"dark":15,"bright":2,"truncated_blocks":0}'
                saved = f'SAVED_PGM width=16384 height=10000 bytes=163840027 path={path}'
                summary = ('SGSCAN {"event":"summary","prefix":"x","rows":10000,"blocks":5,"particles":42,"dark":40,"bright":2,'
                           '"inside":30,"near_edge":4,"outside":8,"unknown":0,"glass_final":true,"truncated_blocks":0}') if proc == 'pl' else ''
                ended = f'SGJSON {{"schema":1,"event":"ended","source":"hardware","processor":"{proc}","error":0,"source_error":0,"processing_error":0,"output_error":0,"stop_error":0,"cancelled":false,"received":"5","processed":"5","bytes":"163840000","id_discontinuities":"{disc}","queue_full_events":"0","queue_peak":1,"elapsed_ms":"1000"}}'
                body = f'{started}\n{progress}\n{saved}\n{summary}\n{ended}\n' if disc == '0' else f'{started}\n{ended}\n'
            elif 'sha256sum' in wire and self.mode == 'bad-hash':
                body, rc = 'sg3000-capture: FAILED\n', 1
            elif 'ls -t /tmp/sg3000-console/*.pgm' in wire:
                body = '' if self.mode == 'no-pgm' else '/tmp/sg3000-console/frame-test.pgm\n'
            elif 'SAVED_SD_BYTES=' in wire:
                if self.mode == 'bad-sd-copy':
                    body, rc = 'cp: write error\n', 1
                else:
                    body = 'SAVED_SD_BYTES=163840027\n' if 'short-' in wire else 'SAVED_SD_BYTES=32768018\n'
            elif self.mode == 'no-marker':
                self.queue.put((wire + '\r\n').encode())
                continue
            # Echo includes marker names; must not count as execution completion.
            reply = wire + '\r\n' + begin + '\r\n' + body + '\r\n' + end + ':' + str(rc) + '\r\n/ # '
            self.queue.put(reply.encode())
        return len(data)

    def close(self):
        self.closed = True


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.c = Console(self.temp.name, FakeSerial)

    def tearDown(self):
        deadline = time.monotonic() + 3
        while self.c.busy and time.monotonic() < deadline:
            time.sleep(.02)
        if self.c.connected and not self.c.busy:
            self.c.disconnect()
        if self.c.reader:
            self.c.reader.join(1)
        self.temp.cleanup()

    def connect(self):
        self.c.connect('COM99')
        self.c.wake()
        deadline = time.monotonic() + 1
        while not self.c.shell_ready and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.c.shell_ready)

    def job(self, action):
        self.c.start(action)
        deadline = time.monotonic() + 4
        while self.c.busy and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.c.busy)
        return self.c.job

    def test_offline_no_auto_connection(self):
        self.assertFalse(self.c.state()['connected'])
        self.assertIsNone(self.c.port)
        with self.assertRaises(ValueError):
            self.c.start('probe')

    def test_identity_gate_and_wrong_model(self):
        self.connect()
        with self.assertRaises(ValueError):
            self.c.start('capture')
        self.c.port.mode = 'wrong-board'
        self.assertEqual(self.job('probe')['status'], 'error')
        self.assertFalse(self.c.identity_ok)
        self.c.port.mode = 'ok'
        self.assertEqual(self.job('probe')['status'], 'success')
        self.assertTrue(self.c.identity_ok)

    def test_prepare_readonly_sd_and_unmount(self):
        self.connect(); self.job('probe')
        self.assertEqual(self.job('prepare')['status'], 'success')
        commands = '\n'.join(self.c.port.commands)
        self.assertIn('mount -t vfat -o ro', commands)
        self.assertIn("tr -d '\\r' < SHA256SUMS | sha256sum -c", commands)
        self.assertIn('umount /mnt/sg3000-console', commands)
        self.assertIn('fi && test -e', commands)
        self.assertIn('sg3000-capture version', commands)
        self.assertNotIn('dd if=', commands)          # D003：不再给二进制打补丁

    def test_prepare_loads_driver_once_with_fast_dma_and_caches_versions(self):
        self.connect(); self.job('probe')
        self.assertEqual(self.job('prepare')['status'], 'success')
        commands = '\n'.join(self.c.port.commands)
        self.assertIn('insmod $k cam_serial=1 dma_fast=1', commands)
        self.assertEqual(commands.count('VER_CAPTURE='), 1)
        self.assertEqual(self.c.driver['mode'], 'fast')
        self.assertEqual(self.c.driver['max_transfer'], 1 << 20)
        self.assertIn('快速', self.c.driver['text'])
        self.assertIn('--results', self.c.checks['caps']['stream_opts'])
        # 之后的操作不再逐个查版本
        self.c.port.commands.clear()
        self.c._prepare_stream()
        self.assertFalse(any('--version' in c or '--help' in c for c in self.c.port.commands))

    def test_prepare_after_autostart_skips_sd_and_keeps_driver(self):
        self.connect(); self.job('probe'); self.c.port.mode = 'autostarted'
        self.assertEqual(self.job('prepare')['status'], 'success')
        commands = '\n'.join(self.c.port.commands)
        self.assertNotIn('mount -t vfat', commands)              # 开机自启已拷过、核对一致：不碰 SD 卡
        self.assertFalse(self.c.driver['loaded_now'])           # 已按 cam_serial=1 dma_fast=1 加载：沿用，不重载
        self.assertIn('沿用', self.c.job['message'])
        self.assertEqual(self.c.pl['autostart']['this_boot']['server'], 'started')
        self.assertTrue(self.c.pl['loaded'])

    def test_dma_fallback_is_reported_not_hidden(self):
        self.connect(); self.job('probe'); self.c.port.mode = 'dma-fallback'
        self.assertEqual(self.job('prepare')['status'], 'success')
        self.assertEqual(self.c.driver['mode'], 'coherent')
        self.assertIn('退回 64 KiB', self.c.driver['text'])

    def test_driver_mode_switch_is_gone(self):
        self.connect(); self.job('probe')
        with self.assertRaises(ValueError):
            self.c.start('driver', {'dma_fast': False})

    def test_prepare_finds_scan_left_on_board(self):
        self.connect(); self.job('probe'); self.c.port.mode = 'board-scan'
        self.assertEqual(self.job('prepare')['status'], 'success')
        self.assertEqual(self.c.scan['name'], 'glass-20261216-090000')
        self.assertTrue(self.c.scan['has_results'])
        self.assertEqual(self.c.scan['height'], 40000)

    def test_board_scan_detects_while_recording_and_keeps_raw_on_board(self):
        self.connect(); self.job('probe'); self.job('prepare')
        self.c.pl = dict(loaded=True)
        self.c.start('scan', {'seconds': 5})                     # 默认：原图留在板上，只传结果
        deadline = time.monotonic() + 4
        while self.c.busy and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.c.job['status'], 'success', self.c.job['message'])
        cmd = next(c for c in self.c.port.commands if '--save-pgm' in c)
        self.assertIn('--processor pl', cmd)
        self.assertIn('--results /tmp/sg3000-scan/glass-', cmd)
        sc = self.c.scan
        self.assertEqual(sc['phase'], 'done')                    # 没配网口：只有计数
        self.assertTrue(sc['board_path'].startswith('/tmp/sg3000-scan/glass-'))
        self.assertEqual(sc['results']['inside'], 30)
        self.assertIn('板内 30', self.c.job['message'])
        self.assertIn('取回结果', self.c.job['message'])
        # 板上还留着原图：不确认就不开始新的一片
        self.c.port.mode = 'board-scan'
        self.c.start('scan', {'seconds': 5})
        deadline = time.monotonic() + 4
        while self.c.busy and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.c.job['status'], 'error')
        self.assertIn('上一片', self.c.job['message'])
        self.assertFalse(any('rm -f /tmp/sg3000-scan/glass-20261216-090000.pgm' in c for c in self.c.port.commands))
        for bad in [{'storage': 'cloud'}, {'replace': 'yes'}, {'storage': 'pc'}]:
            with self.assertRaises(ValueError):
                self.c.start('scan', bad)

    def test_prepare_hash_failure_still_unmounts_and_never_loads(self):
        self.connect(); self.job('probe'); self.c.port.mode = 'bad-hash'
        self.assertEqual(self.job('prepare')['status'], 'error')
        commands = '\n'.join(self.c.port.commands)
        self.assertIn('umount /mnt/sg3000-console', commands)
        self.assertNotIn('insmod', commands)

    def test_preflight_unread_fields_not_zero_configuration(self):
        self.connect(); self.job('probe')
        self.assertEqual(self.job('preflight')['status'], 'error')
        p = self.c.checks['preflight']
        self.assertEqual(p['ddr'], 2)
        self.assertEqual(p['clocks'], 0)
        self.assertIsNone(p['config'])
        self.assertFalse(p['passed'])

    def test_failed_register_read_does_not_claim_known_zero(self):
        self.c._parse_preflight('DDRInitialStatus=0, CameraLinkPixelClocks=0x00000000, CL=0, Color=0, Depth=0\nFailed: I/O error (-5)', 1)
        self.assertFalse(self.c.checks['preflight']['reads_confirmed'])

    def test_ready_and_capture_result_location(self):
        self.connect(); self.job('probe'); self.c.port.mode = 'ready'
        self.assertEqual(self.job('preflight')['status'], 'success')
        self.assertEqual(self.c.checks['preflight']['config']['depth'], 8)
        self.assertEqual(self.job('capture')['status'], 'success')
        self.assertEqual(self.c.last_frame['location'], 'board-ram')
        self.assertTrue(self.c.last_frame['path'].startswith('/tmp/sg3000-console/'))

    def test_timeout_does_not_accept_echo_or_stay_ready(self):
        self.connect(); self.c.port.mode = 'no-marker'
        with self.assertRaises(TimeoutError):
            self.c.exchange('echo test', timeout=.1)
        self.assertFalse(self.c.shell_ready)

    def test_long_command_and_invalid_port_rejected(self):
        with self.assertRaises(ValueError):
            self.c.connect('COM10;rm')
        self.connect()
        with self.assertRaises(ValueError):
            self.c.exchange('a'*1000)

    def test_disconnect_reconnect_clears_stale_status(self):
        self.connect(); self.job('probe'); self.c.disconnect(); self.c.reader.join(1)
        self.c.connect('COM99')
        self.assertFalse(self.c.identity_ok)
        self.assertEqual(self.c.checks, {})

    def test_interrupt_marks_request_and_blocks_next_command(self):
        self.connect(); self.c.busy = True
        self.c.interrupt()
        self.assertTrue(self.c.cancel.is_set())
        with self.assertRaises(InterruptedError):
            self.c.exchange('echo no')
        self.c.busy = False

    def test_replay_stays_offline_and_has_explicit_provenance(self):
        self.c.start('replay')
        deadline = time.monotonic() + 1.5
        while 'started' not in self.c.stream and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.c.connected)
        self.assertIsNone(self.c.port)
        self.assertEqual(self.c.stream['channel'], 'recorded-replay')
        self.c.interrupt()
        while self.c.busy:
            time.sleep(.01)
        self.assertEqual(self.c.stream['status'], 'replay-stopped')

    def test_fragmented_stream_json_updates_results(self):
        self.connect()
        self.c.busy = True
        self.c.job = {'action':'stream'}
        records=[json.loads(line[7:]) for line in (ROOT/'evidence/synthetic-stream.jsonl').read_text().splitlines()[:2]]
        for record in records:record['source']='hardware'
        records[1]['flags']=4
        records[1]['sequence']='9'
        self.c.port.queue.put(('SGJSON '+json.dumps(records[0])+'\nSGJS').encode())
        self.c.port.queue.put(('ON '+json.dumps(records[1])+'\n').encode())
        deadline = time.monotonic() + 1
        while 'result' not in self.c.stream and time.monotonic() < deadline:
            time.sleep(.01)
        self.c.busy = False
        self.assertEqual(self.c.stream['result']['sequence'], '9')
        self.assertEqual(self.c.stream['channel'], 'board')

    def test_invalid_stream_options_rejected_without_serial_write(self):
        self.connect(); self.job('probe')
        count = len(self.c.port.commands)
        for options in [{'seconds':'0; reboot'}, {'seconds':301}, {'processor':'shell'}, {'seconds':True}]:
            with self.assertRaises(ValueError):
                self.c.start('stream', options)
        self.assertEqual(len(self.c.port.commands), count)

    def test_malformed_telemetry_does_not_update_status(self):
        for text in ['SGJSON {bad}', 'SGJSON []', 'SGJSON {"schema":2,"event":"ended"}', 'not SGJSON {}']:
            self.c.accept_stream_line(text, 'board')
        self.assertEqual(self.c.stream, {})

    def test_save_sd_copies_verifies_and_always_unmounts(self):
        self.connect()
        self.c.port.mode = 'no-pgm'
        self.assertEqual(self.job('save_sd')['status'], 'error')
        self.assertNotIn('mount -t vfat /dev/mmcblk0p1', '\n'.join(self.c.port.commands))

        self.c.port.mode = 'bad-sd-copy'
        self.assertEqual(self.job('save_sd')['status'], 'error')
        cmds_fail = '\n'.join(self.c.port.commands)
        self.assertIn('umount /mnt/sg3000-console', cmds_fail)

        self.c.port.commands.clear()
        self.c.port.mode = 'ready'
        self.assertEqual(self.job('save_sd')['status'], 'success')
        cmds = '\n'.join(self.c.port.commands)
        self.assertIn('mount -t vfat /dev/mmcblk0p1 /mnt/sg3000-console', cmds)
        self.assertIn('SAVED_SD_BYTES=', cmds)
        self.assertIn('sync; umount /mnt/sg3000-console', cmds)
        self.assertTrue(self.c.last_frame['sd_saved'])
        self.assertEqual(self.c.last_frame['sd_name'], 'frame-test.pgm')
        self.assertEqual(self.c.last_frame['size_bytes'], 32768018)

    def test_streaming_live_focus_sets_height_parses_sgfocus_and_restores_height(self):
        self.connect(); self.job('probe')
        for bad in ['SGFOCUS {bad}', 'SGFOCUS {"w":16384,"h":200,"bins":128,"pm":"00","plo":"00","phi":"00"}']:
            self.c.accept_live_line(bad)
        self.assertEqual(self.c.live, {})

        def run_live(opts):
            self.c.start('live', opts)
            deadline = time.monotonic() + 4
            while self.c.busy and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertFalse(self.c.busy)
            return self.c.job

        self.c.port.mode = 'old-stream'
        self.assertEqual(run_live({'count': 2})['status'], 'error')

        self.c.port.mode = 'ok'
        self.c.checks.pop('caps', None)          # 换了新程序后要重新「加载程序与驱动」，版本缓存随之作废
        self.c.port.commands.clear()
        job = run_live({'count': 2})
        self.assertEqual(job['status'], 'success')
        cmds = '\n'.join(self.c.port.commands)
        self.assertIn('card-set CameraHeight 200', cmds)
        self.assertIn('--processor focus', cmds)
        self.assertIn('--focus-rows 200 --profile-bins 128 --emit-ms 200', cmds)
        self.assertIn('card-set CameraHeight 2000', cmds)
        self.assertNotIn('pgm-stats', cmds)
        self.assertEqual(self.c.live['count'], 2)
        self.assertEqual(self.c.live['height'], 200)
        self.assertEqual(self.c.live['profile']['bins'], 128)
        self.assertEqual(self.c.live['profile']['mean'][0], 160)
        self.assertAlmostEqual(self.c.live['focus']['edge']['width_px'], 1.65)
        self.assertEqual(self.c.live['bits']['seen'], 255)
        self.assertEqual(self.c.last_frame['height'], 200)
        self.assertEqual(self.c.last_frame['size_bytes'], 3276800)


def git_sh():
    git = shutil.which('git')
    for path in ([Path(git).resolve().parents[k] / 'bin' / 'sh.exe' for k in (1, 2)] if git and os.name == 'nt' else []) + [Path('/bin/sh')]:
        if path.is_file():
            return str(path)
    return None


@unittest.skipUnless(git_sh(), '没有 sh')
class CopyFromSdShellTests(unittest.TestCase):
    """用真的 sh 跑拷程序那条命令（挂载用替身）：FakeSerial 只看得到命令文字，看不出 shell 逻辑写错。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name).resolve()
        self.sd, self.board = root / 'sd' / 'glass-capture', root / 'board'
        self.sd.mkdir(parents=True); self.board.mkdir()
        names = [n for n in transport.BOARD_FILES]
        for n in names:
            (self.sd / n).write_bytes(b'#!/bin/sh\necho new\n')
        (self.sd / 'SHA256SUMS').write_text(''.join(f'{hashlib.sha256((self.sd / n).read_bytes()).hexdigest()}  {n}\n' for n in names))
        self.saved = {k: getattr(transport, k) for k in ('BOARD_DIR', 'SD_MOUNT', 'SD_BUNDLE', 'APP')}
        transport.BOARD_DIR, transport.SD_MOUNT = self.board.as_posix(), (root / 'sd').as_posix()
        transport.SD_BUNDLE, transport.APP = self.sd.as_posix(), self.board.as_posix() + '/sg3000-capture'
        self.c = Console(root / 'runtime')

        def exchange(cmd, timeout=12, allow_cancel=False):
            if 'mount' in cmd:
                return 0, ''
            r = subprocess.run([git_sh(), '-c', cmd.replace(' /run ', ' ').replace('$(pidof sg3000-scan)', '$(false)')],
                               capture_output=True, text=True)
            return r.returncode, r.stdout + r.stderr
        self.c.exchange = exchange

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(transport, k, v)
        self.temp.cleanup()

    def test_good_bundle_replaces_old_programs(self):
        (self.board / 'sg3000-capture').write_bytes(b'#!/bin/sh\necho old\n')
        self.c._copy_from_sd()
        for n in (*transport.BOARD_FILES, 'SHA256SUMS'):
            self.assertEqual((self.board / n).read_bytes(), (self.sd / n).read_bytes(), n)

    def test_bad_hash_fails_even_when_old_programs_are_on_board(self):
        (self.board / 'sg3000-capture').write_bytes(b'#!/bin/sh\necho old\n')
        (self.sd / 'sg3000-stream').write_bytes(b'corrupted')
        with self.assertRaises(RuntimeError):
            self.c._copy_from_sd()
        self.assertEqual((self.board / 'sg3000-capture').read_bytes(), b'#!/bin/sh\necho old\n')   # 一个都没动


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.console = Console(self.temp.name, FakeSerial)
        self.server = server.make_server(0, self.console)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.temp.cleanup()

    def test_static_source_and_no_path_traversal(self):
        with urllib.request.urlopen(self.url+'/') as r:
            html = r.read().decode()
            self.assertIn('采集中控台', html)
            self.assertIn('id="save-sd"', html)
            self.assertIn('id="scan-start"', html)
            self.assertIn("frame-ancestors 'none'", r.headers['Content-Security-Policy'])
        with urllib.request.urlopen(self.url + '/scan.js') as r:
            self.assertIn('scanUpdate', r.read().decode())
        with urllib.request.urlopen(self.url + '/api/scans') as r:
            self.assertIn('scans', json.load(r))
        for bad in ('../../secrets', 'glass-1'):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(self.url + '/api/scan/roi?name=' + bad)
            self.assertEqual(caught.exception.code, 400)
        for key, (path, *_) in server.FILES.items():
            self.assertTrue((ROOT.parent/path).is_file(), path)
            with urllib.request.urlopen(self.url+'/api/source?id='+key) as r:
                self.assertTrue(json.load(r)['text'])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.url+'/api/source?id=../../secrets')
        self.assertEqual(caught.exception.code, 400)

    def test_mutation_token_origin_and_host(self):
        for headers in [{}, {'X-SG-Token':server.TOKEN, 'Origin':'https://evil.example'}, {'X-SG-Token':server.TOKEN,'Host':'evil.example'}]:
            req=urllib.request.Request(self.url+'/api/connect',data=b'{"port":"COM99"}',headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req)
            self.assertEqual(caught.exception.code, 403)
            self.assertFalse(self.console.connected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
