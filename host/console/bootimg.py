"""开机自启：在原厂启动镜像 image.ub 旁边生成 sgimage.ub，不改原文件。

原理（板上 PetaLinux 2022.1，根文件系统是内存盘 initramfs）：
  U-Boot 的 boot.scr 先读 SD 根目录的 uEnv.txt、执行其中的 uenvcmd，再去引导 image.ub。
  我们的 uEnv.txt 只做一件事：SD 上有 sgimage.ub 就引导它；它不在或引导失败（bootm 返回），boot.scr 照常引导 image.ub。
  sgimage.ub = image.ub 里原样的内核、设备树 + 内存盘（原内容一字不改，末尾追加两个文件）：
    /init.d/95-sgauto   initramfs 的启动模块（/init 按文件名顺序执行 /init.d/*，99-finish 之前），后台起 /etc/sgauto.sh 就返回；
    /etc/sgauto.sh      等 SD 出现 → 只读挂载 → 把 glass-capture/autostart.sh 拷到内存 → 卸载 → 执行它。
  真正干活的 autostart.sh 在 SD 的程序目录里（随「经网口更新 SD」一起更新），启动镜像本身以后不用再动。
撤销：删掉 SD 根目录的 uEnv.txt（中控台「关闭开机自启」）即回到原厂启动。

这里只有电脑端的纯函数：解析/生成 FIT（设备树格式）、在 newc cpio 末尾追加文件、生成 uEnv.txt。不访问网络和板子。
"""
import gzip
import hashlib
import struct
import zlib

FDT_MAGIC = 0xD00DFEED
BEGIN, END, PROP, NOP, FEND = 1, 2, 3, 4, 9

# ---- 追加进内存盘的两个文件（必须纯 ASCII：板上 busybox sh 执行） --------------------------------
MODULE = """#!/bin/sh
# glass-capture boot hook (added to the initramfs of sgimage.ub; original files untouched).
# /init sources this file and calls sgauto_enabled / sgauto_run before 99-finish.
sgauto_enabled() {
	return 0
}
sgauto_run() {
	if [ -f /etc/sgauto.sh ]; then
		setsid /bin/sh /etc/sgauto.sh </dev/null >/dev/null 2>&1 &
	fi
	return 0
}
"""

HOOK = """#!/bin/sh
# glass-capture boot hook: wait for the SD card, copy glass-capture/autostart.sh to RAM, run it.
# Log: /run/sgauto.log. The SD card is only mounted read-only here.
mkdir -p /run
exec >>/run/sgauto.log 2>&1
echo "sgauto: start uptime=$(cut -d' ' -f1 /proc/uptime)"
i=0
while [ ! -b /dev/mmcblk0p1 ] && [ $i -lt 150 ]; do sleep 0.2; i=$((i+1)); done
M=/mnt/sgauto
mkdir -p $M
if mount -t vfat -o ro /dev/mmcblk0p1 $M; then
	if [ -f $M/glass-capture/autostart.sh ]; then
		cp $M/glass-capture/autostart.sh /run/sg-autostart.sh
	fi
	umount $M
else
	echo "sgauto: cannot mount /dev/mmcblk0p1"
fi
if [ -f /run/sg-autostart.sh ]; then
	sh /run/sg-autostart.sh
	echo "sgauto: autostart.sh exit=$?"
else
	echo "sgauto: no glass-capture/autostart.sh on the SD card"
fi
"""

OVERLAY = {'init.d/95-sgauto': (0o100755, MODULE.encode('ascii')), 'etc/sgauto.sh': (0o100755, HOOK.encode('ascii'))}

UENV = ("sgboot=if test -e ${devtype} ${devnum}:${distro_bootpart} /sgimage.ub; then "
        "echo glass-capture: booting sgimage.ub; "
        "fatload ${devtype} ${devnum}:${distro_bootpart} 0x10000000 sgimage.ub && bootm 0x10000000; "
        "echo glass-capture: sgimage.ub failed, falling back to image.ub; fi\n"
        "uenvcmd=run sgboot\n")


# ---- FDT（FIT 就是一棵设备树） -----------------------------------------------------------------
class Node:
    def __init__(self, name):
        self.name, self.props, self.children = name, [], []   # props: [name, bytes]；保持原顺序

    def prop(self, name):
        for n, v in self.props:
            if n == name:
                return v
        return None

    def set(self, name, value):
        for p in self.props:
            if p[0] == name:
                p[1] = value
                return
        self.props.append([name, value])

    def child(self, name):
        for c in self.children:
            if c.name == name:
                return c
        return None


def parse_fdt(blob):
    magic, total, off_struct, off_strings, off_rsv, version, last_comp, cpu, size_strings, size_struct = \
        struct.unpack_from('>10I', blob, 0)
    if magic != FDT_MAGIC or version < 17:
        raise ValueError('不是 FDT/FIT（或版本太旧）')
    strings = blob[off_strings:off_strings + size_strings]
    pos, end = off_struct, off_struct + size_struct
    stack, root = [], None
    while pos < end:
        tok, = struct.unpack_from('>I', blob, pos)
        pos += 4
        if tok == BEGIN:
            z = blob.index(b'\0', pos)
            node = Node(blob[pos:z].decode('ascii'))
            pos = (z + 1 + 3) & ~3
            if stack:
                stack[-1].children.append(node)
            else:
                root = node
            stack.append(node)
        elif tok == END:
            stack.pop()
        elif tok == PROP:
            ln, nameoff = struct.unpack_from('>II', blob, pos)
            pos += 8
            name = strings[nameoff:strings.index(b'\0', nameoff)].decode('ascii')
            stack[-1].props.append([name, bytes(blob[pos:pos + ln])])
            pos = (pos + ln + 3) & ~3
        elif tok == NOP:
            continue
        elif tok == FEND:
            break
        else:
            raise ValueError(f'FDT 未知标记 {tok}')
    if root is None or stack:
        raise ValueError('FDT 结构不完整')
    return root, cpu


def build_fdt(root, boot_cpuid=0):
    strings, offs = bytearray(), {}
    out = bytearray()

    def soff(name):
        if name not in offs:
            offs[name] = len(strings)
            strings.extend(name.encode('ascii') + b'\0')
        return offs[name]

    def pad():
        while len(out) % 4:
            out.append(0)

    def emit(node):
        out.extend(struct.pack('>I', BEGIN))
        out.extend(node.name.encode('ascii') + b'\0')
        pad()
        for name, value in node.props:
            out.extend(struct.pack('>III', PROP, len(value), soff(name)))
            out.extend(value)
            pad()
        for c in node.children:
            emit(c)
        out.extend(struct.pack('>I', END))

    emit(root)
    out.extend(struct.pack('>I', FEND))
    hdr_len = 40
    rsv = bytes(16)                                   # 空的保留内存表（一条全 0 结束项）
    off_rsv = (hdr_len + 7) & ~7
    off_struct = off_rsv + len(rsv)
    off_strings = off_struct + len(out)
    total = off_strings + len(strings)
    hdr = struct.pack('>10I', FDT_MAGIC, total, off_struct, off_strings, off_rsv, 17, 16, boot_cpuid, len(strings), len(out))
    blob = hdr + bytes(off_rsv - hdr_len) + rsv + bytes(out) + bytes(strings)
    return blob


def _str(v):
    return v.rstrip(b'\0').decode('ascii', 'replace') if v is not None else None


def _hash(algo, data):
    if algo == 'sha256':
        return hashlib.sha256(data).digest()
    if algo == 'sha1':
        return hashlib.sha1(data).digest()
    if algo == 'md5':
        return hashlib.md5(data).digest()
    if algo == 'crc32':
        return struct.pack('>I', zlib.crc32(data) & 0xFFFFFFFF)
    raise ValueError(f'不认识的哈希算法 {algo}')


def describe(root):
    """FIT 概况：每个镜像的类型、压缩、大小、哈希；默认配置。"""
    images = root.child('images')
    info = dict(description=_str(root.prop('description')), images={}, configs={})
    for img in images.children if images else []:
        data = img.prop('data')
        hashes = [dict(node=h.name, algo=_str(h.prop('algo'))) for h in img.children if h.name.startswith('hash')]
        info['images'][img.name] = dict(type=_str(img.prop('type')), compression=_str(img.prop('compression')),
                                        arch=_str(img.prop('arch')), size=len(data) if data is not None else None,
                                        external=img.prop('data-offset') is not None, hashes=hashes)
    confs = root.child('configurations')
    if confs:
        info['default'] = _str(confs.prop('default'))
        for c in confs.children:
            info['configs'][c.name] = {n: _str(v) for n, v in c.props if n in ('kernel', 'fdt', 'ramdisk')}
            info['configs'][c.name]['signed'] = any(ch.name.startswith('signature') for ch in c.children)
            info['configs'][c.name]['hashed'] = any(ch.name.startswith('hash') for ch in c.children)
    return info


def verify_hashes(root):
    """每个镜像的哈希节点都和数据一致才返回 True。"""
    for img in root.child('images').children:
        data = img.prop('data')
        for h in img.children:
            if h.name.startswith('hash') and _hash(_str(h.prop('algo')), data) != h.prop('value'):
                return False
    return True


# ---- newc cpio ---------------------------------------------------------------------------------
def cpio_entries(raw):
    """[(name, mode, ino, start, end)]，end 是该条（含填充）结束处；最后一条是 TRAILER!!!。只认 newc（070701/070702）。"""
    pos, out = 0, []
    while True:
        if raw[pos:pos + 6] not in (b'070701', b'070702'):
            raise ValueError(f'cpio 第 {pos} 字节不是 newc 头')
        f = [int(raw[pos + 6 + 8 * i: pos + 14 + 8 * i], 16) for i in range(13)]
        ino, mode, namesize, filesize = f[0], f[1], f[11], f[6]
        name = raw[pos + 110: pos + 110 + namesize - 1].decode('utf-8', 'replace')
        data = (pos + 110 + namesize + 3) & ~3
        end = (data + filesize + 3) & ~3
        out.append((name, mode, ino, pos, end))
        if name == 'TRAILER!!!':
            return out
        pos = end


def _cpio_one(name, mode, ino, data, mtime):
    nb = name.encode('ascii') + b'\0'
    hdr = b'070701' + b''.join(b'%08X' % v for v in (ino, mode, 0, 0, 1, mtime, len(data), 0, 0, 0, 0, len(nb), 0))
    body = hdr + nb
    body += b'\0' * ((4 - len(body) % 4) % 4)
    body += data
    body += b'\0' * ((4 - len(body) % 4) % 4)
    return body


def cpio_append(raw, files, mtime=0):
    """在 TRAILER 之前追加 files {相对路径: (mode, bytes)}；原有内容一个字节不动。路径的上级目录必须已在原归档里。"""
    ents = cpio_entries(raw)
    names = {e[0] for e in ents}
    for path in files:
        parent = path.rsplit('/', 1)[0] if '/' in path else ''
        if parent and parent not in names:
            raise ValueError(f'原内存盘里没有目录 {parent}')
        if path in names:
            raise ValueError(f'原内存盘里已有 {path}，不覆盖')
    ino = max(e[2] for e in ents) + 1
    trailer_start = ents[-1][3]
    out = bytearray(raw[:trailer_start])
    for path, (mode, data) in sorted(files.items()):
        out += _cpio_one(path, mode, ino, data, mtime)
        ino += 1
    out += _cpio_one('TRAILER!!!', 0, 0, b'', 0)
    out += b'\0' * ((512 - len(out) % 512) % 512)
    return bytes(out)


# ---- 生成 sgimage.ub ---------------------------------------------------------------------------
def make_sgimage(image_ub, files=None, mtime=0):
    """返回 (sgimage 字节, 说明 dict)。只替换默认配置所用 ramdisk 的数据并更新它的哈希；内核、设备树一字不改。"""
    files = OVERLAY if files is None else files
    root, cpu = parse_fdt(image_ub)
    info = describe(root)
    conf = info['configs'].get(info.get('default') or '')
    if not conf or not conf.get('ramdisk'):
        raise ValueError('image.ub 默认配置里没有 ramdisk（不是内存盘启动），不能用这种方法自启')
    if conf['signed']:
        raise ValueError('image.ub 是签名的 FIT，改了内存盘就验不过，不能用这种方法')
    if not verify_hashes(root):
        raise ValueError('image.ub 自身哈希不对，停止')
    img = root.child('images').child(conf['ramdisk'])
    if img.prop('data') is None:
        raise ValueError('ramdisk 数据在 FIT 外部（data-offset），暂不支持')
    if (_str(img.prop('compression')) or 'none') != 'none':
        raise ValueError('ramdisk 的 FIT 压缩不是 none，暂不支持')
    rd = img.prop('data')
    gz = rd[:2] == b'\x1f\x8b'
    raw = gzip.decompress(rd) if gz else rd
    new_raw = cpio_append(raw, files, mtime)
    new_rd = gzip.compress(new_raw, compresslevel=9, mtime=mtime) if gz else new_raw
    img.set('data', new_rd)
    for h in img.children:
        if h.name.startswith('hash'):
            h.set('value', _hash(_str(h.prop('algo')), new_rd))
    root.set('description', b'glass-capture autostart: ' + (root.prop('description') or b'').rstrip(b'\0') + b'\0')
    out = build_fdt(root, cpu)
    # 自检：重新解析，哈希对得上，内核/设备树和原来一样，内存盘里原内容是前缀
    r2, _ = parse_fdt(out)
    if not verify_hashes(r2):
        raise AssertionError('生成的 sgimage.ub 哈希不对')
    orig, _ = parse_fdt(image_ub)
    for name in (conf['kernel'], conf['fdt']):
        if r2.child('images').child(name).prop('data') != orig.child('images').child(name).prop('data'):
            raise AssertionError(f'{name} 被意外改动')
    back = r2.child('images').child(conf['ramdisk']).prop('data')
    back_raw = gzip.decompress(back) if gz else back
    if back_raw[:cpio_entries(raw)[-1][3]] != raw[:cpio_entries(raw)[-1][3]]:
        raise AssertionError('内存盘原内容被改动')
    added = [e[0] for e in cpio_entries(back_raw)]
    return out, dict(ramdisk=conf['ramdisk'], gzip=gz, ramdisk_old=len(rd), ramdisk_new=len(new_rd),
                     added=[p for p in files if p in added], size=len(out), kernel=conf['kernel'], fdt=conf['fdt'])
