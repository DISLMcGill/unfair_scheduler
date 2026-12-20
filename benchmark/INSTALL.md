# Set up the benchmark on two hosts

You'll run PostgreSQL and the scheduler on one Linux machine (the **server**)
and BenchBase on another (the **client**). The server tells the client when
to start a trial over SSH. BenchBase connects back to PostgreSQL to run the
transactions. The [framework overview](README.md) shows how the
pieces fit together.

Use the same Git revision on both machines. You only need to set up the
containers and load the data once. After that, you can run every experiment
from the server.

## Before you start

| Where | What you'll need |
| --- | --- |
| Both hosts | Docker Engine, Docker Compose v2 with Buildx, and an account that can run Docker commands. The setup script uses Python 3.11 or newer. |
| Server | Python 3.11 or newer for the runner, cgroup v2 with the CPU and cpuset controllers, and a kernel that exposes `/sys/kernel/sched_ext`. |
| Client | An SSH account the server can reach without a password prompt. BenchBase, Java and the Python runtime for trials come with the client image. |

For UFS, install `pkg-config` and the development packages for libbpf and
libnuma on the server. From the repository root, follow the scheduler
[build instructions](../README.md#build-instructions) through `make build`.
The loader needs noninteractive sudo. Leave the scheduler stopped so the
runner can start it for each trial.

Choose an idle server. UFS affects every process on the host while it's
attached. The PostgreSQL container shares the host's network, PID and cgroup
namespaces. It needs write access to the benchmark cgroups and the
`SYS_NICE` capability to set real-time priorities. The client shares only
the host network.

Verify the client's SSH host key on the server. Allow the client through
the server's firewall on the PostgreSQL port (5432 by default). Restrict
access to the client and use a trusted network, since the supplied BenchBase
configuration connects without TLS.

Allow time for the first image builds and data load. The server needs room
for the Q17 dataset, 32 TPC-C warehouses and PostgreSQL's write-ahead log.
Leave space for the database and results to grow as you run experiments.

## 1. Configure both hosts

On both hosts, start at the repository root and make a local copy of the
example configuration. Run the rest of this guide from `benchmark/`.

```bash
cd benchmark
cp environment.example.toml environment.toml
```

Edit `environment.toml` on both hosts. Most installations only need three
values.

| Setting | What to enter |
| --- | --- |
| `server.hostname` | The database server's IP address or hostname as the client sees it. |
| `client.hostname` | The hostname or SSH alias the server uses to reach the client. |
| `database.client_cidr` | The client's source address as PostgreSQL sees it. Use a range such as `192.0.2.10/32` to allow a single IPv4 address. |

Keep the database settings and container names the same on both machines.
Check that the port and container names are available. If you already use
an SSH agent or an alias in `~/.ssh/config`, you can leave `[client.ssh]`
empty. Only the server uses those settings. Keep your SSH key on the server.

Run this on each host and enter the **same database password** both times.

```bash
python3 environment/configure.py
```

The script generates `environment/.env` for Compose and stores the password
in `environment/secrets/db_password`. Git ignores both files. The secrets
directory is private to your account, and the password file is readable by
the different user IDs inside the containers.

## 2. Start PostgreSQL on the server

```bash
sudo bash environment/scripts/setup_cgroups.sh
docker compose -f environment/docker-compose.yml up -d --build --wait --wait-timeout 1200 postgres
```

The first command prepares the `parent/hw` and `parent/lw` cgroups with
weights 10000 and 1. It stops if either group is in use. Run it again after
a reboot. The benchmark runner chooses the CPUs for each workload.

On the first start, PostgreSQL 17.9 creates a dedicated benchmark login and
installs the Q17 worker and its progress table. It also generates, indexes
and checks the two TPC-H tables that Q17 uses, with 200,000 rows in `part`
and 6,001,215 in `lineitem`. Compose waits for that work to finish.
Subsequent starts reuse the `pgdata` volume.

## 3. Start BenchBase and load TPC-C on the client

Once the server's Compose command finishes, run both commands on the client.

```bash
docker compose -f environment/docker-compose.yml up -d --build --wait benchbase
docker compose -f environment/docker-compose.yml exec -T benchbase python3 /opt/ufs/client.py load
```

The client generates its own BenchBase XML, loads 32 warehouses and checks
the data. The same command widens `warehouse.w_ytd` and `district.d_ytd`
from `numeric(12,2)` to `numeric(13,2)`. These totals grow with every
Payment transaction, so the extra digit lets you run more trials before
they overflow.

When you see `Verified 32 TPC-C warehouses and Payment headroom.`, setup
is complete. You can repeat `load` on an idle installation. It reuses
complete data, upgrades the original Payment columns if necessary and
refuses to overwrite a partial load.

## Run your first experiment

On the server, preview the available workloads and check both containers.
These commands leave the scheduler stopped.

```bash
python3 bench.py list
python3 bench.py check tpcc_8 --scheduler eevdf
python3 bench.py check tpcc_8 --scheduler ufs
```

If `tpcc_8` shows up as `SKIPPED`, check the reason in the output.
For a smaller machine, pass the same `--cpus` value to `check` and `run`.
To try a single trial with the native Linux scheduler, run the following.

```bash
python3 bench.py run tpcc_8 --scheduler eevdf --repeat 1
```

Trials write to the database, including during warmup. Keep the server's
`results/` directory and both Docker volumes. See the
[benchmark README](README.md#run-a-benchmark) for UFS and RR runs, paired
comparisons and saved baselines.

## Troubleshooting

- **PostgreSQL isn't ready.** On the server, run
  `docker compose -f environment/docker-compose.yml logs postgres`.
  Check the available disk space if initialization stopped.
- **BenchBase can't connect.** Check the server address, port, client source
  address and password on both machines. On an idle client, run
  `docker compose -f environment/docker-compose.yml exec -T benchbase python3 /opt/ufs/client.py check`
  to verify the existing dataset without changing the tables.
- **The load was interrupted.** Check the logs and disk space before
  retrying. A partial dataset needs recovery or a fresh, empty volume.
  Preserve any data you need before replacing a volume.
- **You changed the configuration.** Rerun `python3 environment/configure.py`
  and the relevant Compose command. The script keeps the existing password.
  Editing the TOML alone won't rename an existing database or rotate its
  credentials. You can point the script and runner at a different TOML file
  with `UFS_ENVIRONMENT`. Shell variables such as `DB_HOST`, `SERVER_CONTAINER`
  and `CLIENT_CONTAINER` override the generated Compose settings.
