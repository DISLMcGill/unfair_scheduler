# See https://github.com/sched-ext/scx/wiki
LOADER_NAME := scx_ufs
# The name before the rename: a build removes what is left of it
OLD_NAME := scx_weightedcg
SCHED_NAME := $(LOADER_NAME).bpf
# local headers, vmlinux.h included; the skeleton is generated
HEADERS = $(filter-out $(SCHED_NAME).skel.h,$(wildcard *.h))

# Kernel version
KVER=$(shell uname -r)

# Strip distro-specific suffixes (e.g. -generic, -amd64) from kernel version
BASVER=$(shell echo "$(KVER)" | sed -e 's/[-+].*//' -e 's/[[:space:]]//g')

KERNEL_SRC_DIR ?= linux-$(BASVER)

# --- loader config ---
CC      ?= cc
# EXTRA_CFLAGS, e.g. -I for libbpf headers outside /usr/include
CFLAGS = -O2 -g -std=gnu11 $(EXTRA_CFLAGS)
# BPF ISA v3 for the 32-bit atomics (__sync_* on u32); older clang defaults to v1
BPF_CFLAGS = $(CFLAGS) -mcpu=v3
PKGCONF ?= pkg-config
BPFTOOL ?= bpftool
LIBBPF_CFLAGS = $(shell $(PKGCONF) --cflags libbpf)
LIBBPF_LIBS   ?= $(shell $(PKGCONF) --libs   libbpf)
NUMA_CFLAGS   = $(shell $(PKGCONF) --cflags numa)
NUMA_LIBS     = $(shell $(PKGCONF) --libs   numa)

.PHONY: all build vmlinux start stop logs state loader start_loader clean \
	test test-offline vm-test veristat

all: build stop loader start_loader

build: $(SCHED_NAME).skel.h

$(SCHED_NAME).o: $(SCHED_NAME).c $(HEADERS)
	clang $(BPF_CFLAGS) -target bpf \
	  -I . \
	  -I $(KERNEL_SRC_DIR)/tools/sched_ext/include \
	  -I $(KERNEL_SRC_DIR)/tools/sched_ext/include/bpf-compat \
	  -c $(SCHED_NAME).c -o $(SCHED_NAME).o

$(SCHED_NAME).skel.h: $(SCHED_NAME).o
	$(BPFTOOL) gen skeleton $(SCHED_NAME).o > $(SCHED_NAME).skel.h

.DELETE_ON_ERROR:

vmlinux:
	$(BPFTOOL) btf dump file /sys/kernel/btf/vmlinux format c > vmlinux.h

start: stop
	# ./clear_traces.sh
	sudo $(BPFTOOL) struct_ops register $(SCHED_NAME).o /sys/fs/bpf/sched_ext

stop:
	sudo rm -rf /sys/fs/bpf/sched_ext

logs:
	sudo dmesg | grep -i 'sched_ext\|bpf'

state:
	sudo cat /sys/kernel/sched_ext/state
	sudo cat /sys/kernel/sched_ext/root/ops

# ------------------------------
# Loader: build & run (libbpf)
# ------------------------------

# Build the userspace loader; depends on the generated skeleton header
loader: $(LOADER_NAME)

$(LOADER_NAME): $(LOADER_NAME).c $(SCHED_NAME).skel.h $(HEADERS)
	$(CC) $(CFLAGS) $(LIBBPF_CFLAGS) $(NUMA_CFLAGS) \
	  -I . \
	  -I /usr/include/bpf \
	  -I $(KERNEL_SRC_DIR)/tools/sched_ext/include \
	  $(LOADER_NAME).c -o $(LOADER_NAME) $(LIBBPF_LIBS) $(NUMA_LIBS)
	rm -f $(OLD_NAME) $(OLD_NAME).bpf.o $(OLD_NAME).bpf.skel.h

# Start your scheduler via the loader (keeps the process alive)
start_loader: loader stop
	#./clear_traces.sh
	sudo ./$(LOADER_NAME)

clean:
	rm -f $(SCHED_NAME).o $(SCHED_NAME).skel.h $(LOADER_NAME)

# ------------------------------
# Tests (see tests/README.md)
# ------------------------------
PYTEST ?= python3 -m pytest
# pytest marker expression: quick, long, or "quick or long"
MARK   ?= quick
CPUS   ?= 4

# On a machine with a sched_ext kernel; the scheduler must not be running
test: build loader
	sudo -E $(PYTEST) -m "$(MARK)" $(PYTEST_ARGS)

# The harness's own unit tests: no root, no sched_ext
test-offline:
	$(PYTEST) tests/test_harness.py

# In a virtme-ng VM with a sched_ext kernel (VM_KERNEL, see tests/vm/run.sh)
vm-test:
	tests/vm/run.sh --cpus $(CPUS) -- -m "$(MARK)" $(PYTEST_ARGS)

# Verifier statistics of every program (https://github.com/libbpf/veristat)
veristat: build
	sudo veristat $(SCHED_NAME).o
