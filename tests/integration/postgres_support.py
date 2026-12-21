"""A throwaway PostgreSQL cluster for the read-only database tests.

Uses the PostgreSQL server binaries on this machine (``CODED_QA_TEST_PG_BIN``, ``initdb`` on PATH, or
``/usr/lib/postgresql/<version>/bin``) and the ``postgres`` extra. When either is missing the tests are skipped with
the reason. As root (``initdb`` refuses to run as root) the cluster runs as the ``postgres`` user."""

from __future__ import annotations

import glob
import os
import pwd
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest


def _bin_dir() -> Path | None:
    if os.environ.get("CODED_QA_TEST_PG_BIN"):
        return Path(os.environ["CODED_QA_TEST_PG_BIN"])
    found = shutil.which("initdb")
    if found:
        return Path(found).parent
    candidates = sorted(glob.glob("/usr/lib/postgresql/*/bin/initdb"), key=lambda p: int(p.split("/")[4]))
    return Path(candidates[-1]).parent if candidates else None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Postgres:
    port: int
    root: Path

    def dsn(self, user: str = "qa_reader", db: str = "loans") -> str:
        return f"postgresql://{user}@127.0.0.1:{self.port}/{db}"

    def admin(self, db: str = "loans"):
        import psycopg

        return psycopg.connect(host="127.0.0.1", port=self.port, user="postgres", dbname=db, autocommit=True)

    def execute(self, sql: str, *params) -> None:
        with self.admin() as conn:
            conn.execute(sql, params or None)

    def rows(self, sql: str, *params) -> list[tuple]:
        with self.admin() as conn:
            return conn.execute(sql, params or None).fetchall()

    def reset(self) -> None:
        self.execute("TRUNCATE applications, accounts")


@pytest.fixture(scope="session")
def pg():
    pytest.importorskip("psycopg", reason="PostgreSQL tests need the postgres extra (uv sync --extra postgres)")
    bindir = _bin_dir()
    if bindir is None or not (bindir / "initdb").exists():
        pytest.skip("PostgreSQL server binaries not found (set CODED_QA_TEST_PG_BIN)")
    prefix: list[str] = []
    owner = None
    if os.geteuid() == 0:
        try:
            owner = pwd.getpwnam("postgres")
        except KeyError:
            pytest.skip("running as root and there is no 'postgres' user to run the test cluster")
        prefix = ["runuser", "-u", "postgres", "--"]
    root = Path(tempfile.mkdtemp(prefix="coded-qa-pg-"))
    if owner:
        os.chown(root, owner.pw_uid, owner.pw_gid)
    data, port = root / "data", _free_port()

    def run(*args: str) -> None:
        subprocess.run([*prefix, *args], check=True, capture_output=True, timeout=120)

    run(str(bindir / "initdb"), "-D", str(data), "-A", "trust", "-U", "postgres", "--no-sync", "-E", "UTF8")
    opts = f"-p {port} -k {root} -c listen_addresses=127.0.0.1 -c fsync=off"
    run(str(bindir / "pg_ctl"), "-D", str(data), "-o", opts, "-l", str(root / "log"), "-w", "start")
    server = Postgres(port=port, root=root)
    try:
        with server.admin(db="postgres") as conn:
            conn.execute("CREATE DATABASE loans")
            conn.execute("CREATE ROLE qa_reader LOGIN")
            conn.execute("CREATE ROLE qa_writer LOGIN")
        server.execute("CREATE TABLE applications (customer text, status text, decided_on date)")
        server.execute("CREATE TABLE accounts (customer text, amount numeric(12, 2))")
        server.execute("CREATE SEQUENCE ids")
        server.execute("GRANT SELECT ON applications, accounts TO qa_reader")
        # A role that *may* write: the server must still not, because the transaction is read-only.
        server.execute("GRANT ALL ON applications, accounts, ids TO qa_writer")
        yield server
    finally:
        subprocess.run(
            [*prefix, str(bindir / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"],
            capture_output=True,
            timeout=60,
        )
        shutil.rmtree(root, ignore_errors=True)
