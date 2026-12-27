"""Read-only access to configured PostgreSQL application databases.

A database is configured by name in ``CODED_QA_APP_DATABASES`` (``name=postgresql://user@host:port/dbname``) and
referenced by that name; a connection string is never taken from a tool call or a test case. The password is never
part of the configuration: libpq finds it the standard way (``~/.pgpass``, ``PGPASSFILE`` or ``PGPASSWORD``), so it
is never stored, logged or returned by this server.

Read-only is enforced in layers, none of which replaces a database role that can only read:

1. one statement, starting with SELECT or WITH (the same rule as for SQLite);
2. the session starts with ``default_transaction_read_only=on`` and the transaction is opened ``READ ONLY``;
   the server confirms ``transaction_read_only`` is on before running the query;
3. the transaction is always rolled back; statement, lock and idle timeouts bound the query;
4. the host must pass the same allow-list and production-marker checks as application URLs.

Connection options that could undo these (``options``, another host, a service file) are refused.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from coded_autonomous_qa.adapters.framework import _ALLOWED_START, ReadOnlyQueryError
from coded_autonomous_qa.config import Settings
from coded_autonomous_qa.safety.guards import SafetyError, validate_app_url

NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
#: Connection parameters a configuration may set besides user, host, port and database.
ALLOWED_PARAMS = {"sslmode", "sslrootcert", "connect_timeout"}
STATEMENT_TIMEOUT_MS = 5000


@dataclass(frozen=True)
class DatabaseTarget:
    name: str
    host: str
    port: int
    dbname: str
    user: str | None
    params: dict[str, str] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        """For status output: no secret is part of a target."""
        return {"name": self.name, "kind": "postgresql", "host": self.host, "port": self.port, "database": self.dbname}


def parse_database(name: str, dsn: str) -> DatabaseTarget:
    """Validate one configured database. Raises SafetyError(invalid_database)."""

    def bad(why: str) -> SafetyError:
        return SafetyError(f"Database {name!r}: {why}", code="invalid_database")

    if not NAME.match(name):
        raise bad("the name must be lowercase letters, digits and underscores, starting with a letter.")
    try:
        parts = urlsplit(dsn)
        raw_port = parts.port
    except ValueError as exc:
        raise bad(f"not a valid postgresql:// URL ({exc}).") from exc
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise bad("port must be between 1 and 65535.")
    port = 5432 if raw_port is None else raw_port
    if parts.scheme not in ("postgresql", "postgres"):
        raise bad("use a postgresql:// URL.")
    if parts.password is not None:
        raise bad("the URL must not contain a password; use ~/.pgpass, PGPASSFILE or PGPASSWORD.")
    if not parts.hostname or "," in parts.netloc:
        raise bad("name exactly one host.")
    dbname = unquote(parts.path.lstrip("/"))
    if not dbname or "/" in dbname:
        raise bad("name the database in the path, e.g. postgresql://reader@host:5432/loans.")
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    extra = sorted(set(params) - ALLOWED_PARAMS)
    if extra:
        raise bad(f"connection parameter(s) {', '.join(extra)} are not allowed (only {sorted(ALLOWED_PARAMS)}).")
    if "connect_timeout" in params:
        raw_timeout = params["connect_timeout"]
        if not re.fullmatch(r"[0-9]+", raw_timeout) or int(raw_timeout) < 1:
            raise bad("connect_timeout must be a positive integer (seconds).")
    return DatabaseTarget(
        name=name,
        host=parts.hostname.lower(),
        port=port,
        dbname=dbname,
        user=unquote(parts.username) if parts.username else None,
        params=params,
    )


def resolve_database(name: str, settings: Settings) -> DatabaseTarget:
    """The configured database called ``name``, after the host safety checks. Raises SafetyError."""
    dsn = settings.app_databases.get(name)
    if dsn is None:
        raise SafetyError(f"Database {name!r} is not configured in CODED_QA_APP_DATABASES.", code="db_not_allowed")
    target = parse_database(name, dsn)
    # The same host rules as an application URL: allow-listed, not production-like.
    host = f"[{target.host}]" if ":" in target.host else target.host
    validate_app_url(f"http://{host}:{target.port}/", settings)
    return target


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    return str(value)


def run_readonly_postgres(target: DatabaseTarget, sql: str, params: list | None = None, max_rows: int = 200) -> dict:
    """Execute a single SELECT in a read-only, always rolled-back transaction. Raises ReadOnlyQueryError."""
    if not _ALLOWED_START.match(sql) or ";" in sql.strip().rstrip(";"):
        raise ReadOnlyQueryError("Only a single SELECT/WITH statement is allowed.")
    try:
        import psycopg
    except ImportError as exc:
        raise ReadOnlyQueryError("PostgreSQL support is not installed (uv sync --extra postgres).") from exc
    options = (
        f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT_MS} "
        f"-c lock_timeout={STATEMENT_TIMEOUT_MS} -c idle_in_transaction_session_timeout={STATEMENT_TIMEOUT_MS * 2}"
    )
    kwargs: dict[str, Any] = {
        "host": target.host,
        "port": target.port,
        "dbname": target.dbname,
        "connect_timeout": int(target.params.get("connect_timeout", "5")),
        "application_name": "coded-autonomous-qa",
        "options": options,
        "autocommit": False,
    }
    if target.user:
        kwargs["user"] = target.user
    for key in ("sslmode", "sslrootcert"):
        if key in target.params:
            kwargs[key] = target.params[key]
    try:
        conn = psycopg.connect(**kwargs)
    except psycopg.Error as exc:
        raise ReadOnlyQueryError(f"could not connect to database {target.name!r}: {exc}".strip()) from exc
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SHOW transaction_read_only")
            row = cur.fetchone()
            if not row or row[0] != "on":
                raise ReadOnlyQueryError("the transaction is not read-only; nothing was run.")
            cur.execute(sql, params or None)
            cols = [d.name for d in cur.description or []]
            rows = cur.fetchmany(max_rows + 1)
        return {
            "columns": cols,
            "rows": [[_plain(v) for v in r] for r in rows[:max_rows]],
            "truncated": len(rows) > max_rows,
        }
    except psycopg.Error as exc:
        raise ReadOnlyQueryError(str(exc).strip()) from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()
