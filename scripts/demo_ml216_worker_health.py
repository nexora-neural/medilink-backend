"""Local synthetic worker stop/restart demo; creates and removes its own resources."""

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.verify_ml172_postgres import database_action  # noqa: E402


async def seed(url, uid):
    from app.modules.identity.models import Role, User, UserRole

    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine).begin() as session:
            role = await session.scalar(select(Role).where(Role.code == "admin"))
            if role is None:
                role = Role(code="admin", label="admin")
                session.add(role)
                await session.flush()
            user = User(firebase_uid=uid, display_name="Synthetic QA", status="active")
            session.add(user)
            await session.flush()
            session.add(UserRole(user_id=user.id, role_id=role.id))
    finally:
        await engine.dispose()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop_owned_redis(client, process):
    try:
        client.ping()
    except redis.AuthenticationError:
        return  # A different Redis instance owns this port.
    except redis.ConnectionError:
        if process.poll() is None:
            raise RuntimeError("Could not verify temporary Redis cleanup") from None
        return
    try:
        client.shutdown(nosave=True)
    except redis.ConnectionError:
        pass  # Redis can close the connection before replying.
    try:
        client.ping()
    except redis.ConnectionError:
        return
    raise RuntimeError("Temporary Redis is still running")


def main():
    from app.database.session import DB_URL

    name = "ml216_demo_" + uuid4().hex
    uid = "synthetic-" + uuid4().hex
    redis_password = uuid4().hex + uuid4().hex
    redis_port, api_port = free_port(), free_port()
    env = os.environ.copy()
    env.update(
        DB_HOST=DB_URL.host or "localhost",
        DB_PORT=str(DB_URL.port or 5432),
        DB_USER=DB_URL.username or "postgres",
        DB_PASSWORD=DB_URL.password or "",
        DB_NAME=name,
        REMINDER_BROKER_URL=f"redis://:{redis_password}@127.0.0.1:{redis_port}/0",
        ML216_DEMO_UID=uid,
    )
    created = False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        asyncio.run(database_action(DB_URL, name, create=True))
        created = True
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        asyncio.run(seed(DB_URL.set(database=name), uid))
        with tempfile.TemporaryDirectory(prefix="ml216_demo_") as temp, ExitStack() as stack:
            tmp = Path(temp)
            # Authentication is replaced only in this isolated synthetic API process.
            (tmp / "demo_api.py").write_text(
                "import os\nfrom app.main import app\n"
                "from app.modules.identity.auth import get_verified_identity\n"
                "async def identity(): return {'uid': os.environ['ML216_DEMO_UID']}\n"
                "app.dependency_overrides[get_verified_identity] = identity\n",
                encoding="utf-8",
            )
            env["PYTHONPATH"] = os.pathsep.join([str(tmp), str(ROOT)])
            logs = stack.enter_context(open(tmp / "processes.log", "w", encoding="utf-8"))

            def stop(process):
                if process.poll() is None:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                            creationflags=flags,
                        )
                    else:
                        process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

            def start(args):
                process = subprocess.Popen(
                    args, cwd=ROOT, env=env, stdout=logs, stderr=logs, creationflags=flags
                )
                stack.callback(stop, process)
                return process

            redis_process = start(
                [
                    "wsl",
                    "-d",
                    "Ubuntu",
                    "--",
                    "redis-server",
                    "--port",
                    str(redis_port),
                    "--bind",
                    "127.0.0.1",
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                    "--requirepass",
                    redis_password,
                ]
            )

            stack.callback(
                stop_owned_redis,
                redis.Redis(
                    host="127.0.0.1", port=redis_port, password=redis_password, socket_timeout=2
                ),
                redis_process,
            )
            start(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "demo_api:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(api_port),
                ]
            )
            start(
                [
                    sys.executable,
                    "-m",
                    "celery",
                    "-A",
                    "app.workers.reminders:app",
                    "beat",
                    "--loglevel=WARNING",
                    f"--schedule={tmp / 'beat'}",
                ]
            )

            def worker():
                return start(
                    [
                        sys.executable,
                        "-m",
                        "celery",
                        "-A",
                        "app.workers.reminders:app",
                        "worker",
                        "--pool=solo",
                        "--loglevel=WARNING",
                    ]
                )

            running = worker()
            url = f"http://127.0.0.1:{api_port}/api/v1/admin/operations/reminder-health"

            def wait_for(expected, timeout):
                deadline = time.monotonic() + timeout
                last = None
                while time.monotonic() < deadline:
                    try:
                        response = httpx.get(url, timeout=3)
                        last = response.json()
                        if response.status_code == 200 and all(
                            last[kind]["status"] == expected for kind in ("doses", "vaccinations")
                        ):
                            print(f"{expected}: {last}", flush=True)
                            return
                    except (httpx.HTTPError, ValueError):
                        pass
                    time.sleep(2)
                raise RuntimeError(f"Timed out waiting for {expected}; last={last}")

            try:
                wait_for("healthy", 120)
                running.terminate()
                running.wait(timeout=20)
                print("Worker stopped; API, Beat and private Redis remain running.", flush=True)
                wait_for("stale", 330)
                worker()
                wait_for("healthy", 120)
            except Exception:
                print("Demo failed; process logs are discarded to avoid exposing configuration.")
                raise
        return 0
    except Exception as error:
        print(f"Demo failed: {type(error).__name__}", flush=True)
        return 1
    finally:
        if created:
            asyncio.run(database_action(DB_URL, name, create=False))
            print(f"Removed disposable database {name}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
