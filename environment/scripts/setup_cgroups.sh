#!/usr/bin/env bash
# Host setup only. The runner owns placement for the duration of a trial.
set -euo pipefail

root=/sys/fs/cgroup
parent=$root/parent
[[ $EUID == 0 ]] || { echo "Run as root on the database host" >&2; exit 1; }
[[ -e $root/cgroup.controllers ]] || { echo "cgroup v2 is required" >&2; exit 1; }

# Never repurpose occupied groups or change the CPU masks of unrelated tasks.
for group in "$parent" "$parent/hw" "$parent/lw"; do
    if [[ -d $group ]] && grep -qx 'populated 1' "$group/cgroup.events"; then
        echo "Cannot configure an occupied cgroup: $group" >&2
        exit 1
    fi
done
for group in "$root" "$parent"; do
    mkdir -p "$group"
    for controller in cpu cpuset; do
        if ! grep -qw "$controller" "$group/cgroup.controllers"; then
            echo "Missing $controller controller at $group" >&2
            exit 1
        fi
    done
    echo '+cpu +cpuset' > "$group/cgroup.subtree_control"
done
mkdir -p "$parent/hw" "$parent/lw"
echo 10000 > "$parent/hw/cpu.weight"
echo 1 > "$parent/lw/cpu.weight"
echo "Prepared parent/hw and parent/lw"
