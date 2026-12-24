# MariaDB session scheduling

`mariadb_sched` lets a connection select a cgroup class and CPU weight.
It calls the separate `mariadb-cgmv` helper to move the connection's Linux
thread. Use Linux cgroup v2 and a trusted workload. Any session can request
the high-priority class.

Use `thread_handling=one-thread-per-connection` and `thread_cache_size=0`.
Thread pooling can assign later queries to a different thread. A cached
thread can pass its placement to a new connection.

## Choose the cgroup layout

By default, loading the plugin moves **all MariaDB threads** to
`/sys/fs/cgroup/mysql`. Prepare that hierarchy before loading the plugin
and before each server restart. If the move fails, the plugin fails to load.

The CMake option `UFS_CGROUP_ROOT` sets the parent of `mysql`. For a custom
path, pass `-DUFS_CGROUP_ROOT=/absolute/path`. For **automatic discovery**,
pass `-DUFS_CGROUP_ROOT=` with an empty value. This leaves the server in its
current cgroup and places connection threads under `<service-cgroup>/mysql`.

## Build and install

Use a complete MariaDB server source tree matching the running version
and its build dependencies. These commands start in this directory with
`src` set to the absolute path of a fresh source tree. We tested 10.6.23.

```sh
build=$(mktemp -d)
helper=/usr/local/libexec/ufs/mariadb-cgmv
cp -R . "$src/plugin/mariadb_sched"
cmake -S "$src" -B "$build" -DPLUGIN_MARIADB_SCHED=DYNAMIC \
    -DUFS_CGMV_PATH="$helper" -DWITH_UNIT_TESTS=OFF
cmake --build "$build" --target mariadb_sched mariadb-cgmv
out="$build/plugin/mariadb_sched"
plugin_dir=$(sudo mariadb -NBe 'SELECT @@plugin_dir')
sudo install -D -o root -g mysql -m 4750 "$out/mariadb-cgmv" "$helper"
sudo install -m 0644 "$out/mariadb_sched.so" "$plugin_dir/mariadb_sched.so"
```

Replace `mysql` with the service account's private group if it differs.
The helper runs setuid root. Keep it and its parent directories under
administrator control. Use an absolute `UFS_CGMV_PATH` if you change its
location. Rebuild and install both targets if you change the cgroup root.
CMake remembers earlier settings. To restore the default in an existing
build directory, pass `-DUFS_CGROUP_ROOT=/sys/fs/cgroup`.

## Prepare the service cgroup

Run the setup as root in the server's cgroup and mount namespaces, with
a writable cgroup v2 mount. Choose one of the following starting points
for a fresh hierarchy.

**Default or custom parent.** Set `cg` to the configured parent. It must
already have the CPU controller enabled for its children.

```sh
set -eu
cg=/sys/fs/cgroup
grep -qw cpu "$cg/cgroup.subtree_control"
mkdir "$cg/mysql"
```

**Automatic discovery.** Set `pid` to the MariaDB server PID. Use a dedicated
service cgroup with no enabled domain controllers or populated domain
children. Make `mysql` threaded so connections can move from the service
cgroup without moving the whole server.

```sh
set -eu
relative=$(sed -n 's/^0:://p' "/proc/$pid/cgroup")
test -n "$relative" && test "$relative" != / || exit 1
cg="/sys/fs/cgroup$relative"
grep -qw cpu "$cg/cgroup.controllers"
mkdir "$cg/mysql"
echo threaded > "$cg/mysql/cgroup.type"
echo +cpu > "$cg/cgroup.subtree_control"
```

**Both layouts.** Create the two scheduling classes and enable per-thread
weights. Repeat the setup whenever the hierarchy is recreated.

```sh
echo +cpu > "$cg/mysql/cgroup.subtree_control"
for class in hw lw
do
    mkdir "$cg/mysql/$class"
    echo threaded > "$cg/mysql/$class/cgroup.type"
    echo +cpu > "$cg/mysql/$class/cgroup.subtree_control"
done
```

## Use and verify

An administrator runs `INSTALL SONAME 'mariadb_sched';` once. MariaDB
persists the registration across restarts. Then in a workload session run

```sql
SET SESSION mariadb_sched_task_weight = 10000;
SET SESSION mariadb_sched_task_class = 'hw';
SHOW WARNINGS;
SELECT TID FROM information_schema.PROCESSLIST WHERE ID = CONNECTION_ID();
```

The class defaults to `none`. For background work use `lw` and a weight of
`1`. Weights range from 1 to 10000 and default to 100. Changing the weight
while `hw` or `lw` is active reapplies placement. Setting the class to
`none` stops further updates **without moving the thread back**.

The variables record requested settings. Check for warnings after each
change and inspect the server log on failure. While the connection stays
open, use the returned Linux TID as `tid` to check the actual placement.

```sh
leaf="$cg/mysql/hw/t$tid"
sudo cat "$leaf/cgroup.threads" "$leaf/cpu.weight"
```

Weighted placement requires a threaded leaf and uses only `cgroup.threads`.
The helper creates or reuses the leaf and leaves empty directories behind
after a thread exits. `UNINSTALL SONAME 'mariadb_sched';` removes the
registration. Unloading does not undo earlier moves.
