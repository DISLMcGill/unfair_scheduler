# Database integrations

Use the plugin for your database to choose a scheduling class and CPU
weight from SQL. Both plugins work independently of the benchmark framework.

| Database | Install | What moves |
| --- | --- | --- |
| PostgreSQL | [`pg_sched` extension](postgres/plugin/README.md) | The session's backend process |
| MariaDB | [`mariadb_sched` plugin](mariadb/plugin/README.md) | All server threads at plugin load by default, then the session's connection thread |

MariaDB uses `/sys/fs/cgroup/mysql` by default. Choose
[automatic discovery](mariadb/plugin/README.md#choose-the-cgroup-layout)
to keep the server in its existing cgroup.

Both use Linux cgroup v2. With the default UFS rules, `hw` selects the
time-sensitive class and `lw` selects background work. The scheduler
excludes subtrees under `user.slice` from the time-sensitive class.
Each plugin creates a leaf cgroup for the process or thread and sets
its `cpu.weight` to a value from 1 to 10000.

Use these plugins where you trust users to choose their own class.
Each database runs under its usual service account. A small setuid-root
helper creates the leaf cgroup, sets its weight and moves the backend or
thread. Each helper accepts a class name and determines the destination
itself. The database account needs no write access to the cgroup tree.

Install the helpers with mode `4750` and restrict their groups to the
respective database services. Use a filesystem that permits setuid
execution and a service configuration that allows it.

## Optional PostgreSQL lock hints

The [server patch](postgres/lock_hinting/patches/) reports spin delays
and relation lock waits to UFS so it can temporarily boost a lock holder.
You can use the SQL plugin and the patch independently.

To try lock hints, install the PostgreSQL build dependencies and libbpf
development files. From the repository root, build the patched PostgreSQL
17.8 server and enable lock hints in both halves of UFS.

```sh
./integrations/postgres/lock_hinting/build.sh
make -B build loader EXTRA_CFLAGS=-DLOCK_HINTING=1
```

The [build script](postgres/lock_hinting/build.sh) clones PostgreSQL into
its own `postgresql/` directory and installs it under `postgresql/install/`.
Pass an empty source directory and an installation prefix as arguments
to choose different paths. Use that installation's `pg_config` if you
also build the SQL plugin.

Run the loader before starting the patched server. The lock-hinting
loader pins the ring buffer at `/sys/fs/bpf/postgres_rb` and sets mode
`0777` on both the pin and `/sys/fs/bpf`. Use an isolated test host.
