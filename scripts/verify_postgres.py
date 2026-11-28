"""Start an isolated real PostgreSQL, run tests, and shut it down.

Development-only helper. Install `pgserver` or set POSTGRES_BIN to a bin directory.
No Docker or hosted database is required. Never points at an existing data directory.
"""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import psycopg


def main():
    root = Path(__file__).resolve().parents[1]
    configured = os.getenv("POSTGRES_BIN")
    if configured:
        binary = Path(configured)
    elif shutil.which("initdb"):
        binary = Path(shutil.which("initdb")).parent
    else:
        import importlib.util

        spec = importlib.util.find_spec("pgserver")
        if spec is None:
            raise SystemExit(
                "Install pgserver for this helper or set POSTGRES_BIN; production does not depend on it."
            )
        binary = Path(spec.origin).parent / "pginstall/bin"
    with tempfile.TemporaryDirectory(prefix="growthos-pg-") as directory:
        folder = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        subprocess.run(
            [
                str(binary / "initdb"),
                "-D",
                str(folder / "data"),
                "-U",
                "testuser",
                "--auth=trust",
                "--no-locale",
                "--encoding=UTF8",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        with (folder / "postgres.log").open("w") as logs:
            process = subprocess.Popen(
                [
                    str(binary / "postgres"),
                    "-D",
                    str(folder / "data"),
                    "-k",
                    "",
                    "-h",
                    "127.0.0.1",
                    "-p",
                    str(port),
                ],
                stdout=logs,
                stderr=logs,
            )
            try:
                connection = f"host=127.0.0.1 port={port} dbname=postgres user=testuser"
                for _ in range(100):
                    try:
                        with psycopg.connect(connection, connect_timeout=1) as conn:
                            print(conn.execute("SELECT version()").fetchone()[0], flush=True)
                        break
                    except psycopg.OperationalError:
                        if process.poll() is not None:
                            raise RuntimeError((folder / "postgres.log").read_text())
                        time.sleep(0.1)
                else:
                    raise RuntimeError("PostgreSQL did not become ready")
                env = dict(os.environ)
                env["GROWTHOS_TEST_DATABASE_URL"] = f"postgresql+psycopg://testuser@127.0.0.1:{port}/postgres"
                result = subprocess.run(
                    [sys.executable, "-m", "pytest", *(sys.argv[1:] or ["-q"])], cwd=root, env=env
                )
                return result.returncode
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
