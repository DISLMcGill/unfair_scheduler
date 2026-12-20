"""Runs inside the selected database container. stdin is the control pipe."""
from itertools import groupby
import json
import os
from pathlib import Path
import pwd
import re
import select
import subprocess
import sys
import time

ROOT = Path("/sys/fs/cgroup/parent")
PSQL = "psql"
GROUPS = {"hw": 10000, "lw": 1}


def emit(event, **details):
    print(json.dumps(dict(event=event, **details)), flush=True)


def psql(sql, *, name="ufs_monitor", worker=False, timeout=10, monitor=None):
    # Keep scheduling privileges in the watcher. Drop them for all SQL commands.
    user = pwd.getpwnam(OS_USER)
    env = dict(os.environ, HOME=user.pw_dir, PGAPPNAME=name, PGCONNECT_TIMEOUT="4",
               PGOPTIONS=f"-c statement_timeout={timeout * 1000}")
    args = [PSQL, "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
            "-U", ENDPOINT["user"], "-d", ENDPOINT["database"], "-c", sql]
    options = dict(env=env, user=user.pw_uid, group=user.pw_gid, extra_groups=[],
                   stdin=subprocess.DEVNULL, text=True)
    if monitor is not None:
        options["stdin"] = subprocess.PIPE
        proc = subprocess.Popen(args[:-2], stdout=monitor, **options)
        proc.stdin.write(sql + f"\n\\watch interval=0.1 count={timeout * 10}\n")
        proc.stdin.close()
        return proc
    if worker:
        return subprocess.Popen(args, stdout=subprocess.DEVNULL, **options)
    return subprocess.check_output(args, timeout=timeout + 2, **options).strip()


def members(group):
    return {int(pid) for pid in (ROOT / group / "cgroup.procs").read_text().split()}


def cpu_mask(cpus):
    """Match Linux cpuset.cpus.effective, which compresses consecutive IDs."""
    ranges = []
    for _, run in groupby(enumerate(sorted(cpus)), key=lambda item: item[1] - item[0]):
        ids = [cpu for _, cpu in run]
        ranges.append(str(ids[0]) if len(ids) == 1 else f"{ids[0]}-{ids[-1]}")
    return ",".join(ranges)


def check_tpcc():
    """Keep deployment checks cheap and read-only before each experiment."""
    ready = psql("""
        BEGIN READ ONLY;
        SET LOCAL lock_timeout = '5s';
        SELECT (SELECT count(*) FROM public.warehouse) = 32
           AND (SELECT count(*) FROM public.district) = 320
           AND EXISTS (SELECT FROM public.customer)
           AND EXISTS (SELECT FROM public.item)
           AND EXISTS (SELECT FROM public.stock)
           AND EXISTS (SELECT FROM public.history)
           AND EXISTS (SELECT FROM public.oorder)
           AND EXISTS (SELECT FROM public.order_line)
           AND EXISTS (SELECT FROM public.new_order)
           AND (SELECT count(*) FROM information_schema.columns
                WHERE table_schema = 'public' AND data_type = 'numeric'
                  AND numeric_precision >= 13 AND numeric_scale = 2
                  AND (table_name, column_name) IN (('warehouse', 'w_ytd'), ('district', 'd_ytd'))
                  AND 10::numeric^(numeric_precision - numeric_scale) -
                      CASE WHEN table_name = 'warehouse' THEN (SELECT max(w_ytd) FROM public.warehouse)
                           ELSE (SELECT max(d_ytd) FROM public.district) END > 1e8) = 2;
        COMMIT;
    """)
    if ready != "t":
        raise RuntimeError("Incomplete TPC-C data or insufficient Payment headroom. "
                           "Run the BenchBase client's check command for details.")


def preflight(cfg):
    if cfg["scheduler"] == "rr":
        caps = next(line for line in Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("CapEff:"))
        if not int(caps.split()[1], 16) & (1 << 23):  # CAP_SYS_NICE
            raise RuntimeError("RR requires CAP_SYS_NICE in the server container")
    for group, weight in GROUPS.items():
        path = ROOT / group
        if members(group) or int((path / "cpu.weight").read_text()) != weight:
            raise RuntimeError(f"{group} is busy or has unexpected weight")
        for file in ("cpuset.cpus", "cgroup.procs"):
            if not os.access(path / file, os.W_OK):
                raise RuntimeError(f"{path / file} is not writable")
    status = psql("""
        SELECT current_setting('server_version_num'), current_setting('max_connections'),
          (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
           AND backend_type='client backend' AND pid<>pg_backend_pid()),
          has_function_privilege('public.tpch_q17_worker(text,integer)','EXECUTE'),
          (SELECT bool_and(has_table_privilege('public.udf_runs', privilege))
             FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) AS privilege),
          md5(pg_get_functiondef('public.tpch_q17_worker(text,integer)'::regprocedure))
    """).split("|")
    if status[2] != "0":
        raise RuntimeError("Other clients connected to the benchmark database")
    if status[3:5] != ["t", "t"] or cfg["clients"] + cfg["burns"] + 5 > int(status[1]):
        raise RuntimeError(f"Check worker grants and connection limit ({status[1]})")
    info = dict(postgres=status[0], procedure=status[5], weights=GROUPS)
    if cfg.get("same_prio"):
        # A long serializable transaction can exhaust the predicate lock table.
        # Keep references with different capacity or promotion settings separate.
        limits = psql("""
            SELECT current_setting('max_pred_locks_per_transaction'),
                   current_setting('max_pred_locks_per_relation'),
                   current_setting('max_pred_locks_per_page'),
                   current_setting('max_connections'),
                   current_setting('max_prepared_transactions')
        """).split("|")
        info["predicate_locks"] = dict(zip(
            ("max_pred_locks_per_transaction", "max_pred_locks_per_relation",
             "max_pred_locks_per_page", "max_connections", "max_prepared_transactions"),
            map(int, limits), strict=True))
    return info


def sessions(name):
    rows = psql(f"""
        SELECT pid FROM pg_stat_activity WHERE datname=current_database()
        AND usename=current_user AND backend_type='client backend'
        AND application_name='{name}' AND pid<>pg_backend_pid()
    """)
    return {int(pid) for pid in rows.split()}


def control(delay, deadline):
    if time.monotonic() > deadline:
        raise TimeoutError("Server watcher expired")
    if select.select([sys.stdin], [], [], delay)[0]:
        message = sys.stdin.readline().strip()
        if message != "measure":
            raise RuntimeError("Runner stopped or disconnected")
        return message


def wait_group(name, count, deadline):
    while True:
        pids = sessions(name)
        if len(pids) == count:
            return pids
        if len(pids) > count:
            raise RuntimeError(f"Unexpected {name} backend count: {len(pids)}")
        if control(0.1, deadline):
            raise RuntimeError("Measurement started before assignment")


def assign(group, pids, cpus):
    path = ROOT / group
    if members(group):
        raise RuntimeError(f"{group} already occupied")
    for pid in sorted(pids):
        (path / "cgroup.procs").write_text(str(pid))
    if members(group) != pids or any(os.sched_getaffinity(pid) != cpus for pid in pids):
        raise RuntimeError(f"{group} assignment or affinity mismatch")


def assign_clients(pids, cpus, rr_priority):
    if not rr_priority:
        assign("hw", pids, cpus)
        return
    # Native RR keeps the original cgroup and sets affinity directly.
    for pid in sorted(pids):
        os.sched_setaffinity(pid, cpus)
        os.sched_setscheduler(pid, os.SCHED_RR, os.sched_param(rr_priority))


def assign_workload(high, low, cpus, rr_priority, same_prio):
    if high & low:
        raise RuntimeError("TPC-C and UDF backend IDs overlap")
    if same_prio:
        # Match --same-prio: one hw group, or RR at the same priority for all.
        assign_clients(high | low, cpus, rr_priority)
    else:
        assign_clients(high, cpus, rr_priority)
        assign("lw", low, cpus)


def live_backends(pids, cpus, rr_priority=0):
    policy = os.SCHED_RR if rr_priority else os.SCHED_OTHER
    live = set()
    for pid in pids:
        try:
            if (os.sched_getscheduler(pid) != policy
                    or os.sched_getparam(pid).sched_priority != rr_priority
                    or os.sched_getaffinity(pid) != cpus):
                raise RuntimeError(f"Unexpected scheduling policy, priority or affinity for {pid}")
            live.add(pid)
        except ProcessLookupError:
            pass
    return live


def shared_clients(high, low, cpus, rr_priority):
    """Verify both tagged sets, then return only the surviving TPC-C PIDs."""
    hw = members("hw")
    expected = set() if rr_priority else high | low
    if members("lw") or not hw <= expected:
        raise RuntimeError("Unexpected cgroup membership during same-priority trial")
    live = live_backends(high | low, cpus, rr_priority)
    if not rr_priority:
        # A disconnect can leave a short-lived zombie visible to sched_get*.
        live &= hw
    if not low <= live:
        raise RuntimeError("UDF worker lost during trial")
    return live & high


def counts(ids):
    if not ids:
        return {}
    rows = psql(f"SELECT worker_id,completed_runs FROM public.udf_runs WHERE worker_id IN ({ids})")
    return {worker: int(n) for worker, n in (row.split("|") for row in rows.splitlines())}


def watch(cfg, token):
    scheduler = cfg["scheduler"]
    rr_priority = cfg["rr"]["priority"] if scheduler == "rr" else 0
    same_prio = cfg.get("same_prio", False)
    udf_priority = rr_priority if same_prio else 0
    client, burn = token + "_tpcc", token + "_udf"
    names = [f"{token}_{i}" for i in range(1, cfg["burns"] + 1)]
    ids = ",".join(f"'{name}'" for name in names)
    cpus = set(cfg["cpus"])
    mask = cpu_mask(cpus)
    deadline = time.monotonic() + cfg["limit"]
    original = {}
    workers = []
    errors = []
    monitor = database = None
    try:
        if counts(ids):
            raise RuntimeError("Run IDs already in use")
        for group in GROUPS:
            if (rr_priority and group == "hw") or (same_prio and group == "lw"):
                continue
            path = ROOT / group / "cpuset.cpus"
            original[path] = path.read_text()
            path.write_text(mask)
            if (path.parent / "cpuset.cpus.effective").read_text().strip() != mask:
                raise RuntimeError(f"Effective cpuset mismatch for {group}")
        emit("ready", cpus=mask)
        # Allow one second for short-lived setup connections to finish.
        while not sessions(client):
            if control(0.1, deadline):
                raise RuntimeError("No matching TPC-C sessions at measurement start")
        if control(1, deadline):
            raise RuntimeError("Warmup too short")
        high = wait_group(client, cfg["clients"], deadline)
        for name in names:
            workers.append(psql(f"CALL public.tpch_q17_worker('{name}', 1)",
                                worker=True, name=burn, timeout=cfg["limit"]))
        if rr_priority and names and control(1, deadline):
            raise RuntimeError("Warmup too short for RR worker startup")
        low = wait_group(burn, len(names), deadline) if names else set()
        if sessions(client) != high:
            raise RuntimeError("Client backends changed before assignment")
        assign_workload(high, low, cpus, rr_priority, same_prio)

        def clients():
            if same_prio:
                return shared_clients(high, low, cpus, rr_priority)
            if scheduler == "ufs":
                return members("hw")
            live = live_backends(high, cpus, rr_priority)
            return live if rr_priority else live & members("hw")

        if clients() != high or live_backends(low, cpus, udf_priority) != low:
            raise RuntimeError("Backend lost during assignment")
        if cfg.get("instrument"):
            monitor = Monitor(cfg["cpus"], hw=high, lw=low)
            database = DatabaseMonitor(psql, high, cfg["limit"])
            monitor.start()
        emit("assigned", hw=sorted(high), lw=sorted(low), scheduler=scheduler,
             tpcc_priority=rr_priority, tpcc_policy="SCHED_RR" if rr_priority else "SCHED_OTHER",
             udf_priority=udf_priority, udf_policy="SCHED_RR" if udf_priority else "SCHED_OTHER")
        start = None
        while True:
            if control(0.05, deadline):
                if monitor:
                    monitor.mark()
                initial = counts(ids)
                if set(initial) != set(names) or start is not None:
                    raise RuntimeError("Incomplete UDF startup or duplicate measure event")
                start = time.monotonic()
                emit("measuring", initial=initial)
            if any(proc.poll() is not None for proc in workers):
                raise RuntimeError("UDF worker lost during trial")
            if not same_prio and (members("lw") != low
                                  or (scheduler != "ufs" and live_backends(low, cpus) != low)):
                raise RuntimeError("UDF worker lost during trial")
            if clients() != high or (start and time.monotonic() - start >= cfg["seconds"]):
                if start is None:
                    raise RuntimeError("TPC-C client lost during warmup")
                # Bound the snapshot by measurement duration even if shutdown is slow.
                final = counts(ids)
                elapsed = time.monotonic() - start
                if set(final) != set(names) or abs(elapsed - cfg["seconds"]) > 0.5:
                    raise RuntimeError(f"Incomplete workload overlap ({elapsed:.3f}s)")
                emit("snapshot", final=final, elapsed=elapsed,
                     udf_count=sum(final.values()) - sum(initial.values()))
                # All RR peers may still be draining their final transactions.
                # The counters and elapsed time above are already frozen.
                until = time.monotonic() + (15 if same_prio else 3)
                while clients():
                    control(0.05, until)
                if monitor:
                    data = monitor.finish()
                    data["postgres"] = database.finish(monitor.epoch)
                    emit("telemetry", data=data)
                emit("completed")
                break
    finally:
        if monitor:
            monitor.done.set()
        if database:
            try:
                database.close()
            except Exception as exc:
                errors.append(str(exc))
        # Never target sessions by address or by a pattern in the process title.
        try:
            # Signal all sessions together. Waiting in each call serializes exits
            # and can leave the last low-priority worker waiting under UFS.
            psql(f"""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                     WHERE datname=current_database() AND usename=current_user
                       AND backend_type='client backend'
                       AND application_name IN ('{burn}', '{client}')""")
            end = time.monotonic() + 10
            for proc in workers:
                proc.wait(timeout=max(0.1, end - time.monotonic()))
            # A local psql exit can precede the backend leaving pg_stat_activity.
            # Share the existing cleanup deadline. Never delete live workers' rows.
            while sessions(burn) or sessions(client):
                if time.monotonic() >= end:
                    raise RuntimeError("Tagged PostgreSQL sessions remain")
                time.sleep(.05)
            if workers:
                psql(f"DELETE FROM public.udf_runs WHERE worker_id IN ({ids})")
        except Exception as exc:
            errors.append(str(exc))
        for path, old in original.items():
            try:
                path.write_text(old)
                if path.read_text().strip() != old.strip():
                    raise RuntimeError(f"Failed to restore {path}")
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError(f"Server cleanup failed: {errors}")
        emit("restored")


if __name__ == "__main__":
    config = json.loads(sys.argv[1])
    ENDPOINT = config["endpoint"]
    OS_USER = "postgres"
    for variable in ("PGHOSTADDR", "PGSERVICE", "PGPASSWORD"):
        os.environ.pop(variable, None)
    os.environ.update(PGHOST="/var/run/postgresql", PGPORT=str(ENDPOINT["port"]))
    if (os.environ.get("POSTGRES_DB"), os.environ.get("POSTGRES_USER")) != (
            ENDPOINT["database"], ENDPOINT["user"]):
        raise RuntimeError("Server image and configured database or role differ")
    if len(sys.argv) == 2:
        check_tpcc()
    info = preflight(config)
    if len(sys.argv) == 2:
        # Match the remote connection to this server before starting TPC-C.
        instance = psql("SELECT extract(epoch FROM pg_postmaster_start_time())::text")
        emit("checked", details=info, instance=instance)
    else:
        if info != config["server"]:
            raise RuntimeError("Server environment changed after preflight")
        run_id = sys.argv[2]
        if not re.fullmatch(r"ufs_[0-9a-f]{16}", run_id):
            raise ValueError("Invalid run ID")
        watch(config, run_id)
