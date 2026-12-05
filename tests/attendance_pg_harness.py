"""Disposable PostgreSQL 18 cluster harness for isolated attendance tests & migrations."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid

from sqlalchemy.ext.asyncio import create_async_engine

PG_BIN_DIR = Path(r"C:\Program Files\PostgreSQL\18\bin")
BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON_EXE = sys.executable


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_temp_postgres18():
    """Start an isolated temporary PostgreSQL 18 cluster and return connection metadata."""
    initdb = PG_BIN_DIR / "initdb.exe"
    pg_ctl = PG_BIN_DIR / "pg_ctl.exe"
    psql = PG_BIN_DIR / "psql.exe"
    if not initdb.exists() or not pg_ctl.exists():
        raise RuntimeError(f"PostgreSQL 18 binaries not found at {PG_BIN_DIR}")

    port = find_free_port()
    base_dir = Path(tempfile.mkdtemp(prefix="ofc_att_pg18_"))
    data_dir = base_dir / "data"
    log_file = base_dir / "postgres.log"
    db_name = f"ofc_att_{uuid.uuid4().hex[:8]}"

    try:
        subprocess.run(
            [
                str(initdb),
                "-D",
                str(data_dir),
                "-U",
                "postgres",
                "-A",
                "trust",
                "-E",
                "UTF8",
                "--no-locale",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        subprocess.run(
            [
                str(pg_ctl),
                "-D",
                str(data_dir),
                "-l",
                str(log_file),
                "-o",
                f"-p {port} -F -h 127.0.0.1 -k \"{base_dir.as_posix()}\"",
                "start",
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        subprocess.run(
            [
                str(psql),
                "-h",
                "127.0.0.1",
                "-p",
                str(port),
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                f"CREATE DATABASE {db_name};",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                str(psql),
                "-h",
                "127.0.0.1",
                "-p",
                str(port),
                "-U",
                "postgres",
                "-d",
                db_name,
                "-c",
                'CREATE EXTENSION IF NOT EXISTS "uuid-ossp"; CREATE EXTENSION IF NOT EXISTS "pgcrypto";',
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        stop_temp_postgres18({"base_dir": base_dir, "data_dir": data_dir})
        raise

    async_url = f"postgresql+asyncpg://postgres@127.0.0.1:{port}/{db_name}"
    sync_url = f"postgresql://postgres@127.0.0.1:{port}/{db_name}"
    return {
        "base_dir": base_dir,
        "data_dir": data_dir,
        "port": port,
        "db_name": db_name,
        "async_url": async_url,
        "sync_url": sync_url,
        "log_file": log_file,
    }


def stop_temp_postgres18(cluster: dict) -> None:
    pg_ctl = PG_BIN_DIR / "pg_ctl.exe"
    data_dir = cluster.get("data_dir")
    base_dir = cluster.get("base_dir")
    if data_dir and Path(data_dir).exists() and pg_ctl.exists():
        subprocess.run(
            [str(pg_ctl), "-D", str(data_dir), "-m", "immediate", "stop"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    if base_dir and Path(base_dir).exists():
        shutil.rmtree(base_dir, ignore_errors=True)


def run_alembic(command_args: list[str], database_url: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    return subprocess.run(
        [PYTHON_EXE, "-m", "alembic", *command_args],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


async def bind_app_to_database(async_url: str):
    """Rebind app.db.database engine and AsyncSessionLocal in place to isolated PG18."""
    import app.db.database as db_mod
    from app.core.config import settings

    old_url = settings.DATABASE_URL
    old_engine = db_mod.engine

    os.environ["DATABASE_URL"] = async_url
    settings.DATABASE_URL = async_url
    isolated_engine = create_async_engine(
        async_url,
        pool_pre_ping=True,
        pool_size=12,
        max_overflow=12,
    )
    db_mod.engine = isolated_engine
    db_mod.AsyncSessionLocal.configure(bind=isolated_engine)
    return old_url, old_engine, isolated_engine
