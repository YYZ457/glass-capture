#!/bin/sh
# glass-capture/autostart.sh -- run once at boot by the hook inside sgimage.ub (see host/console/bootimg.py).
# Does the same as the console's "load programs" step, then loads the PL detector:
#   1. mount the SD card read-only, check SHA256SUMS, copy programs / driver / bitstream to /tmp/sg3000-board
#   2. insmod sg3000_rx.ko (if the card is not bound yet)
#   3. sg3000-pl load sg_pl.bit.bin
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
	for f in sg3000-capture sg3000-stream sg_status sg3000-pl sg_pl.bit.bin sg3000_rx.ko board_session.sh; do
		if [ -f $f ]; then cp $f $B/; fi
	done
	chmod 700 $B/sg* 2>/dev/null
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
elif [ -f $B/sg3000_rx.ko ] && [ -e $DEV ] && insmod $B/sg3000_rx.ko; then
	st driver loaded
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
st result done
st finished "$(cut -d' ' -f1 /proc/uptime)"
