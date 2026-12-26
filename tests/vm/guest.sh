#!/bin/bash
# Inside the VM (started by tests/vm/run.sh), as root: mount what the scheduler and
# the tests need, build the scheduler against the guest kernel, run pytest.
# Also usable as the run step of a CI job that boots its own VM.
set -u
cd "$(dirname "$0")/../.."

mnt() { mountpoint -q "$2" || { mkdir -p "$2" && mount -t "$1" "$1" "$2"; } || { echo "cannot mount $1 on $2" >&2; exit 1; }; }
mnt cgroup2 /sys/fs/cgroup
mnt bpf /sys/fs/bpf              # LOCK_HINTING builds pin their ring buffer here
mnt tracefs /sys/kernel/tracing  # the loader runs ./clear_traces.sh

[ -e /sys/kernel/sched_ext/state ] || { echo "guest kernel $(uname -r) has no sched_ext" >&2; exit 1; }

if [ -z "${UFS_NO_BUILD:-}" ]; then
  BASVER=$(uname -r | sed 's/[-+].*//')
  SRC=${KERNEL_SRC_DIR:-linux-$BASVER}
  [ -d "$SRC/tools/sched_ext" ] || { echo "no sched_ext headers in $SRC: run ./fetch_kernel_src.sh $BASVER on the host" >&2; exit 1; }
  # vmlinux.h must come from the guest kernel: the host kernel may lack sched_ext
  make vmlinux build loader KERNEL_SRC_DIR="$SRC" || exit 1
fi

# UFS_ALL_BUILDS=1: flip every 0/1 switch of the header, one at a time, and run
# pytest with each build.
if [ -n "${UFS_ALL_BUILDS:-}" ]; then
  failed=
  for b in $(awk '/^#ifndef/ {n=$2} /^#define/ && $2 == n && $3 ~ /^[01]$/ {print n "=" 1-$3}' scx_weightedcg.h); do
    echo "=== build with $b"
    make clean && make build loader KERNEL_SRC_DIR="$SRC" EXTRA_CFLAGS="${EXTRA_CFLAGS:-} -D$b" &&
      python3 -m pytest "$@" || failed+=" $b"
  done
  make clean
  echo "=== failed builds:${failed:- none}"
  [ -z "$failed" ]; exit
fi

# Verifier statistics of every program (instructions, states, verification
# time), to spot complexity regressions (such as hitting the jump limit). Needs a
# sched_ext kernel, hence here and not on the host.
if [ -n "${UFS_VERISTAT:-}" ]; then
  out=${UFS_ARTIFACTS:-results}
  mkdir -p "$out"
  if command -v veristat >/dev/null; then
    veristat scx_weightedcg.bpf.o | tee "$out/veristat.txt" || echo "veristat failed" >&2
  else
    echo "UFS_VERISTAT set, but veristat is not installed" >&2
  fi
fi

export UFS_TEST_VM=1
echo "guest: $(uname -r), $(nproc) CPUs, preempt=$(cat /sys/kernel/debug/sched/preempt 2>/dev/null || echo ?)"
exec python3 -m pytest "$@"
