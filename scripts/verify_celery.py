"""Verify real Redis/Celery queues with local rendering and no paid provider calls.

Run: python scripts/verify_celery.py [--postgres]
Uses redis-server on PATH, REDIS_SERVER_BIN, or redislite's bundled executable.
The optional PostgreSQL mode uses POSTGRES_BIN or pgserver's bundled binaries.
All databases, broker data, logs and rendered assets are temporary. This helper
never connects to an operator's existing Redis or database configuration.
"""

import argparse
import asyncio
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def free_tcp_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def bundled_binary(package, relative):
    package_spec = importlib.util.find_spec(package)
    return Path(package_spec.origin).parent / relative if package_spec else None


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


@contextmanager
def child_process(command, folder, name, env=None):
    log = folder / (name + ".log")
    with log.open("w") as output:
        process = subprocess.Popen(
            command, cwd=folder, env=env, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        )
        try:
            yield process
        except BaseException:
            output.flush()
            print(f"{name} log tail:\n{log.read_text()[-8000:]}", file=sys.stderr)
            raise
        finally:
            stop(process)


def wait_until(check, *, processes=(), timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(process.poll() is not None for process in processes):
            raise RuntimeError("A verification subprocess stopped unexpectedly")
        result = check()
        if result:
            return result
        time.sleep(0.1)
    raise TimeoutError("Verification did not complete before its deadline")


@contextmanager
def isolated_environment(folder, database_url, redis_url):
    original, prior_cwd = dict(os.environ), Path.cwd()
    env = {key: value for key, value in original.items() if not key.startswith("GROWTHOS_")}
    env.update(
        {
            "PYTHONPATH": str(ROOT),
            "GROWTHOS_DATABASE_URL": database_url,
            "GROWTHOS_REDIS_URL": redis_url,
            "GROWTHOS_ASSET_DIR": str(folder / "assets"),
            "GROWTHOS_EXTERNAL_ACTIONS_ENABLED": "false",
            "GROWTHOS_ALLOW_SIGNUP": "false",
            "GROWTHOS_JOB_TIMEOUT_SECONDS": "20",
            "GROWTHOS_WORKER_LEASE_SECONDS": "60",
            "GROWTHOS_WORKER_MAINTENANCE_SECONDS": "10",
        }
    )
    # A temporary working directory also prevents loading a repository .env file.
    os.environ.clear()
    os.environ.update(env)
    os.chdir(folder)
    try:
        yield env
    finally:
        os.chdir(prior_cwd)
        os.environ.clear()
        os.environ.update(original)


@contextmanager
def temporary_database(folder, postgres):
    if not postgres:
        yield f"sqlite:///{folder / 'growthos.db'}"
        return
    import psycopg

    configured = os.getenv("POSTGRES_BIN")
    executable = shutil.which("initdb")
    binary = (
        Path(configured)
        if configured
        else Path(executable).parent
        if executable
        else bundled_binary("pgserver", "pginstall/bin")
    )
    if binary is None or not (binary / "initdb").is_file():
        raise RuntimeError("Install pgserver or set POSTGRES_BIN for --postgres")
    subprocess.run(
        [
            str(binary / "initdb"),
            "-D",
            str(folder / "pgdata"),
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
    port = free_tcp_port()
    with child_process(
        [
            str(binary / "postgres"),
            "-D",
            str(folder / "pgdata"),
            "-k",
            "",
            "-h",
            "127.0.0.1",
            "-p",
            str(port),
        ],
        folder,
        "postgres",
    ) as process:

        def ready():
            try:
                with psycopg.connect(
                    host="127.0.0.1", port=port, user="testuser", dbname="postgres", connect_timeout=1
                ) as connection:
                    return connection.execute("SELECT 1").fetchone()[0] == 1
            except psycopg.OperationalError:
                return False

        wait_until(ready, processes=[process], timeout=10)
        yield f"postgresql+psycopg://testuser@127.0.0.1:{port}/postgres"


def verify(folder, redis_url, env):
    import celery as celery_package
    import redis
    from PIL import Image
    from sqlalchemy import select

    from growthos.auth import Principal, create_user
    from growthos.config import Settings
    from growthos.db import Base, utcnow
    from growthos.models import Asset, Campaign, Job, Tenant, UsageEntry
    from growthos.runtime import Runtime
    from growthos.service import Service
    from growthos.tasks import celery

    runtime = Runtime(Settings(_env_file=None))
    Base.metadata.create_all(runtime.engine)
    broker = redis.Redis.from_url(redis_url, socket_timeout=2)
    try:
        owner = create_user(
            runtime,
            email="broker-verification@example.com",
            password="local-verification-password",
            business_name="Broker verification",
        )
        principal = Principal(owner["tenant_id"], owner["user_id"], frozenset({"*"}))
        service = Service(runtime)

        async def seed():
            brand = await service.execute(principal, "create_brand", {"name": "Broker verification"})
            campaign = await service.execute(
                principal,
                "create_campaign",
                {"brand_id": brand["id"], "objective": "Verify expired campaign maintenance only"},
            )
            job = await service.execute(
                principal,
                "generate_graphic",
                {
                    "brand_id": brand["id"],
                    "idempotency_key": "real-celery-local-graphic",
                    "spec": {
                        "title": "Real Redis and Celery execution",
                        "subtitle": "Local template rendering",
                        "brand": "Growth OS",
                        "cta": "Verified broker path",
                        "size": "square",
                    },
                },
            )
            return campaign["id"], job["job_id"]

        campaign_id, job_id = asyncio.run(seed())
        with runtime.session_factory() as db, db.begin():
            campaign = db.get(Campaign, campaign_id)
            campaign.status = "active"
            campaign.ends_at = utcnow() - timedelta(minutes=1)
            campaign.next_run_at = utcnow() - timedelta(minutes=2)

        job_task = celery.send_task("growthos.run_one")
        maintenance_task = celery.send_task("growthos.tick")
        queues = {name: broker.llen(name) for name in ("jobs", "maintenance")}
        if queues != {"jobs": 1, "maintenance": 1}:
            raise AssertionError(f"Actual task routing did not populate both queues: {queues}")
        command = [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "growthos.tasks:celery",
            "worker",
            "--queues",
            "jobs,maintenance",
            "--pool",
            "prefork",
            "--concurrency",
            "1",
            "--hostname",
            "verification@%h",
            "--loglevel",
            "INFO",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
        ]
        with child_process(command, folder, "celery", env=env) as worker:

            def completed():
                with runtime.session_factory() as db:
                    job = db.get(Job, job_id)
                    campaign = db.get(Campaign, campaign_id)
                    if job.status in {"failed", "needs_input", "cancelled"}:
                        raise AssertionError(f"Real worker did not complete the graphic: {job.error}")
                    return job.status == "succeeded" and campaign.status == "completed"

            wait_until(completed, processes=[worker])

            with runtime.session_factory() as db:
                job, tenant = db.get(Job, job_id), db.get(Tenant, owner["tenant_id"])
                assets = db.scalars(select(Asset).where(Asset.tenant_id == tenant.id)).all()
                usage = db.scalars(select(UsageEntry).where(UsageEntry.reference == job_id)).all()
                assert job.attempts == 1 and job.finished_at is not None
                assert len(assets) == 1
                assert sorted(entry.kind for entry in usage) == ["reserve", "settle"]
                assert tenant.credits == runtime.settings.signup_initial_credits - 1
                assert tenant.ai_cost_micros == tenant.ai_reserved_micros == 0
                files = []
                for asset in assets:
                    for artifact in asset.content["files"]:
                        path = (runtime.settings.asset_dir / tenant.id / artifact["storage_key"]).resolve()
                        assert path.is_relative_to(runtime.settings.asset_dir.resolve()) and path.is_file()
                        raw = path.read_bytes()
                        checksum = hashlib.sha256(raw).hexdigest()
                        assert checksum == artifact["sha256"]
                        files.append({"mime": artifact["mime"], "bytes": len(raw), "sha256": checksum})
                        if artifact["mime"] == "image/png":
                            with Image.open(path) as image:
                                image.verify()
                assert {file["mime"] for file in files} == {"image/png", "image/svg+xml"}
                return {
                    "verified": True,
                    "database": runtime.engine.dialect.name,
                    "redis_version": broker.info("server")["redis_version"],
                    "celery_version": celery_package.__version__,
                    "worker_pool": "prefork",
                    "broker_queues_before_worker_start": queues,
                    "broker_tasks": {"growthos.run_one": job_task.id, "growthos.tick": maintenance_task.id},
                    "job_status": job.status,
                    "job_attempts": job.attempts,
                    "maintenance_campaign_status": "completed",
                    "files": files,
                    "credit_entries": sorted(entry.kind for entry in usage),
                    "actual_ai_cost_micros": 0,
                    "external_actions_enabled": False,
                }
    finally:
        broker.close()
        celery.close()
        asyncio.run(runtime.aclose())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true", help="Use an isolated real PostgreSQL process")
    args = parser.parse_args()
    configured = os.getenv("REDIS_SERVER_BIN") or shutil.which("redis-server")
    binary = Path(configured) if configured else bundled_binary("redislite", "bin/redis-server")
    if binary is None or not binary.is_file():
        raise SystemExit("Install redislite or set REDIS_SERVER_BIN for this verification helper")
    import redis

    with tempfile.TemporaryDirectory(prefix="growthos-celery-") as directory:
        folder = Path(directory)
        port = free_tcp_port()
        redis_url = f"redis://127.0.0.1:{port}/0"
        command = [
            str(binary),
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--unixsocket",
            "",
            "--save",
            "",
            "--appendonly",
            "no",
            "--protected-mode",
            "yes",
            "--dir",
            str(folder),
        ]
        with child_process(command, folder, "redis") as process:
            client = redis.Redis.from_url(redis_url, socket_timeout=1)
            try:

                def ready():
                    try:
                        return client.ping() and client.info("server")["process_id"] == process.pid
                    except redis.ConnectionError:
                        return False

                wait_until(ready, processes=[process], timeout=10)
            finally:
                client.close()
            with temporary_database(folder, args.postgres) as database_url:
                with isolated_environment(folder, database_url, redis_url) as env:
                    result = verify(folder, redis_url, env)
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
