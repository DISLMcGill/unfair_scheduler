"""Runs inside the BenchBase client container. Never transmit the JDBC password."""
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

JAR = Path("benchbase-postgres/benchbase.jar")
CONFIG = Path("config/postgres/sample_tpcc_config.xml")


def emit(event, **details):
    print(json.dumps(dict(event=event, **details)), flush=True)


def pin_client(cfg):
    """The JVM and monitoring threads inherit the helper's affinity at creation."""
    if "client_cpus" not in cfg:
        return
    cpus = set(cfg["client_cpus"])
    if not cpus or not cpus.isdisjoint(cfg["cpus"]):
        raise RuntimeError("BenchBase needs CPUs separate from the database workload")
    os.sched_setaffinity(0, cpus)
    if os.sched_getaffinity(0) != cpus:
        raise RuntimeError("BenchBase container cannot use all selected client CPUs")


def configure(cfg, token):
    root = ET.parse(CONFIG).getroot()
    url = root.findtext("url")
    target = urlsplit(url.removeprefix("jdbc:"))
    db = cfg["endpoint"]
    if (not url.startswith("jdbc:postgresql://") or target.username is not None
            or target.hostname != db["host"].lower() or target.path != "/" + db["database"]
            or (target.port or 5432) != db["port"] or root.findtext("username") != db["user"]
            or len(root.findall("works/work")) != 1):
        raise ValueError("Unexpected TPC-C server, port, user, database or phase configuration")
    for key, value in (("terminals", cfg["clients"]), ("works/work/warmup", cfg["warmup"]),
                       ("works/work/time", cfg["seconds"])):
        root.find(key).text = str(value)
    tagged, n = re.subn(r"([?&]ApplicationName=)[^&]*", r"\g<1>" + token + "_tpcc", url)
    if n != 1:
        raise ValueError("Expected one JDBC ApplicationName parameter")
    # Hash the normalized workload before inserting the trial-specific session tag.
    password = root.findtext("password")
    root.find("password").text = "[redacted]"
    info = dict(config_sha256=hashlib.sha256(ET.tostring(root)).hexdigest(),
                jar_sha256=hashlib.sha256(JAR.read_bytes()).hexdigest(),
                scale=root.findtext("scalefactor"), isolation=root.findtext("isolation"),
                rate=root.findtext("works/work/rate"), mix=root.findtext("works/work/weights"))
    root.find("password").text = password
    root.find("url").text = tagged
    return root, info


def execute(cfg, token, root):
    # Keep BenchBase's generated XML and parameter dumps private and temporary.
    out = Path("results/ufs") / token
    out.mkdir(mode=0o700, parents=True)
    with tempfile.TemporaryDirectory(prefix=token) as tmp:
        xml = Path(tmp) / "tpcc.xml"
        ET.ElementTree(root).write(xml, encoding="utf-8")
        results = Path(tmp) / "results"
        results.mkdir()
        command = ["java", "-jar", str(JAR), "-b", "tpcc", "-c", str(xml),
                   "--create=false", "--load=false", "--execute=true",
                   "--directory", str(results)]
        instrument = cfg.get("instrument")
        if instrument:
            pauses = Path(tmp) / "pauses.log"
            command.insert(1, f"-Xlog:gc,safepoint:file={pauses}:timemillis")
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace")
        if instrument:
            monitor = Monitor(cfg.get("client_cpus", []), java=[proc.pid])
            monitor.start()
        password = root.findtext("password")

        def forward():
            for line in proc.stdout:
                if "Warmup complete, starting measurements" in line:
                    if instrument:
                        monitor.mark()
                    emit("measure")
                if password:
                    line = line.replace(password, "[redacted]")
                if "jdbc:" not in line.lower() and "password" not in line.lower():
                    emit("log", line=line.rstrip())

        reader = threading.Thread(target=forward, daemon=True)
        reader.start()
        deadline = time.monotonic() + cfg["limit"]
        try:
            while proc.poll() is None:
                if select.select([sys.stdin], [], [], 0.1)[0]:
                    raise RuntimeError("Runner stopped or disconnected")
                if time.monotonic() > deadline:
                    raise TimeoutError("BenchBase exceeded deadline")
            reader.join(5)
            if proc.returncode:
                raise RuntimeError(f"BenchBase exited with {proc.returncode}")
        finally:
            if instrument:
                monitor.done.set()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        summary, = results.glob("*.summary.json")
        for file in [summary, *results.glob("*.csv")]:
            shutil.copyfile(file, out / file.name)
        if instrument:
            data = monitor.finish()
            raw, = out.glob("*.raw.csv")
            data["transactions"] = transaction_bins(raw, monitor.epoch)
            data["pauses"] = []
            for line in pauses.read_text().splitlines():
                match = re.search(r"^\[(\d+)ms\].*Safepoint [^,]+,.*Total: (\d+) ns", line)
                if match:
                    data["pauses"].append(dict(s=int(match[1])/1000-monitor.epoch,
                                               ms=int(match[2])/1e6, gc="GC" in line or "Collect" in line))
            emit("telemetry", data=data)
        files = {f.name: f.read_text() for f in out.iterdir() if not f.name.endswith(".raw.csv")}
        emit("results", path=str(out), files=files)


if __name__ == "__main__":
    config = json.loads(sys.argv[1])
    run_id = sys.argv[2] if len(sys.argv) > 2 else "ufs_0000000000000000"
    if not re.fullmatch(r"ufs_[0-9a-f]{16}", run_id):
        raise ValueError("Invalid run ID")
    if not shutil.which("java") or not os.access("results", os.W_OK):
        raise RuntimeError("Client needs Java and writable results/")
    pin_client(config)
    tree, details = configure(config, run_id)
    if len(sys.argv) == 2:
        # A matching XML alone does not establish that the database is
        # reachable from the client or that its credentials work.
        import psycopg2
        from contextlib import closing
        db = config["endpoint"]
        with closing(psycopg2.connect(host=db["host"], port=db["port"],
                                      dbname=db["database"], user=db["user"],
                                      password=tree.findtext("password"),
                                      connect_timeout=6)) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT extract(epoch FROM pg_postmaster_start_time())::text "
                               "FROM public.warehouse LIMIT 1")
                row = cursor.fetchone()
                if not row:
                    raise RuntimeError("No accessible warehouse data")
                instance = row[0]
        emit("checked", details=details, instance=instance)
    else:
        if details != config["client"]:
            raise RuntimeError("Client configuration changed after preflight")
        execute(config, run_id, tree)
