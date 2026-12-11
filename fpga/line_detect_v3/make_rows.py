"""从一张整片扫描 PGM 截取测试用的行：python make_rows.py SCAN.pgm 起始行 行数 rows.bin（宽 16384）"""
import os, sys
import numpy as np
path, first, count, dst = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
W = 16384
with open(path, 'rb') as f:
    head = f.read(64)
offset = os.path.getsize(path) % W            # PGM 头长度（像素区是 W 的整数倍）
if not head.startswith(b'P5') or not 0 < offset < 64:
    sys.exit('not a 16384-wide P5 PGM')
np.memmap(path, np.uint8, 'r', offset + first * W, (count, W)).tofile(dst)
