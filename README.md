# Unfair Scheduler

This repository contains the implementation of the **Unfair Scheduler**, a selectively unfair `sched_ext` eBPF scheduler designed for mixed database workloads.

For more details, see our paper [Unfair by design: eBPF-based scheduling of mixed database workloads](https://www.vldb.org/pvldb/volumes/20/paper/Unfair%20by%20design%3A%20eBPF-based%20scheduling%20of%20mixed%20database%20workloads) (PVLDB 20(3): 649-662), accepted at VLDB 2027.

## Code Structure

- `scx_weightedcg.c`: C loader used to load and run the BPF scheduler.
- `scx_weightedcg.bpf.c`: BPF scheduler implementation.

## Dependencies

To build and run the scheduler, you need the following dependencies:

1. **clang**

   Used to compile the scheduler. It should be available through your distribution's package manager.

2. **bpftool**

   Used to generate the `vmlinux.h` header and load the scheduler as a BPF module.

   You can build and install it from source:

   ```bash
   git clone --recurse-submodules https://github.com/libbpf/bpftool.git
   cd bpftool/src
   make
   sudo make install
   ```

   On some distributions, you may need to install development tools first, such as `base-devel` on Arch Linux.

## Build Instructions

1. Verify that your kernel supports `sched_ext`:

   ```bash
   uname -r
   ```

   The kernel version should be **6.12 or newer**.

2. Verify that `sched_ext` is enabled in your kernel:

   ```bash
   zgrep CONFIG_SCHED_CLASS_EXT /proc/config.gz
   ```

   This should print:

   ```text
   CONFIG_SCHED_CLASS_EXT=y
   ```

   If it does not, your distribution may not enable `sched_ext` by default. In that case, you need to rebuild your kernel with `CONFIG_SCHED_CLASS_EXT=y`.

3. Generate the `vmlinux.h` header:

   ```bash
   make vmlinux
   ```

4. Download the source code for your running kernel, so the scheduler can compile against the correct kernel headers:

   ```bash
   ./fetch_kernel_src.sh
   ```

5. Compile the BPF scheduler:

   ```bash
   make build
   ```

6. Compile and run the C loader:

   ```bash
   make
   ```

## Database integrations

The [database integrations](integrations/README.md) let PostgreSQL and
MariaDB sessions select their UFS class and CPU weight from SQL. PostgreSQL
can also report lock waits to UFS through an optional server patch.

## Benchmark framework

Use the [benchmark framework](benchmark/README.md) to compare UFS, EEVDF
and `SCHED_RR` with TPC-C transactions and competing PostgreSQL Q17 queries.
Follow the [setup guide](benchmark/INSTALL.md) for one or two hosts,
then [run and compare workloads](benchmark/README.md#run-a-benchmark)
from the `benchmark/` directory.

## Artifacts

The artifacts from the paper, along with the scripts used to generate the plots, are available in the artifact repository:

https://github.com/normal-account/unfair_scheduler_artifacts
