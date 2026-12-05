"""Read-only company data, straight from MySQL as `alcove_mcp_ro`.

That login (alcove_mcp_server/sql/mcp_readonly_user.sql) may only SELECT, from
alcovedb_2024, alcove_checklist and fms_*, with MySQL-side caps (8 connections,
2000 queries/hour, 0 updates). MySQL is therefore the hard read-only boundary.

What the MCP server's policy added on top is re-done here, because answers go
out on WhatsApp:
  * columns nobody may read (passwords - the employee master keeps them in
    plain text -, OTPs, tokens, PAN/Aadhaar, bank, pay, buyer names, and
    personal phone/e-mail): a query that names one is refused, and a result
    column with such a name (SELECT *) is blanked;
  * system schemas are refused even though the grant does not cover them;
  * one statement, SELECT/WITH/SHOW/DESCRIBE/EXPLAIN only, 15 s, 200 rows.
"""
import fnmatch
import logging
import re
import threading
import time
from decimal import Decimal

from . import config

log = logging.getLogger("ea.db")

ALLOWED_SCHEMA_PATTERNS = ("alcovedb_2024", "alcove_checklist", "fms_*")
FORBIDDEN_SCHEMAS = {"mysql", "information_schema", "performance_schema", "sys", "phpmyadmin"}

# From alcove_mcp_server/policy.yaml defaults.deny_columns, plus personal contact
# details (WhatsApp) and the session/token/OTP tables.
DENY = (
    "password", "passwd", "pwd", "*_password", "password_*", "*_hash", "session_token", "*_token",
    "*_tokens", "*_secret", "secret", "api_key", "*_api_key", "otp", "*_otp", "device_fp", "*_fingerprint",
    "customer_name", "co_applicant", "co_applicant_*", "applicant_name",
    "aadhar_no", "aadhaar*", "aadhar*", "pan_no", "pan_number", "bank_account_no", "account_no", "ifsc*",
    "uan", "esic_registration_no", "esi_number",
    "ctc*", "*_ctc", "*ctc_lpa", "*salary*", "gross_pay", "net_pay",
    "*password*", "*passwd*", "*pwd*", "customername", "*applicantname*", "panno", "pannumber",
    "*aadh*", "*adhar*", "*bankacc*", "bank_acc*",
    # personal contact details - never on WhatsApp
    "*mobile*", "contact_number", "*contact_no*", "*phone*", "whatsapp*", "*email*", "emergency_*",
    "*address*", "dob", "date_of_birth",
    # tables
    "*_sessions", "login_otp", "*_otp_*",
)
_DENY_RE = re.compile("|".join(fnmatch.translate(p) for p in DENY), re.IGNORECASE)

MAX_ROWS = 200
TIMEOUT_MS = 15000
_FIRST = {"select", "with", "show", "describe", "desc", "explain"}
_BAD = re.compile(r"\b(into\s+(out|dump)file|load_file|sleep|benchmark|get_lock|release_lock|"
                  r"prepare|execute|handler|lock\s+tables?|for\s+update|lock\s+in\s+share)\b", re.IGNORECASE)


class QueryRefused(Exception):
    pass


def enabled():
    return bool(config.EA_DB_USER and config.EA_DB_PASSWORD)


def denied(name):
    return bool(name) and bool(_DENY_RE.fullmatch(str(name)))


def _strip_literals(sql):
    """SQL with string literals and comments removed (so 'password reset' in a
    WHERE text match is not mistaken for a column)."""
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    sql = re.sub(r"(--|#)[^\n]*", " ", sql)
    return re.sub(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"", "''", sql)


def check(sql):
    """Raises QueryRefused with a reason Claude can act on."""
    s = (sql or "").strip().rstrip(";").strip()
    if not s:
        raise QueryRefused("empty query")
    bare = _strip_literals(s)
    if ";" in bare:
        raise QueryRefused("one statement only")
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_$]*", bare)
    if not words or words[0].lower() not in _FIRST:
        raise QueryRefused("only SELECT / WITH / SHOW / DESCRIBE / EXPLAIN are allowed")
    if _BAD.search(bare):
        raise QueryRefused("that construct is not allowed (file access, locks, sleep, prepared statements)")
    idents = set(re.findall(r"`([^`]+)`", bare)) | set(words)
    for w in idents:
        if w.lower() in FORBIDDEN_SCHEMAS:
            raise QueryRefused("system schemas are not readable")
        if denied(w):
            raise QueryRefused("'{0}' is a restricted column/table (passwords, OTPs, tokens, ID numbers, bank, "
                               "pay, buyer names and personal phone/e-mail/address are never readable)".format(w))


def _schema_ok(schema):
    return any(fnmatch.fnmatch(schema.lower(), p) for p in ALLOWED_SCHEMA_PATTERNS)


_local = threading.local()


def _conn():
    import pymysql
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.ping(reconnect=False)
            return c
        except Exception:  # noqa: BLE001
            _local.conn = None
    c = pymysql.connect(host=config.EA_DB_HOST, port=config.EA_DB_PORT, user=config.EA_DB_USER,
                        password=config.EA_DB_PASSWORD, connect_timeout=8, read_timeout=30,
                        charset="utf8mb4", autocommit=True)
    with c.cursor() as cur:
        cur.execute("SET SESSION MAX_EXECUTION_TIME = %s", (TIMEOUT_MS,))
        cur.execute("SET SESSION TRANSACTION READ ONLY")
    _local.conn = c
    return c


def _cell(v):
    if isinstance(v, Decimal):
        return float(v) if v != int(v) else int(v)
    if isinstance(v, (bytes, bytearray)):
        return "<binary>"
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _run(sql, args=None, max_rows=MAX_ROWS):
    t0 = time.time()
    c = _conn()
    try:
        with c.cursor() as cur:
            cur.execute(sql, args)
            cols = [d[0] for d in (cur.description or [])]
            rows = cur.fetchmany(max_rows + 1)
    except Exception:
        _local.conn = None
        raise
    hidden = [i for i, n in enumerate(cols) if denied(n)]
    out = [[("<hidden>" if i in hidden else _cell(v)) for i, v in enumerate(r)] for r in rows[:max_rows]]
    return {"columns": cols, "rows": out, "row_count": len(out), "truncated": len(rows) > max_rows,
            "hidden_columns": [cols[i] for i in hidden], "seconds": round(time.time() - t0, 2)}


# -- tools -----------------------------------------------------------------------------

def query(sql, max_rows=None):
    check(sql)
    n = max(1, min(int(max_rows or 50), MAX_ROWS))
    return _run(sql.strip().rstrip(";"), max_rows=n)


def list_tables(schema=None):
    if schema:
        if not _schema_ok(schema) or schema.lower() in FORBIDDEN_SCHEMAS:
            raise QueryRefused("schema not allowed; readable: alcovedb_2024, alcove_checklist, fms_*")
        r = _run("SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s "
                 "ORDER BY TABLE_NAME", (schema,), max_rows=1000)
        return {"schema": schema, "tables": [{"table": t, "approx_rows": n} for t, n in r["rows"] if not denied(t)]}
    r = _run("SELECT TABLE_SCHEMA, COUNT(*) FROM information_schema.TABLES GROUP BY TABLE_SCHEMA "
             "ORDER BY TABLE_SCHEMA", max_rows=500)
    return {"schemas": [{"schema": s, "tables": n} for s, n in r["rows"] if _schema_ok(s)]}


def describe(table):
    schema, _, name = (table or "").partition(".")
    if not name:
        raise QueryRefused("give the table as schema.table")
    if not _schema_ok(schema) or denied(name):
        raise QueryRefused("table not readable")
    r = _run("SELECT COLUMN_NAME, COLUMN_TYPE, COLUMN_KEY, IS_NULLABLE FROM information_schema.COLUMNS "
             "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION", (schema, name), max_rows=500)
    if not r["rows"]:
        raise QueryRefused("no such table (or not readable)")
    cols = [{"column": c, "type": t, "key": k or None} for c, t, k, _n in r["rows"] if not denied(c)]
    hidden = [c for c, *_ in r["rows"] if denied(c)]
    return {"table": table, "columns": cols, "restricted_columns_not_shown": len(hidden)}


def search(term):
    t = "%" + (term or "").strip().replace("%", "") + "%"
    if len(t) < 4:
        raise QueryRefused("search term too short")
    r = _run("SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS "
             "WHERE (TABLE_NAME LIKE %s OR COLUMN_NAME LIKE %s) ORDER BY TABLE_SCHEMA, TABLE_NAME LIMIT 400",
             (t, t), max_rows=400)
    hits = {}
    for s, tb, col in r["rows"]:
        if _schema_ok(s) and not denied(tb):
            entry = hits.setdefault(s + "." + tb, [])
            if not denied(col) and term.lower() in col.lower():
                entry.append(col)
    return {"matches": [{"table": k, "matching_columns": v[:10]} for k, v in list(hits.items())[:60]]}
