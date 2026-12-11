"""rx_tcp · 电脑端接收板子经网口发来的数据（I6 协议）。

职责：监听端口 → 按 32 字节头拆消息 → 校验 → 落盘
  类型 1 原图块 → OUT/frames/<序号>_<block_id>.pgm
  类型 2 候选   → OUT/candidates/<序号>_<block_id>.json
  类型 3 状态   → 追加到 OUT/status.jsonl
不做任何检测。一次只接一个板子连接；连接断了就等下一个。
例外：Receiver 可以带 frame_hook，原图块先交给它；它返回 True 表示已在内存里处理（实时看图），
这一块就不落盘。CRC / 序号 / 尺寸校验照做。
中控台里用的是同一份代码（Receiver 类，后台线程）。
任何校验失败（魔数、版本、类型、长度、CRC）都断开这条连接，不尝试"跳过坏消息"。

对端：board/transport/tx_tcp.c
用法：python -I host/receiver/rx_tcp.py --port 8770 --out runtime/
"""
import argparse
import json
import os
import time
import socket
import struct
import sys
import threading
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "detect"))
import glass_roi  # noqa: E402  玻璃范围分类（和板上 sg_glass 逐位一致）

HEADER_SIZE = 32
HEADER = struct.Struct("<4sHHQIIII")   # 魔数 版本 类型 序号 block_id 负载长度 CRC 保留
MAGIC = b"GCAP"
VERSION = 1
TYPE_FRAME, TYPE_CANDIDATES, TYPE_STATUS = 1, 2, 3
CANDIDATE = struct.Struct("<6I2f")     # x0 y0 x1 y1 area peak cx cy，32 字节
MAX_PAYLOAD = 64 * 1024 * 1024
MAX_STATUS = 64 * 1024


class ProtocolError(Exception):
    pass


def recv_exact(conn, n):
    """收满 n 字节；对方在消息边界正常断开返回 None，消息中途断开算协议错误。"""
    chunks, got = [], 0
    while got < n:
        part = conn.recv(min(n - got, 1 << 20))
        if not part:
            if got == 0:
                return None
            raise ProtocolError(f"connection closed mid-message ({got}/{n} bytes)")
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


def parse_header(raw):
    magic, version, kind, seq, block_id, length, crc, reserved = HEADER.unpack(raw)
    if magic != MAGIC:
        raise ProtocolError(f"bad magic {magic!r}")
    if version != VERSION:
        raise ProtocolError(f"unsupported version {version}")
    if kind not in (TYPE_FRAME, TYPE_CANDIDATES, TYPE_STATUS):
        raise ProtocolError(f"unknown type {kind}")
    if length > MAX_PAYLOAD or (kind == TYPE_STATUS and length > MAX_STATUS):
        raise ProtocolError(f"payload too large: {length}")
    if reserved != 0:
        raise ProtocolError("reserved field not zero")
    return kind, seq, block_id, length, crc


def decode_frame(payload):
    if len(payload) < 8:
        raise ProtocolError("frame payload too short")
    width, height = struct.unpack_from("<II", payload)
    if width == 0 or height == 0 or width * height != len(payload) - 8:
        raise ProtocolError(f"frame size mismatch: {width}x{height} vs {len(payload) - 8} bytes")
    return width, height, payload[8:]


FLAG_TRUNCATED, FLAG_SIGNED_ROWS, FLAG_GLASS = 1, 2, 4
SIGNED_ROWS = struct.Struct("<4i")
GLASS = struct.Struct("<25i")          # 玻璃范围（bit2），见 I6_board_host.md
GLASS_NEAR_COLUMNS = 200               # 离有边一侧的 ROI 边界不到这么多列（≈1 mm）算"靠边"
GLASS_CLASS = {glass_roi.OUTSIDE: "outside", glass_roi.NEAR_EDGE: "near_edge", glass_roi.INSIDE: "inside"}


def decode_glass(raw):
    """100 字节 → 和 glass_roi.GlassRoi.end_block() 一样的字典（det_* 没找到为 None），可直接交给 glass_roi.finalize / classify。"""
    v = GLASS.unpack(raw)
    det = lambda f, e, k, i: [e, k, i] if f else None
    side = lambda st, e, i, k, h, j: dict(state=st, edge=e, inner=i, kind=k, held=h, jumped=j)
    return dict(index=v[0], rows_used=v[1], level=v[2], det_left=det(*v[3:7]), det_right=det(*v[7:11]),
                left=side(*v[11:17]), right=side(*v[17:23]), roi_x0=v[23], roi_x1=v[24])


def decode_candidates_full(payload):
    """返回 (候选列表, flags, 玻璃范围或 None)。负载：u32 count、u32 flags、count × 32 字节[、bit2 时 100 字节玻璃范围]。
    flags bit0 截断；bit1 行坐标是相对本块首行的有符号 32 位（板上 PL 检测：颗粒跨块不切开，可能从前一块开始，y0 为负）；
    bit2 后跟本块玻璃范围（板上流式临时结果），每个候选按它标 glass = outside / near_edge / inside（只标，不删）。"""
    if len(payload) < 8:
        raise ProtocolError("candidate payload too short")
    count, flags = struct.unpack_from("<II", payload)
    if flags & ~(FLAG_TRUNCATED | FLAG_SIGNED_ROWS | FLAG_GLASS):
        raise ProtocolError(f"unknown candidate flags 0x{flags:x}")
    tail = GLASS.size if flags & FLAG_GLASS else 0
    if len(payload) != 8 + count * CANDIDATE.size + tail:
        raise ProtocolError("candidate count does not match payload length")
    glass = decode_glass(payload[8 + count * CANDIDATE.size:]) if tail else None
    items = []
    for i in range(count):
        off = 8 + i * CANDIDATE.size
        x0, y0, x1, y1, area, peak, cx, cy = CANDIDATE.unpack_from(payload, off)
        if flags & FLAG_SIGNED_ROWS:
            x0, y0, x1, y1 = SIGNED_ROWS.unpack_from(payload, off)
        item = {"bbox": [x0, y0, x1, y1], "area": area, "peak": peak, "cx": round(cx, 3), "cy": round(cy, 3)}
        if glass is not None:
            item["glass"] = GLASS_CLASS[glass_roi.classify(glass, cx, GLASS_NEAR_COLUMNS)]
        items.append(item)
    return items, flags, glass


def decode_candidates_ex(payload):
    """返回 (候选列表, flags)。见 decode_candidates_full。"""
    items, flags, _ = decode_candidates_full(payload)
    return items, flags


def decode_candidates(payload):
    """返回 (候选列表, 是否截断)。"""
    items, flags = decode_candidates_ex(payload)
    return items, bool(flags & FLAG_TRUNCATED)


def write_new(path, data):
    """先写临时文件再改名；目标已存在就报错，绝不覆盖。"""
    tmp = path.with_name(path.name + ".partial")
    with open(tmp, "xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink()


class Layout:
    """落盘位置。命令行默认 OUT/frames、OUT/candidates、OUT/status.jsonl；
    中控台把原图直接放进采集目录（和串口回传的图放在一起）。"""

    def __init__(self, frames, candidates, status):
        self.frames, self.candidates, self.status = Path(frames), Path(candidates), Path(status)
        self.frames.mkdir(parents=True, exist_ok=True)
        self.candidates.mkdir(parents=True, exist_ok=True)

    @classmethod
    def under(cls, out):
        out = Path(out)
        return cls(out / "frames", out / "candidates", out / "status.jsonl")


def store(layout, kind, seq, block_id, payload, prefix=""):
    """校验并落盘一条消息，返回 (说明文字, 落盘路径或 None)。"""
    name = f"{prefix}{seq:010d}_{block_id}"
    if kind == TYPE_FRAME:
        width, height, pixels = decode_frame(payload)
        path = layout.frames / f"{name}.pgm"
        write_new(path, f"P5\n{width} {height}\n255\n".encode("ascii") + pixels)
        return f"frame {width}x{height} -> {path}", path
    if kind == TYPE_CANDIDATES:
        items, flags, glass = decode_candidates_full(payload)
        truncated = bool(flags & FLAG_TRUNCATED)
        doc = {"schema_version": "board-candidates-v0", "sequence": seq, "block_id": block_id,
               "bbox_convention": "half-open", "connectivity": 8, "decision": "unknown",
               "truncated": truncated, "count": len(items), "candidates": items}
        if flags & FLAG_SIGNED_ROWS:
            doc["rows"] = "relative-to-block-signed"     # PL 检测：颗粒跨块不切开，y 可为负
            doc["area_unit"] = "pixel"
        if glass is not None:
            doc["glass"] = dict(glass, near_columns=GLASS_NEAR_COLUMNS, final=False)   # 流式临时结果；整片收尾用 glass_roi.finalize
            doc["glass_counts"] = {k: sum(i["glass"] == k for i in items) for k in GLASS_CLASS.values()}
        path = layout.candidates / f"{name}.json"
        write_new(path, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
        roi = ""
        if glass is not None:
            c = doc["glass_counts"]
            roi = (f", glass x {glass['roi_x0']}-{glass['roi_x1']} (inside {c['inside']}, near edge {c['near_edge']}, "
                   f"outside {c['outside']})")
        return f"{len(items)} candidates{' (TRUNCATED)' if truncated else ''}{roi} -> {path}", path
    text = payload.decode("utf-8")
    if "\n" in text:
        raise ProtocolError("status must be a single line")
    status = json.loads(text)                     # 必须是合法 JSON
    with open(layout.status, "a", encoding="utf-8") as f:
        f.write(json.dumps({"sequence": seq, "block_id": block_id, "status": status},
                           ensure_ascii=False) + "\n")
    return "status", None


def serve_connection(conn, layout, on_message, prefix="", frame_hook=None):
    """处理一个连接直到对方正常关闭。on_message(kind, seq, block_id, 说明, 路径)。
    frame_hook(seq, block_id, width, height, pixels) 返回 True：原图只留在内存，不落盘、不回调 on_message。"""
    last_seq = 0
    while True:
        raw = recv_exact(conn, HEADER_SIZE)
        if raw is None:
            return
        kind, seq, block_id, length, crc = parse_header(raw)
        if seq != last_seq + 1:
            raise ProtocolError(f"sequence jump {last_seq} -> {seq}")
        payload = recv_exact(conn, length) if length else b""
        if payload is None:
            raise ProtocolError("connection closed before payload")
        if zlib.crc32(payload) != crc:
            raise ProtocolError(f"CRC mismatch on message {seq}")
        last_seq = seq
        if kind == TYPE_FRAME and frame_hook is not None:
            width, height, pixels = decode_frame(payload)
            if frame_hook(seq, block_id, width, height, pixels):
                continue
        text, path = store(layout, kind, seq, block_id, payload, prefix)
        on_message(kind, seq, block_id, text, path)


class Receiver:
    """后台线程版，给中控台用：start() 开始监听，stop() 停止。一次服务一个连接。"""

    def __init__(self, layout, on_message, on_event=lambda text: None, frame_hook=None):
        self.layout, self.on_message, self.on_event = layout, on_message, on_event
        self.frame_hook = frame_hook
        self.server = None
        self.thread = None
        self.connections = 0
        self.started = time.strftime("%Y%m%d-%H%M%S")

    def start(self, host="0.0.0.0", port=8770):
        if self.server is not None:
            return
        self.server = socket.create_server((host, port))
        self.server.settimeout(0.5)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        server, self.server = self.server, None
        if server is not None:
            server.close()
        if self.thread is not None:
            self.thread.join(timeout=2)

    @property
    def running(self):
        return self.server is not None

    def _loop(self):
        while self.server is not None:
            try:
                conn, peer = self.server.accept()
            except (socket.timeout, OSError):
                continue
            self.connections += 1
            # 带上接收器启动时刻：中控台重启后编号从头数，也不会和上次的文件重名（重名会报错断开，绝不覆盖）
            prefix = f"net{self.started}-{self.connections:04d}-"
            with conn:
                conn.settimeout(30)
                try:
                    serve_connection(conn, self.layout, self.on_message, prefix, self.frame_hook)
                    self.on_event(f"网口连接 {peer[0]} 正常结束。")
                except (ProtocolError, UnicodeDecodeError, ValueError, OSError) as e:
                    self.on_event(f"网口连接 {peer[0]} 出错断开：{e}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="I6 receiver")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--out", type=Path, default=Path("runtime"))
    parser.add_argument("--once", action="store_true", help="处理完一个连接就退出（测试用）")
    args = parser.parse_args(argv)

    layout = Layout.under(args.out)

    def show(kind, seq, block_id, text, path):
        print(f"#{seq} block {block_id}: {text}", flush=True)

    with socket.create_server((args.host, args.port), reuse_port=False) as server:
        print(f"rx_tcp listening on {args.host}:{args.port}, writing to {args.out}", file=sys.stderr)
        while True:
            conn, peer = server.accept()
            print(f"connected: {peer[0]}:{peer[1]}", file=sys.stderr)
            error = None
            with conn:
                try:
                    serve_connection(conn, layout, show)
                except (ProtocolError, UnicodeDecodeError, ValueError, OSError) as e:
                    error = e
            print(f"disconnected: {error or 'clean close'}", file=sys.stderr)
            if args.once:
                return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())
