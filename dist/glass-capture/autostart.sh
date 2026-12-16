#!/bin/sh
# glass-capture/autostart.sh -- run once at boot by the hook inside sgimage.ub (see host/console/bootimg.py).
# Does the same as the console's "load programs and driver" step, so the console does not repeat it:
#   1. mount the SD card read-only, check SHA256SUMS, copy programs / driver / bitstream (and SHA256SUMS,
#      so the console can verify them later without touching the SD card) to /tmp/sg3000-board
#   2. insmod sg3000_rx.ko once, with the parameters the console needs (cam_serial=1 dma_fast=1);
#      if the 1 MiB fast DMA buffer cannot be allocated the driver itself falls back to 64 KiB
#   3. sg3000-pl load sg_pl.bit.bin
#   4. start the scan results service (sg3000-scan serve, HTTP port 8772, read only)
# It never writes the SD card. Result: /run/sg3000-autostart.status (one KEY=VALUE per line), log in /run/sgauto.log.
# ASCII only (busybox sh).
B=/tmp/sg3000-board
M=/mnt/sg3000-autostart
S=/run/sg3000-autostart.status
DEV=/sys/bus/pci/devices/0000:01:00.0
st() { echo "$1=$2" >> $S; echo "autostart: $1=$2"; }
rm -f $S
st started "$(cut -d' ' -f1 /proc/uptime)"
mkdir -p $M $B
if ! mount -t vfat -o ro /dev/mmcblk0p1 $M; then st result mount_failed; exit 1; fi
ok=0
if cd $M/glass-capture && tr -d '\r' < SHA256SUMS | sha256sum -c >/dev/null 2>&1; then
	for f in sg3000-capture sg3000-stream sg_status sg3000-pl sg3000-scan sg_pl.bit.bin sg3000_rx.ko board_session.sh SHA256SUMS; do
		if [ -f $f ]; then cp $f $B/; fi
	done
	chmod 700 $B/sg* $B/board_session.sh 2>/dev/null
	ok=1
fi
cd /
umount $M
if [ $ok != 1 ]; then st result sha256_failed; exit 1; fi
st programs copied

i=0
while [ ! -e $DEV ] && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done
if [ -L $DEV/driver ]; then
	st driver already_bound
elif [ -f $B/sg3000_rx.ko ] && [ -e $DEV ] && { insmod $B/sg3000_rx.ko cam_serial=1 dma_fast=1 || insmod $B/sg3000_rx.ko; }; then
	st driver loaded
	if dmesg | tail -n 20 | grep -q 'fast cached DMA'; then st dma fast; else st dma standard; fi
else
	st driver failed
fi

if [ -x $B/sg3000-pl ] && [ -f $B/sg_pl.bit.bin ]; then
	out=$($B/sg3000-pl load $B/sg_pl.bit.bin 2>&1)
	echo "$out"
	if echo "$out" | grep -q '"ok":true'; then st pl loaded; else st pl failed; fi
else
	st pl missing
fi

if [ -x $B/sg3000-scan ]; then
	mkdir -p /tmp/sg3000-scan
	SS=
	if command -v setsid >/dev/null; then SS=setsid; fi
	$SS $B/sg3000-scan serve --dir /tmp/sg3000-scan --port 8772 </dev/null >/run/sg3000-scan.log 2>&1 &
	st server started
else
	st server missing
fi
st result done
st finished "$(cut -d' ' -f1 /proc/uptime)"
