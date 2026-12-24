# PostgreSQL session scheduling

`pg_sched` lets a session move its own PostgreSQL backend to a UFS class
and set its CPU weight. It works with an unmodified PostgreSQL server.

## Prepare the cgroups

As root, create a dedicated cgroup v2 subtree under a parent with the
CPU controller enabled. This example starts with a new directory.

```sh
set -eu
root=/sys/fs/cgroup/parent
mkdir "$root"
grep -qw cpu "$root/cgroup.controllers"
mkdir "$root/hw" "$root/lw"
for dir in "$root" "$root/hw" "$root/lw"
do
    echo +cpu > "$dir/cgroup.subtree_control"
done
```

Start PostgreSQL as usual. Leave `hw` and `lw` empty so they can distribute
CPU to their children. Use a separate subtree if another tool places
processes directly in those groups.

## Build and install

From this directory, use the target server's `pg_config` and PGXS development
files. Set `root` to the path prepared above and `PG_GROUP` to the private
group of the PostgreSQL service account.

```sh
config=$(command -v pg_config)
root=/sys/fs/cgroup/parent
make PG_CONFIG="$config" CGROUP_ROOT="$root"
sudo make install PG_CONFIG="$config" CGROUP_ROOT="$root" PG_GROUP=postgres
```

Run `make clean` before changing the server version or cgroup path.
PGXS installs `pg_sched-cgmv` alongside the server executable with owner
`root`, group `PG_GROUP` and mode `4750`. Keep that directory under
administrator control. The helper uses the calling backend's PID to
create the leaf, set its weight, move the backend and request `SCHED_EXT`.

## Enable and verify

As an administrator, create the extension once per database. To load
the settings automatically for new connections, add `pg_sched` to
`session_preload_libraries`. This example assumes the list is empty.

```sql
CREATE EXTENSION pg_sched;
ALTER DATABASE mydb SET session_preload_libraries = 'pg_sched';
```

Reconnect to `mydb`. An administrator can also run `LOAD 'pg_sched';`
for a single session. Loading the module matters because PostgreSQL can
accept custom setting names before the code that handles them is loaded.

```sql
SET pg_sched.task_weight = 10000;
SET pg_sched.task_class = 'hw';
SELECT * FROM ufs.backend_settings;
```

The settings default to `none` and weight 100. Use `lw` for background
work. Setting a weight from 1 to 10000 while a class is active reapplies
placement. Selecting `none` stops further moves and leaves the current
placement intact, including when a transaction restores `none`.

The view shows the requested settings. Grant access to the `ufs` schema
and view if other roles need to read them. Placement failures produce
warnings. While the session is open, verify its actual placement with
the PID from the view.

```sh
leaf="$root/hw/p$pid"
sudo cat "$leaf/cgroup.procs" "$leaf/cpu.weight"
```

Empty leaves remain after a backend exits. Remove them when they are
no longer in use.

## Test

Point `PGHOST` and `PGPORT` at a disposable server and run
`make installcheck PG_CONFIG="$config"` after installation. PGXS recreates
the `contrib_regression` database. The test checks installation, setting
validation and transaction rollback with the class left at `none`.
