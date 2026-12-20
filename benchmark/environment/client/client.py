"""Entrypoint for the BenchBase container and its one-time TPC-C loader."""
import argparse
from contextlib import closing
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

TEMPLATE = Path(__file__).with_name("tpcc.xml")
CONFIG = Path("config/postgres/sample_tpcc_config.xml")
JAR = Path("benchbase-postgres/benchbase.jar")
TABLES = ["warehouse", "district", "customer", "item", "stock",
          "history", "oorder", "order_line", "new_order"]


def connection():
    password = Path(os.environ.get("DB_PASSWORD_FILE", "/run/secrets/db_password"))
    params = dict(host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]),
                  dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
                  password=password.read_text().rstrip("\r\n"))
    if not params["password"] or "\n" in params["password"] or "\r" in params["password"]:
        raise SystemExit("Expected a single-line nonempty database password")
    if not 1 <= params["port"] <= 65535:
        raise SystemExit("Invalid database port")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", params["dbname"]):
        raise SystemExit("Invalid database name")
    return params


def render(params):
    host = params["host"]
    if ":" in host:
        host = f"[{ipaddress.IPv6Address(host)}]"
    elif not re.fullmatch(r"[a-zA-Z0-9_.-]+", host):
        raise SystemExit("Invalid database host")
    root = ET.parse(TEMPLATE).getroot()
    root.find("url").text = (
        f"jdbc:postgresql://{host}:{params['port']}/{params['dbname']}"
        "?sslmode=disable&ApplicationName=tpcc&reWriteBatchedInserts=true"
    )
    root.find("username").text = params["user"]
    root.find("password").text = params["password"]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def validate(cursor):
    # The first five sizes remain constant. History and orders grow after
    # loading. A partial last warehouse can leave missing order lines.
    cursor.execute("""
        SELECT (SELECT count(*) FROM warehouse), (SELECT count(*) FROM district),
               (SELECT count(*) FROM customer), (SELECT count(*) FROM item),
               (SELECT count(*) FROM stock),
               (SELECT count(*) >= 960000 FROM history),
               (SELECT count(*) >= 960000 FROM oorder),
               (SELECT count(*) FROM order_line) = (SELECT sum(o_ol_cnt) FROM oorder),
               EXISTS (SELECT FROM new_order)
    """)
    if cursor.fetchone() != (32, 320, 960000, 100000, 3200000, True, True, True, True):
        raise SystemExit("Incomplete or incompatible TPC-C data. Refusing to overwrite it.")


def payment_columns(cursor, load):
    """Keep both Payment totals usable across repeated trials, or change neither."""
    # psycopg2 2.9 opens a transaction here even on the autocommit connection.
    with cursor.connection:
        if not load:
            cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        for table, column in (("warehouse", "w_ytd"), ("district", "d_ytd")):
            cursor.execute("""
                SELECT numeric_precision, numeric_scale FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
                  AND data_type = 'numeric'
            """, (table, column))
            spec = cursor.fetchone()
            if spec == (12, 2):
                if not load:
                    raise SystemExit(f"Run load to upgrade {table}.{column} from numeric(12,2).")
                # Only widen the original BenchBase type. Both identifiers are constants.
                cursor.execute(f"ALTER TABLE public.{table} ALTER COLUMN {column} TYPE numeric(13,2)")
                spec = (13, 2)
            if not spec or not spec[0] or spec[0] < 13 or spec[1] != 2:
                raise SystemExit(f"Unexpected type for {table}.{column}. Only the original "
                                 "numeric(12,2) columns can be upgraded automatically.")
            cursor.execute(f"SELECT max({column}) FROM public.{table}")
            total, = cursor.fetchone()
            if total is None or 10 ** (spec[0] - 2) - total <= 100_000_000:
                raise SystemExit(f"Insufficient Payment headroom in {table}.{column}")


def provision(cursor, load):
    # BenchBase's PostgreSQL DDL starts with DROP TABLE ... CASCADE. Only
    # permit it on an empty TPC-C schema in a prepared UFS database.
    cursor.execute("""
        SELECT pg_try_advisory_lock(hashtextextended('ufs-tpcc-loader', 0)),
               current_schema() = 'public',
               to_regprocedure('public.tpch_q17_worker(text,integer)') IS NOT NULL,
               to_regclass('public.udf_runs') IS NOT NULL,
               EXISTS (SELECT FROM public.lineitem), EXISTS (SELECT FROM public.part)
    """)
    if not all(cursor.fetchone()):
        raise SystemExit("Check server initialization and competing loaders")
    cursor.execute("SELECT count(to_regclass(name)) FROM unnest(%s::text[]) AS t(name)",
                   (TABLES,))
    count, = cursor.fetchone()
    if 0 < count < len(TABLES):
        raise SystemExit("Partial TPC-C schema found. Refusing to overwrite it.")
    if not count:
        if not load:
            raise SystemExit("Missing TPC-C dataset. Run the client load command.")
        with tempfile.TemporaryDirectory() as output:
            subprocess.run(["java", "-jar", str(JAR), "-b", "tpcc", "-c", str(CONFIG),
                            "--create=true", "--load=true", "--execute=false",
                            "--directory", output], check=True)
    validate(cursor)
    payment_columns(cursor, load)
    print("Verified 32 TPC-C warehouses and Payment headroom.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "ready", "load", "check"])
    action = parser.parse_args().action
    if not JAR.is_file() or not os.access("results", os.W_OK):
        raise SystemExit("BenchBase JAR or writable results directory missing")
    params = connection()
    xml = render(params)
    if action == "ready":
        # Health checks must never add a database session to a running trial.
        if not CONFIG.exists() or CONFIG.read_bytes() != xml:
            raise SystemExit("Client configuration is missing or stale")
        return
    # Keep secrets out of the image, command line, and results.
    with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False) as tmp:
        tmp.write(xml)
    os.replace(tmp.name, CONFIG)
    if action == "serve":
        os.execlp("sleep", "sleep", "infinity")

    import psycopg2
    with closing(psycopg2.connect(**params, connect_timeout=10)) as db:
        db.autocommit = True  # Hold the session lock without a long transaction.
        with db.cursor() as cursor:
            provision(cursor, action == "load")


if __name__ == "__main__":
    main()
