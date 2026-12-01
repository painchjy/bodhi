"""Independent JDBC access for the DSDF PostgreSQL service."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

# JayDeBeApi/JPype starts the JVM lazily inside connect(); two concurrent first
# calls can race ("JVM is already started").  Serialise connection creation
# only: statements still run concurrently on their own connections.
_CONNECT_LOCK = threading.Lock()



@dataclass(frozen=True)
class JdbcConfig:
    host: str
    port: int
    database: str
    user: str
    password: str
    driver_class: str
    jdbc_jar: str
    service_id: str
    service_name: str
    scope: str

    @property
    def jdbc_url(self) -> str:
        return "jdbc:postgresql://%s:%d/%s" % (self.host, self.port, self.database)

    def service(self) -> dict[str, str]:
        return {"service_id": self.service_id, "service_name": self.service_name,
                "database_type": "postgresql", "scope": self.scope}


def load_config(environ: dict[str, str] | None = None) -> JdbcConfig:
    env = os.environ if environ is None else environ
    raw_port = str(env.get("DSDF_DB_PORT", "5432")).strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError("DSDF_DB_PORT 必须是 1 到 65535 的整数") from exc
    if not 1 <= port <= 65535:
        raise ValueError("DSDF_DB_PORT 必须是 1 到 65535 的整数")
    return JdbcConfig(
        host=str(env.get("DSDF_DB_HOST", "")).strip(),
        port=port,
        database=str(env.get("DSDF_DB_NAME", "")).strip(),
        user=str(env.get("DSDF_DB_USER", "")).strip(),
        password=str(env.get("DSDF_DB_PASSWORD", "")),
        driver_class=str(env.get("DSDF_JDBC_DRIVER", "org.postgresql.Driver")).strip(),
        jdbc_jar=str(env.get("DSDF_JDBC_JAR", "")).strip(),
        service_id=str(env.get("DSDF_SERVICE_ID", "dsdf")).strip() or "dsdf",
        service_name=str(env.get("DSDF_SERVICE_NAME", "DSDF DWS")).strip() or "DSDF DWS",
        scope=str(env.get("DSDF_SERVICE_SCOPE", "")).strip(),
    )


def validate_config(config: JdbcConfig) -> None:
    required = {
        "DSDF_DB_HOST": config.host,
        "DSDF_DB_NAME": config.database,
        "DSDF_DB_USER": config.user,
        "DSDF_DB_PASSWORD": config.password,
        "DSDF_JDBC_JAR": config.jdbc_jar,
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError("缺少 DSDF JDBC 配置：" + ", ".join(missing))
    if not Path(config.jdbc_jar).is_file():
        raise ValueError("DSDF_JDBC_JAR 文件不存在：%s" % config.jdbc_jar)
    if not config.driver_class:
        raise ValueError("DSDF_JDBC_DRIVER 不能为空")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def quote_identifier(name: str) -> str:
    """Quote one search_path element; quoting keeps SET LOCAL injection-free."""
    value = str(name if name is not None else "").strip()
    if not value:
        raise ValueError("search_path 中的 schema 名不能为空")
    return '"' + value.replace('"', '""') + '"'


def _session_statements(search_path: Sequence[str] | None,
                        statement_timeout_ms: int | None) -> list[str]:
    statements: list[str] = []
    schemas = [quote_identifier(item) for item in list(search_path or ())]
    if schemas:
        statements.append("SET LOCAL search_path TO " + ", ".join(schemas))
    if statement_timeout_ms is not None:
        try:
            timeout = int(statement_timeout_ms)
        except (TypeError, ValueError) as exc:
            raise ValueError("statement_timeout_ms 必须是正整数") from exc
        if timeout <= 0:
            raise ValueError("statement_timeout_ms 必须是正整数")
        statements.append("SET LOCAL statement_timeout = %d" % timeout)
    return statements


def connection_url(config: JdbcConfig,
                   socket_timeout_seconds: int | None = None) -> str:
    """JDBC URL plus optional driver properties (never any secret in the URL).

    ``socketTimeout`` is the client-side safety net for a query the server did
    not cancel: the driver aborts the read instead of blocking the HTTP thread.
    """
    url = config.jdbc_url
    if socket_timeout_seconds is None:
        return url
    try:
        timeout = int(socket_timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("socket_timeout_seconds 必须是正整数") from exc
    if timeout <= 0:
        raise ValueError("socket_timeout_seconds 必须是正整数")
    return "%s?socketTimeout=%d" % (url, timeout)


def sanitize(message: Any) -> str:
    """Strip the configured DB password out of an error message."""
    text = str(message)
    secret = str(os.environ.get("DSDF_DB_PASSWORD", "") or "")
    if secret:
        text = text.replace(secret, "***")
    return text[:300]


def query(sql: str, params: Sequence[Any] = (),
          connector: Callable[..., Any] | None = None,
          search_path: Sequence[str] | None = None,
          statement_timeout_ms: int | None = None,
          socket_timeout_seconds: int | None = None) -> list[dict[str, str]]:
    """Run one statement in a JDBC read-only transaction and return psql-like strings.

    ``search_path`` / ``statement_timeout_ms`` are applied with ``SET LOCAL``
    inside the read-only transaction, before ``sql`` runs.  ``socket_timeout_seconds``
    is the PostgreSQL JDBC driver ``socketTimeout`` connection property: it makes
    the client give up on a silent socket, so a metadata query cannot outlive the
    HTTP response even if the server never answers.
    """
    config = load_config()
    validate_config(config)
    statements = _session_statements(search_path, statement_timeout_ms)
    if connector is None:
        try:
            import jaydebeapi
        except ImportError as exc:
            raise RuntimeError("缺少 JayDeBeApi，请安装 requirements.txt 中的依赖") from exc
        connector = jaydebeapi.connect

    conn = None
    with _CONNECT_LOCK:
        conn = connector(config.driver_class,
                         connection_url(config, socket_timeout_seconds),
                         [config.user, config.password], jars=[config.jdbc_jar])
    cursor = None
    try:
        jdbc_connection = getattr(conn, "jconn", None)
        if jdbc_connection is not None:
            jdbc_connection.setReadOnly(True)
            jdbc_connection.setAutoCommit(False)
        cursor = conn.cursor()
        cursor.execute("SET TRANSACTION READ ONLY")
        for statement in statements:
            cursor.execute(statement, ())
        cursor.execute(sql, tuple(params))
        description = cursor.description or ()
        names = [str(column[0]) for column in description]
        return [{name: _text(value) for name, value in zip(names, row)}
                for row in cursor.fetchall()]
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()


def explain(sql: str, search_path: Sequence[str] | None = None,
            statement_timeout_ms: int | None = None,
            connector: Callable[..., Any] | None = None) -> Any:
    """Return the parsed ``EXPLAIN (VERBOSE, FORMAT JSON)`` plan for ``sql``.

    The plan is what scope checking trusts, so the SQL is never parsed locally.
    Any failure surfaces as ``ValueError`` with the password scrubbed.
    """
    text = str(sql if sql is not None else "").strip()
    if not text:
        raise ValueError("sql 不能为空")
    statement = "EXPLAIN (VERBOSE, FORMAT JSON) " + text
    try:
        rows = query(statement, (), connector=connector, search_path=search_path,
                     statement_timeout_ms=statement_timeout_ms)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("EXPLAIN 执行失败：%s" % sanitize(exc)) from exc
    if not rows:
        raise ValueError("EXPLAIN 未返回执行计划")
    # Some drivers add columns around the plan; take the first JSON value.
    for payload in rows[0].values():
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, (dict, list)):
            return parsed
    raise ValueError("EXPLAIN 返回的执行计划不是合法 JSON")
