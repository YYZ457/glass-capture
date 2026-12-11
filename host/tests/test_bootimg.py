"""开机自启镜像（host/console/bootimg.py）：生成的 sgimage.ub 内核/设备树逐字不变、内存盘原内容是前缀、哈希正确、脚本纯 ASCII。
用合成的 FIT 测；电脑上有板子的 image.ub 拷贝（D:/SG3000_Captures/boot/image.ub）时顺便用真文件测。"""
import gzip
import hashlib
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'host' / 'console'))
import bootimg  # noqa: E402
from bootimg import Node  # noqa: E402


def cpio(files):
    out = b''
    for i, (name, mode, data) in enumerate(files, 1):
        out += bootimg._cpio_one(name, mode, i, data, 0)
    out += bootimg._cpio_one('TRAILER!!!', 0, 0, b'', 0)
    return out + b'\0' * ((512 - len(out) % 512) % 512)


def fit(ramdisk, signed=False):
    root = Node('')
    root.props = [['description', b'test fit\0'], ['#address-cells', b'\0\0\0\1']]
    images, confs = Node('images'), Node('configurations')
    for name, typ, data in (('kernel-1', b'kernel', b'K' * 1000), ('fdt-1', b'flat_dt', b'D' * 77), ('ramdisk-1', b'ramdisk', ramdisk)):
        n = Node(name)
        n.props = [['data', data], ['type', typ + b'\0'], ['compression', b'none\0']]
        h = Node('hash-1')
        h.props = [['value', hashlib.sha256(data).digest()], ['algo', b'sha256\0']]
        n.children = [h]
        images.children.append(n)
    confs.props = [['default', b'conf-1\0']]
    c = Node('conf-1')
    c.props = [['kernel', b'kernel-1\0'], ['fdt', b'fdt-1\0'], ['ramdisk', b'ramdisk-1\0']]
    if signed:
        c.children = [Node('signature-1')]
    confs.children = [c]
    root.children = [images, confs]
    return bootimg.build_fdt(root)


BASE = [('init', 0o100755, b'#!/bin/sh\n'), ('init.d', 0o40755, b''), ('init.d/99-finish', 0o100755, b'x\n'),
        ('etc', 0o40755, b''), ('etc/passwd', 0o100644, b'root::0:0\n')]


def test_overlay_scripts_are_ascii_and_small():
    for name, (mode, data) in bootimg.OVERLAY.items():
        data.decode('ascii')
        assert b'\r' not in data and mode == 0o100755
    bootimg.UENV.encode('ascii')
    assert 'image.ub' in bootimg.UENV and 'bootm 0x10000000' in bootimg.UENV


@pytest.mark.parametrize('gz', [True, False])
def test_make_sgimage(gz):
    raw = cpio(BASE)
    src = fit(gzip.compress(raw, mtime=0) if gz else raw)
    out, info = bootimg.make_sgimage(src)
    root, _ = bootimg.parse_fdt(out)
    orig, _ = bootimg.parse_fdt(src)
    assert bootimg.verify_hashes(root)
    for n in ('kernel-1', 'fdt-1'):
        assert root.child('images').child(n).prop('data') == orig.child('images').child(n).prop('data')
    rd = root.child('images').child('ramdisk-1').prop('data')
    new_raw = gzip.decompress(rd) if gz else rd
    ents = bootimg.cpio_entries(new_raw)
    names = [e[0] for e in ents]
    assert names[:len(BASE)] == [b[0] for b in BASE]
    assert set(bootimg.OVERLAY) <= set(names) and names[-1] == 'TRAILER!!!'
    assert new_raw[:ents[len(BASE)][3]] == raw[:ents[len(BASE)][3]]
    assert sorted(info['added']) == sorted(bootimg.OVERLAY)


def test_refuses_signed_and_missing_dirs():
    with pytest.raises(ValueError):
        bootimg.make_sgimage(fit(cpio(BASE), signed=True))
    with pytest.raises(ValueError):
        bootimg.make_sgimage(fit(cpio(BASE[:1])))                      # 没有 init.d / etc 目录


def test_fdt_roundtrip():
    src = fit(cpio(BASE))
    root, cpu = bootimg.parse_fdt(src)
    assert bootimg.build_fdt(root, cpu) == src


def test_real_image_if_present():
    p = Path('D:/SG3000_Captures/boot/image.ub')
    if not p.is_file():
        pytest.skip('电脑上没有板子 image.ub 的拷贝')
    out, info = bootimg.make_sgimage(p.read_bytes())
    assert info['kernel'] and info['fdt'] and sorted(info['added']) == sorted(bootimg.OVERLAY)
