"""Single-owner serial transport. No connection or command runs on import."""
import codecs
import gzip
import json
import math
import re
import threading
import time
import uuid
import copy
import ipaddress
import os
import sys
from collections import deque
from datetime import datetime
from pathlib import Path

import serial
from serial.tools import list_ports
from telemetry import parse as parse_telemetry

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'receiver'))
import rx_tcp  # noqa: E402
import scan as scanlib  # noqa: E402
import bootimg  # noqa: E402

KERNEL = '5.15.19-xilinx-v2022.1'
DEVICE = '/sys/bus/pci/devices/0000:01:00.0'
DEV_NODE = '/dev/sg3000_rx_0000:01:00.0'
BOARD_DIR = '/tmp/sg3000-board'
BOARD_CAPTURES = '/tmp/sg3000-console'   # 板上存采集图的目录（内存盘，断电即失）
BOARD_SCAN = '/tmp/sg3000-scan'          # 整片扫描专用 tmpfs（单独挂载，见 _board_ram_budget）
APP = BOARD_DIR + '/sg3000-capture'
STREAM_APP = BOARD_DIR + '/sg3000-stream'
STATUS_APP = BOARD_DIR + '/sg_status'
PL_APP = BOARD_DIR + '/sg3000-pl'                # PL 检测核：加载、自检（board/apps/sg_pl_main.c）
SCAN_APP = BOARD_DIR + '/sg3000-scan'            # 板上扫描结果请求接口（HTTP，board/apps/sg_scan_main.c，I8）
SCAN_PORT = 8772
SCAN_VERSION = 'sg3000-scan 0.1'
SCAN_LOG = '/run/sg3000-scan.log'
# 板上程序清单：SD 包里有哪个就拷哪个、核对哪个（autostart.sh 用同一份）
BOARD_FILES = ('sg3000-capture', 'sg3000-stream', 'sg_status', 'sg3000-pl', 'sg3000-scan', 'sg_pl.bit.bin',
               'sg3000_rx.ko', 'board_session.sh')
AUTOSTART_STATUS = '/run/sg3000-autostart.status'   # 开机自启脚本（board/scripts/autostart.sh）的结果
PL_BIT = BOARD_DIR + '/sg_pl.bit.bin'           # fpga/sg_pl 生成的比特流（SD 包里有才会拷）
PL_VERSION = 'sg3000-pl 0.2'
CARD_XML_DIR = BOARD_DIR + '/card-xml'   # 板上存卡 XML 的目录
CAMERA_XML_DIR = BOARD_DIR + '/camera-xml'   # 板上存相机 XML 的目录
CAM_SERIAL_PARAM = '/sys/module/sg3000_rx/parameters/cam_serial'
DMA_FAST_PARAM = '/sys/module/sg3000_rx/parameters/dma_fast'
APP_VERSION = 'sg3000-capture 1.0 ABI 1'
STREAM_VERSION = 'sg3000-stream 0.2 ABI 1'

# SD 卡第一个分区上的目录：
#   glass-capture/          本仓库编译的程序（tools/make_sd_bundle.py 生成）
#   sg3000-linux-20261023/  旧目录，只从这里取驱动 sg3000_rx.ko（新目录里没有 .ko 时）
SD_MOUNT = '/mnt/sg3000-console'
SD_BUNDLE = SD_MOUNT + '/glass-capture'
SD_LEGACY = SD_MOUNT + '/sg3000-linux-20261023'

NET_PORT = 8770
UPDATE_PORT = 8771                       # 经网口更新 SD 卡时，电脑临时提供程序下载的端口
BUNDLE_DIR = Path(__file__).resolve().parents[2] / 'dist' / 'glass-capture'   # 本机打包好的板上程序
NET_LIVE_FPS = 5                         # 网口实时看图目标帧率（张/秒）
HEXDUMP = '/usr/bin/hexdump'               # 串口回传文件时用板上的 hexdump 转成十六进制文本
CAPTURES = Path(os.environ.get('SG_CAPTURES_DIR') or ('D:/SG3000_Captures' if os.name == 'nt' else Path.home() / 'SG3000_Captures'))
SCAN_DIR = CAPTURES / 'scans'          # 整片扫描长图（GB 级）放这里，见 scan.py
PROMPT = re.compile(r'(?:^|[\r\n])[^\r\n]{0,140}# ?$')


class Console:
    def __init__(self, runtime, serial_factory=None):
        self.runtime = Path(runtime)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.serial_factory = serial_factory
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.wire_lock = threading.Lock()
        self.port = None
        self.reader = None
        self.rx = ''
        self.events = deque(maxlen=2000)
        self.seq = 0
        self.cancel = threading.Event()
        self.busy = False
        self.connected = False
        self.shell_ready = False
        self.identity_ok = False
        # 板子初始化的 sh 没有控制终端（启动日志 "can't access tty; job control turned off"），
        # 串口发 Ctrl+C 只回显 ^C、SIGINT 谁也收不到。检查板卡时确认有 setsid 后，
        # 每条命令用 setsid -c 包一层：新会话把串口设为控制终端，Ctrl+C 才能真正打断命令（2026-12-05 实测）。
        self.use_setsid = False
        self.port_name = ''
        self.job = None
        captures_dir = CAPTURES
        captures_dir.mkdir(parents=True, exist_ok=True)
        pgms = sorted(captures_dir.glob('*.pgm'), key=lambda p: p.stat().st_mtime, reverse=True)
        if pgms:
            latest = pgms[0]
            self.last_frame = dict(
                name=latest.name,
                path=f"{BOARD_CAPTURES}/{latest.name}",
                location='local-pc',
                local_path=str(latest),
                size_bytes=latest.stat().st_size,
                at=datetime.fromtimestamp(latest.stat().st_mtime).isoformat(timespec='seconds'),
                width=4096,
                height=2000
            )
        else:
            self.last_frame = None
        self.checks = {}
        self.stream = {}
        self.stream_lines = ''
        self.silent_rx = False
        self.net = {}                 # 配置好网口后：pc_ip、board_ip、port
        self.net_frames = deque(maxlen=50)
        self.net_candidates = 0
        self.receiver = None
        # 网口实时看图：只在内存里保留最新一块原图（不落盘）。net_live 是给页面的元数据。
        self.net_live_frame = None    # (width, height, pixels bytes)
        self.net_live = {}
        self.net_live_accept = False  # 只在实时对焦走网口时为 True；其它时候原图照常落盘
        self.scan = {}                # 整片扫描：阶段、尺寸、板上待传文件、电脑上的文件
        self.scan_rx = None           # 正在接收的长图（scan.LongWriter），接收线程把分块交给它
        self.scan_options = {}
        self.camera = {}              # 相机参数（camera-get / camera-set --params 读回的），名字 → dict
        self.live = {}                # 最近一次"采一帧看轮廓"的结果 + 历史
        self.live_stop = False
        self.live_streaming = False
        self.live_restart = False
        self.live_lines = ''
        self.live_sets = []           # 实时调试时排队的相机参数修改（暂停流→写入→恢复流）
        self.bench = []               # sg3000-capture bench 的结果
        self.pl = {}                  # PL 检测核：是否已加载、最近一次自检结果
        self.pl_options = {}
        self.driver = {}              # cam_serial / dma_fast 当前值
        self.log_path = self.runtime / ('session-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '.jsonl')
        self.event('system', '中控台已启动。尚未连接设备；历史记录不代表当前状态。')

    def event(self, kind, text):
        with self.lock:
            self.seq += 1
            item = dict(seq=self.seq, time=datetime.now().isoformat(timespec='seconds'), kind=kind, text=text)
            self.events.append(item)
            with self.log_path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(item, ensure_ascii=False) + '\n')

    def ports(self):
        return [dict(device=p.device, description=p.description, serial=p.serial_number,
                     suggested=p.vid == 0x10C4) for p in list_ports.comports()]

    def state(self, after=0):
        with self.lock:
            return copy.deepcopy(dict(connected=self.connected, port=self.port_name, shell_ready=self.shell_ready,
                        identity_ok=self.identity_ok, busy=self.busy, job=self.job,
                        checks=dict(self.checks), last_frame=self.last_frame, seq=self.seq,
                        stream=dict(self.stream), net=dict(self.net), captures=str(CAPTURES),
                        camera=self.camera, live=dict(self.live, pending=[o['name'] for o in self.live_sets]), bench=self.bench, pl=self.pl, driver=self.driver,
                        net_live={k: v for k, v in self.net_live.items() if not k.startswith('_')},
                        scan=self._scan_state(), scan_dir=str(SCAN_DIR),
                        events=[e for e in self.events if e['seq'] > after]))

    def _stream_unknown(self, message):
        if self.stream.get('channel')=='board' and self.stream.get('status') in {'starting','running'}:
            self.stream.update(status='unknown',error=message)

    def connect(self, name):
        with self.lock:
            if self.connected or self.busy:
                raise ValueError('请先断开当前连接。')
            if self.reader and self.reader.is_alive():
                raise ValueError('旧串口读取线程尚未退出，请稍后再连接。')
            if not re.fullmatch(r'COM\d+', name, re.I):
                raise ValueError('请选择有效 COM 端口。')
            if self.serial_factory:
                p = self.serial_factory(name)
            else:
                p = serial.Serial(port=None, baudrate=115200, timeout=0.08,
                                  write_timeout=2, rtscts=False, dsrdtr=False, xonxoff=False)
                p.port = name
                p.dtr = False
                p.rts = False
                p.open()
            self.port = p
            self.port_name = name
            self.connected = True
            self.shell_ready = False
            self.identity_ok = False
            self.use_setsid = False       # 换了板子 / 重启过：等「检查板卡」重新确认
            self.checks = {}
            self.last_frame = None
            self.stream = {}
            self.stream_lines = ''
            self.rx = ''
            self.reader = threading.Thread(target=self._read, args=(p,), daemon=True)
            self.reader.start()
            self.event('system', f'已打开 {name}，115200 / 8N1。点击「唤醒终端」等待 Linux root 提示符。')

    def _read(self, port):
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        try:
            while self.connected and self.port is port:
                chunk = port.read(4096)
                if not chunk:
                    continue
                text = decoder.decode(chunk)
                with self.cv:
                    self.rx = (self.rx + text)[-25_000_000:]
                    if self.job and self.job.get('action') in {'stream', 'scan'} and self.busy:
                        self.stream_lines = (self.stream_lines + text)[-12000:]
                        while '\n' in self.stream_lines:
                            line, self.stream_lines = self.stream_lines.split('\n', 1)
                            self.accept_stream_line(line.strip(), 'board')
                    elif self.job and self.job.get('action') == 'live' and self.busy:
                        self.live_lines = (self.live_lines + text)[-16000:]
                        while '\n' in self.live_lines:
                            line, self.live_lines = self.live_lines.split('\n', 1)
                            self.accept_live_line(line.strip())
                    if re.search(r'U-Boot \d|Linux version \d', self.rx[-500:]):
                        self.identity_ok = False
                        self.checks = {}
                        self.last_frame = None
                        self._stream_unknown('检测到板端重新启动；本次接收完整性未知。')
                    if not self.busy:
                        self.shell_ready = bool(PROMPT.search(self.rx[-300:]))
                    if not self.silent_rx:
                        self.event('rx', text)
                    self.cv.notify_all()
        except Exception as exc:
            with self.cv:
                self.connected = False
                self.shell_ready = False
                self.identity_ok = False
                self._stream_unknown('串口连接丢失；未确认完整接收和停止。')
                self.event('error', '串口断开：' + str(exc))
                self.cv.notify_all()
        finally:
            port.close()

    def disconnect(self):
        with self.lock:
            if self.busy:
                raise ValueError('操作仍在运行。先点中断并等待结果，避免丢失停止状态。')
            self.connected = False
            self.shell_ready = False
            self.identity_ok = False
            self._stream_unknown('连接已断开；未确认完整接收和停止。')
            if self.port:
                self.port.close()
            self.event('system', '串口已断开。下面的检查结果属于断开前的记录。')

    def _write(self, data):
        with self.wire_lock:
            if not self.connected:
                raise ValueError('串口未连接。')
            for offset in range(0, len(data), 32):
                piece=data[offset:offset+32]
                written=0
                deadline=time.monotonic()+2
                while written<len(piece):
                    if time.monotonic()>=deadline:raise TimeoutError('串口写入超时，命令可能不完整。')
                    count=self.port.write(piece[written:])
                    if type(count) is not int or not 0<count<=len(piece)-written:
                        raise ConnectionError('串口未完整写入，命令状态未知。')
                    written+=count
                time.sleep(0.004)
            try:
                self.port.flush()
            except Exception:
                pass

    def wake(self):
        if self.busy:
            raise ValueError('操作进行中。')
        self._write(b'\r\n')

    def interrupt(self):
        if not self.busy:
            raise ValueError('没有正在运行的操作。')
        self.cancel.set()
        if self.job and self.job.get('action') == 'replay':
            self.event('system', '已停止离线回放；未向串口发送命令。')
            return
        self._write(b'\x03')
        self.event('system', '已发送 Ctrl+C，正在等待程序清理。此操作不等于已确认 DMA 停止。')

    def exchange(self, command, timeout=12, allow_cancel=False):
        if self.cancel.is_set() and not allow_cancel:
            raise InterruptedError('操作已中断。')
        tag = uuid.uuid4().hex[:12]
        begin, end = '__SG_BEGIN_' + tag + '__', '__SG_END_' + tag + '__'
        if self.use_setsid:
            quoted = "'" + command.replace("'", "'\\''") + "'"
            body = f"setsid -c sh -c {quoted}"
        else:
            body = f"( {command} )"
        wire = f"printf '\\n{begin}\\n'; {body}; _sg_rc=$?; printf '\\n{end}:%s\\n' \"$_sg_rc\"\r"
        if len(wire.encode('ascii')) > 1000:
            raise ValueError('命令超过串口单行限制。')
        with self.cv:
            self.rx = ''
        self.event('tx', command)
        try:
            self._write(wire.encode('ascii'))
        except Exception:
            with self.lock:
                self.shell_ready=False;self.identity_ok=False
                self._stream_unknown('命令写入失败；板端状态未知。')
            raise
        deadline = time.monotonic() + timeout
        cancel_deadline = None
        with self.cv:
            while True:
                if not self.connected:
                    raise ConnectionError('连接丢失，板上操作结果未知。')
                match = re.search(r'(?:\r?\n)' + end + r':(\d+)\r?\n', self.rx)
                if match:
                    start = re.search(r'(?:\r?\n)' + begin + r'\r?\n', self.rx)
                    output = self.rx[start.end() if start else 0:match.start()]
                    # A completed marker proves this shell executed the command.
                    self.shell_ready = True
                    return int(match.group(1)), output
                remaining = deadline - time.monotonic()
                if self.cancel.is_set() and not allow_cancel:
                    if cancel_deadline is None:
                        cancel_deadline = time.monotonic() + 12
                    remaining = min(remaining, cancel_deadline - time.monotonic())
                if remaining <= 0:
                    self.shell_ready = False
                    self.identity_ok = False
                    raise TimeoutError('未收到命令完成标记。板上状态未知，请查看原始日志并唤醒终端；不要立即断电。')
                self.cv.wait(min(remaining, 0.1))

    def run_checked(self, command, timeout=12, allow_cancel=False):
        rc, output = self.exchange(command, timeout, allow_cancel)
        if rc:
            raise RuntimeError(f'板上命令退出码 {rc}。' + output[-1200:])
        return output

    def start(self, action, options=None):
        if action not in {'probe', 'prepare', 'preflight', 'capture', 'fetch_last', 'save_sd', 'dmesg', 'release', 'prepare_stream', 'stream', 'scan', 'scan_fetch', 'scan_discard', 'replay', 'status', 'network', 'card_xml', 'card_set', 'camera_probe', 'camera_xml', 'camera_regs', 'camera_set', 'board_session',
                          'camera_get', 'camera_preset', 'snap', 'live', 'bench', 'wrap_check', 'update_sd', 'pl_probe', 'pl_load', 'pl_selftest', 'pl_push', 'pl_calib', 'pl_detect', 'pl_replay', 'boot_fetch', 'autostart_install', 'autostart_remove', 'board_reboot',
                          'scan_results', 'scan_region', 'scan_sd'}:
            raise ValueError('未知操作。')
        with self.lock:
            if action != 'replay' and (not self.connected or not self.shell_ready):
                raise ValueError('先连接并唤醒 Linux root 终端；如出现登录界面，请先用串口工具登录。')
            if self.busy and action == 'camera_set' and self.job and self.job.get('action') == 'live' and self.live.get('running'):
                o = self._check_camera_set(options if isinstance(options, dict) else {})
                if o['name'] not in self.LIVE_ADJUSTABLE:
                    raise ValueError(f"实时调试时只能改曝光、行频、数字位移、增益、黑电平、TDI 和测试图；{o['name']} 要先停止实时调试。")
                self.live_sets = [x for x in self.live_sets if x['name'] != o['name']] + [o]   # 同一参数只留最新值
                need_kick = self.live_streaming and not self.live_restart
                if need_kick:
                    self.live_restart = True
                self.event('system', f"实时调试中：{o['name']} = {o['text']} 已排队，立即暂停流写入并恢复。")
                kick = need_kick
            else:
                kick = None
        if kick is not None:
            if kick:
                self._write(b'\x03')
            return
        with self.lock:
            if self.busy:
                raise ValueError('上一个操作尚未完成。')
            if action not in {'probe', 'dmesg', 'replay', 'fetch_last', 'save_sd'} and not self.identity_ok:
                raise ValueError('先执行「检查板卡」，确认板型、内核和采集卡。')
            options = {} if options is None else options
            if not isinstance(options,dict):raise ValueError('操作参数必须是对象。')
            seconds = options.get('seconds', 30)
            processor = options.get('processor', 'stats')
            if type(seconds) is not int or not 0 <= seconds <= 300 or processor not in {'stats', 'candidates', 'pl'}:
                raise ValueError('连续时长必须为 0..300 秒，处理后端为 stats、candidates 或 pl。')
            self.stream_options = dict(seconds=seconds, processor=processor)
            if action == 'network':
                self.net_options = self._check_net_options(options)
            if action in {'pl_selftest', 'pl_push', 'pl_calib', 'pl_detect', 'pl_replay'}:
                self.pl_options = self._check_pl_options(options)
                if action == 'pl_push' and not self.pl_options['name']:
                    raise ValueError('要给出电脑上 D:/SG3000_Captures/pl_test/ 里的文件名。')
            if action == 'card_set':
                self.card_set_options = self._check_card_set(options)
            if action == 'camera_set':
                self.camera_set_options = self._check_camera_set(options)
            if action in {'snap', 'live'}:
                fetch, count = options.get('fetch', False), options.get('count', 0)
                if type(fetch) is not bool or type(count) is not int or not 0 <= count <= 10000:
                    raise ValueError('fetch 必须是 true / false，count 必须是 0..10000（0 = 直到点停止）。')
                self.snap_options = dict(fetch=fetch, count=count)
                self.live_stop = False
            if action == 'scan':
                storage, replace = options.get('storage', 'board'), options.get('replace', False)
                if storage not in {'board', 'pc', 'sd'} or type(replace) is not bool:
                    raise ValueError('整片扫描的原图去向只能是 board（留在板上，只传检测结果）、pc（整张传电脑）或 sd（存 SD 卡）。')
                if storage == 'pc' and not self.net:
                    raise ValueError('整张传到电脑要先「配置网口」；没有网线时选「留在板上」或「存 SD 卡」。')
                self.scan_options = dict(seconds=seconds, storage=storage, replace=replace)
            if action in {'scan_fetch', 'scan_discard', 'scan_sd', 'scan_results', 'scan_region'} and not self.scan.get('board_path'):
                raise ValueError('板上没有这片扫描的原图了。')
            if action in {'scan_fetch', 'scan_results', 'scan_region'} and not self.net:
                raise ValueError('要先在 设置 → 网络 里「配置并测试」网口。')
            if action == 'scan_region':
                self.region_options = self._check_region(options)
            if action in {'stream', 'replay', 'scan'}:
                self.stream = {'channel': 'recorded-replay' if action == 'replay' else 'board', 'status': 'starting'}
                self.stream_lines = ''
            self.busy = True
            self.cancel.clear()
            self.job = dict(action=action, status='running', message='正在执行', started=datetime.now().isoformat(timespec='seconds'))
            threading.Thread(target=self._job, args=(action,), daemon=True).start()

    def _job(self, action):
        try:
            result = getattr(self, '_' + action)()
            if self.cancel.is_set() and action not in {'stream', 'replay', 'scan'}:
                raise InterruptedError('已请求中断，请检查日志中的停止结果。')
            with self.lock:
                self.job.update(status='success', message=result)
            self.event('result', result)
        except Exception as exc:
            with self.lock:
                self.job.update(status='error', message=str(exc))
                if action=='stream':self._stream_unknown(str(exc))
                if action in {'scan', 'scan_fetch', 'scan_results'} and self.scan.get('phase') not in {'pending', 'done'}:
                    self.scan.update(phase='error', error=str(exc))
            self.event('error', str(exc))
        finally:
            with self.lock:
                self.busy = False

    def _probe(self):
        self.identity_ok = False
        self.use_setsid = False
        rc_s, out_s = self.exchange("command -v setsid >/dev/null && setsid -c true && echo SETSID_OK")
        self.use_setsid = rc_s == 0 and 'SETSID_OK' in out_s
        if not self.use_setsid:
            self.event('system', '板上没有可用的 setsid：Ctrl+C（停止 / 中断）可能打不断正在运行的板上程序。')
        output = self.run_checked("printf 'KERNEL='; uname -r; printf 'ARCH='; uname -m; printf 'MODEL='; tr '\\000' ' ' < /proc/device-tree/model; echo; printf 'VENDOR='; cat " + DEVICE + "/vendor; printf 'DEVICE='; cat " + DEVICE + "/device; printf 'DRIVER='; readlink " + DEVICE + "/driver; echo; printf 'SD='; test -b /dev/mmcblk0p1 && echo present")
        fields = dict(re.findall(r'^(KERNEL|ARCH|MODEL|VENDOR|DEVICE|DRIVER|SD)=(.*)$', output.replace('\r', ''), re.M))
        self.identity_ok = (fields.get('KERNEL') == KERNEL and fields.get('ARCH') == 'aarch64'
                            and 'zcu102' in fields.get('MODEL', '').lower()
                            and fields.get('VENDOR') == '0x4c54' and fields.get('DEVICE') == '0x3000')
        with self.lock:
            self.checks = dict(fields=fields, at=datetime.now().isoformat(timespec='seconds'))
        if not self.identity_ok:
            raise RuntimeError('板型、内核或 PCIe 身份不匹配；已禁止加载与采集。请查看日志。')
        return '板卡身份检查通过。尚未检查相机信号，也未运行 DMA。'

    def _prepare(self, force=False):
        """让板上程序和驱动就位，每样只做一次：
        1. 程序：/tmp/sg3000-board 里已有（开机自启拷过，或本次开机已加载过）且和那里的 SHA256SUMS 对得上，就不再碰 SD 卡；
           否则 SD 卡只读挂载、核对、拷贝（不改任何二进制，D003）。force=True（刚经网口更新过 SD）一定重拷。
        2. 版本和功能：一条命令读全，存进 checks['caps']，之后扫描 / 实时 / 吞吐都不再逐个查版本。
        3. 驱动：已按 cam_serial=1 dma_fast=1 加载就不动；没加载就加载一次（快速 DMA 申请不到 1 MiB 连续内存时驱动自己退回 64 KiB）。"""
        self.run_checked("test \"$(uname -r)\" = '" + KERNEL + "' && test \"$(cat " + DEVICE + "/vendor)\" = 0x4c54 && test \"$(cat " + DEVICE + "/device)\" = 0x3000")
        names = '|'.join(n.replace('.', '\\.') for n in BOARD_FILES)
        _, out = self.exchange(f"cat {AUTOSTART_STATUS} 2>/dev/null; cd {BOARD_DIR} 2>/dev/null && test -x sg3000-capture && test -x sg3000-stream && "
                               f"test -x sg_status && test -s SHA256SUMS && tr -d '\\r' < SHA256SUMS | grep -E ' [*]?({names})$' > .want && "
                               f"sha256sum -c .want >/dev/null 2>&1 && echo BOARD_FILES_OK", 60)
        boot = self._autostart_state(out)
        copied = False
        if force or 'BOARD_FILES_OK' not in out:
            self._copy_from_sd()
            copied = True
        elif boot.get('this_boot'):
            self.event('system', '开机自启已把程序拷到板上（SHA256 核对一致），不再从 SD 卡拷贝。')
        else:
            self.event('system', '板上已有本次开机加载过的程序（SHA256 核对一致），不再从 SD 卡拷贝。')
        caps = self._read_caps()
        for key, expected in (('capture', APP_VERSION), ('stream', STREAM_VERSION)):
            if expected not in caps[key]:
                raise RuntimeError(f'板上 {key} 程序版本不对：期望 {expected}，实际「{caps[key] or "无"}」。SD 卡上的程序可能是旧的。')
        self._load_driver_once()
        self.checks['prepared'] = True
        self.checks['stream_prepared'] = True
        self._scan_find_on_board()
        return ('已从 SD 卡校验并拷贝程序' if copied else '程序已在板上（未重复拷贝）') + \
               f"；驱动{'已加载' if self.driver.get('loaded_now') else '沿用已加载的'}（DMA {self._dma_text()}）。尚未启动采集。"

    def _copy_from_sd(self):
        """SD 卡只读挂载 → 核对 SHA256SUMS → 把有的程序拷进 /tmp/sg3000-board（连同 SHA256SUMS，下次可以免拷）→ 卸载。"""
        self.run_checked(f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; mount -t vfat -o ro /dev/mmcblk0p1 {SD_MOUNT}")
        try:
            rc, _ = self.exchange(f"test -d {SD_BUNDLE}")
            if rc:
                raise RuntimeError('SD 卡第一个分区根目录下没有 glass-capture 文件夹。按 docs/BRINGUP.md 第 1 节拷贝。')
            # 花括号不能省：校验失败时后面整组都不执行，否则板上有旧程序时末尾的 test 会把失败盖住。
            # 结果接口在后台跑着，直接覆盖会 "Text file busy"：先停掉、先删再拷；要用时再起新版（_ensure_board_server）。
            self.run_checked(f"cd {SD_BUNDLE} && test -s SHA256SUMS && tr -d '\\r' < SHA256SUMS | sha256sum -c && mkdir -p {BOARD_DIR} /run && "
                             f"{{ p=$(pidof sg3000-scan) && kill $p; for f in {' '.join(BOARD_FILES)} SHA256SUMS; do "
                             f"if [ -f $f ]; then rm -f {BOARD_DIR}/$f; cp $f {BOARD_DIR}/ || exit 1; fi; done; "
                             f"chmod 700 {BOARD_DIR}/sg* {BOARD_DIR}/board_session.sh 2>/dev/null; test -x {APP}; }}", 90)
            # 新包里没有驱动时，用旧目录里校验过的那一份
            self.run_checked(f"if [ ! -f {SD_BUNDLE}/sg3000_rx.ko ]; then cd {SD_LEGACY} && test -s SHA256SUMS && "
                             f"tr -d '\\r' < SHA256SUMS | grep ' sg3000_rx.ko$' | sha256sum -c && cp sg3000_rx.ko {BOARD_DIR}/; fi", 20)
            _, auto = self.exchange(f"test -f {SD_MOUNT}/uEnv.txt && test -f {SD_MOUNT}/sgimage.ub && echo AUTOSTART_INSTALLED; "
                                    f"cat {AUTOSTART_STATUS} 2>/dev/null", 10)
            self._autostart_state(auto)
        finally:
            self.run_checked('umount ' + SD_MOUNT, allow_cancel=True)

    def _read_caps(self):
        """一条命令读出板上各程序的版本和支持的选项，存进 checks['caps']（重启 / 重连 / 重新加载后作废）。"""
        _, out = self.exchange(
            f"cd {BOARD_DIR} && printf 'VER_CAPTURE=%s\\n' \"$(./sg3000-capture version 2>&1 | head -n1)\"; "
            f"printf 'VER_STREAM=%s\\n' \"$(./sg3000-stream --version 2>&1 | head -n1)\"; "
            f"printf 'VER_PL=%s\\n' \"$(./sg3000-pl --version 2>/dev/null | head -n1)\"; "
            f"printf 'VER_SCAN=%s\\n' \"$(./sg3000-scan --version 2>/dev/null | head -n1)\"; "
            f"printf 'OPT_STREAM=%s\\n' \"$(./sg3000-stream --help 2>&1 | grep -o -E -e '--[a-z-]+' | sort -u | tr '\\n' ' ')\"; "
            f"printf 'OPT_CAPTURE=%s\\n' \"$(./sg3000-capture --help 2>&1 | grep -o -E -e 'send-long|camera-set|bench' | sort -u | tr '\\n' ' ')\"; "
            f"test -s sg_pl.bit.bin && echo HAVE_BIT", 30)
        text = out.replace('\r', '')
        field = lambda k: (re.search(rf'^{k}=(.*)$', text, re.M) or [None, ''])[1].strip()
        caps = dict(capture=field('VER_CAPTURE'), stream=field('VER_STREAM'), pl=field('VER_PL'), scan=field('VER_SCAN'),
                    stream_opts=sorted(set(field('OPT_STREAM').split())), capture_cmds=sorted(set(field('OPT_CAPTURE').split())),
                    bitstream='HAVE_BIT' in text, at=datetime.now().isoformat(timespec='seconds'))
        with self.lock:
            self.checks['caps'] = caps
        return caps

    def _caps(self):
        """缓存的板上程序版本 / 选项；还没读过（没做初始化）就读一次。"""
        return self.checks.get('caps') or self._read_caps()

    def _need(self, what, ok, hint='用新版 dist/glass-capture「经网口更新 SD 卡」后再试。'):
        if not ok:
            raise RuntimeError(f'板上程序不支持{what}（是旧版）：{hint}')

    def _load_driver_once(self):
        """驱动只加载一次：已是 cam_serial=1 + dma_fast=1 就沿用；否则（没加载 / 参数不对）加载一次。
        旧驱动没有这两个参数时退回不带参数加载（DMA 标准模式、相机串口不可用，界面会显示）。"""
        params = os.path.dirname(CAM_SERIAL_PARAM)          # /sys/module/sg3000_rx/parameters（两个参数同目录）
        assert params == os.path.dirname(DMA_FAST_PARAM)
        rc, out = self.exchange(
            f"P={params}; d=$(basename \"$(readlink {DEVICE}/driver 2>/dev/null)\"); "
            f"if [ \"$d\" = sg3000_rx ] && [ \"$(cat $P/cam_serial 2>/dev/null)$(cat $P/dma_fast 2>/dev/null)\" = YY ]; then echo DRIVER_KEPT; "
            f"else if [ -d /sys/module/sg3000_rx ]; then rmmod sg3000_rx || exit 9; fi; k={BOARD_DIR}/sg3000_rx.ko; "
            f"insmod $k cam_serial=1 dma_fast=1 || insmod $k cam_serial=1 || insmod $k || exit 8; echo DRIVER_LOADED; "
            f"fi && test -e {DEV_NODE}; r=$?; echo CAM_SERIAL=$(cat $P/cam_serial 2>/dev/null || echo MISSING); "
            f"echo DMA_FAST=$(cat $P/dma_fast 2>/dev/null || echo MISSING); dmesg | grep -o 'ready at /dev/sg3000[^(]*([^)]*)' | tail -n 1; exit $r", 30)
        self._read_driver_params(out)
        if rc:
            raise RuntimeError('驱动没有加载成功（' + ('板上有别的程序占着采集卡' if rc == 9 else 'insmod 失败') + '）：' + out[-400:])
        with self.lock:
            self.driver = dict(self.driver, loaded_now='DRIVER_LOADED' in out)

    def _dma_text(self):
        d = self.driver or {}
        mode = d.get('mode')
        if d.get('dma_fast') == 'MISSING':
            return '标准（旧版驱动，没有快速模式）'
        if mode == 'fast':
            return '快速（每次 1 MiB）'
        if mode == 'coherent' and d.get('dma_fast') == 'Y':
            return '标准（快速模式申请不到 1 MiB 连续内存，驱动已退回 64 KiB）'
        if mode == 'coherent':
            return '标准（64 KiB）'
        return '快速（已请求）' if d.get('dma_fast') == 'Y' else '未知'

    def _status(self):
        """只读体检：驱动信息、预检五项、两个状态寄存器。不启动采集。"""
        rc, output = self.exchange(f"{STATUS_APP}; _rc=$?; printf 'CAM_SERIAL='; cat {CAM_SERIAL_PARAM} 2>/dev/null || echo MISSING; "
                                   f"printf 'DMA_FAST='; cat {DMA_FAST_PARAM} 2>/dev/null || echo MISSING; exit $_rc", 15)
        self._parse_preflight_status(output)
        self._read_driver_params(output)
        card = {}
        for name, value in re.findall(r'^CardParam (\w+)\s+(?:0x[0-9a-f]+ = )?([\d.]+)', output.replace('\r', ''), re.M):
            card[name] = float(value) if '.' in value else int(value)
        for key, pattern in (('max_transfer', r'^max_transfer\s+(\d+)'), ('poisoned', r'^poisoned\s+(\d+)'),
                             ('hdr_ready', r'^SG_HDR_READY\s+(\d+)')):
            found = re.search(pattern, output.replace('\r', ''), re.M)
            if found:
                card[key] = int(found.group(1))
        if card:
            with self.lock:
                self.checks['card'] = card
                if card.get('max_transfer'):
                    self.driver = dict(self.driver, mode='fast' if card['max_transfer'] >= 1 << 20 else 'coherent',
                                       max_transfer=card['max_transfer'])
                    self.driver['text'] = self._dma_text()
        if rc == 2:
            raise RuntimeError('打不开采集卡设备（驱动没加载，或被别的程序占用）。')
        if rc == 1:
            if 'BOTH Camera Link cables' in output:
                raise RuntimeError('预检没通过：采集卡设成了 EightyBit（双线），但第 2、3 路像素时钟没有——第二根 Camera Link 线没接上或没信号。'
                                   '接好第二根线；或者重做设备面板里的「单线模式」（相机和卡都切 Base 3 Tap）。')
            raise RuntimeError('体检完成，但预检没通过。看日志里的 Preflight FAILED 那一行和时钟位。')
        return '体检通过：驱动正常、预检五项正常。没有启动采集。'

    def _card_xml(self):
        """只读：从采集卡存储里读出卡自己的 GenICam XML，取回电脑（宽度寄存器的地址在里面）。"""
        self.event('system', '正在从采集卡存储读 XML：每次读 4 字节，可能要一两分钟，请不要中断。')
        rc, output = self.exchange(f"mkdir -p {CARD_XML_DIR} && {STATUS_APP} --card-xml {CARD_XML_DIR}", 900)
        if rc == 2:
            raise RuntimeError('打不开采集卡设备（驱动没加载，或被别的程序占用）。先做「加载程序与驱动」。')
        saved = re.search(r'CardXML saved: (\S+) \((\d+) bytes', output)
        if not saved:
            fail = re.search(r'CardXML FAILED: ([^\r\n]*)', output)
            raise RuntimeError('没读出采集卡 XML：' + (fail.group(1) if fail else output[-400:])
                               + '。把日志里 == Card XML == 那一段发给 Claude。')
        local, n, *_ = self._fetch_file_from_board(saved.group(1), CAPTURES / 'card-xml', preview=False)
        return f'采集卡 XML 已存到电脑：{local}（{n:,} 字节）。把它发给 Claude：CameraWidth 等寄存器的地址就在里面。'

    # ---- 相机（GenCP over Camera Link 串口，全部只读）--------------------------------

    def _ensure_cam_serial(self):
        """相机命令需要新驱动带 cam_serial=1。已是 Y 就不动；是 N 就重新加载（不影响采图）。"""
        rc, out = self.exchange(f"cat {CAM_SERIAL_PARAM} 2>/dev/null || echo MISSING", 10)
        state = out.replace('\r', '').strip().splitlines()[-1:] or ['']
        if state[0] == 'Y':
            return
        if state[0] == 'MISSING':
            raise RuntimeError('板上加载的是旧驱动（没有 cam_serial 参数），不能和相机通信。'
                               'SD 卡 glass-capture/ 里放新编译的 sg3000_rx.ko，再做「加载程序与驱动」。')
        # 正常情况下「加载程序与驱动」已按 cam_serial=1 dma_fast=1 加载，不会走到这里；这是别人用别的参数加载过驱动时的补救
        self.event('system', '驱动没有放开相机串口：以 cam_serial=1 dma_fast=1 重新加载一次（采图行为不变）。')
        out = self.run_checked(f"rmmod sg3000_rx && k={BOARD_DIR}/sg3000_rx.ko && (insmod $k cam_serial=1 dma_fast=1 || insmod $k cam_serial=1) && "
                               f"test -e {DEV_NODE} && test \"$(cat {CAM_SERIAL_PARAM})\" = Y && printf 'CAM_SERIAL=Y\\nDMA_FAST=' && "
                               f"(cat {DMA_FAST_PARAM} 2>/dev/null || echo MISSING) && dmesg | grep -o 'ready at /dev/sg3000[^(]*([^)]*)' | tail -n 1", 20)
        self._read_driver_params(out)

    def _camera_probe(self):
        """只读：GenCP 读相机厂商、型号、序列号、XML 清单表。"""
        self._ensure_cam_serial()
        rc, output = self.exchange(f"{APP} camera-probe 2>&1", 60)
        model = re.search(r'CameraModel=([^\r\n]*)', output)
        if rc or not model:
            raise RuntimeError('相机没有应答：' + output[-400:] + '。确认相机已上电、串口线（第一根 Camera Link 线）已接。')
        manifest = re.findall(r'CameraManifest\[\d+\][^\r\n]*', output)
        return f'相机：{model.group(1)}。XML 清单：' + ('；'.join(manifest) if manifest else '未列出')

    def _latest_camera_xml(self):
        path = getattr(self, 'camera_xml_path', None)
        if path and Path(path).exists():
            return Path(path)
        folder = CAPTURES / 'camera-xml'
        files = sorted((p for p in folder.glob('*') if p.suffix.lower() in ('.zip', '.xml')),
                       key=lambda p: p.stat().st_mtime) if folder.exists() else []
        return files[-1] if files else None

    def _camera_xml(self):
        """只读：经 GenCP 清单表从相机本身读出它的 GenICam XML，校验 SHA1，取回电脑。"""
        self._ensure_cam_serial()
        self.event('system', '正在经 Camera Link 串口从相机读 XML（115200 波特，几十 KB 约需 10–60 秒，大的几分钟），请不要中断。')
        rc, output = self.exchange(f"mkdir -p {CAMERA_XML_DIR} && {APP} camera-xml {CAMERA_XML_DIR} 2>&1", 1800)
        saved = re.search(r'CameraXML saved: (\S+) \((\d+) bytes', output)
        if rc or not saved:
            fail = re.search(r'CameraXML FAILED: ([^\r\n]*)', output)
            raise RuntimeError('没读出相机 XML：' + (fail.group(1) if fail else output[-400:])
                               + '。把日志里 CameraManifest 那几行和报错发给 Claude。')
        remote = saved.group(1)
        sha = re.search(r'CameraXML SHA1 expected ([0-9a-f]{40})', output)
        if sha:
            out = self.run_checked(f"sha1sum '{remote}'", 20)
            if sha.group(1) not in out:
                raise RuntimeError('相机 XML 的 SHA1 和相机清单里写的不一致（串口传输出错）。再读一次。')
        local, n, *_ = self._fetch_file_from_board(remote, CAPTURES / 'camera-xml', preview=False)
        self.camera_xml_path = str(local)
        return (f'相机 XML 已存到电脑：{local}（{n:,} 字节' + ('，SHA1 与相机一致' if sha else '，相机没给 SHA1') +
                '）。下一步点「读相机寄存器」核对相机实际输出格式。')

    def _camera_regs(self):
        """只读：按相机 XML 读出宽度、像素格式、Tap、CL 配置等，翻译成名字。"""
        import genicam
        xml = self._latest_camera_xml()
        if xml is None:
            raise RuntimeError('电脑上还没有相机 XML。先点「读取相机 XML」。')
        model = genicam.Model(genicam.load_xml(xml.read_bytes()))
        infos = genicam.features(model)
        args = genicam.board_args(infos)
        if not args:
            raise RuntimeError(f'{xml.name} 里找不到可直接读的标准特征（Width、PixelFormat……）。把 XML 发给 Claude。')
        self._ensure_cam_serial()
        rc, output = self.exchange(f"{APP} camera-regs {' '.join(args)} 2>&1", 300)
        if 'CameraRegs done' not in output:
            raise RuntimeError('读相机寄存器失败：' + output[-400:])
        rows = genicam.decode_board_output(infos, output)
        report = '\n'.join(f'{n:28s} {("0x%08x" % a) if a is not None else "-":>12s}  {v}' for n, a, v in rows)
        folder = CAPTURES / 'camera-xml'
        folder.mkdir(parents=True, exist_ok=True)
        out_file = folder / f"camera-regs-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
        out_file.write_text(f'# {xml.name}\n' + report + '\n\n# raw board output\n' + output, encoding='utf-8')
        self.event('system', '相机寄存器：\n' + report)
        key = {n: v for n, _, v in rows if n in ('Width', 'PixelFormat', 'ClConfiguration', 'DeviceTapGeometry',
                                                 'AcquisitionLineRate', 'ExposureTime')}
        return (f'已读相机寄存器（{len(rows)} 项，已存 {out_file}）。' +
                '；'.join(f'{k}={v}' for k, v in key.items()))

    def _board_session(self):
        """一键上板测试：板上跑 board_session.sh（测试图、实拍、DMA 吞吐、15 kHz、CPU 基准，约 4–6 分钟），取回结果包并解开。"""
        import tarfile
        rc, _ = self.exchange(f"test -f {BOARD_DIR}/board_session.sh", 10)
        if rc:
            raise RuntimeError('板上没有 board_session.sh：SD 卡里的 glass-capture/ 是旧版。用新 dist 更新 SD 卡，再做「加载程序与驱动」。')
        self.event('system', '一键上板测试开始：会重载驱动、切相机和卡到 Base 3 Tap / 16384、拍测试图、调曝光增益、测 DMA 吞吐和 15 kHz，最后测 CPU 处理速度。'
                             '全部断电可恢复，约 4–6 分钟，请不要中断。')
        rc, output = self.exchange(f"sh {BOARD_DIR}/board_session.sh 2>&1", 1800)
        saved = re.search(r'BoardSession saved: (\S+\.tar\.gz) \((\d+) bytes', output)
        if not saved:
            raise RuntimeError('一键测试没有生成结果包：' + output[-600:])
        local, n, *_ = self._fetch_file_from_board(saved.group(1), CAPTURES / 'board-session', preview=False)
        folder = Path(local).parent
        with tarfile.open(local, 'r:gz') as tar:
            # 只解普通文件、只解到 folder 里面（不用 extractall：老版本 Python 没有安全过滤）
            for member in tar.getmembers():
                target = (folder / member.name).resolve()
                if not member.isfile() or folder.resolve() not in target.parents:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
        failed = re.search(r'== Summary: (\d+) step', output)
        lines = [l.strip() for l in output.replace('\r', '').splitlines()
                 if l.strip().startswith(('StreamSummary', 'StreamHint', 'Ramp ', 'FAIL', 'SKIP', 'Bench name'))]
        head = f"一键测试完成：{failed.group(1) if failed else '?'} 步失败。结果已存到 {folder}（session.log、summary.txt、缩略图）。"
        if rc and not failed:
            raise RuntimeError(head + ' 脚本中途退出：' + output[-400:])
        return head + ' ' + '；'.join(lines[:16]) + '。把整个文件夹发给 Claude。'

    def _parse_preflight_status(self, output):
        ddr = re.search(r'DDR status\s+(\d+)', output)
        clk = re.search(r'pixel clocks\s+0x([0-9a-fA-F]+)', output)
        cl = re.search(r'CL config\s+(\d+)', output)
        if ddr and clk:
            self.checks['preflight'] = dict(at=datetime.now().isoformat(timespec='seconds'),
                                            passed='Preflight passed.' in output, known=True,
                                            ddr=int(ddr.group(1)), clocks=int(clk.group(1), 16),
                                            config=dict(cl=int(cl.group(1)) if cl else 0, color=0, depth=8)
                                            if 'Preflight passed.' in output else None,
                                            reads_confirmed=True)

    def _preflight(self):
        rc, output = self.exchange(APP + ' preflight', 15)
        self._parse_preflight(output, rc)
        if rc:
            if 'BOTH Camera Link cables' in output:
                raise RuntimeError('采集条件未满足：EightyBit 需要两根 Camera Link 线，第 2、3 路像素时钟没有。没有启动 DMA。')
            raise RuntimeError('采集条件未满足。请查看信号检查和原始输出；没有启动 DMA。')
        return '采集前检查通过。尚未启动 DMA，不能据此认定能采到图像。'

    def _parse_preflight(self, output, rc):
        match = re.search(r'DDRInitialStatus=(\d+), CameraLinkPixelClocks=0x([0-9a-fA-F]+), CL=(\d+), Color=(\d+), Depth=(\d+)', output)
        data = dict(at=datetime.now().isoformat(timespec='seconds'), passed=rc == 0, known=False)
        if match:
            ddr, clocks, cl, color, depth = match.groups()
            # Existing binary prints zero-initialized unread fields on early return.
            # Values are trusted as a complete configuration only after full success.
            data.update(known=True, ddr=int(ddr), clocks=int(clocks, 16),
                        config=dict(cl=int(cl), color=int(color), depth=int(depth)) if rc == 0 else None,
                        reads_confirmed=rc == 0 or '(-67)' in output or '(-95)' in output)
        self.checks['preflight'] = data

    def _fetch_file_from_board(self, remote_path, local_dest_dir=CAPTURES, preview=True):
        local_dest_dir = Path(local_dest_dir)
        local_dest_dir.mkdir(parents=True, exist_ok=True)
        filename = Path(remote_path).name
        local_file = local_dest_dir / filename
        temp_gz = f"/tmp/{filename}.gz"

        self.event('system', f'正在板端打包压缩：{filename} ...')
        self.run_checked(f"gzip -1 -c '{remote_path}' > '{temp_gz}'", timeout=20)

        size_str = self.run_checked(f"wc -c < '{temp_gz}'", timeout=10)
        try:
            gz_size = int(size_str.strip())
        except ValueError:
            gz_size = 0

        self.event('system', f'板端打包完成（压缩后 {gz_size:,} 字节），正在通过 USB 串口传输到电脑，请稍候...')
        transfer_timeout = max(35, int(gz_size * 2 / 5000) + 15)

        self.silent_rx = True
        try:
            rc, hex_output = self.exchange(f"{HEXDUMP} -v -e '16/1 \"%02x\" \"\\n\"' '{temp_gz}'", timeout=transfer_timeout)
        finally:
            self.silent_rx = False

        if rc:
            raise RuntimeError(f"读取板端压缩文件失败 (退出码 {rc})")

        self.exchange(f"rm -f '{temp_gz}'", timeout=5, allow_cancel=True)

        clean_hex = re.sub(r'[^0-9a-fA-F]', '', hex_output)
        if len(clean_hex) % 2 != 0:
            clean_hex = clean_hex[:-1]
        gz_bytes = bytes.fromhex(clean_hex)
        if gz_size > 0 and len(gz_bytes) != gz_size:
            self.event('system', f"提示：回传大小存在轻微偏差（期望 {gz_size:,} 字节，实际接收 {len(gz_bytes):,} 字节），尝试解包...")

        try:
            decompressed = gzip.decompress(gz_bytes)
        except Exception as dec_err:
            raise ValueError(f"图像解包校验失败（期望 {gz_size:,} 字节，接收 {len(gz_bytes):,} 字节）：{dec_err}")
        local_file.write_bytes(decompressed)
        self.event('system', f'文件已存入电脑：{local_file}（{len(decompressed):,} 字节）')

        preview_file = local_dest_dir / (local_file.stem + '_preview.png')
        width, height = 4096, 2000
        if not preview:
            return local_file, len(decompressed), gz_size, 0, 0
        try:
            from PIL import Image
            import io
            img = Image.open(io.BytesIO(decompressed))
            width, height = img.size
            if img.mode != 'L':
                img = img.convert('L')
            img.save(preview_file)
        except Exception as p_err:
            self.event('system', f'生成预览图提示: {p_err}')

        return local_file, len(decompressed), gz_size, width, height

    def _fetch_last(self):
        rc, output = self.exchange(f"ls -t {BOARD_CAPTURES}/*.pgm 2>/dev/null | head -n 1", timeout=10)
        lines = [l.strip() for l in output.strip().splitlines() if l.strip()]
        target = lines[-1] if lines else ""
        if not target or not target.startswith(BOARD_CAPTURES + '/'):
            rc_sd, output_sd = self.exchange("mkdir -p /mnt/sd && mount -t vfat /dev/mmcblk0p1 /mnt/sd 2>/dev/null; ls -t /mnt/sd/frame-*.pgm 2>/dev/null | head -n 1; umount /mnt/sd 2>/dev/null", timeout=10)
            sd_lines = [l.strip() for l in output_sd.strip().splitlines() if 'frame-' in l and l.endswith('.pgm')]
            if sd_lines:
                target_sd = sd_lines[-1]
                self.run_checked(f"mkdir -p /mnt/sd && mount -t vfat /dev/mmcblk0p1 /mnt/sd && cp '{target_sd}' {BOARD_CAPTURES}/ && umount /mnt/sd", 15)
                target = f"{BOARD_CAPTURES}/{Path(target_sd).name}"
            else:
                raise RuntimeError('板上尚未找到任何已采集的 .pgm 图像。请先点击「单帧」。')

        if self.net:
            local_file, size, w, h = self._fetch_over_network(target)
            gz_size = size
        else:
            local_file, size, gz_size, w, h = self._fetch_file_from_board(target)
        with self.lock:
            self.last_frame = dict(
                name=local_file.name,
                path=target,
                location='board-ram + local-pc',
                local_path=str(local_file),
                size_bytes=size,
                gz_bytes=gz_size,
                at=datetime.now().isoformat(timespec='seconds'),
                width=w,
                height=h
            )
        via = '网口' if self.net else f'USB 串口（压缩后 {gz_size:,} 字节）'
        return f"最新图像已回传并保存至 {local_file}（{size:,} 字节，经{via}）。"

    def _bundle_files(self):
        """读本机 dist/glass-capture/SHA256SUMS，逐个核对本机文件；返回 [(文件名, sha256)]。"""
        import hashlib
        sums = (BUNDLE_DIR / 'SHA256SUMS').read_text(encoding='ascii').splitlines()
        files = []
        for line in sums:
            m = re.fullmatch(r'([0-9a-f]{64}) [ *]?([A-Za-z0-9._-]+)', line.strip())
            if not m:
                continue
            digest, name = m.groups()
            if hashlib.sha256((BUNDLE_DIR / name).read_bytes()).hexdigest() != digest:
                raise RuntimeError(f'本机 dist/glass-capture/{name} 和 SHA256SUMS 对不上，先重新打包（tools/make_sd_bundle.py）。')
            files.append((name, digest))
        names = {n for n, _ in files}
        if not {'sg3000-capture', 'sg3000-stream', 'sg_status'} <= names:
            raise RuntimeError('本机 dist/glass-capture 不完整：缺少板上程序。')
        return files

    def _serve_bundle(self, names):
        return self._serve_files(BUNDLE_DIR, names)

    def _serve_files(self, directory, names):
        """在网口地址上临时开下载服务，只给 directory 里 names 这些文件（白名单），返回 (server, port)。"""
        import http.server
        import functools
        allowed = set(names)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self):
                if self.path.lstrip('/') not in allowed:
                    self.send_error(404)
                    return
                super().do_GET()

            def list_directory(self, path):
                self.send_error(404)

            def log_message(self, *args):
                pass

        handler = functools.partial(Handler, directory=str(directory))
        server = http.server.ThreadingHTTPServer((self.net['pc_ip'], UPDATE_PORT), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, UPDATE_PORT

    def _update_sd(self):
        """经网口把本机 dist/glass-capture 写进板上 SD 卡（不用拔卡），再从 SD 重新加载程序。
        步骤：本机核对 → 板子下载到 /tmp 并核对 → 写进 SD 的 glass-capture.new → 清缓存从卡上读回再核对
        → 旧目录改名 glass-capture.prev、新目录换上 → sync、卸载 → 「加载程序与驱动」。任何一步失败都不动旧目录。"""
        if not self.net:
            raise RuntimeError('先在 设置 → 网络 里「配置并测试」网口：程序要经网口传到板子。')
        files = self._bundle_files()
        names = [n for n, _ in files] + (['BUILD-INFO.txt'] if (BUNDLE_DIR / 'BUILD-INFO.txt').is_file() else []) + ['SHA256SUMS']
        stage, sd_new, sd_cur, sd_prev = '/tmp/sg3000-update', SD_BUNDLE + '.new', SD_BUNDLE, SD_BUNDLE + '.prev'
        server, port = self._serve_bundle(names)
        try:
            url = f"http://{self.net['pc_ip']}:{port}"
            self.run_checked(f"rm -rf {stage} && mkdir -p {stage} && cd {stage} && "
                             f"for f in {' '.join(names)}; do wget -q -O \"$f\" \"{url}/$f\" || exit 1; done && "
                             f"tr -d '\\r' < SHA256SUMS | sha256sum -c", 120)
        finally:
            server.shutdown()
            server.server_close()
        self.event('system', f'板子已从电脑下载 {len(names)} 个文件到内存并核对 SHA256。开始写 SD 卡。')
        self.run_checked(f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; "
                         f"mount -t vfat /dev/mmcblk0p1 {SD_MOUNT}", 15)
        try:
            self.run_checked(f"cd {SD_MOUNT} && rm -rf {sd_new} && mkdir {sd_new} && cp {stage}/* {sd_new}/ && sync && "
                             f"echo 3 > /proc/sys/vm/drop_caches && cd {sd_new} && tr -d '\\r' < SHA256SUMS | sha256sum -c", 60)
            self.run_checked(f"cd {SD_MOUNT} && rm -rf {sd_prev} && "
                             f"if [ -d {sd_cur} ]; then mv {sd_cur} {sd_prev}; fi && mv {sd_new} {sd_cur} && sync", 30)
        finally:
            self.run_checked(f"cd /; sync; umount {SD_MOUNT}", 15, allow_cancel=True)
        self.event('system', 'SD 卡上的 glass-capture 已更新（旧版留在 glass-capture.prev），已 sync 并卸载。开始从 SD 重新加载程序。')
        loaded = self._prepare(force=True)
        return 'SD 卡已经网口更新（旧版在 glass-capture.prev），并且 ' + loaded

    def _save_sd(self):
        """把板上内存最新的 .pgm 写入 SD 卡根目录，sync 并卸载，便于断电拔卡插回电脑读取。"""
        rc, output = self.exchange(f"ls -t {BOARD_CAPTURES}/*.pgm 2>/dev/null | head -n 1", timeout=10)
        lines = [l.strip() for l in output.strip().splitlines() if l.strip()]
        target = lines[-1] if lines else ''
        if rc or not target.startswith(BOARD_CAPTURES + '/'):
            raise RuntimeError('板上内存里还没有已采集的 .pgm 图像。请先点击「单帧」采集。')
        fname = Path(target).name
        if not re.fullmatch(r'[A-Za-z0-9._-]+\.pgm', fname):
            raise RuntimeError('板上图像文件名异常，已拒绝写入 SD 卡。')
        self.run_checked(
            f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; "
            f"mount -t vfat /dev/mmcblk0p1 {SD_MOUNT}",
            15,
        )
        try:
            out = self.run_checked(
                f"src_sz=$(wc -c < '{target}' | tr -d ' \\t') && test \"$src_sz\" -gt 0 && "
                f"cp '{target}' '{SD_MOUNT}/{fname}' && sync && "
                f"dst_sz=$(wc -c < '{SD_MOUNT}/{fname}' | tr -d ' \\t') && test \"$src_sz\" = \"$dst_sz\" && "
                f"printf 'SAVED_SD_BYTES=%s\\n' \"$dst_sz\"",
                45,
            )
        finally:
            self.run_checked(f"cd /; sync; umount {SD_MOUNT}", allow_cancel=True)
        m = re.search(r'SAVED_SD_BYTES=(\d+)', out)
        if not m:
            raise RuntimeError('写入 SD 卡后大小核对失败：' + out[-200:])
        size = int(m.group(1))
        with self.lock:
            prev = dict(self.last_frame or {})
            prev.update(
                name=fname,
                path=target,
                size_bytes=size,
                sd_saved=True,
                sd_name=fname,
                location='board-ram + sd-card + local-pc' if prev.get('local_path') else 'board-ram + sd-card',
            )
            self.last_frame = prev
        return f"已写入 SD 卡根目录（{fname}，{size:,} 字节），并完成 sync 与卸载。可断电拔卡插回电脑，到「图像 → 打开 PGM…」查看。"

    def _capture(self):
        self.last_frame = None
        name = 'frame-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6] + '.pgm'
        path = BOARD_CAPTURES + '/' + name
        rc, output = self.exchange('mkdir -p ' + BOARD_CAPTURES + ' && ' + APP + ' capture --timeout-ms 10000 --output ' + path, 25)
        self._parse_preflight(output, rc)
        saved = re.search(r'Saved complete Mono8 frame: (\d+) x (\d+), (\d+) bytes', output)
        if rc or not saved:
            raise RuntimeError('未确认生成完整图像。请查看采集和停止日志；不会显示成功预览。')
        w, h, n = (int(v) for v in saved.groups())

        with self.lock:
            self.last_frame = dict(
                name=name,
                path=path,
                location='board-ram',
                size_bytes=n,
                at=datetime.now().isoformat(timespec='seconds'),
                width=w,
                height=h
            )
        return f'完整图像采集成功！已存入板载内存：{path}（{w} × {h}，{n:,} 字节）。点「回传最新图像」传到电脑。'

    def _dmesg(self):
        self.run_checked('dmesg | tail -n 60')
        return '已读取最近 60 行内核日志。'

    # 只读：查板上 Linux 能不能在线加载 PL、要用的内核功能在不在。不写任何寄存器、不挂载、不改设置。
    PL_PROBE = (
        "ls /sys/class/fpga_manager/ 2>&1; for f in name state flags; do printf 'FPGA_%s=' $f; "
        "cat /sys/class/fpga_manager/fpga0/$f 2>&1; done",
        "zcat /proc/config.gz 2>/dev/null | grep -E 'FPGA|OF_OVERLAY|OF_CONFIGFS|CONFIG_UIO|HUGETLB|DEVMEM|DMABUF_HEAP|"
        "CONFIG_CMA|CMA_SIZE|DMA_CMA|FCLK|AFI|CONFIGFS_FS|XILINX_DMA|FW_LOADER=' || echo NO_CONFIG_GZ",
        "grep -i -E 'huge|cma' /proc/meminfo; ls -d /dev/mem /dev/uio* /dev/dma_heap/* 2>&1; "
        "command -v devmem fpgautil 2>&1; echo CMDLINE=$(cat /proc/cmdline)",
        "mount | grep -E 'configfs|debugfs'; echo CFG=$(ls /sys/kernel/config 2>&1); echo DT=$(ls /proc/device-tree/); "
        "echo AXI=$(ls /proc/device-tree/axi 2>/dev/null)",
        "echo FULL=$(ls /proc/device-tree/fpga-full 2>&1); echo AMBA_PL=$(ls -d /proc/device-tree/amba_pl* 2>&1); "
        "echo FW=$(ls /lib/firmware 2>&1 | head -20)",
        "grep -E ' pl[0-3]' /sys/kernel/debug/clk/clk_summary 2>/dev/null || echo NO_DEBUGFS_CLK; "
        "echo COMPAT=$(tr '\\0' ' ' < /proc/device-tree/compatible); free -m",
        # 现有 PL 设计里挂了什么、绑定了哪些驱动；fclk 的频率；UIO 是谁
        "for d in /proc/device-tree/amba_pl@0/*/; do echo PLNODE=$d $(tr '\\0' ' ' < $d/compatible 2>/dev/null) "
        "REG=$(od -An -tx4 $d/reg 2>/dev/null | tr -s ' '); done; echo FULLCOMPAT=$(tr '\\0' ' ' < /proc/device-tree/fpga-full/compatible)",
        "for n in 0 1 2 3; do echo FCLK$n=$(ls /sys/bus/platform/devices/fclk$n/ 2>&1 | tr '\\n' ' '); "
        "cat /sys/bus/platform/devices/fclk$n/set_rate 2>/dev/null; done; for u in /sys/class/uio/uio*; do echo UIO=$u $(cat $u/name); done",
        # PS-PL 接口位宽（AFI_FS、AFIFM 读/写控制；UG1087），fpga_manager 属性，根文件系统和内存布局。只读。
        "for a in 0xFD615000 0xFF419000 0xFD360000 0xFD360014 0xFD370000 0xFD380000 0xFD380014 0xFD390000 "
        "0xFD3A0000 0xFD3B0000 0xFF9B0000; do echo AFI_$a=$(devmem $a 32); done",
        "echo MGR=$(ls /sys/class/fpga_manager/fpga0/ | tr '\\n' ' '); echo MODS=$(ls /lib/modules 2>&1); "
        "mount | head -5; df -h / /run/media/* 2>/dev/null | head; grep -i -E 'System RAM|reserved|cma' /proc/iomem | head",
        # 开机流程：init 是谁、有哪些启动脚本、SD 有没有自动挂载、启动分区里有什么。只读。
        "echo INIT=$(readlink /sbin/init); grep -v '^#' /etc/inittab 2>/dev/null | grep -v '^$' | head -20; "
        "echo RC5=$(ls /etc/rc5.d 2>&1 | tr '\\n' ' '); echo INITD=$(ls /etc/init.d 2>&1 | tr '\\n' ' ')",
        "echo PID1=$(tr '\\0' ' ' < /proc/1/cmdline); ls /init.d | tr '\\n' ' '; echo; cat /scripts/functions 2>&1 | head -40",
        "echo APPLETS=$(busybox --list 2>&1 | tr '\\n' ' '); ls -la /bin/busybox* /sbin/switch_root 2>&1",
    )

    BOOT_DIR = CAPTURES / 'boot'                 # 板上 SD 的 image.ub 拷贝、生成的 sgimage.ub / uEnv.txt

    def _boot_fetch(self):
        """只读：把板上 SD 根目录的 image.ub（原厂启动镜像）经网口拷到电脑 BOOT_DIR，核对 SHA256。不改 SD。"""
        import hashlib
        import socket
        if not self.net:
            raise RuntimeError('先在 设置 → 网络 里「配置并测试」网口。')
        self.run_checked(f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; "
                         f"mount -t vfat -o ro /dev/mmcblk0p1 {SD_MOUNT}", 15)
        try:
            out = self.run_checked(f"cd {SD_MOUNT} && echo IMG=$(stat -c %s image.ub) $(sha256sum image.ub)", 30)
            m = re.search(r'IMG=(\d+) ([0-9a-f]{64})', out)
            if not m:
                raise RuntimeError('SD 卡上没有 image.ub：' + out[-200:])
            size, sha = int(m.group(1)), m.group(2)
            self.BOOT_DIR.mkdir(parents=True, exist_ok=True)
            dest = self.BOOT_DIR / 'image.ub'
            if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
                return f'电脑上已有同一份 image.ub（{size} 字节，SHA256 一致）：{dest}'
            srv = socket.create_server((self.net['pc_ip'], UPDATE_PORT))
            srv.settimeout(30)
            got = bytearray()

            def recv():
                try:
                    conn, _ = srv.accept()
                    with conn:
                        conn.settimeout(30)
                        while len(got) < size:
                            chunk = conn.recv(1 << 20)
                            if not chunk:
                                break
                            got.extend(chunk)
                except OSError:
                    pass
            th = threading.Thread(target=recv, daemon=True)
            th.start()
            try:
                self.run_checked(f"cd {SD_MOUNT} && nc {self.net['pc_ip']} {UPDATE_PORT} < image.ub", 120)
            finally:
                th.join(timeout=30)
                srv.close()
        finally:
            self.run_checked(f"cd /; umount {SD_MOUNT}", 15, allow_cancel=True)
        if len(got) != size or hashlib.sha256(got).hexdigest() != sha:
            raise RuntimeError(f'image.ub 传输不完整或校验不符（收到 {len(got)} / {size} 字节）。')
        dest.write_bytes(bytes(got))
        return f'已把板上 image.ub（{size} 字节，SHA256 {sha[:12]}…）拷到 {dest}。SD 卡只读挂载、未改动。'

    def _autostart_state(self, text):
        """解析「SD 上装没装开机自启」和本次开机 autostart.sh 的结果（/run/sg3000-autostart.status）。"""
        text = text.replace('\r', '')
        kv = dict(re.findall(r'^(started|programs|driver|dma|server|pl|result|finished)=(\S+)$', text, re.M))
        info = dict(installed='AUTOSTART_INSTALLED' in text, this_boot=kv or None)
        with self.lock:
            self.pl = dict(self.pl, autostart=info)
            if kv.get('pl') == 'loaded' and not self.pl.get('loaded'):
                self.pl.update(loaded=True, id=f'0x{0x53474431:08x}', at='开机自动加载')
        return info

    def _autostart_install(self):
        """开机自启：SD 根目录写入 sgimage.ub（原 image.ub + 两个启动脚本）和 uEnv.txt。原 image.ub、BOOT.BIN、boot.scr 不动。
        生成前在电脑上自检（内核/设备树逐字相同、内存盘原内容是前缀、哈希正确），写卡后读回核对 SHA256。"""
        import hashlib
        if not self.net:
            raise RuntimeError('先在 设置 → 网络 里「配置并测试」网口。')
        src = self.BOOT_DIR / 'image.ub'
        self.event('system', '先核对电脑上的 image.ub 和板上 SD 的是同一份。')
        self._boot_fetch()
        image, info = bootimg.make_sgimage(src.read_bytes())
        (self.BOOT_DIR / 'sgimage.ub').write_bytes(image)
        (self.BOOT_DIR / 'uEnv.txt').write_bytes(bootimg.UENV.encode('ascii'))
        for name, (_, data) in bootimg.OVERLAY.items():
            (self.BOOT_DIR / name.replace('/', '_')).write_bytes(data)
        names = ['sgimage.ub', 'uEnv.txt'] + [n.replace('/', '_') for n in bootimg.OVERLAY]
        sums = {n: hashlib.sha256((self.BOOT_DIR / n).read_bytes()).hexdigest() for n in names}
        (self.BOOT_DIR / 'SHA256SUMS').write_text(''.join(f'{d}  {n}\n' for n, d in sums.items()), encoding='ascii')
        stage = '/tmp/sg3000-boot'
        server, port = self._serve_files(self.BOOT_DIR, names + ['SHA256SUMS'])
        try:
            url = f"http://{self.net['pc_ip']}:{port}"
            self.run_checked(f"rm -rf {stage} && mkdir -p {stage} && cd {stage} && "
                             f"for f in {' '.join(names)} SHA256SUMS; do wget -q -O \"$f\" \"{url}/$f\" || exit 1; done && "
                             f"sha256sum -c SHA256SUMS", 120)
        finally:
            server.shutdown()
            server.server_close()
        # 两个脚本先在板上 busybox sh 里做语法检查，并试着 source 模块（不执行 run）
        mod, hook = (f"{stage}/{n.replace('/', '_')}" for n in bootimg.OVERLAY)
        self.run_checked(f"sh -n {mod} && sh -n {hook} && sh -c '. {mod} && sgauto_enabled && command -v sgauto_run' >/dev/null", 15)
        self.run_checked(f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; "
                         f"mount -t vfat /dev/mmcblk0p1 {SD_MOUNT}", 15)
        try:
            self.run_checked(f"test -f {SD_MOUNT}/image.ub && test -f {SD_MOUNT}/boot.scr && test -f {SD_BUNDLE}/autostart.sh", 10)
            # 先写 .new 再改名：任何时候 SD 上要么是完整的新文件，要么没有
            self.run_checked(f"cd {SD_MOUNT} && cp {stage}/sgimage.ub sgimage.ub.new && sync && echo 3 > /proc/sys/vm/drop_caches && "
                             f"test \"$(sha256sum < sgimage.ub.new | cut -d' ' -f1)\" = {sums['sgimage.ub']} && mv sgimage.ub.new sgimage.ub && "
                             f"cp {stage}/uEnv.txt uEnv.txt.new && sync && mv uEnv.txt.new uEnv.txt && sync && "
                             f"test \"$(sha256sum < uEnv.txt | cut -d' ' -f1)\" = {sums['uEnv.txt']}", 120)
        finally:
            self.run_checked(f"cd /; sync; umount {SD_MOUNT}", 15, allow_cancel=True)
        with self.lock:
            self.pl = dict(self.pl, autostart=dict(self.pl.get('autostart') or {}, installed=True))
        return (f"开机自启已装好：SD 根目录新增 sgimage.ub（{info['size']} 字节，原 image.ub 的内核和设备树原样、内存盘末尾加了 "
                f"{len(info['added'])} 个启动脚本）和 uEnv.txt。原 image.ub、BOOT.BIN、boot.scr 没动。"
                f"下次上电会自动：校验并拷贝程序、加载驱动、加载 PL。要撤销点「关闭开机自启」。")

    def _board_reboot(self):
        """sync 后重启板子（验证开机自启用）。重启后约 30 秒再连接；PL、驱动、网口地址都要重新来（开了自启则 PL 和驱动自动加载）。"""
        self.exchange('sync; (sleep 1; reboot) >/dev/null 2>&1 &', 10)
        with self.lock:
            self.checks = {}
            self.pl = {}
            self.net = {}
            self.identity_ok = False
        return '已请求重启板子（已 sync）。约 30 秒后重新「连接」，再「加载程序与驱动」查看开机自启结果。'

    def _autostart_remove(self):
        """撤销开机自启：删掉 SD 根目录的 uEnv.txt 和 sgimage.ub（都是我们加的），下次上电回到原厂引导。"""
        self.run_checked(f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; "
                         f"mount -t vfat /dev/mmcblk0p1 {SD_MOUNT}", 15)
        try:
            self.run_checked(f"cd {SD_MOUNT} && rm -f uEnv.txt uEnv.txt.new sgimage.ub sgimage.ub.new && sync && "
                             f"test ! -e uEnv.txt && test -f image.ub", 30)
        finally:
            self.run_checked(f"cd /; sync; umount {SD_MOUNT}", 15, allow_cancel=True)
        with self.lock:
            self.pl = dict(self.pl, autostart=dict(self.pl.get('autostart') or {}, installed=False))
        return '已关闭开机自启：删掉了 SD 根目录的 uEnv.txt 和 sgimage.ub，下次上电按原厂 image.ub 引导（本次开机已加载的 PL 不受影响）。'

    def _pl_probe(self):
        out = []
        for command in self.PL_PROBE:
            rc, text = self.exchange(command, 15)
            out.append(text)
        text = '\n'.join(out).replace('\r', '')
        found = lambda pattern: bool(re.search(pattern, text, re.M))
        info = dict(at=datetime.now().isoformat(timespec='seconds'),
                    fpga_manager=found(r'^FPGA_name=(?!.*No such)'),
                    state=(re.search(r'^FPGA_state=(.*)$', text, re.M) or [None, ''])[1].strip(),
                    overlay_configfs=found(r'CONFIG_OF_CONFIGFS=y'),
                    overlay=found(r'CONFIG_OF_OVERLAY=y'),
                    uio=found(r'CONFIG_UIO_PDRV_GENIRQ=[ym]'),
                    hugetlb=found(r'CONFIG_HUGETLBFS=y'),
                    devmem=found(r'CONFIG_DEVMEM=y'),
                    fclk=found(r'CONFIG_XILINX_FCLK=[ym]'),
                    afi=found(r'CONFIG_XILINX_AFI_FPGA=[ym]|CONFIG_FPGA_MGR_ZYNQMP_AFI|AFI_FPGA=[ym]'))
        with self.lock:
            self.checks['pl'] = info
        yes = [k for k, v in info.items() if v is True]
        return f"PL 支持只读检查完成：fpga_manager {'有' if info['fpga_manager'] else '没有'}，状态 {info['state'] or '?'}；" \
               f"具备 {', '.join(yes) or '无'}。详细输出在日志里。"

    def _release(self):
        self.run_checked('if [ -d /sys/module/sg3000_rx ]; then rmmod sg3000_rx || exit $?; fi; sync', 15)
        self.checks['prepared'] = False
        self.checks.pop('preflight', None)
        return '接收驱动已卸载，已请求同步文件。此操作不会关闭 Linux。'

    def accept_stream_line(self, line, channel):
        if 'SGSCAN {' in line:          # 边录边检的累计颗粒数（每秒一行）
            progress = self._sgscan(line, 'progress')
            if progress:
                with self.lock:
                    if self.scan.get('phase') == 'recording':
                        self.scan['live'] = progress
            return
        data=parse_telemetry(line,channel)
        if data is None:return
        with self.lock:
            if self.stream.get('status') in {'ended','error','unknown'}:return
            kind=data['event']
            started=self.stream.get('started')
            if kind=='started' and started:return
            if kind=='result' and not started:return
            if started and kind in {'result','ended'} and any(data[k]!=started[k] for k in ('source','processor')):return
            previous=self.stream.get('result')
            if kind=='result' and previous and (int(data['sequence'])<=int(previous['sequence']) or int(data['processed_total'])<=int(previous['processed_total'])):return
            if kind=='ended':
                errors=('error','source_error','processing_error','output_error','stop_error')
                if not started and all(data[k]==0 for k in errors):return
                if started and data['queue_peak']>started['queue_depth']:return
                if previous and (int(data['received'])<int(previous['sequence']) or int(data['processed'])<int(previous['processed_total'])):return
            self.stream['channel'] = channel
            self.stream['updated_at'] = datetime.now().isoformat(timespec='seconds')
            self.stream[kind] = data
            if kind == 'started': self.stream['status'] = 'running'
            elif kind == 'ended': self.stream['status'] = 'ended' if all(data[k]==0 for k in ('error','source_error','processing_error','output_error','stop_error')) else 'error'

    def _prepare_stream(self):
        if STREAM_VERSION not in self._caps()['stream']:
            raise RuntimeError('板上没有连续程序，先执行「加载程序与驱动」。')
        self.checks['stream_prepared'] = True
        return '连续程序已在板上（「加载程序与驱动」时一起拷贝的）。'

    def _stream(self):
        seconds, processor = self.stream_options['seconds'], self.stream_options['processor']
        if STREAM_VERSION not in self._caps()['stream']: raise RuntimeError('先执行「加载程序与驱动」。')
        command = (STREAM_APP + ' --source hardware --processor ' + processor + ' --seconds ' + str(seconds)
                   + ' --queue 4 --max-frame-mib 48 --emit-ms 1000')   # 16384 × 2000 一块约 31 MiB
        if processor == 'pl':
            if not self.pl.get('loaded'):
                raise RuntimeError('PL 还没加载：先执行「加载 PL」（板子重启后要重新加载）。')
            command += ' --pl-bin 3 --max-candidates 65536'
        if processor in ('candidates', 'pl'):
            if self.net:
                self._ensure_receiver()
                command += f" --tcp {self.net['pc_ip']}:{self.net['port']}"
                self.event('system', f'候选会经网口存到 {CAPTURES / "candidates"}。')
            else:
                self.event('system', '网口未配置：只能看到每块的候选个数，候选坐标不会传回电脑。')
        rc, output = self.exchange(command, seconds + 40 if seconds else float('inf'))
        ended = self.stream.get('ended', {})
        if rc or self.stream.get('status')!='ended' or any(ended.get(k)!=0 for k in ('error','source_error','processing_error','output_error','stop_error')):
            raise RuntimeError('连续接收未正常结束，请查看停止状态与原始日志。' + output[-300:])
        what = {'candidates': '候选检测（第一版算法，未对真值）', 'pl': 'PL 逐像素检测 + ARM 连颗粒（实时）'}.get(processor, '灰度统计（不是缺陷判定）')
        return '连续接收已结束，收到 ' + str(ended.get('received', '?')) + ' 块，处理 ' + str(ended.get('processed', '?')) + ' 块。处理方式：' + what + '。'

    def _check_record_result(self, rc, output):
        ended = self.stream.get('ended', {})
        if (
            rc
            or self.stream.get('status') != 'ended'
            or any(ended.get(k) != 0 for k in ('error', 'source_error', 'processing_error', 'output_error', 'stop_error'))
            or int(ended.get('id_discontinuities', 0)) != 0
            or int(ended.get('queue_full_events', 0)) != 0
        ):
            raise RuntimeError('录制未完整成功（丢块、队列满或写入错误），板上半截文件已丢弃。' + output[-300:])
        # 不锚定行首：按「停止」时终端回显的 ^C 会和这一行粘在一起（实板 "^CSAVED_PGM width=..."）
        m = re.search(r'SAVED_PGM width=(\d+) height=(\d+) bytes=(\d+) path=(\S+)', output.replace('\r', ''))
        if not m:
            raise RuntimeError('录制结束但未收到 SAVED_PGM 确认，请查看日志。' + output[-300:])
        return dict(width=int(m.group(1)), height=int(m.group(2)), bytes=int(m.group(3)), path=m.group(4))

    # ==== 整片扫描 ======================================================
    # 原理：15 kHz × 16384 = 246 MB/s，网口（千兆 ~110 MB/s）和 SD 卡（~19 MB/s）都跟不上整张原图，
    # 所以整片玻璃不丢行地录进板上内存（/tmp，约 3 GB），同时 PL 逐像素检测 + ARM 连颗粒（边录边检），
    # 结果写进板上的结果文件（sg_scanres）。默认原图留在板上，电脑只经板上结果接口（sg3000-scan，HTTP 8772，I8）
    # 取回：检测汇总、颗粒表、16 倍缩小的预览、缺陷周围的原分辨率小图；要看哪块原图再按区域请求。
    # 以后板载触控屏走的也是同一个接口。旧流程（整张传电脑 / 存 SD 卡）保留，给调试和论文对比用。
    RESULT_CROPS = 600            # 录完自动取回多少颗缺陷的小图（按 板内优先、挡光面积从大到小）
    CROP_SIZE = 64

    def _scan_state(self):
        s = dict(self.scan)
        writer = self.scan_rx
        if writer is not None:
            s.update(recv=writer.progress())
        return s

    def _board_ram_budget(self):
        """给整片扫描准备板上内存盘，返回 (可录字节数, MemAvailable KiB)。
        板上根文件系统是 initramfs（tmpfs，size = 内存的一半 ≈ 1.8 GiB，df 看不到），
        2026-12-05 实测在 1.87 GB 处 ENOSPC。所以单独挂一个 tmpfs，大小 = MemAvailable − 640 MiB
        （给系统、DMA 缓存和采集队列留余量），只在空的时候重挂；容量用 stat -f 读（df 对 rootfs 无效）。
        录制上限再留 256 MiB 给检测结果文件（每颗 48 字节，约 500 万颗）。"""
        out = self.run_checked(
            f"mkdir -p {BOARD_SCAN}; printf 'MEM_AVAIL='; awk '/^MemAvailable:/{{print $2; ok=1; exit}} /^MemFree:/{{f=$2}} END{{if(!ok) print f+0}}' /proc/meminfo; "
            f"printf 'MOUNTED='; grep -c ' {BOARD_SCAN} tmpfs ' /proc/mounts; printf 'FILES='; ls -A {BOARD_SCAN} | wc -l", 10).replace(chr(13), '')
        mem_m = re.search(r'^MEM_AVAIL=(\d+)', out, re.M)
        mounted = re.search(r'^MOUNTED=(\d+)', out, re.M)
        files = re.search(r'^FILES=\s*(\d+)', out, re.M)
        mem_kib = int(mem_m.group(1)) if mem_m else 0
        size_kib = min(mem_kib - 640 * 1024, 3_300_000)
        if size_kib < 384 * 1024:
            raise RuntimeError(f'板上可用内存不足（MemAvailable={mem_kib // 1024} MiB），先删掉板上旧扫描或重启板子。')
        if not (files and int(files.group(1)) == 0) and not (mounted and int(mounted.group(1))):
            raise RuntimeError(f'{BOARD_SCAN} 里有别的文件，拒绝挂载内存盘；请检查板上这个目录。')
        if mounted and int(mounted.group(1)):
            if files and int(files.group(1)) == 0:   # 空的：按现在的空闲内存重挂，容量跟着变
                self.run_checked(f"umount {BOARD_SCAN} && mount -t tmpfs -o size={size_kib}k,mode=0700 sg3000-scan {BOARD_SCAN}", 10)
        else:
            self.run_checked(f"mount -t tmpfs -o size={size_kib}k,mode=0700 sg3000-scan {BOARD_SCAN}", 10)
        st = self.run_checked(f"stat -f -c 'STATFS %S %a' {BOARD_SCAN}", 10)
        m = re.search(r'STATFS (\d+) (\d+)', st)
        if not m:
            raise RuntimeError('读不到板上内存盘容量（stat -f）。' + st[-200:])
        budget = int(m.group(1)) * int(m.group(2)) - 256 * 1024 * 1024
        if budget < 64 * 1024 * 1024:
            raise RuntimeError('板上内存盘空间不足，先删掉板上旧扫描。')
        return min(budget, 4_200_000_000), mem_kib

    def _scan_pending_on_board(self):
        """板上内存盘里的整片扫描（可能是上次中控台会话留下的）。返回 dict 或 None。只读文件头 27 字节。"""
        rc, out = self.exchange(f"for f in {BOARD_SCAN}/glass-*.pgm; do [ -f \"$f\" ] || continue; "
                                "printf 'PENDING %s %s ' \"$f\" $(wc -c < \"$f\"); head -c 27 \"$f\" | sed -n 2p | tr -d '\\n'; "
                                "if [ -f \"${f%.pgm}-summary.json\" ]; then echo ' RESULTS'; else echo; fi; done", 10)
        for line in out.replace('\r', '').splitlines():
            m = re.match(rf'PENDING ({re.escape(BOARD_SCAN)}/(glass-\d{{8}}-\d{{6}}(?:-\d+)?)\.pgm) (\d+) +(\d+) +(\d+)( RESULTS)?\s*$', line)
            if m:
                w, h, n = int(m.group(4)), int(m.group(5)), int(m.group(3))
                if n == 27 + w * h or n > w * h:
                    return dict(board_path=m.group(1), name=m.group(2), width=w, height=h, bytes=w * h, has_results=bool(m.group(6)))
        return None

    def _scan_find_on_board(self):
        """加载程序时顺便看一眼：板上有没有留着的扫描（中控台重启过也能接着取结果、请求原图或删除）。"""
        try:
            found = self._scan_pending_on_board()
        except Exception:
            return
        with self.lock:
            if found and self.scan.get('board_path') != found['board_path']:
                local = (SCAN_DIR / (found['name'] + '.result.json')).is_file()
                self.scan = dict(found, phase='done' if local else 'pending', storage='board' if found['has_results'] else 'pc',
                                 results_saved=local, note='中控台这次启动前就留在板上的扫描')
            elif not found and self.scan.get('board_path'):
                self.scan = dict(self.scan, board_path=None)

    def _scan_delete_board(self, name):
        if not scanlib.NAME.fullmatch(name):
            raise RuntimeError('板上扫描名不对，拒绝删除。')
        self.run_checked(f"rm -f {BOARD_SCAN}/{name}.pgm {BOARD_SCAN}/{name}-particles.bin {BOARD_SCAN}/{name}-summary.json", 15)

    @staticmethod
    def _sgscan(output, event):
        """板上 SGSCAN {...} 行（不锚定行首：可能粘在回显的 ^C 后面）。"""
        for text in reversed(re.findall(r'SGSCAN (\{[^\r\n]*\})', output)):
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if isinstance(data, dict) and data.get('event') == event:
                return data
        return None

    @staticmethod
    def _counts_text(c):
        if not c:
            return '检测结果未知'
        text = f"颗粒 {int(c.get('particles', 0)):,} 个（板内 {int(c.get('inside', 0)):,}、靠边 {int(c.get('near_edge', 0)):,}、板外 {int(c.get('outside', 0)):,}"
        if c.get('unknown'):
            text += f"、没有玻璃范围 {int(c['unknown']):,}"
        text += '）'
        if c.get('truncated_blocks'):
            text += f"；注意 {c['truncated_blocks']} 块颗粒太多被截断，结果不完整"
        return text

    def _scan(self):
        seconds, storage, replace = self.scan_options['seconds'], self.scan_options['storage'], self.scan_options['replace']
        caps = self._caps()
        if STREAM_VERSION not in caps['stream']:
            raise RuntimeError('先执行「加载程序与驱动」。')
        self._need('整片扫描（--save-pgm）', '--save-pgm' in caps['stream_opts'])
        if storage == 'board':
            self._need('边录边检（--results）', '--results' in caps['stream_opts'])
        if storage == 'pc':
            self._need('整张传电脑（send-long）', 'send-long' in caps['capture_cmds'])
        self.exchange(f"rm -f {BOARD_SCAN}/glass-*.tmp", 10)   # 上次录到一半被打断留下的临时文件
        pending = self._scan_pending_on_board()
        if pending:
            if not replace:
                with self.lock:
                    keep = self.scan if self.scan.get('name') == pending['name'] else {}
                    self.scan = dict(keep, **pending, phase=keep.get('phase') if keep.get('phase') in {'done', 'pending'} else 'pending')
                raise RuntimeError(f"板上还有上一片 {pending['name']} 的原图（占板上内存）。确认不要了再开始（会先删掉它）。")
            saved = (SCAN_DIR / (pending['name'] + '.result.json')).is_file() or (SCAN_DIR / (pending['name'] + '.pgm')).is_file()
            self._scan_delete_board(pending['name'])
            self.event('system', f"已删掉板上上一片 {pending['name']} 的原图" + ('（检测结果已存电脑）。' if saved else '（电脑上没有它的结果）。'))
        if storage == 'board' and not self.pl.get('loaded'):
            self.event('system', 'PL 还没加载（边录边检要用），先加载 PL。')
            self._pl_load()
        budget, mem_kib = self._board_ram_budget()
        card = self.checks.get('card') or {}
        width = int(card.get('CameraWidth') or 16384)
        params = (self.camera or {}).get('params') or {}
        rate = (params.get('LineRate') or {}).get('value') or card.get('LineRateHz')
        exposure = (params.get('ExposureTime') or {}).get('value')
        max_s = budget / (width * rate) if rate else None
        if seconds and max_s and seconds > max_s:
            self.event('system', f'板上内存最多录约 {max_s:.1f} 秒（{budget // 1048576} MiB），到上限会自动停并提示。')
        name = scanlib.new_name(SCAN_DIR)
        path = f'{BOARD_SCAN}/{name}.pgm'
        with self.lock:
            self.scan = dict(phase='recording', name=name, storage=storage, seconds=seconds, budget=budget,
                             line_rate=rate, exposure=exposure, width=width, max_seconds=round(max_s, 1) if max_s else None,
                             started=datetime.now().isoformat(timespec='seconds'), live=None)
            self.job['message'] = '录制中：现在让玻璃匀速通过相机，整片过去后点「停止」。'
        self.event('system', f"整片扫描开始录制（板上内存上限 {budget // 1048576} MiB"
                   + (f"，约 {max_s:.1f} 秒" if max_s else '') + '）' + ('，PL 边录边检' if storage == 'board' else '')
                   + '。现在让玻璃通过相机；整片过去后点「停止」。')
        command = (f"{STREAM_APP} --source hardware --seconds {seconds} --queue 4 --max-frame-mib 48 --block-policy strict "
                   f"--max-bytes {budget} --save-pgm {path} --emit-ms 1000")
        if storage == 'board':
            command += f" --processor pl --pl-bin 3 --max-candidates 65536 --results {BOARD_SCAN}/{name}"
        else:
            command += " --processor stats"
        rc, output = self.exchange(command, seconds + 60 if seconds else float('inf'))
        saved = self._check_record_result(rc, output)
        summary = self._sgscan(output, 'summary') if storage == 'board' else None
        if storage == 'board' and not summary:
            raise RuntimeError('长图录好了，但没收到检测汇总（SGSCAN summary），检测结果可能没写成；原图在板上。' + output[-300:])
        ended = dict(self.stream.get('ended', {}))
        w, h, n = saved['width'], saved['height'], saved['width'] * saved['height']
        limit = ended.get('limit_reached') is True
        with self.lock:
            self.scan.update(phase='pending', board_path=saved['path'], width=w, height=h, bytes=n, limit_reached=limit,
                             cancelled=bool(ended.get('cancelled')), elapsed_ms=int(ended.get('elapsed_ms', 0)),
                             queue_peak=ended.get('queue_peak'), recorded=datetime.now().isoformat(timespec='seconds'),
                             has_results=storage == 'board', results=summary, results_saved=False)
        self.cancel.clear()        # 「停止」= 玻璃已过、结束录制；之后的传输可以再按「停止」中断
        if limit:
            self.event('system', '注意：录满板上内存上限后自动停止，玻璃末尾可能没录到。')
        if storage == 'sd':
            return self._scan_to_sd()
        if storage == 'pc':
            return self._scan_send()
        if not self.net:
            with self.lock:
                self.scan.update(phase='done')
            return (f"整片扫描完成：{w} × {h}，{self._counts_text(summary)}。网口没配：颗粒位置、预览和缺陷小图都在板上，"
                    f"配好网口后点「取回结果」。原图留在板上。")
        return self._scan_results()

    def _scan_results(self):
        """经板上结果接口把检测汇总、颗粒表、16 倍预览（最暗 / 平均 / 最亮）和缺陷小图取回电脑；原图留在板上。"""
        s = dict(self.scan)
        name = s['name']
        if not s.get('has_results', True):
            raise RuntimeError('这片是不带检测录的（原图去向选了整张传电脑 / 存 SD 卡），板上没有检测结果。')
        with self.lock:
            self.scan.update(phase='fetching', error=None)
            self.job['message'] = '正在从板上取回检测结果…'
        try:
            self._ensure_board_server()
            base = f'/api/v1/scans/{name}'
            summary = json.loads(self._board_get(base + '/summary'))
            particles = self._board_get(base + '/particles', 300)
            recs = scanlib.parse_particles(particles)
            self.job['message'] = f'已取回 {len(recs):,} 颗的颗粒表，正在取 16 倍预览（板上第一次要算几秒）…'
            previews = {}
            for k in scanlib.OVERVIEW_KINDS:
                self._stop_if_cancelled()
                previews[k] = scanlib.parse_pgm(self._board_get(f'{base}/preview?kind={k}&factor={scanlib.RESULT_FACTOR}', 180))
            ids = scanlib.crop_order(recs, self.RESULT_CROPS)
            crops = []
            for i in range(0, len(ids), 200):
                self._stop_if_cancelled()
                self.job['message'] = f'正在取缺陷小图 {i} / {len(ids)}…'
                crops.append(self._board_get(f"{base}/crops?ids={','.join(map(str, ids[i:i + 200]))}&size={self.CROP_SIZE}", 120))
            meta = dict(self._scan_meta(), board_name=name, board_path=s.get('board_path'))
            path = scanlib.save_board_results(SCAN_DIR, name, meta, summary, particles, previews, crops)
        except BaseException as exc:
            with self.lock:
                self.scan.update(phase='pending', error=str(exc))
            raise
        with self.lock:
            # 每块的玻璃范围留在 result.json 里，不放进每次轮询都要传的状态
            brief = {k: v for k, v in summary.items() if not isinstance(v, list)}
            self.scan.update(phase='done', results=brief, results_saved=True, local_result=str(path), error=None)
        note = '（录满内存上限，末尾可能缺）' if s.get('limit_reached') else ''
        return (f"整片扫描完成{note}：{s.get('width')} × {s.get('height')}，{self._counts_text(summary)}。"
                f"检测结果、预览和 {len(ids)} 颗缺陷的原分辨率小图已存电脑；原图留在板上，可以框选区域取原图、整张传电脑或删除。")

    def _stop_if_cancelled(self):
        if self.cancel.is_set():
            raise InterruptedError('已中断；板上原图和结果都还在，可以再点「取回结果」。')

    def _scan_fetch(self):
        return self._scan_send()

    def _scan_sd(self):
        return self._scan_to_sd()

    def _scan_discard(self):
        name = self.scan.get('name') or ''
        if self.scan.get('board_path') != f'{BOARD_SCAN}/{name}.pgm':
            raise RuntimeError('板上文件路径不对，拒绝删除。')
        self._scan_delete_board(name)
        with self.lock:
            self.scan = dict(self.scan, phase='discarded' if not self.scan.get('results_saved') else 'done', board_path=None)
        return '已删掉板上这片扫描的原图和板上结果，板上内存已释放。' + ('电脑上的检测结果还在。' if self.scan.get('results_saved') else '')

    def _scan_meta(self):
        s = self.scan
        meta = {k: s.get(k) for k in ('width', 'height', 'line_rate', 'exposure', 'recorded', 'elapsed_ms',
                                      'limit_reached', 'cancelled', 'queue_peak', 'storage')}
        if meta['line_rate'] is None:   # 中控台重启后重传的板上旧文件：行频按现在的相机参数补（标注出来）
            params = (self.camera or {}).get('params') or {}
            meta['line_rate'] = (params.get('LineRate') or {}).get('value')
            meta['line_rate_note'] = '录制时的行频未知，这里是重传时相机的行频'
        return meta

    def _scan_send(self):
        s = dict(self.scan)
        name, path, w, h, n = s['name'], s['board_path'], s['width'], s['height'], s['bytes']
        self._need('整张传电脑（send-long）', 'send-long' in self._caps()['capture_cmds'])
        self._ensure_receiver()
        writer = scanlib.LongWriter(SCAN_DIR, name, w, h)
        with self.lock:
            self.scan_rx = writer
            self.scan.update(phase='sending', error=None)
            self.job['message'] = f'正在经网口传到电脑（{n / 1e6:.0f} MB）…'
        try:
            rc, output = self.exchange(f"{APP} send-long '{path}' --to {self.net['pc_ip']}:{self.net['port']} --rows 2000",
                                       n / 4e6 + 60)
            if rc or 'Sent long:' not in output:
                raise RuntimeError('网口传输失败；板上文件还在，可以点「整张传到电脑」重试。' + output[-300:])
            if not writer.done.wait(30):
                raise RuntimeError(f'板子说发完了，电脑只收到 {writer.lines} / {h} 行；板上文件还在，可以重试。')
            final = writer.finish()
        except BaseException as exc:
            writer.abort()
            with self.lock:
                self.scan_rx = None
                self.scan.update(phase='pending' if not s.get('results_saved') else 'done', error=str(exc))
            raise
        with self.lock:
            self.scan_rx = None
        scanlib.write_meta(SCAN_DIR, name, self._scan_meta())
        self._scan_delete_board(name)
        with self.lock:
            self.scan.update(phase='done', board_path=None, local_path=str(final))
        note = '（录满内存上限，末尾可能缺）' if s.get('limit_reached') else ''
        return f'整张原图已传到电脑{note}：{final}（{w} × {h}，{n / 1048576:.0f} MB），已从板上内存删除。'

    def _scan_to_sd(self):
        s = dict(self.scan)
        name, path, n = s['name'], s['board_path'], s['bytes'] + 27
        with self.lock:
            self.scan.update(phase='saving_sd')
            self.job['message'] = f'正在写入 SD 卡并 sync（{n / 1048576:.0f} MB，约 {n / 19e6:.0f} 秒，请勿断电）…'
        mounted = False
        try:
            self.run_checked(f"mkdir -p {SD_MOUNT}; cd /; umount {SD_MOUNT} 2>/dev/null; umount /mnt/sd* 2>/dev/null; mount -t vfat /dev/mmcblk0p1 {SD_MOUNT}", 15)
            mounted = True
            df = re.search(r'(\d+)', self.run_checked(f"df -k {SD_MOUNT} 2>/dev/null | awk 'NR>1 && NF>=4 {{v=$(NF-2)}} END{{print v+0}}'", 10))
            if df and 0 < int(df.group(1)) * 1024 < n + 16 * 1024 * 1024:
                raise RuntimeError('SD 卡剩余空间不足；板上文件还在。')
            out = self.run_checked(f"cp '{path}' '{SD_MOUNT}/{name}.pgm' && sync && printf 'SAVED_SD_BYTES=' && wc -c < '{SD_MOUNT}/{name}.pgm'",
                                   max(120, n // 4_000_000 + 60))
            got = re.search(r'SAVED_SD_BYTES=(\d+)', out)
            if not got or int(got.group(1)) != n:
                raise RuntimeError('SD 卡上的文件字节数与板上不一致；板上文件还在。')
        except BaseException as exc:
            with self.lock:
                self.scan.update(phase='pending' if not s.get('results_saved') else 'done', error=str(exc))
            raise
        finally:
            if mounted:
                self.exchange(f"cd /; sync; umount {SD_MOUNT}", 120, allow_cancel=True)
        self._scan_delete_board(name)
        with self.lock:
            self.scan.update(phase='done', board_path=None, sd_name=name + '.pgm')
        return (f"整片扫描原图已存 SD 卡：{name}.pgm（{s['width']} × {s['height']}，{n / 1048576:.0f} MB），已 sync 并卸载。"
                f"断电拔卡后把它拷到 {SCAN_DIR}，「整片扫描」列表里就能看。")

    # ---- 板上结果接口（sg3000-scan，HTTP）--------------------------------

    def _board_get(self, path, timeout=30):
        """GET 板上结果接口。不走系统代理；HTTP 错误、长度不对都报错。"""
        import urllib.error
        import urllib.request
        ip = (self.net or {}).get('board_ip')
        if not ip:
            raise RuntimeError('不知道板子的网口地址：在 设置 → 网络 里重新「配置并测试」。')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f'http://{ip}:{SCAN_PORT}{path}', timeout=timeout) as r:
                data = r.read()
                length = r.headers.get('Content-Length')
                if length is not None and int(length) != len(data):
                    raise RuntimeError(f'板上结果接口回复不完整（{len(data)} / {length} 字节）。')
                return data
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get('error', '')
            except ValueError:
                detail = ''
            raise RuntimeError(f'板上结果接口返回 {exc.code}（{detail or exc.reason}）：{path.split("?")[0]}')

    def _ensure_board_server(self):
        """板上结果接口在不在；不在就经串口在后台起一个（开机自启已经起了的话不会走到这里）。"""
        try:
            self._board_get('/api/v1/ping', 3)
            return
        except Exception:
            pass
        self._need('结果请求接口（sg3000-scan）', SCAN_VERSION in self._caps().get('scan', ''))
        self.run_checked(f"mkdir -p {BOARD_SCAN}; S=; command -v setsid >/dev/null && S=setsid; "
                         f"($S {SCAN_APP} serve --dir {BOARD_SCAN} --port {SCAN_PORT} </dev/null >{SCAN_LOG} 2>&1 &); sleep 1; cat {SCAN_LOG}", 15)
        last = None
        for _ in range(6):
            try:
                self._board_get('/api/v1/ping', 3)
                self.event('system', f"板上结果接口已启动：http://{self.net['board_ip']}:{SCAN_PORT}/api/v1/")
                return
            except Exception as exc:
                last = exc
                time.sleep(0.5)
        raise RuntimeError(f"板上结果接口（{self.net.get('board_ip')}:{SCAN_PORT}）连不上：{last}。日志里有 {SCAN_LOG} 的内容。")

    @staticmethod
    def _check_region(options):
        vals = {k: options.get(k) for k in ('x0', 'y0', 'w', 'h')}
        if any(type(v) is not int or v < 0 for v in vals.values()) or vals['w'] < 1 or vals['h'] < 1 \
                or vals['w'] > 65535 or vals['w'] * vals['h'] > 1 << 30:
            raise ValueError('区域要是非负整数 x0、y0、w、h，宽 ≤ 65535，面积 ≤ 1 GiB。')
        return vals

    def _scan_region(self):
        """把板上原图的一块（框选的区域，原分辨率）存成电脑上的一张 PGM。分条请求（每条 ≤ 32 MB），边收边写。"""
        o, s = self.region_options, dict(self.scan)
        name, W, H = s['name'], int(s['width']), int(s['height'])
        x0, y0 = min(o['x0'], W - 1), min(o['y0'], H - 1)
        w, h = min(o['w'], W - x0), min(o['h'], H - y0)
        self._ensure_board_server()
        SCAN_DIR.mkdir(parents=True, exist_ok=True)
        out = SCAN_DIR / f'{name}-x{x0}-y{y0}-{w}x{h}.pgm'
        part = out.with_name(out.name + '.partial')
        band = max(1, min(h, (32 << 20) // w))
        done = 0
        try:
            with open(part, 'wb') as f:
                f.write(f'P5\n{w} {h}\n255\n'.encode('ascii'))
                while done < h:
                    if self.cancel.is_set():
                        raise InterruptedError('已停止取原图（没有保存）。')
                    n = min(band, h - done)
                    img = scanlib.parse_pgm(self._board_get(f'/api/v1/scans/{name}/roi?x={x0}&y={y0 + done}&w={w}&h={n}&step=1', 120))
                    if img.shape != (n, w):
                        raise RuntimeError(f'板上回的区域尺寸不对：{img.shape}，期望 {(n, w)}。')
                    f.write(img.tobytes())
                    done += n
                    self.job['message'] = f'正在取原图 {done:,} / {h:,} 行…'
            os.replace(part, out)
        except BaseException:
            try:
                part.unlink()
            except OSError:
                pass
            raise
        return f'已把板上原图 x {x0}–{x0 + w - 1}、y {y0:,}–{y0 + h - 1:,}（{w} × {h}，{w * h / 1e6:.1f} MB）存到 {out}。'

    def board_roi_png(self, name, x0, y0, w, h, step=1, kind='mean'):
        """页面看原图（这片原图在板上、电脑上没有时）：向板上请求一块，转成 PNG。"""
        name = scanlib.check_name(name)
        if kind not in scanlib.OVERVIEW_KINDS or not 1 <= int(step) <= 256:
            raise ValueError('step 1..256，kind 只能是 min / mean / max。')
        data = self._board_get(f'/api/v1/scans/{name}/roi?x={int(x0)}&y={int(y0)}&w={int(w)}&h={int(h)}&step={int(step)}&kind={kind}', 60)
        return scanlib.png_bytes(scanlib.parse_pgm(data))

    def board_crop_png(self, name, pid, size=64):
        name = scanlib.check_name(name)
        data = self._board_get(f'/api/v1/scans/{name}/crop?id={int(pid)}&size={int(size)}&fmt=pgm', 30)
        return scanlib.png_bytes(scanlib.parse_pgm(data))

    # ==== 网口 ==========================================================

    # 和 board/capture/sg_mailbox.c 的 sg_mbx_write_allowed 一致（值域来自卡的 XML）
    CARD_SET_RANGES = {'CameraWidth': range(128, 65536), 'CameraHeight': range(200, 65536),
                       'DeviceTapGeometry': range(1, 11), 'ClConfiguration': (0, 1, 2, 4),
                       'CameraScanType': (0, 1)}

    @classmethod
    def _check_card_set(cls, options):
        name, value = options.get('name'), options.get('value')
        if name not in cls.CARD_SET_RANGES or type(value) is not int or value not in cls.CARD_SET_RANGES[name]:
            raise ValueError('卡参数名或数值不在卡 XML 允许的范围内。')
        return dict(name=name, value=value)

    def _card_set(self):
        """写一个卡参数（只在采集停止时；写后读回核对）。不启动采集。"""
        o = self.card_set_options
        rc, output = self.exchange(f"{APP} card-set {o['name']} {o['value']} 2>&1", 15)
        done = re.search(r'CardSet (\w+) 0x[0-9a-f]+: (\d+) -> (\d+), readback (\d+)', output)
        if rc or not done:
            raise RuntimeError('卡参数没写成：' + output[-400:])
        old, _, back = (int(x) for x in done.groups()[1:])
        return f"采集卡 {o['name']}：{old} → {back}（已读回确认）。重新「单帧」看效果；断电后恢复默认。"

    # 和板上 cam_set_check()（board/camera_ctrl/cam_set.c）一致；锁定条件和曝光上下限由板上按相机当前状态再查一次。
    CAMERA_SET_INTS = {'ClConfiguration': (0, 3), 'DeviceTapGeometry': (2, 3),
                       'TestPattern': (0, 1, 2, 3, 5), 'AnalogGain': (0, 1, 2, 3, 4),
                       'DigitalShift': (0, 1, 2, 3, 4), 'TDIStage': (0, 1), 'TDIMode': (0, 1),
                       'FFCEnable': (0, 1), 'FFCUserSetSelector': (0, 1, 2, 3), 'FFCSampleFrames': (1024, 2048),
                       'FFCCalTargetMode': (0, 1, 2), 'FFCCalTargetValue': range(0, 251),
                       'BlackLevel': range(-65536, 65537),          # 真正的范围由板上按相机报的上下限查
                       # 命令：值只能是 1。永远没有 UserSetSave / FFCUserSetSave。
                       'FFCCalFPN': (1,), 'FFCCalPRNU': (1,), 'FFCUserSetLoad': (1,)}
    CAMERA_COMMANDS = ('FFCCalFPN', 'FFCCalPRNU', 'FFCUserSetLoad')
    # 实时调试时可以边看边改的参数（都不改变图像尺寸和输出模式）。
    LIVE_ADJUSTABLE = ('ExposureTime', 'LineRate', 'DigitalShift', 'DigitalGain', 'AnalogGain', 'BlackLevel', 'TDIStage', 'TDIMode', 'TestPattern')
    CAMERA_SET_FLOATS = {'ExposureTime': (0.0, 100000.0), 'DigitalGain': (0.10, 15.99), 'LineRate': (100.0, 200000.0)}

    @classmethod
    def _check_camera_set(cls, options):
        name, value = options.get('name'), options.get('value')
        if name in cls.CAMERA_SET_INTS and type(value) is int and value in cls.CAMERA_SET_INTS[name]:
            return dict(name=name, value=value, text=str(value))
        if name in cls.CAMERA_SET_FLOATS and type(value) in (int, float):
            lo, hi = cls.CAMERA_SET_FLOATS[name]
            if (lo < value if name == 'ExposureTime' else lo <= value) and value <= hi:
                return dict(name=name, value=value, text=f'{value:g}')
        raise ValueError('相机参数不在允许范围：ClConfiguration 0/3，DeviceTapGeometry 2/3（仅 Base），'
                         'TestPattern 0/1/2/3/5，ExposureTime 微秒，DigitalGain 0.10–15.99，AnalogGain 0–4，LineRate 100–200000 Hz，'
                         'DigitalShift 0–4，TDIStage / TDIMode / FFCEnable 0/1，FFCUserSetSelector 0–3，FFCSampleFrames 1024/2048，'
                         'FFCCalTargetMode 0–2，FFCCalTargetValue 0–250，BlackLevel 整数，命令 FFCCalFPN / FFCCalPRNU / FFCUserSetLoad 只能是 1。')

    @staticmethod
    def _parse_camera_params(output):
        """把板上 CameraParam 行变成 {名字: {raw, value, min, max, unit, locked, error}}。"""
        params = {}
        for name, rest in re.findall(r'^CameraParam (\w+) ([^\r\n]*)', output.replace('\r', ''), re.M):
            item = {}
            for key, text in re.findall(r'(\w+)=(\S+)', rest):
                if key in ('value', 'min', 'max'):
                    try: item[key] = float(text)
                    except ValueError: pass
                elif key == 'raw':
                    try: item[key] = int(text, 0)
                    except ValueError: pass
                elif key == 'locked':
                    item[key] = text == '1'
                else:
                    item[key] = text
            params[name] = item
        return params

    def _store_camera_params(self, output):
        params = self._parse_camera_params(output)
        if params:
            with self.lock:
                self.camera = dict(params=params, at=datetime.now().isoformat(timespec='seconds'),
                                   partial='CameraParamAbort' in output)
        return params

    def _camera_get(self):
        """只读：一次读出相机当前全部常用参数（曝光、行频、增益、输出模式、平场校正、TDI……）。"""
        self._ensure_cam_serial()
        rc, output = self.exchange(f"{APP} camera-get 2>&1", 90)
        params = self._store_camera_params(output)
        if rc or not params:
            raise RuntimeError('没读到相机参数：' + output[-400:] + '。确认相机已上电、第一根 Camera Link 线已接。')
        bad = [n for n, v in params.items() if 'error' in v]
        return f'已读相机参数 {len(params)} 项' + (f'（{len(bad)} 项读不出：{"、".join(bad)}）' if bad else '') + '。只读，没有改动相机。'

    def _camera_set(self):
        """写相机的一个运行时参数，或发一个校正命令（都不保存，相机断电恢复）。写后读回核对，并刷新参数表。"""
        o = self.camera_set_options
        self._ensure_cam_serial()
        command = o['name'] in self.CAMERA_COMMANDS
        rc, output = self.exchange(f"{APP} camera-set {o['name']} {o['text']} --params 2>&1", 120 if command else 90)
        self._store_camera_params(output)
        if command:
            sent = re.search(r'CameraCommand (\w+) 0x[0-9a-f]+: sent, camera answered again after about (\d+) ms', output)
            if rc or not sent:
                raise RuntimeError('相机命令没执行：' + output[-500:])
            what = {'FFCCalFPN': '暗场校正（FPN）', 'FFCCalPRNU': '亮场校正（PRNU）', 'FFCUserSetLoad': '重新载入已存的平场校正数据'}[o['name']]
            return f"相机已执行{what}，约 {int(sent.group(2)) / 1000:.1f} 秒后恢复应答。校正结果只在相机内存里，断电恢复原样。采一帧看轮廓是否变平。"
        done = re.search(r'CameraSet (\w+) 0x[0-9a-f]+: (\d+) -> (\d+), readback (\d+)', output)
        if rc or not done:
            raise RuntimeError('相机参数没写成：' + output[-500:])
        state = re.search(r'CameraState ClConfiguration=(\d+).*?DeviceTapGeometry=(\d+)', output)
        old, _, back = (int(x) for x in done.groups()[1:])
        mode = {0: 'Base', 3: 'EightyBit'}
        now = (f"相机现在 ClConfiguration={state.group(1)}（{mode.get(int(state.group(1)), '?')}）、"
               f"DeviceTapGeometry={state.group(2)}。") if state else ''
        value = re.search(r'CameraValue \w+ = ([^\r\n]*)', output)
        tail = '采集卡要改成同样的模式；' if o['name'] in ('ClConfiguration', 'DeviceTapGeometry') else ''
        return (f"相机 {o['name']}：{old} → {back}（已读回确认" + (f"，= {value.group(1)}" if value else '') + "）。" + now +
                tail + '没有保存，相机断电后恢复。')

    def _camera_preset(self):
        """B 方案一键配置：相机和采集卡都切到 Base 3 Tap、宽 16384（单线），然后体检。都不保存。"""
        self._ensure_cam_serial()
        for name, value in (('ClConfiguration', 0), ('DeviceTapGeometry', 3)):
            rc, output = self.exchange(f"{APP} camera-set {name} {value}" + (' --params' if name == 'DeviceTapGeometry' else '') + " 2>&1", 90)
            self._store_camera_params(output)
            if rc or not re.search(r'CameraSet ' + name + r' 0x[0-9a-f]+: \d+ -> \d+, readback ' + str(value), output):
                raise RuntimeError(f'相机 {name} 没写成：' + output[-400:])
        rc, output = self.exchange(f"{APP} card-set CameraWidth 16384 2>&1", 15)
        if rc or not re.search(r'CardSet CameraWidth 0x[0-9a-f]+: \d+ -> 16384, readback 16384', output):
            raise RuntimeError('采集卡 CameraWidth 没写成：' + output[-400:])
        self._status()
        return '相机和采集卡都已切到 Base 3 Tap、宽 16384，体检通过。没有保存：相机或板子断电后要重做一次。'

    # ---- 采一帧 / 实时调试：采图后在板上算亮度、线轮廓和对焦指标，只把这些数字传回来 ----
    LIVE_BINS = 256

    @staticmethod
    def _parse_snapshot(output):
        text = output.replace('\r', '')
        stats = re.search(r'PGMStats \S+ (\d+)x(\d+) min=(\d+) max=(\d+) mean=([\d.]+) p1=(\d+) p50=(\d+) p99=(\d+) saturated=(\d+)', text)
        if not stats:
            return None
        w, h, lo, hi, mean, p1, p50, p99, sat = stats.groups()
        data = dict(width=int(w), height=int(h),
                    stats=dict(min=int(lo), max=int(hi), mean=float(mean), p1=int(p1), p50=int(p50), p99=int(p99), saturated=int(sat)))
        bits = re.search(r'PGMBits OR=0x([0-9a-f]+) missing=(\S+)', text)
        if bits:
            data['bits'] = dict(seen=int(bits.group(1), 16), missing=bits.group(2))
        head = re.search(r'PGMProfile bins=(\d+) width=(\d+) scale=(\d+)', text)
        if head:
            bins, scale = int(head.group(1)), int(head.group(3))
            profile = dict(bins=bins, width=int(head.group(2)))
            for key, tag in (('mean', 'PGMProfileMean'), ('min', 'PGMProfileMin'), ('max', 'PGMProfileMax')):
                values = []
                for row in re.findall(r'^' + tag + r' \d+:([ \d]*)$', text, re.M):
                    values.extend(int(v) / scale for v in row.split())
                if len(values) != bins:
                    profile = None
                    break
                profile[key] = values
            if profile:
                data['profile'] = profile
        focus = re.search(r'PGMFocus sharpness=([\d.]+) contrast=([\d.]+) edge=(\w+)(?: x=(\d+) width_px=([\d.]+) edge_contrast=([\d.]+))?', text)
        if focus:
            data['focus'] = dict(sharpness=float(focus.group(1)), contrast=float(focus.group(2)),
                                 edge=dict(x=int(focus.group(4)), width_px=float(focus.group(5)), contrast=float(focus.group(6)))
                                 if focus.group(3) == 'found' else None)
            seg = re.search(r'^PGMFocusSeg((?: [\d.]+)+)$', text, re.M)
            if seg:
                data['focus']['segments'] = [float(v) for v in seg.group(1).split()]
        return data

    def _snap_once(self, name):
        """板上采一帧到 name，算统计 / 轮廓 / 对焦指标，更新 self.live。返回 (板上路径, 解析结果)。"""
        path = BOARD_CAPTURES + '/' + name
        rc, output = self.exchange(f"mkdir -p {BOARD_CAPTURES} && {APP} capture --timeout-ms 10000 --output {path}", 30)
        self._parse_preflight(output, rc)
        saved = re.search(r'Saved complete Mono8 frame: (\d+) x (\d+), (\d+) bytes', output)
        if rc or not saved:
            raise RuntimeError('未确认生成完整图像。请查看采集和停止日志。')
        w, h, n = (int(v) for v in saved.groups())
        with self.lock:
            self.last_frame = dict(name=name, path=path, location='board-ram', size_bytes=n,
                                   at=datetime.now().isoformat(timespec='seconds'), width=w, height=h)
        rc, output = self.exchange(f"{APP} pgm-stats {path} --quick --profile {self.LIVE_BINS} 2>&1", 30)
        data = None if rc else self._parse_snapshot(output)
        if not data:
            raise RuntimeError('图已采到，但板上统计失败（板上程序可能是旧版，没有 --profile）：' + output[-300:])
        now = datetime.now().isoformat(timespec='seconds')
        with self.lock:
            history = list(self.live.get('history', []))[-119:]
            focus = data.get('focus') or {}
            history.append(dict(at=now, sharpness=focus.get('sharpness'), mean=data['stats']['mean'], max=data['stats']['max'],
                                edge_width=(focus.get('edge') or {}).get('width_px')))
            self.live = dict(data, name=name, at=now, count=self.live.get('count', 0) + 1, history=history,
                             running=self.live.get('running', False), last_set=self.live.get('last_set'))
        return path, data

    @staticmethod
    def _snapshot_text(data):
        st, focus = data['stats'], data.get('focus') or {}
        edge = focus.get('edge')
        return (f"{data['width']} × {data['height']}，灰度 {st['min']}–{st['max']}，均值 {st['mean']:.1f}"
                + (f"，饱和 {st['saturated']} 个像素" if st['saturated'] else '')
                + (f"；最强边缘 {edge['width_px']:.2f} 像素（x = {edge['x']}）" if edge else '；画面里没有明显的边缘'))

    def _snap(self):
        """采一帧：统计、轮廓、对焦指标马上显示；fetch=True 时再把整张图传回电脑。"""
        name = 'frame-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6] + '.pgm'
        _, data = self._snap_once(name)
        text = '采到一帧：' + self._snapshot_text(data) + '。'
        if self.snap_options['fetch']:
            return text + self._fetch_last()
        return text + '图在板上内存里，需要看整张图再点「保存到电脑」。'

    def accept_live_line(self, line):
        """解析板端流式对焦发回的 SGFOCUS 行并刷新 self.live。"""
        if not line.startswith('SGFOCUS ') or len(line) > 4000:
            return
        try:
            d = json.loads(line[8:])
            w, h = int(d['w']), int(d['h'])
            bins = int(d['bins'])
            pm, plo, phi = d['pm'], d['plo'], d['phi']
            if not (8 <= bins <= 256 and len(pm) == 2 * bins and len(plo) == 2 * bins and len(phi) == 2 * bins):
                return
            decode = lambda s: [int(s[i:i + 2], 16) for i in range(0, len(s), 2)]
            seen = int(d['or']) & 0xff
            missing = ','.join(str(b) for b in range(8) if not (seen >> b & 1)) or 'none'
            edge_raw = d.get('edge')
            edge = (dict(x=int(edge_raw[0]), width_px=float(edge_raw[1]), contrast=float(edge_raw[2]))
                    if isinstance(edge_raw, list) and len(edge_raw) == 3 else None)
            seg = [float(v) for v in d.get('seg', [])]
            data = dict(
                width=w,
                height=h,
                window_rows=int(d.get('rows', h)),
                stats=dict(min=int(d['min']), max=int(d['max']), mean=float(d['mean']),
                           p1=int(d['p1']), p50=int(d['p50']), p99=int(d['p99']), saturated=int(d['sat'])),
                bits=dict(seen=seen, missing=missing),
                profile=dict(bins=bins, width=w, mean=decode(pm), min=decode(plo), max=decode(phi)),
                focus=dict(sharpness=float(d['sharp']), contrast=float(d['contrast']), edge=edge, segments=seg),
            )
        except (ValueError, KeyError, TypeError):
            return
        now = datetime.now().isoformat(timespec='seconds')
        with self.lock:
            history = list(self.live.get('history', []))[-119:]
            history.append(dict(at=now, sharpness=data['focus']['sharpness'], mean=data['stats']['mean'],
                                max=data['stats']['max'], edge_width=edge['width_px'] if edge else None))
            self.live = dict(data, name='live-stream', at=now, count=self.live.get('count', 0) + 1,
                             history=history, running=self.live.get('running', False),
                             last_set=self.live.get('last_set'))

    def stop_live(self):
        """请求流式实时对焦立即停下（发送 Ctrl+C 结束 sg3000-stream 并自动恢复 CameraHeight）。"""
        with self.lock:
            if not self.busy or not self.job or self.job.get('action') != 'live':
                raise ValueError('实时调试没有在运行。')
            self.live_stop = True
            need_kick = self.live_streaming
        if need_kick:
            self._write(b'\x03')
        self.event('system', '已请求停止流式实时对焦。')

    def clear_live_history(self):
        """清空对焦曲线（换了靶标、重新开始对焦时用）。"""
        with self.lock:
            if self.live:
                self.live = dict(self.live, history=[])

    def _live(self):
        """流式实时对焦：临时切 CameraHeight=200，用 sg3000-stream --processor focus 连续吐出 SGFOCUS（~4–5 Hz，零文件 I/O）；退出时恢复原块高并保存最后一帧。"""
        caps = self._caps()
        if STREAM_VERSION not in caps['stream']:
            raise RuntimeError('先执行「加载程序与驱动」。')
        self._need('实时预览（--processor focus）', '--focus-rows' in caps['stream_opts'])

        limit = self.snap_options['count']
        saved_height = None
        rc_h, out_h = self.exchange(f"{APP} card-set CameraHeight 200 2>&1", 15)
        m_h = re.search(r'CardSet CameraHeight 0x[0-9a-f]+: (\d+) -> 200, readback 200', out_h)
        if not rc_h and m_h:
            old_h = int(m_h.group(1))
            if old_h != 200:
                saved_height = old_h
                self.event('system', f'流式对焦：采集卡 CameraHeight 已临时切为 200 行（原 {old_h} 行，停止后自动恢复）。')

        net_every = self._net_live_every()
        if net_every:
            self._ensure_receiver()
            self.event('system', f'网口实时看图：每 {net_every} 块（200 行一块）发一块原图到电脑，只留在内存、不存盘。')
        start_count = self.live.get('count', 0)
        with self.lock:
            self.live = dict(self.live, running=True)
            self.live_lines = ''
            self.net_live = dict(self.net_live, active=bool(net_every), every=net_every, _times=[])
            self.net_live_accept = bool(net_every)
        try:
            while not self.live_stop and not self.cancel.is_set():
                self._apply_live_sets()
                if self.live_stop or self.cancel.is_set():
                    break
                rem_blocks = 0
                if limit:
                    done_now = self.live.get('count', 0) - start_count
                    if done_now >= limit:
                        break
                    rem_blocks = limit - done_now
                last_name = f"live-{datetime.now().strftime('%H%M%S')}.pgm"
                last_path = f"{BOARD_CAPTURES}/{last_name}"
                self.live_restart = False
                cmd = (
                    f"mkdir -p {BOARD_CAPTURES} && {STREAM_APP} --source hardware --processor focus "
                    f"--seconds 0 --max-blocks {rem_blocks} --queue 4 --max-frame-mib 48 "
                    f"--focus-rows 200 --profile-bins 128 --emit-ms 200 --save-last {last_path}"
                )
                if net_every:
                    net_every = self._net_live_every()     # 实时中改了行频，重启流时按新行频重算
                    with self.lock:
                        self.net_live = dict(self.net_live, every=net_every)
                    cmd += f" --tcp {self.net['pc_ip']}:{self.net['port']} --tcp-frame-every {net_every}"
                with self.lock:
                    self.live_streaming = True
                    self.live_lines = ''
                try:
                    rc, output = self.exchange(cmd, float('inf'), allow_cancel=True)
                finally:
                    with self.lock:
                        self.live_streaming = False
                m_last = re.search(r'SAVED_LAST width=(\d+) height=(\d+) bytes=(\d+) path=(\S+)', output.replace('\r', ''))   # 可能紧跟在回显的 ^C 后面
                if m_last:
                    w, h, n = int(m_last.group(1)), int(m_last.group(2)), int(m_last.group(3))
                    with self.lock:
                        self.last_frame = dict(
                            name=last_name,
                            path=m_last.group(4),
                            location='board-ram',
                            size_bytes=n,
                            at=datetime.now().isoformat(timespec='seconds'),
                            width=w,
                            height=h,
                        )
                if self.live_restart:
                    continue
                if rc and not self.live_stop and not self.cancel.is_set():
                    raise RuntimeError('流式实时对焦异常结束：' + output[-300:])
                if self.live_stop or self.cancel.is_set() or (limit and (self.live.get('count', 0) - start_count) >= limit):
                    break
        finally:
            # 恢复失败（比如串口中途断了）也不能跳过下面的状态清零，否则页面一直以为实时还开着
            if saved_height is not None:
                try:
                    rc_r, out_r = self.exchange(f"{APP} card-set CameraHeight {saved_height} 2>&1", 15, allow_cancel=True)
                    if rc_r:
                        self.event('error', f'恢复 CameraHeight={saved_height} 失败，请手动检查：' + out_r[-200:])
                    else:
                        self.event('system', f'流式对焦结束：采集卡 CameraHeight 已恢复为 {saved_height} 行。')
                except Exception as exc:
                    self.event('error', f'没能恢复 CameraHeight={saved_height}（{exc}）。重新连接后做一次初始化，'
                                        '或在采集卡参数里把 CameraHeight 改回 2000。')
            with self.lock:
                self.live = dict(self.live, running=False)
                self.net_live_accept = False
                self.net_live = dict(self.net_live, active=False)
                self.live_streaming = False
                self.live_restart = False
                dropped, self.live_sets = self.live_sets, []
            if dropped:
                self.event('system', '实时调试已停止，未写入的修改作废：' + '、'.join(o['name'] for o in dropped))
        done = self.live.get('count', 0) - start_count
        return f'流式实时对焦结束，共刷新 {done} 帧（200 行窗口）。最后一帧留在板上，可以「保存到电脑」或「存到 SD 卡」。'

    def _net_live_every(self):
        """网口已配好时，按行频算每几块发一块原图，目标约 5 张/秒（一块 16384×200 = 3.3 MB，约 16 MB/s，千兆网够用）。
        网口没配返回 0：实时对焦照常跑，只是没有图。"""
        if not self.net:
            return 0
        rate = (self.camera.get('params', {}).get('LineRate') or {}).get('value') or 10000.0
        blocks_per_s = float(rate) / 200.0
        return max(1, math.ceil(blocks_per_s / NET_LIVE_FPS))

    def _apply_live_sets(self):
        """实时调试两帧之间：把排队的相机参数依次写入。写失败只记下原因，不中断实时调试。"""
        while True:
            with self.lock:
                if not self.live_sets:
                    return
                o = self.live_sets.pop(0)
            self.camera_set_options = o
            try:
                message, ok = self._camera_set(), True
            except Exception as exc:
                message, ok = str(exc), False
            with self.lock:
                self.live = dict(self.live, last_set=dict(name=o['name'], value=o['text'], ok=ok, message=message,
                                                          at=datetime.now().isoformat(timespec='seconds')))
            self.event('result' if ok else 'error', message)

    def _read_driver_params(self, output):
        """CAM_SERIAL= / DMA_FAST= 两行（模块参数）和驱动加载时的 dmesg 那一行（实际用上的 DMA 方式）。"""
        text = output.replace('\r', '')
        cam = re.search(r'^CAM_SERIAL=(\S*)', text, re.M)
        fast = re.search(r'^DMA_FAST=(\S*)', text, re.M)
        ready = re.search(r'\((?:experimental, )?(fast cached|coherent) DMA, (\d+)-byte transfers\)', text)
        if cam or fast or ready:
            with self.lock:
                d = dict(self.driver)
                if cam or fast:
                    d.update(cam_serial=cam.group(1) if cam else '', dma_fast=fast.group(1) if fast else '')
                if ready:
                    d.update(mode='fast' if ready.group(1) == 'fast cached' else 'coherent', max_transfer=int(ready.group(2)))
                d['at'] = datetime.now().isoformat(timespec='seconds')
                d['text'] = None
                self.driver = d
                self.driver['text'] = self._dma_text()

    def _wrap_check(self):
        """4 GiB 回绕实测：卡的 src_addr 是 32 位递增地址，累计 4 GiB 时有一块跨过 2^32，程序在边界处拆两段读。
        这里连续采到跨过边界后几块，让 sg3000-stream --wrap-check 把跨界那块和紧随其后那块分别与上一块逐字节比较。
        画面静止（建议开测试图）时应全为 0；不为 0 说明卡不是按 32 位自然回绕写的，拆读方式不对。"""
        self._need(' 4 GiB 回绕验证（--wrap-check）', '--wrap-check' in self._caps()['stream_opts'])
        rate = float((self.camera.get('params', {}).get('LineRate') or {}).get('value') or 10000.0)
        blocks = 1330                                   # 16384×200 一块 3276800 B，第 1311 块跨 4 GiB
        timeout = blocks / (rate / 200.0) + 60
        pattern = (self.camera.get('params', {}).get('TestPattern') or {}).get('raw')
        saved_height = None
        rc_h, out_h = self.exchange(f"{APP} card-set CameraHeight 200 2>&1", 15)
        m_h = re.search(r'CardSet CameraHeight 0x[0-9a-f]+: (\d+) -> 200, readback 200', out_h)
        if rc_h or not m_h:
            raise RuntimeError('没能把 CameraHeight 切到 200：' + out_h[-300:])
        if int(m_h.group(1)) != 200:
            saved_height = int(m_h.group(1))
        self.event('system', f'4 GiB 回绕验证：采 {blocks} 块（约 {blocks / (rate / 200.0):.0f} 秒），'
                             f'{"测试图已开" if pattern else "未开测试图，画面要保持静止"}。')
        try:
            rc, output = self.exchange(f"{STREAM_APP} --source hardware --processor stats --seconds 0 "
                                       f"--max-blocks {blocks} --queue 4 --max-frame-mib 48 --emit-ms 5000 --wrap-check",
                                       timeout, allow_cancel=True)
        finally:
            if saved_height is not None:
                try:
                    self.exchange(f"{APP} card-set CameraHeight {saved_height} 2>&1", 15, allow_cancel=True)
                except Exception as exc:
                    self.event('error', f'没能恢复 CameraHeight={saved_height}：{exc}')
        text = output.replace('\r', '')
        checks = {m.group(1): dict(block=int(m.group(2)), mismatched=int(m.group(3)), mad=float(m.group(4)))
                  for m in re.finditer(r'^WRAPCHECK kind=(\w+) block=(\d+) prev=\d+ bytes=\d+ mismatched=(\d+) mad=([\d.]+)', text, re.M)}
        wraps = re.search(r'"addr_wraps":"(\d+)"', text)
        summary = '；'.join(f"{k} 块 {v['block']}：不同 {v['mismatched']:,} 字节，平均差 {v['mad']:.3f}"
                           for k, v in checks.items())
        if rc:
            raise RuntimeError('采集没有正常结束：' + text[-600:])
        if 'wrapped' not in checks or 'after' not in checks:
            raise RuntimeError(f'没有采到跨 4 GiB 的块（addr_wraps={wraps.group(1) if wraps else "?"}）。' + summary)
        base = checks.get('baseline', {}).get('mad', 0.0)
        if pattern:   # 测试图逐字节固定：必须完全一致
            ok = all(checks[k]['mismatched'] == 0 for k in ('wrapped', 'after'))
        else:         # 实景有噪声：平均差不超过正常相邻两块（基线）的 2 倍
            ok = all(checks[k]['mad'] <= max(2 * base, 0.5) for k in ('wrapped', 'after'))
        verdict = ('通过：跨 4 GiB 的块与前一块一致，卡按 32 位地址自然回绕，拆两段读是对的。' if ok else
                   '不通过：跨 4 GiB 的块和前一块对不上，卡不是按 32 位自然回绕写的，拆读方式要改。')
        if not ok:
            raise RuntimeError(verdict + summary)
        return verdict + summary + f'（addr_wraps={wraps.group(1) if wraps else "?"}）'

    # ---------------------------------------------------------------- PL 检测核
    def _sgpl(self, output, event):
        found = re.findall(r'^SGPL (\{.*\})\s*$', output.replace('\r', ''), re.M)
        for text in reversed(found):
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if data.get('event') == event:
                return data
        return None

    def _pl_load(self):
        """在线加载 PL 比特流（fpga_manager），确认 ID。不动 BOOT.BIN；重启后要重新加载。"""
        rc, _ = self.exchange(f"test -x {PL_APP} && test -s {PL_BIT}")
        if rc:
            raise RuntimeError('板上没有 sg3000-pl 或比特流：先把新 SD 包（含 sg_pl.bit.bin）经网口更新到 SD，再「加载程序与驱动」。')
        if PL_VERSION not in self._caps()['pl']:
            raise RuntimeError(f'sg3000-pl 版本不对：期望 {PL_VERSION}。')
        rc, output = self.exchange(f"{PL_APP} load {PL_BIT} 2>&1", 60)
        data = self._sgpl(output, 'load')
        if rc or not data or not data.get('ok'):
            raise RuntimeError('PL 加载失败：' + ((data or {}).get('error') or output[-300:]))
        with self.lock:
            self.pl = dict(self.pl, loaded=True, id=data.get('id'), at=datetime.now().isoformat(timespec='seconds'))
        return f"PL 已加载：ID {data.get('id')}，PL 缓冲区物理地址 {data.get('phys')}。"

    def _pl_source(self, source):
        """PL 操作用的板上图像：最新一帧 / 整片扫描 / 从电脑传上来的图。"""
        if source == 'scan':
            path = self.scan.get('board_path')
            if not path:
                raise RuntimeError('板上没有整片扫描：先在「整片扫描」里录一次。')
        elif source == 'pushed':
            path = self.pl.get('pushed')
            if not path:
                raise RuntimeError('还没有从电脑传图到板上：先执行「传图到板上」。')
        else:
            path = (self.last_frame or {}).get('path')
            if not path or (self.last_frame or {}).get('location') != 'board-ram':
                raise RuntimeError('板上内存里没有最新一帧：先点「单帧」采一帧。')
        if not re.fullmatch(r'/tmp/[A-Za-z0-9._/-]+\.pgm', path):
            raise RuntimeError('板上图像路径异常，已拒绝。')
        return path

    def _pl_push(self):
        """把电脑 D:/SG3000_Captures/pl_test/ 里的一张 PGM 经网口传到板上内存（/tmp），给 PL 自检、板上标定离线用。"""
        if not self.net:
            raise RuntimeError('先在 设置 → 网络 里「配置并测试」网口。')
        name = self.pl_options['name']
        local = CAPTURES / 'pl_test' / name
        if not local.is_file():
            raise RuntimeError(f'电脑上没有 {local}。')
        size = local.stat().st_size
        out = self.run_checked("awk '/^MemAvailable:/{print $2}' /proc/meminfo", 10)
        avail = int(re.findall(r'\d+', out)[-1]) * 1024 if re.findall(r'\d+', out) else 0
        if avail < size + (768 << 20):
            raise RuntimeError(f'板上可用内存 {avail >> 20} MiB，不够放 {size >> 20} MiB 的图（还要给 PL 缓冲和系统留余量）。')
        server, port = self._serve_files(local.parent, [name])
        dest = f"{BOARD_CAPTURES}/{name}"
        try:
            t0 = time.time()
            self.run_checked(f"mkdir -p {BOARD_CAPTURES} && rm -f {dest} {dest}.part && "
                             f"wget -q -O {dest}.part http://{self.net['pc_ip']}:{port}/{name} && mv {dest}.part {dest} && "
                             f"test $(stat -c %s {dest}) -eq {size}", 60 + size / 4e6)
            dt = time.time() - t0
        finally:
            server.shutdown()
            server.server_close()
        with self.lock:
            self.pl = dict(self.pl, pushed=dest)
        return f'已把 {name}（{size / 1e6:.0f} MB）传到板上内存 {dest}，用时 {dt:.0f} s（{size / 1e6 / max(dt, 0.1):.1f} MB/s）。'

    def _pl_calib(self):
        """板上标定：PL 在整张图上找暗点，ARM 认点阵、拟合（sg3000-pl calib）。结果和电脑版同一套规则。"""
        import calib as caliblib
        o = self.pl_options
        path = self._pl_source(o['source'])
        out = path[:-4] + '-calib.json'
        rc, output = self.exchange(f"{PL_APP} calib {path} --line-rate {o['line_rate']} --out {out} 2>&1", 900, allow_cancel=True)
        data = self._sgpl(output, 'calib')
        if not data:
            raise RuntimeError('板上标定没有结果：' + output[-400:])
        res = data.get('result') or {}
        if rc or not data.get('ok') or not res.get('ok'):
            raise RuntimeError(f"板上标定失败：{res.get('error') or data.get('error') or ''}（找到暗点 {data.get('dots')} 个）")
        res['warnings'] = caliblib.warnings_for(res)
        with self.lock:
            self.pl = dict(self.pl, calib=dict(res, file=path, board_json=out, dots=data.get('dots'), pl_s=data.get('pl_s'),
                                               fit_s=data.get('fit_s'), all_s=data.get('all_s'), rows=data.get('rows')))
        return (f"板上标定完成（{data.get('rows')} 行，暗点 {data.get('dots')} 个，认进点阵 {res['dots_on_lattice']} 个，"
                f"PL {data.get('pl_s', 0):.1f} s + 拟合 {data.get('fit_s', 0):.1f} s，共 {data.get('all_s', 0):.1f} s）："
                f"横向 {res['um_per_px']:.4f} µm/像素，纵向 {res['um_per_row']:.4f} µm/行，相机倾斜 {res['camera_tilt_deg']:.2f}°。"
                + (' 告警：' + ' '.join(res['warnings']) if res['warnings'] else ''))

    def _pl_replay(self):
        """文件当作连续流、按 2000 行一块走实时处理器（--processor pl 同一份代码）：核对结果、测每块耗时。"""
        o = self.pl_options
        path = self._pl_source(o['source'])
        out = path[:-4] + '-replay.csv'
        rc, output = self.exchange(f"{PL_APP} replay {path} --bin {o['bin']} --out {out} 2>&1", 900, allow_cancel=True)
        data = self._sgpl(output, 'replay')
        if rc or not data or not data.get('ok'):
            raise RuntimeError('板上回放失败：' + ((data or {}).get('error') or output[-400:]))
        with self.lock:
            self.pl = dict(self.pl, replay=dict(data, board_csv=out))
        return (f"回放完成：{data['rows']} 行 {data['blocks']} 块，颗粒 {data['particles']} 个；每块平均 {data['process_ms']:.0f} ms"
                f"（拷贝 {data['copy_ms']:.0f}、等 PL {data['pl_wait_ms']:.0f}、连颗粒 {data['feed_ms']:.0f}），最长 {data['process_ms_max']:.0f} ms。")

    def _pl_detect(self):
        """板上整张图检测：PL 逐像素 + ARM 连颗粒，颗粒表存在板上（sg3000-pl detect）。"""
        o = self.pl_options
        path = self._pl_source(o['source'])
        out = path[:-4] + '-particles.csv'
        rc, output = self.exchange(f"{PL_APP} detect {path} --bin {o['bin']} --out {out} 2>&1", 900, allow_cancel=True)
        data = self._sgpl(output, 'detect')
        if rc or not data or not data.get('ok'):
            raise RuntimeError('板上检测失败：' + ((data or {}).get('error') or output[-400:]))
        with self.lock:
            self.pl = dict(self.pl, detect=dict(data, board_csv=out))
        return (f"板上检测完成：{data['rows']} 行，暗颗粒 {data['dark']} 个、亮颗粒 {data['bright']} 个；"
                f"PL {data['pl_mpx_s']:.0f} Mpx/s，含读文件和连颗粒整体 {data['total_mpx_s']:.0f} Mpx/s（相机满速要 246）。颗粒表在板上 {out}。")

    def _pl_selftest(self):
        """同一批行 PL 和 ARM 参考实现各跑一遍、逐字比对；同时测 PL 速度。"""
        o = self.pl_options
        path = self._pl_source(o['source'])
        cmd = f"{PL_APP} selftest {path} --bin {o['bin']}" + (f" --rows {o['rows']}" if o['rows'] else '') + ('' if o['arm'] else ' --no-arm')
        rc, output = self.exchange(cmd + ' 2>&1', 900, allow_cancel=True)
        data = self._sgpl(output, 'selftest')
        if not data:
            raise RuntimeError('PL 自检没有结果：' + output[-400:])
        with self.lock:
            self.pl = dict(self.pl, selftest=data)
        speed = f"PL {data['pl_mpx_s']:.0f} Mpx/s（相机满速要 246）"
        if data.get('arm_checked'):
            speed += f"，ARM 参考 {data['arm_mpx_s']:.0f} Mpx/s"
        if rc or not data.get('ok'):
            raise RuntimeError(f"PL 自检不通过：{data.get('error') or ''} 不一致 {data.get('mismatches')} 处"
                               f"（第一处在第 {data.get('first_bad_group')} 组）。{speed}。")
        check = 'PL 与 ARM 参考实现输出逐字一致' if data.get('arm_checked') else '只跑了 PL（没有和 ARM 比对）'
        return (f"PL 自检通过：{data['rows']} 行、{data['groups']} 组，{check}；命中字 {data['hit_words']} 个。{speed}。")

    @staticmethod
    def _check_pl_options(options):
        source = options.get('source', 'frame')
        bin_ = options.get('bin', 3)
        rows = options.get('rows', 0)
        arm = options.get('arm', True)
        rate = options.get('line_rate', 10000)
        name = str(options.get('name', ''))
        if source not in {'frame', 'scan', 'pushed'} or bin_ not in {1, 3} or type(rows) is not int or not 0 <= rows <= 2000000 \
                or type(arm) is not bool or not isinstance(rate, (int, float)) or not 0 < rate <= 100000:
            raise ValueError('PL 参数：source 为 frame/scan/pushed，bin 为 1 或 3，rows 为 0..2000000，arm 为布尔，line_rate 为 0..100000。')
        if name and not re.fullmatch(r'[A-Za-z0-9._-]{1,80}\.pgm', name):
            raise ValueError('文件名只能用字母数字和 ._-，以 .pgm 结尾。')
        return dict(source=source, bin=bin_, rows=rows, arm=arm, line_rate=float(rate), name=name)

    def _bench(self):
        """板上 CPU 基准（不碰采集卡）：各处理环节一个核的速度，是 15 kHz 数据率的多少倍。"""
        rc, output = self.exchange(f"{APP} bench 2>&1", 180)
        rows = [dict(name=n, ms=float(ms), mbps=float(mbps), x15k=float(x), extra=extra.strip())
                for n, ms, mbps, x, extra in re.findall(r'^Bench name=(\w+) ms=([\d.]+) MBps=([\d.]+) x15k=([\d.]+)([^\r\n]*)', output.replace('\r', ''), re.M)]
        if rc or not rows:
            raise RuntimeError('基准没有跑出来（板上程序可能是旧版）：' + output[-300:])
        with self.lock:
            self.bench = rows
        slow = [r['name'] for r in rows if r['x15k'] < 1]
        return 'CPU 基准完成：' + '；'.join(f"{r['name']} {r['mbps']:.0f} MB/s（{r['x15k']:.2f}×）" for r in rows) + \
               ('。一个核跟不上 15 kHz 的环节：' + '、'.join(slow) if slow else '。各环节一个核都跟得上 15 kHz') + '。'

    @staticmethod
    def _check_net_options(options):
        pc, board = str(options.get('pc_ip', '')).strip(), str(options.get('board_ip', '')).strip()
        try:
            ipaddress.IPv4Address(pc)
            if board:
                ipaddress.IPv4Address(board)
        except ValueError:
            raise ValueError('IP 地址格式不对，应类似 192.168.1.10。板子 IP 可以留空（板子已有地址时）。')
        if pc == board:
            raise ValueError('电脑和板子不能用同一个 IP。')
        return dict(pc_ip=pc, board_ip=board)

    def _ensure_receiver(self):
        if self.receiver is not None and self.receiver.running:
            return
        layout = rx_tcp.Layout(CAPTURES, CAPTURES / 'candidates', CAPTURES / 'status.jsonl')
        self.receiver = rx_tcp.Receiver(layout, self._on_net_message, lambda text: self.event('system', text),
                                        frame_hook=self._net_live_hook)
        try:
            self.receiver.start('0.0.0.0', NET_PORT)
        except OSError as exc:
            self.receiver = None
            raise RuntimeError(f'电脑上 {NET_PORT} 端口打不开（可能被别的程序占用）：{exc}')
        self.event('system', f'电脑端网口接收已启动，端口 {NET_PORT}，存到 {CAPTURES}。')

    def _net_live_hook(self, seq, block_id, width, height, pixels):
        """接收线程调用：实时对焦期间的原图只替换内存里的最新一块，不写盘。返回 False 则照常落盘。
        整片扫描传输期间，分块交给 LongWriter 直接写进长图文件（出错抛异常，连接随之断开）。"""
        writer = self.scan_rx
        if writer is not None:
            return writer.frame(block_id, width, height, pixels)
        if not self.net_live_accept:
            return False
        now = time.monotonic()
        with self.lock:
            prev = self.net_live
            times = [t for t in prev.get('_times', []) if now - t < 3] + [now]
            fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) >= 2 and times[-1] > times[0] else None
            self.net_live_frame = (width, height, bytes(pixels))
            self.net_live = dict(seq=seq, block_id=block_id, width=width, height=height,
                                 at=datetime.now().isoformat(timespec='milliseconds'),
                                 count=prev.get('count', 0) + 1, fps=round(fps, 1) if fps else None,
                                 every=prev.get('every'), active=True, _times=times[-15:])
        return True

    def net_live_meta(self):
        with self.lock:
            return dict({k: v for k, v in self.net_live.items() if not k.startswith('_')},
                        configured=bool(self.net), live=bool(self.live.get('running')))

    def net_live_image(self, kind, x0=0, width=1024):
        """网口最新一块 → PNG 字节。kind='overview'：整行宽按列平均缩到约 2048 宽；
        kind='roi'：从 x0 开始取 width 列，原始分辨率（不缩放，页面里按最近邻放大）。"""
        import io
        import numpy as np
        from PIL import Image
        with self.lock:
            frame = self.net_live_frame
        if frame is None:
            raise ValueError('还没有收到网口实时图。')
        w, h, data = frame
        img = np.frombuffer(data, dtype=np.uint8).reshape(h, w)
        if kind == 'overview':
            factor = max(1, w // 2048)
            usable = (w // factor) * factor
            out = img[:, :usable].reshape(h, usable // factor, factor).mean(axis=2).astype(np.uint8)
        elif kind == 'roi':
            width = max(16, min(int(width), 4096, w))
            x0 = max(0, min(int(x0), w - width))
            out = np.ascontiguousarray(img[:, x0:x0 + width])
        else:
            raise ValueError('kind 只能是 overview 或 roi。')
        buf = io.BytesIO()
        Image.fromarray(out, mode='L').save(buf, format='PNG', compress_level=1)
        return buf.getvalue()

    def net_live_save(self):
        """把内存里当前这一块存成一张 PGM（只存这一张，用户点了才存）。"""
        with self.lock:
            frame, meta = self.net_live_frame, dict(self.net_live)
        if frame is None:
            raise ValueError('还没有收到网口实时图。')
        w, h, data = frame
        CAPTURES.mkdir(parents=True, exist_ok=True)
        path = CAPTURES / f"netlive-{datetime.now().strftime('%Y%m%d-%H%M%S')}-b{meta.get('block_id', 0)}.pgm"
        rx_tcp.write_new(path, f"P5\n{w} {h}\n255\n".encode('ascii') + data)
        self.event('system', f'已保存当前网口实时图：{path}（{w} × {h}）')
        return str(path)

    def _on_net_message(self, kind, seq, block_id, text, path):
        with self.cv:
            if kind == rx_tcp.TYPE_FRAME:
                self.net_frames.append(path)
                self.cv.notify_all()
            elif kind == rx_tcp.TYPE_CANDIDATES:
                self.net_candidates += 1
        if kind == rx_tcp.TYPE_FRAME or (kind == rx_tcp.TYPE_CANDIDATES and not text.startswith('0 candidates')):
            self.event('net', f'#{seq} 块 {block_id}：{text}')

    def _wait_net_frame(self, before, timeout):
        deadline = time.monotonic() + timeout
        with self.cv:
            while len(self.net_frames) == before or (self.net_frames and self.net_frames[-1] is None):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('板子说发出去了，但电脑在规定时间内没收到完整的图。')
                self.cv.wait(min(remaining, 0.2))
            return self.net_frames[-1]

    def _network(self):
        """配置板子网口 → 电脑开始监听 → 板子发一张 4×1 的测试图 → 电脑确认收到且内容一致。"""
        o = self.net_options
        self.net = {}
        if APP_VERSION not in self.run_checked(APP + ' version'):
            raise RuntimeError('先执行「加载程序与驱动」：网口测试要用新版 sg3000-capture。')
        self._ensure_receiver()
        show = 'if command -v ip >/dev/null; then ip -4 addr show dev eth0; else ifconfig eth0; fi'
        # 板子每次重启 eth0 都没有地址（DHCP 拿不到）。没填板子 IP 又没地址时，自动用电脑同网段的 .20
        if not o['board_ip'] and 'inet ' not in self.run_checked(show):
            pc = ipaddress.IPv4Address(o['pc_ip'])
            auto = ipaddress.IPv4Address((int(pc) & 0xFFFFFF00) | (21 if int(pc) & 0xFF == 20 else 20))
            o = dict(o, board_ip=str(auto))
            self.event('system', f'板子网口还没有地址（刚重启过），自动设为 {auto}（和电脑 {pc} 同一网段）。')
        # 板上可能只有 ifconfig（BusyBox），也可能有 ip（iproute2），两种都支持
        if o['board_ip']:
            b = o['board_ip']
            self.run_checked(f"if command -v ip >/dev/null; then ip link set eth0 up && "
                             f"(ip -4 addr show dev eth0 | grep -q 'inet {b}/' || ip addr add {b}/24 dev eth0); "
                             f"else ifconfig eth0 {b} netmask 255.255.255.0 up; fi")
        shown = self.run_checked(show)
        addr = re.search(r'inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)', shown)
        if not addr:
            raise RuntimeError('板子网口 eth0 没有拿到 IP 地址，网口没法用。')
        if not o['board_ip']:
            o = dict(o, board_ip=addr.group(1))     # 板子本来就有地址：记下来，结果接口要用
        before = len(self.net_frames)
        rc, output = self.exchange(f"printf 'P5\\n4 1\\n255\\nABCD' > {BOARD_DIR}/nettest.pgm && "
                                   f"{APP} send {BOARD_DIR}/nettest.pgm --to {o['pc_ip']}:{NET_PORT}", 20)
        if rc and 'unreachable' in output:
            raise RuntimeError(f"板子到电脑 {o['pc_ip']} 没有路由（Network is unreachable）：板子 IP {o['board_ip'] or '?'} "
                               f"和电脑不在同一网段，或板子网口没起来。" + output[-200:])
        if rc:
            raise RuntimeError(f"板子连不上电脑 {o['pc_ip']}:{NET_PORT}。依次检查：网线是否插在板子网口和电脑之间；"
                               f"电脑网卡 IP 是否是 {o['pc_ip']}、和板子同一网段；Windows 防火墙是否允许 Python 接收连接。"
                               + output[-300:])
        path = self._wait_net_frame(before, 5)
        data = Path(path).read_bytes()
        Path(path).unlink()
        if not data.endswith(b'ABCD'):
            raise RuntimeError('收到的测试图内容不对，网口数据有错。')
        self.net = dict(o, port=NET_PORT)
        return f"网口已通：板子 → 电脑 {o['pc_ip']}:{NET_PORT}。之后回传图像、连续候选都走网口。"

    def _fetch_over_network(self, target):
        before = len(self.net_frames)
        rc, output = self.exchange(f"{APP} send '{target}' --to {self.net['pc_ip']}:{self.net['port']}", 60)
        sent = re.search(r'Sent frame: (\d+) x (\d+), (\d+) bytes', output)
        if rc or not sent:
            raise RuntimeError('网口发送失败。可以重新做「配置网口」，或清空网口设置后走串口。' + output[-400:])
        path = Path(self._wait_net_frame(before, 30))
        final = CAPTURES / Path(target).name
        if not final.exists():
            os.replace(path, final)
            path = final
        w, h, n = (int(v) for v in sent.groups())
        self._make_preview(path)
        self.event('system', f'图像已经网口存入电脑：{path}（{n:,} 字节）')
        return path, n, w, h

    @staticmethod
    def _make_preview(pgm_path):
        try:
            from PIL import Image
            img = Image.open(pgm_path)
            img.convert('L').save(Path(pgm_path).with_name(Path(pgm_path).stem + '_preview.png'))
        except Exception:
            pass

    def _replay(self):
        path = Path(__file__).resolve().parents[1] / 'evidence' / 'synthetic-stream.jsonl'
        self.event('system', '离线回放：记录来自合成图像的软件测试，不连接硬件。')
        for line in path.read_text(encoding='utf-8').splitlines():
            if self.cancel.wait(0.35):
                self.stream['status'] = 'replay-stopped'
                return '离线回放已停止。'
            self.accept_stream_line(line, 'recorded-replay')
        return '离线回放完成；未读取相机或运行板上 DMA。'
