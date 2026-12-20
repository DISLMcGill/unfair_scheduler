"""Generate local Compose settings. Run once on each host before deployment."""
import getpass
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from benchmark import config


def configure(site, directory):
    # Compose bind mounts file secrets with host ownership. Restrict traversal
    # on the host while allowing each container's different UID to read it.
    values = site.compose()
    secrets = directory / "secrets"
    secrets.mkdir(mode=0o700, exist_ok=True)
    secrets.chmod(0o700)
    path = secrets / "db_password"
    if not path.exists():
        password = getpass.getpass("Benchmark database password (same on both hosts): ")
        if not password or any(c in password for c in "\n\r\x00"):
            raise ValueError("Provide a nonempty single-line password")
        with path.open("x") as secret:
            secret.write(password + "\n")
    path.chmod(0o444)
    # Only validated nonsecret fields, never SSH identity or user configuration.
    (directory / ".env").write_text("".join(f"{key}={value}\n" for key, value in values.items()))


if __name__ == "__main__":
    try:
        configure(config.load(), HERE)
        print("Prepared local Compose settings in environment/.env")
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
