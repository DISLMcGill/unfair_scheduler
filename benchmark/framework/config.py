"""Deployment settings shared by the runner and the Compose installer."""
from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re
import tomllib

from . import BENCHMARK_DIR

DEFAULT = BENCHMARK_DIR / "environment.toml"


def section(data, key, allowed):
    table = data.get(key, {})
    if not isinstance(table, dict):
        raise ValueError(f"{key} must be a table")
    extra = set(table) - set(allowed.split())
    if extra:
        raise ValueError(f"Unknown settings in {key}: {', '.join(sorted(extra))}")
    return table


def field(obj, key, pattern, default=None):
    value = obj.get(key, default)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Missing or invalid {key} in environment.toml")
    return value


def port(table, default):
    value = table.get("port", default)
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Port must be an integer from 1 to 65535")
    return value


@dataclass(frozen=True)
class Environment:
    server: str
    client: str | None
    server_container: str
    client_container: str
    database: str
    user: str
    port: int
    client_cidr: str | None
    ssh: dict

    @property
    def local(self):
        return self.client is None

    def endpoint(self):
        # Only deployment identity enters experiment metadata and helper arguments.
        return dict(host=self.server, port=self.port, database=self.database,
                    user=self.user, client=self.client,
                    server_container=self.server_container, client_container=self.client_container)

    def ssh_command(self):
        if self.local:
            raise ValueError("The local BenchBase container does not use SSH")
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
        for flag, key in [("-l", "user"), ("-p", "port"), ("-i", "identity_file")]:
            if key in self.ssh:
                args.extend([flag, str(self.ssh[key])])
        return args + [self.client]

    def compose(self):
        if not self.client_cidr:
            raise ValueError("Set database.client_cidr to the allowed client IP range before deploying")
        return dict(DB_HOST=self.server, DB_PORT=str(self.port), DB_NAME=self.database,
                    DB_LISTEN_ADDRESSES="127.0.0.1" if self.local else "*",
                    BENCHBASE_MODE="local" if self.local else "ssh",
                    DB_USER=self.user, DB_CLIENT_CIDR=self.client_cidr,
                    SERVER_CONTAINER=self.server_container, CLIENT_CONTAINER=self.client_container)


def local_client():
    """Allow offline previews before a deployment has been configured."""
    if not os.environ.get("UFS_ENVIRONMENT") and not DEFAULT.exists():
        return False
    return load().local


def load(path=None):
    path = Path(path or os.environ.get("UFS_ENVIRONMENT", DEFAULT)).expanduser()
    if not path.is_file():
        raise ValueError(f"Missing {path}. Copy environment.example.toml and configure the deployment.")
    with path.open("rb") as f:
        data = tomllib.load(f)
    section({"environment": data}, "environment", "server client database")
    server = section(data, "server", "hostname container")
    client = section(data, "client", "mode hostname container ssh")
    local = field(client, "mode", "ssh|local", "ssh") == "local"
    ssh = section(client, "ssh", "user identity_file port")
    db = section(data, "database", "port name user client_cidr")
    hostname = r"[A-Za-z0-9][A-Za-z0-9.-]*"
    container = r"[A-Za-z0-9][A-Za-z0-9_.-]+"
    identifier = r"[a-z_][a-z0-9_]{0,62}"
    host = "127.0.0.1" if local else field(server, "hostname", hostname)
    remote = None if local else field(client, "hostname", r"[A-Za-z0-9][A-Za-z0-9_.-]*")
    if "identity_file" in ssh:
        ssh["identity_file"] = os.path.expanduser(field(ssh, "identity_file", r"[^\0\n\r]+"))
    if "port" in ssh:
        port(ssh, None)
    if "user" in ssh:
        field(ssh, "user", r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
    user = field(db, "user", identifier, "admin")
    database = field(db, "name", identifier, "benchbase")
    if user == "postgres" or user.startswith("pg_") or database in ("postgres", "template0", "template1"):
        raise ValueError("Use a dedicated benchmark role and database")
    cidr = None
    if local:
        cidr = "127.0.0.1/32"
    elif "client_cidr" in db:
        cidr = str(ipaddress.ip_network(field(db, "client_cidr", r"[0-9a-fA-F:./]+")))
    postgres = field(server, "container", container, "ufs-postgres")
    benchbase = field(client, "container", container, "ufs-benchbase")
    if local and postgres == benchbase:
        raise ValueError("Local PostgreSQL and BenchBase need distinct container names")
    return Environment(host, remote, postgres, benchbase, database, user, port(db, 5432), cidr, ssh)
