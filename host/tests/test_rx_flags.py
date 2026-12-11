"""网口候选消息的 flags：bit1（PL 检测，行坐标为有符号、相对本块首行）、bit2（后跟玻璃范围）要能正确解码；未知位要报错。"""
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'receiver'))
import rx_tcp  # noqa: E402


def payload(flags, rows):
    body = b''.join(struct.pack('<iiiiIIff', x0, y0, x1, y1, 9, 40, (x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1 in rows)
    return struct.pack('<II', len(rows), flags) + body


def test_signed_rows():
    items, flags = rx_tcp.decode_candidates_ex(payload(2, [(100, -4, 104, 3), (9000, 1990, 9003, 2001)]))
    assert flags == 2
    assert items[0]['bbox'] == [100, -4, 104, 3] and items[1]['bbox'] == [9000, 1990, 9003, 2001]
    assert rx_tcp.decode_candidates(payload(3, [(1, -1, 2, 2)]))[1] is True


def test_unknown_flag_rejected():
    with pytest.raises(rx_tcp.ProtocolError):
        rx_tcp.decode_candidates_ex(payload(8, []))
    with pytest.raises(rx_tcp.ProtocolError):                 # bit2 但没带玻璃范围
        rx_tcp.decode_candidates_ex(payload(4, []))


def test_store_marks_signed_rows(tmp_path):
    layout = rx_tcp.Layout.under(tmp_path)
    text, path = rx_tcp.store(layout, rx_tcp.TYPE_CANDIDATES, 1, 7, payload(2, [(5, -2, 8, 4)]))
    import json
    doc = json.loads(path.read_text(encoding='utf-8'))
    assert doc['rows'] == 'relative-to-block-signed' and doc['candidates'][0]['bbox'][1] == -2


def glass_tail(roi_x0=600, roi_x1=16000, left=(1, 480, 600, 1), right=(1, 16200, 16000, 1)):
    """25 个 i32，顺序同 board/transport/tx_tcp.c put_glass。左右各 state edge inner kind held jumped。"""
    v = [3, 250, 150, 1, left[1], left[3], left[2], 0, 0, 0, 0,
         left[0], left[1], left[2], left[3], 0, 0, right[0], right[1], right[2], right[3], 0, 0, roi_x0, roi_x1]
    return struct.pack('<25i', *v)


def test_glass_trailer_and_classes(tmp_path):
    rows = [(100, 0, 104, 3), (700, 5, 704, 8), (8000, 1, 8004, 4), (16100, 2, 16104, 5)]
    raw = payload(2 | 4, rows) + glass_tail()
    items, flags, glass = rx_tcp.decode_candidates_full(raw)
    assert flags == 6 and glass['roi_x0'] == 600 and glass['roi_x1'] == 16000
    assert glass['det_left'] == [480, 1, 600] and glass['det_right'] is None and glass['left']['state'] == 1
    assert [i['glass'] for i in items] == ['outside', 'near_edge', 'inside', 'outside']
    layout = rx_tcp.Layout.under(tmp_path)
    _, path = rx_tcp.store(layout, rx_tcp.TYPE_CANDIDATES, 2, 9, raw)
    import json
    doc = json.loads(path.read_text(encoding='utf-8'))
    assert doc['glass']['final'] is False and doc['glass_counts'] == {'outside': 2, 'near_edge': 1, 'inside': 1}
    assert len(doc['candidates']) == 4                         # 只标，不删
