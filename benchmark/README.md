# UFS benchmark framework

How well does a scheduler protect short database transactions when long
queries compete for the same CPUs? The framework runs both workloads in
PostgreSQL and measures how much work each gets done. You can compare UFS
with Linux EEVDF and round-robin scheduling (`SCHED_RR`), or test a change
to UFS against an earlier Git revision.

The **foreground** workload is BenchBase's TPC-C transaction mix. Each client
connects to PostgreSQL, where a backend process handles its requests. Each
**background** worker repeatedly runs TPC-H query 17 (Q17) in a PostgreSQL
procedure. These workers appear as `burns` in the configuration.

## schbench

To reproduce [Figure 7](https://www.vldb.org/pvldb/vol20/p649-scherzinger.pdf#page=10),
run schbench directly on the scheduler host. You can skip the database,
Docker and SSH setup. From `benchmark/`, build the paper's revision once.

```bash
git clone https://kernel.googlesource.com/pub/scm/linux/kernel/git/mason/schbench tools/schbench
git -C tools/schbench checkout --detach 6300b8f3a8922c61ea6bb2cdfa1901a42c0cc6fc
make -C tools/schbench
sudo -v
python3 bench.py check schbench
python3 bench.py run schbench --scheduler eevdf
python3 bench.py run schbench --scheduler ufs
```

The runner uses sudo to create a temporary cgroup with CPU weight 100.
Run as a regular user with access to all online logical CPUs and the
cgroup v2 CPU controller enabled. Each trial calibrates for 10 seconds,
then measures 90 seconds with `-F 256 -n 5`. Results include requests per
second and the p50, p99 and p99.9 wakeup and request latency in
microseconds.

Use `--revision baseline` to test a trusted local UFS revision without
switching branches. Compare the printed IDs with
`python3 bench.py compare "$EEVDF_ID" "$UFS_ID"`.

## Getting started

Follow the [installation guide](INSTALL.md) to run both containers on
one machine or put BenchBase on a separate host. From the repository root
on the database server, you can preview workloads before installing the
containers.

```bash
cd benchmark
python3 bench.py list
python3 bench.py run --suite full --dry-run
```

Run the rest of the commands from this directory. Jump to
[run a benchmark](#run-a-benchmark), [compare runs](#compare-runs),
[baselines](#baselines) or [paired studies](#paired-studies).

## How the runner connects

The database server runs [`bench.py`](bench.py) and the PostgreSQL
container. Set `client.mode` in `environment.toml` to choose where to run
the BenchBase container.

| Mode | Where BenchBase runs | How the runner starts a trial |
| --- | --- | --- |
| `local` | On the database server | Directly with `docker exec`. No SSH required. |
| `ssh` (default) | On a second machine | Over SSH to Docker on the client host. |

```text
bench.py ──── local Docker or SSH ────▶ BenchBase
    │                                       │
    └── local Docker ──▶ PostgreSQL ◀── JDBC ┘
```

BenchBase sends transactions to PostgreSQL over JDBC, using loopback in
local mode. In both modes, the TPC-C backends and Q17 workers compete for
the same physical cores on the database server.

## What happens during a trial

1. The [runner](framework/runner.py) checks both containers, the database and the
   selected CPUs. For UFS it builds the scheduler once per experiment and
   attaches it for each trial. EEVDF and RR require `sched_ext` to stay
   disabled.
2. The [server helper](framework/server.py) prepares the CPU sets. The runner then
   starts the [client helper](framework/client.py), which launches BenchBase with a
   temporary configuration and a unique session tag.
3. During warmup, the server helper identifies the tagged TPC-C backends,
   starts the Q17 workers and applies the scheduling policy to both groups.
   The runner checks that placement is complete before measurement starts.
4. When BenchBase finishes warming up, the runner starts counting CPU time
   and Q17 completions for the measurement window. BenchBase records
   transaction throughput and latency over the same period.
5. Cleanup stops the trial's workers, restores the CPU sets and detaches
   UFS if the runner started it. The runner checks the results for
   unexpected SQL errors. By default, the database retains changes made
   during warmup and measurement.

## Choosing a workload

Connection settings live in `environment.toml` ([example](environment.example.toml)).
[`benchmarks.toml`](benchmarks.toml) defines the workloads. A **profile**
specifies the core, client and worker counts, priority mode and timing. A
**suite** runs a list of profiles in order, one experiment per profile.

| Profile | Physical cores | TPC-C clients | Q17 workers | What it tests |
| --- | ---: | ---: | ---: | --- |
| `tpcc_8`, `tpcc_16`, `tpcc_24` | 8, 16 or 24 | One per core | One per core | Mixed priorities at different scales |
| `tpcc_24_numa` | 24 | 24 | 24 | Mixed priorities across two NUMA nodes |
| `tpcc_oversubscribed` | 8 | 24 | 24 | More foreground clients than cores |
| `tpcc_standalone` | 8 | 8 | 0 | TPC-C alone |
| `tpcc_24_same_prio` | 24 | 24 | 24 | CPU sharing when both workloads have equal priority |

The runner [discovers CPU topology](framework/topology.py) and picks one available
hardware thread per physical core. It keeps the database workload on one
NUMA node unless the profile requests a split. For example, `tpcc_24_numa`
needs 12 cores on each of two nodes.

In local mode, BenchBase uses the remaining physical cores, one hardware
thread per core. The runner excludes all SMT siblings of the database
CPUs from the JVM's affinity mask. On a 32-core server with 24 cores on
one node, `tpcc_24` leaves eight for BenchBase. If the profile won't fit
or no core remains for the local client, the runner prints `SKIPPED` with
the reason and continues to the next profile.

For mixed priorities, UFS and EEVDF put TPC-C in the `hw` cgroup with
weight 10000 and Q17 in `lw` with weight 1. RR gives the TPC-C backends
real-time priority 90 and leaves Q17 under `SCHED_OTHER` in `lw`.
With equal priorities, both workloads share `hw` under UFS and EEVDF, or
both run at RR priority 90. Even then, a backend waiting for a lock or
disk I/O can leave more CPU time for Q17.

## Run a benchmark

Use an idle server and leave `sched_ext` disabled. The runner starts and
stops UFS for you. UFS affects the whole server while attached.

```bash
python3 bench.py check tpcc_8
python3 bench.py run tpcc_8
python3 bench.py run tpcc_8 --scheduler rr
python3 bench.py run tpcc_8 --scheduler eevdf
```

The default is UFS with three trials. Each trial warms up for 10 seconds
and measures for 60 seconds. Add `--repeat 1` for a quick check or
`--instrument` for host, PostgreSQL and JVM diagnostics. Use
`python3 bench.py run --help` for other options.

## Compare runs

Open `results/experiments/<ID>/` on the server using the ID printed after
each run. Look in `summary.csv` for individual trials and `metadata.json`
for the Git revision, settings and aggregate results. The full raw
transaction CSV stays in the BenchBase results volume.

Compare runs from the same mode. Local runs use loopback and share the
host's memory and scheduler. UFS also schedules the local JVM, and
host-wide counters from the two containers describe the same machine.
The runner keeps local and SSH baselines separate.

Read TPC-C requests per second alongside p95 and p99 latency. Check Q17
completions per second (`udf_runs_s`) to see what the foreground performance
costs the background workload. For equal priorities, `tpcc_cpu_pct` and
`udf_cpu_pct` show how the two groups split their combined CPU time.
The slowest worker's completion count (`udf_min_runs`) can reveal uneven
progress that the total hides.

To compare the two runs, set `RR_ID` and `UFS_ID` to the experiment IDs
the runner printed. The first ID is the reference, so a positive throughput
change means UFS processed more requests per second than RR. For latency,
lower is better.

```bash
python3 bench.py compare "$RR_ID" "$UFS_ID"
```

## Baselines

Saving a reference is optional. Baselines are local to the deployment,
workload and scheduler. A new run never replaces one automatically.

```bash
python3 bench.py baseline set "$RR_ID" --reason "RR reference"
python3 bench.py baseline history
python3 bench.py compare "$UFS_ID" --against rr
```

## Paired studies

Storage delays, database growth and trial order can affect small
differences. To compare two UFS revisions, replace `my-change` with a
trusted local Git branch or commit. The runner builds both revisions in
temporary directories and runs them back to back. Each revision goes first
in half the pairs, in randomized order.

```bash
python3 bench.py study tpcc_8 --base main --candidate my-change --pairs 10
python3 bench.py analyze "$STUDY_ID"
```

Set `STUDY_ID` to the ID printed at startup. The analysis reports paired
changes and confidence intervals in `results/studies/<ID>/`.
To resume an interrupted study, run
`python3 bench.py study --resume "$STUDY_ID"` from the same revision and
environment. The runner repeats any incomplete pair.

## Testing the framework

Run the offline checks from `benchmark/` with Python 3.11 or newer.
They use synthetic data and temporary files. You can run them without
Docker, SSH, sudo or a running scheduler.

```bash
python3 -m unittest discover -s tests
```

The [scheduler tests](../tests/README.md) have their own harness.
