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

## How the two hosts work together

Run [`bench.py`](../bench.py) from the repository root on the database
server. It coordinates the whole experiment. Once you've followed the
[installation guide](../environment/README.md), you can run trials without
switching between machines.

```text
Database server                                  Load generator
┌───────────────────────────────┐                ┌──────────────────────┐
│ bench.py                      │─── SSH ───────▶│ Docker               │
│   ├── host scheduler          │                │   └── ufs-benchbase  │
│   └── Docker                  │                │         BenchBase    │
│         └── ufs-postgres      │                │            │         │
│               PostgreSQL ◀────┼──── JDBC ──────┼────────────┘         │
└───────────────────────────────┘                └──────────────────────┘
```

SSH carries the runner's commands and results. BenchBase sends transactions
directly to PostgreSQL over a separate connection. The load generator runs
the Java client, while **both sets of PostgreSQL processes compete on the
database server**. An eight-core profile limits those processes to eight
physical cores on that server.

## What happens during a trial

1. The [runner](runner.py) checks both containers, the database and the
   selected CPUs. For UFS it builds the scheduler once per experiment and
   attaches it for each trial. EEVDF and RR require `sched_ext` to stay
   disabled.
2. The [server helper](server.py) prepares the CPU sets. The runner then
   starts the [client helper](client.py), which launches BenchBase with a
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

UFS affects the entire server while attached. Use an idle benchmark host
and let the runner start and stop the scheduler.

## Choosing a workload

Connection settings live in `environment.toml` ([example](../environment.example.toml)).
[`benchmarks.toml`](../benchmarks.toml) defines the workloads. A **profile**
specifies the core, client and worker counts, priority mode and timing. A
**suite** runs a list of profiles in order, one experiment per profile.

| Profile | Physical cores | TPC-C clients | Q17 workers | What it tests |
| --- | ---: | ---: | ---: | --- |
| `tpcc_8`, `tpcc_16`, `tpcc_24` | 8, 16 or 24 | One per core | One per core | Mixed priorities at different scales |
| `tpcc_24_numa` | 24 | 24 | 24 | Mixed priorities across two NUMA nodes |
| `tpcc_oversubscribed` | 8 | 24 | 24 | More foreground clients than cores |
| `tpcc_standalone` | 8 | 8 | 0 | TPC-C alone |
| `tpcc_24_same_prio` | 24 | 24 | 24 | CPU sharing when both workloads have equal priority |

The runner [discovers CPU topology](topology.py) and picks one available
hardware thread per physical core. It keeps all cores on one NUMA node
unless the profile requests a split. For example, `tpcc_24_numa` needs
12 cores on each of two nodes. If a profile won't fit, the runner prints
`SKIPPED` with the reason and continues to the next profile.

For mixed priorities, UFS and EEVDF put TPC-C in the `hw` cgroup with
weight 10000 and Q17 in `lw` with weight 1. RR gives the TPC-C backends
real-time priority 90 and leaves Q17 under `SCHED_OTHER` in `lw`.
With equal priorities, both workloads share `hw` under UFS and EEVDF, or
both run at RR priority 90. Even then, a backend waiting for a lock or
disk I/O can leave more CPU time for Q17.

## Running and reading an experiment

Preview the available profiles and their CPU assignments locally.

```bash
python3 bench.py list
python3 bench.py run --suite full --dry-run
```

After installation, check the setup and run the default UFS workload.
Run the same profile with RR to get a reference.

```bash
python3 bench.py check tpcc_8
python3 bench.py run tpcc_8
python3 bench.py run tpcc_8 --scheduler rr
```

By default, each experiment runs three trials with 10 seconds of warmup
and 30 seconds of measurement each. Use the printed experiment ID to open
`benchmark_results/experiments/<ID>/` on the server. Start with `summary.csv`
for individual trials and `metadata.json` for the Git revision, settings and
aggregate results. The full raw transaction CSV stays on the client.

Read TPC-C requests per second alongside p95 and p99 latency. Check Q17
completions per second (`udf_runs_s`) to see what the foreground performance
costs the background workload. For equal priorities, `tpcc_cpu_pct` and
`udf_cpu_pct` show how the two groups split their combined CPU time.
The slowest worker's completion count (`udf_min_runs`) can reveal uneven
progress that the total hides.

To compare the two runs, set `RR_ID` and `UFS_ID` to the experiment IDs
the runner printed. The first ID is the reference, so a positive throughput
change means UFS processed more requests per second than RR.

```bash
python3 bench.py compare "$RR_ID" "$UFS_ID"
```

The comparison reads local results. You decide which experiments to keep
as [baselines](../BENCHMARKING.md#baselines).

Small differences can come from database growth, storage delays or the
order of the trials. To evaluate a scheduler change, use a
[paired study](../BENCHMARKING.md#paired-studies). It runs two revisions
back to back, randomizes which goes first and balances both orders. The
[command reference](../BENCHMARKING.md) shows how to run a study, resume it
and read the results.

## Testing the framework

Run the offline checks from the repository root with Python 3.11 or newer.
They use synthetic data and temporary files. You can run them without
Docker, SSH, sudo or a running scheduler.

```bash
python3 -m unittest discover -s benchmark/tests
```

The [scheduler tests](../tests/README.md) have their own harness.
