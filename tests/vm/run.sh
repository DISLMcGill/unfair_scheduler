#!/bin/bash
# Run the test suite in a virtme-ng VM with a sched_ext kernel, on any Linux
# machine with KVM (the user must be in the group kvm).
#
#   tests/vm/run.sh [--kernel K | --kit KERNEL] [--cpus N] [--memory M] [-- PYTEST_ARGS...]
#
#   --kernel K           a kernel image (/boot/vmlinuz-7.3.4+bpo-amd64), an installed
#                        kernel release, or a bzImage; default: $VM_KERNEL
#   --kit KERNEL         a prebuilt kernel with the sched_ext headers of its version
#                        (tests/vm/kernel-kit.sh), e.g. debian:7.3.4+deb13-amd64 or
#                        mainline:7.0.14, cached in ~/.cache/ufs-kernels (UFS_KERNEL_CACHE)
#   --cpus N             vCPUs (default 4); 8 exercises more of the time-sensitive CPU assignment
#   --append ARGS        extra kernel command line (e.g. preempt=full)
#
# The guest sees the host's root filesystem (clang, bpftool, stress-ng, pytest
# come from the host) and this repository read-write. tests/vm/guest.sh builds the
# scheduler against the guest kernel and runs pytest as root.
#
# Example: tests/vm/run.sh --kit debian:7.3.4+deb13-amd64 --append preempt=full -- -m quick
set -euo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
CPUS=4
MEM=4G
KERNEL=${VM_KERNEL:-}
KITNAME=
APPEND=()
while [ $# -gt 0 ]; do
  case $1 in
    --kernel) KERNEL=$2; shift 2;;
    --kit) KITNAME=$2; shift 2;;
    --cpus) CPUS=$2; shift 2;;
    --append) APPEND=(--append "$2"); shift 2;;
    --memory) MEM=$2; shift 2;;
    --) shift; break;;
    *) break;;
  esac
done

command -v vng >/dev/null || { echo "virtme-ng not found: apt install virtme-ng (or pip install virtme-ng)" >&2; exit 1; }
[ -r /dev/kvm ] && [ -w /dev/kvm ] || echo "warning: no access to /dev/kvm (add yourself to the group kvm): the VM is emulated and too slow for timing tests" >&2

SRC=${KERNEL_SRC_DIR:-}
if [ -n "$KITNAME" ]; then
  KIT=${UFS_KERNEL_CACHE:-$HOME/.cache/ufs-kernels}/${KITNAME/:/-}
  [ -f "$KIT/env" ] || "$REPO/tests/vm/kernel-kit.sh" "$KITNAME" "$KIT"
  KERNEL=$(sed -n 's/^KIMG=//p' "$KIT/env")
  # the kit's sched_ext headers, unless set by the caller
  SRC=${SRC:-$(sed -n 's/^KERNEL_SRC_DIR=//p' "$KIT/env")}
fi
[ -n "$KERNEL" ] || { echo "no kernel: use --kernel, --kit or VM_KERNEL" >&2; exit 1; }

# The guest's root writes to the shared repository as the calling user, so it
# cannot write into directories that root created on the host (results/ after
# sudo pytest). Create the artifacts directory here, as that user.
export UFS_ARTIFACTS=${UFS_ARTIFACTS:-results/vm/$(date +%Y%m%d-%H%M%S)}
case $UFS_ARTIFACTS in /*) mkdir -p "$UFS_ARTIFACTS";; *) mkdir -p "$REPO/$UFS_ARTIFACTS";; esac

CMD="cd $(printf %q "$REPO") && ${SRC:+KERNEL_SRC_DIR=$(printf %q "$SRC") }"
# The host's build and test environment, if set (a libbpf outside the default
# paths, bpftool, ...). The guest shares the host's
# root filesystem, so the paths are valid there.
for v in PATH EXTRA_CFLAGS LIBBPF_LIBS BPFTOOL PKG_CONFIG_PATH PKG_CONFIG_SYSROOT_DIR \
         PYTHONPATH UFS_NO_BUILD UFS_ARTIFACTS UFS_LOAD_MAX_S UFS_VERISTAT UFS_REQUIRE UFS_ALL_BUILDS; do
  [ -n "${!v:-}" ] && CMD+="$v=$(printf %q "${!v}") "
done
CMD+="tests/vm/guest.sh $(printf '%q ' "$@")"
# Through a pipe: virtme-ng writes the guest's console to stdout through a
# file handle of its own, so with stdout redirected to a file, later output of
# the caller would overwrite the start of the file. pipefail keeps the exit
# status of the guest command.
vng --run "$KERNEL" "${APPEND[@]}" --user root --cpus "$CPUS" --memory "$MEM" --rwdir "$REPO" --exec "$CMD" | cat
