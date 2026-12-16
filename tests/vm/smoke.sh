#!/bin/bash
# Inside the VM, as root: build the scheduler against the guest kernel, load it
# and create and remove cgroups with short-lived busy tasks.
#
#   tests/vm/smoke.sh KIT [CGROUPS]      KIT: a directory made by tests/vm/kernel-kit.sh
set -euo pipefail
KIT=$1
N=${2:-300}
cd "$(dirname "$0")/../.."

mnt() { mountpoint -q "$2" || mount -t "$1" "$1" "$2"; }
mnt cgroup2 /sys/fs/cgroup
mnt bpf /sys/fs/bpf
mnt tracefs /sys/kernel/tracing	# the loader runs ./clear_traces.sh

. "$KIT/env"
make vmlinux build loader KERNEL_SRC_DIR="$KERNEL_SRC_DIR"

state() { cat /sys/kernel/sched_ext/state; }
fail() {
	echo "FAIL: $*" >&2
	dmesg | grep -A8 'sched_ext' | tail -30 >&2
	tail -20 loader.log >&2
	exit 1
}

./scx_weightedcg > loader.log 2>&1 &
loader=$!
trap 'kill $loader 2>/dev/null || true' EXIT
for _ in $(seq 30); do [ "$(state)" = enabled ] && break; sleep 1; done
[ "$(state)" = enabled ] || fail "the scheduler did not load"

# only cgroups with the cpu controller reach the scheduler's cgroup callbacks
top=/sys/fs/cgroup/smoke
echo +cpu > /sys/fs/cgroup/cgroup.subtree_control
mkdir "$top"
echo +cpu > "$top/cgroup.subtree_control"

for i in $(seq "$N"); do
	cg=$top/c$i
	mkdir "$cg" || fail "mkdir of cgroup $i"
	pids=
	for _ in 1 2 3 4; do
		(echo $BASHPID > "$cg/cgroup.procs"
		 exec timeout 0.05 sh -c 'while :; do :; done') &
		pids="$pids $!"
	done
	wait $pids || true	# timeout exits with 124
	rmdir "$cg" 2>/dev/null || { sleep 0.2; rmdir "$cg"; }
	[ "$(state)" = enabled ] || fail "scheduler ejected after $i cgroups"
done

kill "$loader"
wait "$loader" || true
echo "OK: $N cgroups, scheduler stayed loaded ($(uname -r))"
