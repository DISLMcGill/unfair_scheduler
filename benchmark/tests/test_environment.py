"""Portable deployment checks without Docker, cgroups, SSH or credentials."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from framework import client, config, diagnostics, probes, runner, server
from environment import configure
from environment.client import client as bootstrap

BASE = """[server]
hostname="db.test"
container="my-db"
[client]
hostname="loadhost"
container="my-load"
[database]
name="testdb"
port=55487
user="experiment"
client_cidr="192.0.2.10/32"
"""


class SiteTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.home / "site.toml"
        self.path.write_text(BASE)
        self.enterContext(patch.dict(os.environ, UFS_ENVIRONMENT=str(self.path)))

    def test_alias_default_and_connection_override(self):
        alias = config.load()
        self.assertFalse(alias.local)
        self.assertEqual(alias.compose()["BENCHBASE_MODE"], "ssh")
        self.assertEqual(alias.compose()["DB_LISTEN_ADDRESSES"], "*")
        self.assertEqual(alias.ssh_command()[-1], "loadhost")
        self.assertTrue(set(["-i", "-p", "-l"]).isdisjoint(alias.ssh_command()))
        self.path.write_text(BASE + '[client.ssh]\nuser="driver"\nidentity_file="~/.ssh/my key"\nport=2200')
        site = config.load()
        self.assertEqual(alias.endpoint(), site.endpoint())
        cfg = {"endpoint": site.endpoint()}
        local, _ = runner.helper("server", cfg)
        remote, _ = runner.helper("client", cfg)
        self.assertIn("my-db", local)
        self.assertEqual(remote[-8:-1], ["-l", "driver", "-p", "2200", "-i",
                                          str(Path.home() / ".ssh/my key"), "loadhost"])
        args = shlex.split(remote[-1])
        self.assertIn("my-load", args)
        self.assertEqual(json.loads(args[-1]), cfg)
        self.assertNotIn("my key", args[-1])
        self.path.write_text(BASE.replace("db.test", "different.test"))
        with self.assertRaisesRegex(RuntimeError, "changed"):
            runner.helper("client", cfg)

    def test_local_deployment_uses_only_loopback(self):
        for data in ['[client]\nmode="local"', BASE.replace("[client]", '[client]\nmode="local"')]:
            self.path.write_text(data)
            site = config.load()
            self.assertTrue(site.local)
            self.assertEqual(site.compose()["BENCHBASE_MODE"], "local")
            self.assertEqual(site.endpoint()["host"], "127.0.0.1")
            self.assertEqual(site.compose()["DB_HOST"], "127.0.0.1")
            self.assertEqual(site.compose()["DB_LISTEN_ADDRESSES"], "127.0.0.1")
            self.assertEqual(site.compose()["DB_CLIENT_CIDR"], "127.0.0.1/32")
            with self.assertRaisesRegex(ValueError, "does not use SSH"):
                site.ssh_command()

    def test_local_preflight_and_trials_use_docker_without_ssh(self):
        self.path.write_text(BASE.replace("[client]", '[client]\nmode="local"'))
        cfg = dict(scheduler="eevdf", cpus=[0], client_cpus=[1])
        reply = '{"details":{},"instance":"a"}'
        with patch.object(runner, "check_idle"), patch.object(runner, "read", return_value="0"), \
                patch.object(runner.shutil, "which", side_effect=lambda exe: exe == "docker"), \
                patch.object(runner.sp, "check_output", side_effect=["host", reply, reply]) as run, \
                redirect_stdout(io.StringIO()):
            cfg.update(runner.check(cfg))
            for call, name in zip(run.call_args_list[1:], ("my-db", "my-load"), strict=True):
                cmd = call.args[0]
                self.assertEqual(cmd[:2], ["docker", "exec"])
                self.assertIn(name, cmd)
            cmd, _ = runner.helper("client", cfg, "token")
            self.assertEqual(cmd[:2], ["docker", "exec"])
            self.assertIn("my-load", cmd)
            self.assertEqual(cmd[-1], "token")
            self.path.write_text(BASE)
            with self.assertRaisesRegex(RuntimeError, "Client mode changed"):
                runner.check(cfg)

    def test_client_affinity_is_local_and_checked_before_launch(self):
        cfg = dict(cpus=[0, 2])
        with patch.object(client.os, "sched_setaffinity") as pin, \
                patch.object(client.os, "sched_getaffinity", return_value={1, 3}):
            client.pin_client(cfg)
            for invalid in ([], [1, 2]):
                with self.assertRaisesRegex(RuntimeError, "separate"):
                    client.pin_client(dict(cfg, client_cpus=invalid))
            pin.assert_not_called()
            client.pin_client(dict(cfg, client_cpus=[1, 3]))
            pin.assert_called_once_with(0, {1, 3})
            with self.assertRaisesRegex(RuntimeError, "cannot use all"):
                client.pin_client(dict(cfg, client_cpus=[1, 3, 5]))

    def test_reject_stale_jdbc_target_and_wrong_instances(self):
        url = bootstrap.render(dict(host="db.test", port=55487, user="experiment",
                                    dbname="testdb", password="p&<>'"))
        xml = self.home / "tpcc.xml"
        xml.write_bytes(url)
        cfg = dict(endpoint=config.load().endpoint(), clients=7, warmup=2, seconds=4,
                   scheduler="eevdf", cpus=[0])
        with patch.object(client, "CONFIG", xml), patch.object(client, "JAR", xml):
            tree, info = client.configure(cfg, "token")
            self.assertEqual(tree.findtext("password"), "p&<>'")
            self.assertIn("db.test:55487/testdb?", tree.findtext("url"))
            self.assertEqual(tree.findtext("terminals"), "7")
            self.assertNotIn("p&", json.dumps(info))
            for key, value in [("port", 5432), ("user", "admin"), ("database", "other")]:
                with self.assertRaisesRegex(ValueError, "Unexpected"):
                    client.configure(dict(cfg, endpoint=cfg["endpoint"] | {key:value}), "token")
        with patch.object(runner, "check_idle"), patch.object(runner, "read", return_value="0"), \
                patch.object(runner.shutil, "which", return_value=True), redirect_stdout(io.StringIO()), \
                patch.object(runner.sp, "check_output", side_effect=["host",
                    '{"details":{},"instance":"a"}', '{"details":{},"instance":"b"}']):
            with self.assertRaisesRegex(RuntimeError, "different PostgreSQL"):
                runner.check(cfg)

    def test_shared_nonsecret_compose_config(self):
        site = config.load()
        with patch("getpass.getpass", return_value="local-only") as ask:
            configure.configure(site, self.home)
            configure.configure(site, self.home)
            ask.assert_called_once()
        data = (self.home / ".env").read_text()
        self.assertNotIn("local-only", data)
        self.assertIn("DB_HOST=db.test\n", data)
        self.assertIn("SERVER_CONTAINER=my-db\n", data)
        self.assertIn("DB_PORT=55487\n", data)
        self.assertEqual((self.home / "secrets").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.home / "secrets/db_password").read_text(), "local-only\n")

    def test_reject_misconfiguration(self):
        for s in [BASE.replace("loadhost", "-Fconfig"), BASE.replace("my-load", "foo;echo"),
                  '[client]\nmode="localhost"',
                  '[client]\nmode="local"\ncontainer="ufs-postgres"',
                  BASE.replace("55487", "true"), BASE.replace("55487", "65536"),
                  BASE + "password='secret'", BASE + "[hardware]\ncpus=[0,1]",
                  BASE.replace("192.0.2.10/32","invalid")]:
            self.path.write_text(s)
            with self.subTest(s=s), self.assertRaises(ValueError):
                config.load()
        self.path.write_text(BASE.split("client_cidr")[0])
        with self.assertRaisesRegex(ValueError, "client_cidr"):
            config.load().compose()
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            config.load()

    @staticmethod
    def dataset(existing, *payments, warehouses=32):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [
            (True,) * 6, (existing,),
            (warehouses, 320, 960000, 100000, 3200000, True, True, True, True),
            *payments,
        ]
        return cursor

    @staticmethod
    def alterations(cursor):
        return [call.args[0] for call in cursor.execute.call_args_list
                if call.args[0].startswith("ALTER TABLE")]

    def test_load_widens_only_original_columns_and_never_reloads_existing_data(self):
        for existing, widths, changed in [(0, (12, 12), ["warehouse", "district"]),
                                         (9, (13, 12), ["district"]), (9, (14, 13), [])]:
            cursor = self.dataset(existing, (widths[0], 2), (300000,), (widths[1], 2), (30000,))
            with self.subTest(widths=widths), patch.object(bootstrap.subprocess, "run") as java, \
                    redirect_stdout(io.StringIO()):
                bootstrap.provision(cursor, True)
                self.assertEqual(java.call_count, int(existing == 0))
                self.assertEqual(self.alterations(cursor), [
                    f"ALTER TABLE public.{table} ALTER COLUMN {table[0]}_ytd TYPE numeric(13,2)"
                    for table in changed])

    def test_invalid_load_cannot_change_columns(self):
        for existing in (3, 9):
            cursor = self.dataset(existing, warehouses=31)
            with patch.object(bootstrap.subprocess, "run") as java, self.assertRaises(SystemExit):
                bootstrap.provision(cursor, True)
            java.assert_not_called()
            cursor.connection.__enter__.assert_not_called()
            self.assertEqual(self.alterations(cursor), [])

    def test_check_cannot_upgrade_or_create(self):
        for existing, spec in [(0, None), (9, (12, 2)), (9, (13, 2))]:
            cursor = self.dataset(existing, spec, (300000,), (13, 2), (30000,))
            with patch.object(bootstrap.subprocess, "run") as java, redirect_stdout(io.StringIO()):
                if spec == (13, 2):
                    bootstrap.provision(cursor, False)
                else:
                    with self.assertRaises(SystemExit):
                        bootstrap.provision(cursor, False)
                java.assert_not_called()
                self.assertEqual(self.alterations(cursor), [])

    def test_payment_error_aborts_both_changes(self):
        for second in [None, (13, 3), (13, 2)]:
            cursor = self.dataset(9, (12, 2), (300000,), second, (99_900_000_000,))
            with self.assertRaisesRegex(SystemExit, "district.d_ytd"):
                bootstrap.provision(cursor, True)
            self.assertEqual(len(self.alterations(cursor)), 1)
            self.assertIs(cursor.connection.__exit__.call_args.args[0], SystemExit)

    def test_server_preflight_is_read_only(self):
        with patch.object(server, "psql", side_effect=["t", "f"]) as sql:
            server.check_tpcc()
            self.assertIn("BEGIN READ ONLY", sql.call_args.args[0])
            with self.assertRaisesRegex(RuntimeError, "Payment headroom"):
                server.check_tpcc()

    def test_unavailable_hardware_counters(self):
        with patch("shutil.which", return_value=None), redirect_stdout(io.StringIO()), \
                patch.object(runner.sp, "Popen") as start:
            with runner.counters(self.home, {}):
                pass
            start.assert_not_called()
        self.assertIsNone(diagnostics.processor_metrics(self.home, 30)["cache_refs"])
        self.assertEqual(probes.optional_lines(self.home / 'absent'), [])
        row = dict(temp_mc=[], cpu=dict(cpu=[0]*8, intr=0), tcp={}, disk={},
                   psi_us={}, core_throttles=[], pkg_throttles=[], cost_ms=1)
        rows = [dict(row, s=t) for t in (0,1)]
        hw = diagnostics.host_metrics(rows)
        for k in ("peak_c", "retrans", "throttles", "io_stall_pct"):
            self.assertIsNone(hw[k])
        self.assertIsNone(diagnostics.disk_metrics(rows,None)["disk_reads"])
