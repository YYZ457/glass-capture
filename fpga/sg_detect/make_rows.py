"""从整片扫描 PGM 里截一段连续行，给 HLS 测试平台用。
python make_rows.py 扫描.pgm 起始行 行数 输出.bin"""
import sys


def header(f):
    fields = []
    while len(fields) < 4:
        line = f.readline()
        if not line:
            raise ValueError('PGM 头不完整')
        line = line.split(b'#')[0]
        fields += line.split()
    if fields[0] != b'P5' or int(fields[3]) != 255:
        raise ValueError('只支持 8 位 P5')
    return int(fields[1]), int(fields[2]), f.tell()


src, start, rows, out = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
with open(src, 'rb') as f:
    w, h, off = header(f)
    if w != 16384 or start + rows > h:
        raise SystemExit(f'图像 {w}×{h}，要的行 {start}..{start + rows} 超出范围或宽度不是 16384')
    f.seek(off + start * w)
    data = f.read(rows * w)
with open(out, 'wb') as g:
    g.write(data)
print(f'{rows} 行 × {w} → {out}')
