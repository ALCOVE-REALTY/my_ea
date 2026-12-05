"""Read-only HighRise ERP (SQL Server 2025 Express on the SQL VM, 10.10.0.12).

Login `alcove_mcp_ro` (alcove_mcp_server/sql/highrise_readonly_login.sql):
db_datareader in every ERP database, DENY EXECUTE / INSERT / UPDATE / DELETE,
no server roles, and the HR/payroll database H2KHR never mapped. SQL Server is
therefore the hard read-only boundary.

On top, as the MCP server did (highrise_db.py + tsqlguard.py):
  * only SELECT / WITH; writes, DDL, EXEC, USE, SET, DECLARE, transactions,
    SELECT INTO, OPENROWSET & co., WAITFOR, blocking lock hints and the
    identity/password functions are refused;
  * system databases (master, msdb, ...), H2KHR and the sys /
    INFORMATION_SCHEMA schemas are refused;
  * the same restricted columns as MySQL (ea/db.py; the ERP's PascalCase
    spellings like CustomerName, PANNo, BankAccNo, UserPwd included): named in a
    query = refused, returned by SELECT * = blanked;
  * LOCK_TIMEOUT 5 s, DEADLOCK_PRIORITY LOW, 20 s per query, 200 rows: the VM is
    1 vCPU / 4 GB and HighRise's own users share it.

The VM runs on a desktop PC and is off when that PC is: errors then say so
plainly, and the MySQL / server tools keep working.
"""
import fnmatch
import logging
import re
import time
from decimal import Decimal

from . import config
from .db import QueryRefused, denied, _strip_literals

log = logging.getLogger("ea.highrise")

FORBIDDEN_DATABASES = {"master", "model", "msdb", "tempdb", "distribution", "ssisdb",
                       "model_replicatedmaster", "h2khr"}
FORBIDDEN_DB_PATTERNS = ("reportserver*",)
FORBIDDEN_SCHEMAS = {"sys", "information_schema"}

BANNED = frozenset({
    "INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "DROP", "CREATE", "ALTER", "BULK",
    "READTEXT", "WRITETEXT", "UPDATETEXT", "INTO",
    "GRANT", "REVOKE", "DENY", "REVERT", "SETUSER",
    "EXEC", "EXECUTE", "DECLARE", "SET", "USE", "GO",
    "BEGIN", "COMMIT", "ROLLBACK", "SAVE", "TRAN", "TRANSACTION",
    "PRINT", "RAISERROR", "THROW", "GOTO", "RETURN",
    "DBCC", "KILL", "SHUTDOWN", "RECONFIGURE", "CHECKPOINT", "BACKUP", "RESTORE",
    "OPENROWSET", "OPENQUERY", "OPENDATASOURCE", "OPENXML", "WAITFOR",
    "TABLOCK", "TABLOCKX", "XLOCK", "UPDLOCK", "HOLDLOCK", "PAGLOCK", "SERIALIZABLE", "REPEATABLEREAD",
    "PWDCOMPARE", "PWDENCRYPT", "LOGINPROPERTY",
    "SUSER_NAME", "SUSER_SNAME", "SUSER_ID", "SUSER_SID", "USER_NAME", "USER_ID",
    "ORIGINAL_LOGIN", "HOST_NAME", "HOST_ID",
    "FN_DBLOG", "FN_DUMP_DBLOG", "FN_GET_AUDIT_FILE", "FN_TRACE_GETTABLE", "FN_XE_FILE_TARGET_READ_FILE",
    "FN_GET_SQL", "CURRENT_USER", "SESSION_USER", "SYSTEM_USER",
})
MAX_ROWS = 200
QUERY_TIMEOUT_S = 20
LOCK_TIMEOUT_MS = 5000
_UNREACHABLE = (20009, 20002, 20003, 20047, 20006)


class HighRiseError(Exception):
    pass


def enabled():
    return bool(config.HR_DB_HOST and config.HR_DB_USER and config.HR_DB_PASSWORD)


def _db_ok(name):
    n = (name or "").strip().lower()
    return bool(n) and n not in FORBIDDEN_DATABASES and not any(fnmatch.fnmatch(n, p) for p in FORBIDDEN_DB_PATTERNS)


def check(sql, database):
    if not _db_ok(database):
        raise QueryRefused("that database is not readable (system databases and H2KHR are excluded)")
    s = (sql or "").strip().rstrip(";").strip()
    if not s:
        raise QueryRefused("empty query")
    # Brackets and double quotes are identifiers in T-SQL: read the names inside them.
    bare = _strip_literals(re.sub(r"\[([^\]]*)\]", lambda m: " " + m.group(1).replace(" ", "_") + " ", s))
    if ";" in bare:
        raise QueryRefused("one statement only")
    words = re.findall(r"[A-Za-z_@#][A-Za-z0-9_$@#]*", bare)
    if not words or words[0].upper() not in ("SELECT", "WITH"):
        raise QueryRefused("only SELECT / WITH are allowed")
    upper = {w.upper() for w in words}
    hit = sorted(upper & BANNED)
    if hit:
        raise QueryRefused("not allowed in a read-only query: " + ", ".join(hit[:5]))
    if any(w.startswith(("@", "#")) for w in words):
        raise QueryRefused("variables and temp tables are not allowed")
    if re.search(r"\b(xp|sp)_\w+", bare, re.IGNORECASE):
        raise QueryRefused("system procedures are not allowed")
    for w in set(words):
        lw = w.lower()
        if lw in FORBIDDEN_SCHEMAS:
            raise QueryRefused("the sys / INFORMATION_SCHEMA schemas are not readable; use hr_list_tables / "
                               "hr_describe_table")
        if lw in FORBIDDEN_DATABASES or any(fnmatch.fnmatch(lw, p) for p in FORBIDDEN_DB_PATTERNS):
            raise QueryRefused("system databases and H2KHR are not readable")
        if denied(w):
            raise QueryRefused("'{0}' is a restricted column/table (passwords, ID numbers, bank, pay, buyer "
                               "names and personal phone/e-mail/address are never readable)".format(w))


# -- connection -----------------------------------------------------------------------

def _connect(database=None):
    import pymssql
    props = ["SET ARITHABORT ON", "SET CONCAT_NULL_YIELDS_NULL ON", "SET ANSI_NULLS ON",
             "SET ANSI_NULL_DFLT_ON ON", "SET ANSI_PADDING ON", "SET ANSI_WARNINGS ON",
             "SET QUOTED_IDENTIFIER ON", "SET TEXTSIZE 2147483647", "SET NOCOUNT ON",
             "SET LOCK_TIMEOUT {0:d}".format(LOCK_TIMEOUT_MS), "SET DEADLOCK_PRIORITY LOW",
             "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"]
    kwargs = dict(server=config.HR_DB_HOST, port=str(config.HR_DB_PORT), user=config.HR_DB_USER,
                  password=config.HR_DB_PASSWORD, database=database or "", timeout=QUERY_TIMEOUT_S,
                  login_timeout=10, charset="UTF-8", appname="alcove-ops-ea", autocommit=True,
                  tds_version="7.4", conn_properties=props, encryption="request")
    last = None
    for _ in range(2):           # one retry for connection failures only (lossy PC uplink)
        try:
            return pymssql.connect(**kwargs)
        except pymssql.Error as e:
            last = e
            if _code(e) not in (20009, 20002, 20003):
                break
    raise HighRiseError(_explain(last))


def _code(e):
    try:
        a = e.args[0]
        return int(a[0]) if isinstance(a, tuple) else int(a)
    except (IndexError, TypeError, ValueError):
        return None


def _explain(e):
    if _code(e) in _UNREACHABLE:
        return ("HighRise's SQL server cannot be reached right now (its VM runs on an office PC that may be "
                "off or offline). The ERP data is unavailable until it is back.")
    msg = str(e.args[0][1] if e.args and isinstance(e.args[0], tuple) and len(e.args[0]) > 1 else e)
    if isinstance(msg, bytes):
        msg = msg.decode("utf-8", "replace")
    return msg.split("DB-Lib")[0].strip()[:400]


def _cell(v):
    if isinstance(v, Decimal):
        return float(v) if v != int(v) else int(v)
    if isinstance(v, (bytes, bytearray)):
        return "<binary>"
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _rows(cur, max_rows):
    cols = [d[0] or "col{0}".format(i + 1) for i, d in enumerate(cur.description or [])]
    rows = cur.fetchmany(max_rows + 1) or []
    hidden = {i for i, n in enumerate(cols) if denied(n)}
    out = [[("<hidden>" if i in hidden else _cell(v)) for i, v in enumerate(r)] for r in rows[:max_rows]]
    return cols, out, len(rows) > max_rows, [cols[i] for i in sorted(hidden)]


def _catalogue(sql, params=None, database=None, max_rows=2000):
    import pymssql
    conn = _connect(database)
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        return _rows(cur, max_rows)[1]
    except pymssql.Error as e:
        raise HighRiseError(_explain(e))
    finally:
        conn.close()


# -- tools ----------------------------------------------------------------------------------

def list_databases():
    rows = _catalogue("SELECT name, HAS_DBACCESS(name) FROM sys.databases WHERE database_id > 4 "
                      "AND state_desc = 'ONLINE' ORDER BY name")
    return {"databases": [n for n, ok in rows if ok and _db_ok(n)]}


def list_tables(database):
    if not _db_ok(database):
        raise QueryRefused("that database is not readable")
    rows = _catalogue(
        "SELECT s.name, o.name, CASE o.type WHEN 'U' THEN 'table' ELSE 'view' END, "
        "(SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id = o.object_id AND p.index_id IN (0, 1)) "
        "FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
        "WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0 ORDER BY s.name, o.name", database=database)
    return {"database": database, "tables": [{"table": "{0}.{1}".format(s, t), "type": k, "approx_rows": n}
                                             for s, t, k, n in rows if not denied(t)][:500]}


def describe(database, table):
    if not _db_ok(database):
        raise QueryRefused("that database is not readable")
    schema, _, name = (table or "").rpartition(".")
    schema = schema or "dbo"
    if denied(name):
        raise QueryRefused("table not readable")
    rows = _catalogue("SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS "
                      "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
                      (schema, name), database=database)
    if not rows:
        raise QueryRefused("no such table in {0} (give it as schema.table, e.g. dbo.Booking)".format(database))
    return {"database": database, "table": "{0}.{1}".format(schema, name),
            "columns": [{"column": c, "type": t + ("({0})".format(n) if n and n > 0 else "")}
                        for c, t, n in rows if not denied(c)],
            "restricted_columns_not_shown": sum(1 for c, *_ in rows if denied(c))}


def search(term):
    import pymssql
    t = (term or "").strip()
    if len(t) < 3:
        raise QueryRefused("search term too short")
    like = "%{0}%".format(t.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]"))
    dbs = list_databases()["databases"]
    sql = ("SELECT TOP 100 s.name, o.name, STUFF((SELECT ', ' + c.name FROM sys.columns c "
           "WHERE c.object_id = o.object_id AND c.name LIKE %s ORDER BY c.column_id FOR XML PATH('')), 1, 2, '') "
           "FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
           "WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0 AND (o.name LIKE %s OR EXISTS "
           "(SELECT 1 FROM sys.columns c WHERE c.object_id = o.object_id AND c.name LIKE %s)) ORDER BY s.name, o.name")
    hits = []
    conn = _connect()
    try:
        cur = conn.cursor()
        for name in dbs:
            try:
                cur.execute("USE [" + name.replace("]", "]]") + "]")    # our own statement, names from sys.databases
                cur.execute(sql, (like, like, like))
                for s, tb, cols in cur.fetchall():
                    if denied(tb):
                        continue
                    shown = [c for c in (cols or "").split(", ") if c and not denied(c)]
                    hits.append({"database": name, "table": "{0}.{1}".format(s, tb), "matching_columns": shown[:10]})
            except pymssql.Error as e:
                if _code(e) in _UNREACHABLE:
                    raise HighRiseError(_explain(e))
                continue
            if len(hits) >= 80:
                break
    finally:
        conn.close()
    return {"matches": hits[:80]}


def query(database, sql, max_rows=None):
    import pymssql
    check(sql, database)
    n = max(1, min(int(max_rows or 50), MAX_ROWS))
    t0 = time.time()
    conn = _connect(database)
    try:
        cur = conn.cursor()
        cur.execute(sql.strip().rstrip(";"))
        cols, rows, truncated, hidden = _rows(cur, n)
    except pymssql.Error as e:
        raise HighRiseError(_explain(e))
    finally:
        conn.close()
    return {"database": database, "columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated,
            "hidden_columns": hidden, "seconds": round(time.time() - t0, 2)}
