# Running UFS benchmarks

Start with the [framework overview](benchmark/README.md) and
[two-host setup guide](environment/README.md). Run these commands from the
repository root on the database server. Use an idle server and leave
`sched_ext` disabled. The runner starts and stops UFS for you.

## Choose a workload

[benchmarks.toml](benchmarks.toml) defines the profiles and suites.
These commands show what would run without contacting the client.

```bash
python3 bench.py list
python3 bench.py run --suite full --dry-run
```

The runner chooses physical cores automatically. If a profile needs more
cores or NUMA nodes than the server has, it prints `SKIPPED` and the reason.

## Run a benchmark

```bash
python3 bench.py check tpcc_8
python3 bench.py run tpcc_8
python3 bench.py run tpcc_8 --scheduler rr
python3 bench.py run tpcc_8 --scheduler eevdf
```

The default is UFS with three trials. Each trial warms up for 10 seconds
and measures for 30 seconds. Add `--repeat 1` for a quick check or
`--instrument` for host, PostgreSQL and JVM diagnostics. Use
`python3 bench.py run --help` for other options.

The runner prints an experiment ID for each profile. Open
`benchmark_results/experiments/<ID>/summary.csv` for individual trials
and `metadata.json` for the settings, Git revision and summary.
PostgreSQL keeps changes between trials, including warmup.

## Compare runs

Use the IDs printed by the runner. Put the reference first. A positive
throughput change means the candidate was faster. For latency, lower is
better. On equal-priority runs, also compare CPU shares and Q17 progress.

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

For a closer comparison, replace `my-change` with a trusted local Git
branch or commit. The runner builds both revisions in temporary directories
and runs them back to back, balancing which runs first.

```bash
python3 bench.py study tpcc_8 --base main --candidate my-change --pairs 10
python3 bench.py analyze "$STUDY_ID"
```

Use the study ID printed at startup. The analysis reports paired changes
and confidence intervals. To resume an interrupted study, run
`python3 bench.py study --resume "$STUDY_ID"` from the same revision and
environment. The runner repeats any incomplete pair.
