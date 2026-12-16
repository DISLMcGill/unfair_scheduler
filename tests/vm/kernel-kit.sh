#!/bin/bash
# Fetch a prebuilt sched_ext kernel and the sched_ext headers of its version
# into one directory, the "kit", for the test VMs:
#
#   root/                 the unpacked kernel packages (image and modules)
#   src/tools/sched_ext   the sched_ext headers the scheduler is built against
#   env                   KIMG (the kernel image), KERNEL_SRC_DIR
#
#   tests/vm/kernel-kit.sh debian:7.3.4+deb13-amd64 ~/.cache/ufs-kernels/debian-7.3.4
#   tests/vm/kernel-kit.sh mainline:7.0.14 ~/.cache/ufs-kernels/mainline-7.0.14
#
# debian:RELEASE is the Debian kernel linux-image-RELEASE from DEB_SUITE
# (default trixie-backports), mainline:VERSION the Ubuntu mainline build of
# an upstream release (kernel.ubuntu.com). The headers must match the kernel,
# as vmlinux.h comes from the BTF of the kernel the VM runs. bpftool and libbpf
# come from the distribution. Needs curl, xz and dpkg-deb.
set -euo pipefail
[ $# = 2 ] || { sed -n '2,/^set /p' "$0" | sed '$d; s/^# \{0,1\}//' >&2; exit 2; }
KERNEL=$1
KIT=$(realpath -m "$2")
DEB_MIRROR=${DEB_MIRROR:-https://deb.debian.org/debian}
DEB_SUITE=${DEB_SUITE:-trixie-backports}
MAINLINE=https://kernel.ubuntu.com/mainline

get() { curl -fsSL --retry 3 "$@"; }

rm -rf "$KIT"
mkdir -p "$KIT/root" "$KIT/src" "$KIT/debs"
case $KERNEL in
debian:*)
	REL=${KERNEL#debian:}	# 7.3.4+deb13-amd64
	VER=${REL%%+*}
	BASE=$DEB_MIRROR
	# linux-image-* only depends on these three
	get "$DEB_MIRROR/dists/$DEB_SUITE/main/binary-amd64/Packages.xz" | xz -d |
		awk -v rel="$REL" '$1 == "Package:" { p = ($2 == "linux-binary-" rel || $2 == "linux-modules-" rel || $2 == "linux-base-" rel) }
			p && $1 == "Filename:" { print $2 }' > "$KIT/debs/list"
	N=3 ;;
mainline:*)
	VER=${KERNEL#mainline:}	# 7.0.14
	BASE=$MAINLINE/v$VER/amd64
	get "$BASE/" | grep -oE 'linux-(image-unsigned|modules)-[^"/]*-generic_[^"/]*_amd64\.deb' | sort -u > "$KIT/debs/list"
	N=2 ;;
*)
	echo "unknown kernel $KERNEL: use debian:RELEASE or mainline:VERSION" >&2
	exit 2 ;;
esac
[ "$(wc -l < "$KIT/debs/list")" = $N ] || { echo "$KERNEL: packages not found" >&2; cat "$KIT/debs/list" >&2; exit 1; }
while read -r f; do
	get -o "$KIT/debs/${f##*/}" "$BASE/$f"
	dpkg-deb -x "$KIT/debs/${f##*/}" "$KIT/root"
done < "$KIT/debs/list"
rm -rf "$KIT/debs"
# virtme-ng looks for the modules in lib/modules, the packages have them in usr/lib
[ -e "$KIT/root/lib" ] || ln -s usr/lib "$KIT/root/lib"

KIMG=$(find "$KIT/root" -type f -name 'vmlinuz*' | head -1)
CONFIG=$(find "$KIT/root" -type f \( -name 'config-*' -o -name config \) | head -1)
[ -n "$KIMG" ] || { echo "$KERNEL: no kernel image" >&2; exit 1; }
grep -q '^CONFIG_SCHED_CLASS_EXT=y' "$CONFIG" || { echo "$KERNEL: no sched_ext" >&2; exit 1; }

# Only tools/sched_ext of the release tarball
get "https://cdn.kernel.org/pub/linux/kernel/v${VER%%.*}.x/linux-$VER.tar.xz" |
	tar -xJ -C "$KIT/src" --strip-components=1 "linux-$VER/tools/sched_ext"

cat > "$KIT/env" <<EOF
KIMG=$KIMG
KERNEL_SRC_DIR=$KIT/src
EOF
echo "kit: $KIT ($KERNEL, $(basename "$KIMG"))"
