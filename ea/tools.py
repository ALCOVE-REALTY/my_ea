"""The EA's tools. Every one of them only READS: health endpoints, Prometheus,
HTTP probes, and (for owners) company data through a read-only MySQL login
whose grant only allows SELECT. There is no tool that restarts, deploys or
changes anything, so a crafted WhatsApp message cannot make the EA do damage.
"""
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from . import config, db, gateway, highrise, prom

log = logging.getLogger("ea.tools")
MAX_RESULT_CHARS = 12000

TOOLS = [
    {
        "name": "check_whatsapp_gateway",
        "description": (
            "Checks the company WhatsApp gateway (togetherwecan.alcoverealty.in/whatsapp): whether the "
            "service answers, and for every linked number whether it is connected, its send queue, "
            "backlogs, messages in/out in the last hour, decryption failures and which server runs it. "
            "Use for any question about WhatsApp messages not going/arriving, the gateway being down, "
            "a number being disconnected or needing a re-link."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "server_status",
        "description": (
            "Live health of one server from Prometheus: CPU (busy %, by mode incl. iowait/steal, peak "
            "in the last hour, same time yesterday), load vs cores, memory/swap, pressure stall, disk "
            "space and disk busy %, network, uptime. Servers: 'prod' (on-prem app server running all "
            "apps), 'db' (AWS: MySQL + the front door every request passes + builder), 'standby' (AWS "
            "standby app server, normally powered off). Use 'all' to get the three at once."),
        "input_schema": {
            "type": "object",
            "properties": {"server": {"type": "string", "enum": ["prod", "db", "standby", "all"]}},
            "required": ["server"], "additionalProperties": False,
        },
    },
    {
        "name": "mysql_status",
        "description": (
            "Live MySQL figures on the DB server: up, connections vs max, threads running (and 1 h peak), "
            "queries/s, slow queries, row-lock waits, aborted connects, too-many-connections errors, "
            "buffer pool hit rate. A slow database makes every app slow."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "probe_websites",
        "description": (
            "Loads the main company websites the way a user would (through the internet and the front "
            "door) and reports HTTP status and how many milliseconds each took. Use to confirm whether "
            "sites are actually slow or down right now."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "monitoring_targets",
        "description": "Lists every machine/exporter Prometheus watches and whether each is up (1) or down (0).",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "prometheus_query",
        "description": (
            "Runs a read-only PromQL query against prod's Prometheus for follow-up questions the other "
            "tools do not cover, or to see a trend ('since when?'). With range_minutes it returns min/avg/"
            "max/last and the peak time per series over that window; without, the current value. Jobs: "
            "onprem-app-node (prod), aws-db-node (DB server), aws-db-mysql (MySQL), aws-standby-node "
            "(standby), prometheus. node_exporter and mysqld_exporter metric names."),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "PromQL expression"},
                "range_minutes": {"type": "integer", "description": "Optional window, 5 to 10080"},
            },
            "required": ["query"], "additionalProperties": False,
        },
    },
]

if config.FAULTS_URL:
    TOOLS.append({
        "name": "server_faults",
        "description": (
            "What is failing on the prod server right now (refreshed every 2 min): failed or "
            "restart-looping systemd services, containers that are restarting, exited or unhealthy "
            "(with restart counts), and why the server is not 'ready' if it is not."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    })


# ---------------------------------------------------------------------------

def _probe_one(entry):
    label, _, url = entry.partition("|")
    if not url:
        label, url = entry, entry
    t0 = time.time()
    try:
        r = requests.get(url, timeout=config.HTTP_TIMEOUT, allow_redirects=False,
                         headers={"User-Agent": "alcove-ops-ea/1.0 (probe)"})
        return {"site": label, "http": r.status_code, "ms": int((time.time() - t0) * 1000),
                "ok": r.status_code < 500}
    except requests.RequestException as e:
        return {"site": label, "http": None, "ms": int((time.time() - t0) * 1000), "ok": False,
                "error": type(e).__name__}


def probe_websites():
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_probe_one, config.PROBE_URLS))
    return {"results": results,
            "how_to_read": "Under ~1500 ms is normal for these pages; several seconds means slow; "
                           "http null/5xx means down or failing. The probe runs from the prod server, "
                           "so it includes the trip out over the office line to the front door and back."}


def server_faults():
    r = requests.get(config.FAULTS_URL, timeout=config.HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _server_status(server):
    if server == "all":
        out = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {n: pool.submit(_safe, prom.server_status, n) for n in prom.SERVERS}
            for n, f in futs.items():
                out[n] = f.result()
        return out
    if server not in prom.SERVERS:
        raise ValueError("server must be prod, db, standby or all")
    return prom.server_status(server)


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # one server failing must not hide the others
        return {"error": str(e)[:300]}


def _prom_query(query, range_minutes=None):
    if range_minutes:
        return prom.range_summary(query, range_minutes)
    rows = prom.instant(query)
    return {"query": query, "results": [{"labels": m, "value": v} for m, v in rows[:40]],
            "truncated": len(rows) > 40}


HANDLERS = {
    "check_whatsapp_gateway": lambda a: gateway.health_report(),
    "server_status": lambda a: _server_status(a.get("server", "all")),
    "mysql_status": lambda a: prom.mysql_status(),
    "probe_websites": lambda a: probe_websites(),
    "monitoring_targets": lambda a: prom.targets_overview(),
    "prometheus_query": lambda a: _prom_query(a["query"], a.get("range_minutes")),
    "server_faults": lambda a: server_faults(),
}


DATA_TOOLS = [
    {
        "name": "db_search",
        "description": (
            "Finds company tables and columns whose name contains a word (e.g. 'followup', 'booking', "
            "'delegation', 'checklist'). Schemas: alcovedb_2024 (intranet: employees, delegation tasks, "
            "tickets, ...), alcove_checklist, fms_* (one database per FMS workflow). Start here."),
        "input_schema": {"type": "object", "properties": {"term": {"type": "string"}},
                         "required": ["term"], "additionalProperties": False},
    },
    {
        "name": "db_list_tables",
        "description": "Lists the readable databases, or the tables (with approximate row counts) in one of them.",
        "input_schema": {"type": "object", "properties": {"schema": {"type": "string"}},
                         "additionalProperties": False},
    },
    {
        "name": "db_describe_table",
        "description": "Columns and types of one table, given as schema.table. Restricted columns are not shown.",
        "input_schema": {"type": "object", "properties": {"table": {"type": "string"}},
                         "required": ["table"], "additionalProperties": False},
    },
    {
        "name": "db_query",
        "description": (
            "Runs ONE read-only MySQL SELECT (or WITH/SHOW/EXPLAIN) on the company databases and returns "
            "columns and rows (max_rows default 50, at most 200; 15 s limit). Always qualify tables as "
            "schema.table. Passwords, OTPs, tokens, ID numbers, bank, pay, buyer names and personal "
            "phone/e-mail/address are restricted: a query naming them is refused, and SELECT * blanks them."),
        "input_schema": {"type": "object", "properties": {
            "sql": {"type": "string"},
            "max_rows": {"type": "integer", "description": "1-200, default 50"}},
            "required": ["sql"], "additionalProperties": False},
    },
]

HR_TOOLS = [
    {
        "name": "hr_search",
        "description": (
            "HighRise ERP (SQL Server; bookings, units, collections, payments, purchase, accounts...): finds "
            "tables and columns whose name contains a word, across every readable ERP database. Start here "
            "for ERP questions."),
        "input_schema": {"type": "object", "properties": {"term": {"type": "string"}},
                         "required": ["term"], "additionalProperties": False},
    },
    {
        "name": "hr_list_databases",
        "description": "Lists the readable HighRise ERP databases (one per company / module).",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "hr_list_tables",
        "description": "Tables and views (with approximate row counts) in one HighRise database.",
        "input_schema": {"type": "object", "properties": {"database": {"type": "string"}},
                         "required": ["database"], "additionalProperties": False},
    },
    {
        "name": "hr_describe_table",
        "description": "Columns of one HighRise table, given as schema.table (usually dbo.Name).",
        "input_schema": {"type": "object", "properties": {
            "database": {"type": "string"}, "table": {"type": "string"}},
            "required": ["database", "table"], "additionalProperties": False},
    },
    {
        "name": "hr_query",
        "description": (
            "Runs ONE read-only T-SQL SELECT (or WITH ... SELECT) in one HighRise database. T-SQL syntax: "
            "TOP n, not LIMIT; square brackets for odd names. 20 s limit, max_rows default 50 (max 200). "
            "The ERP's VM is small and shared with its users: aggregate in SQL, filter by date, avoid "
            "scanning whole large tables. Restricted columns (passwords, ID numbers, bank, pay, buyer "
            "names, personal phone/e-mail/address) are refused or blanked."),
        "input_schema": {"type": "object", "properties": {
            "database": {"type": "string"}, "sql": {"type": "string"},
            "max_rows": {"type": "integer", "description": "1-200, default 50"}},
            "required": ["database", "sql"], "additionalProperties": False},
    },
]

HR_HANDLERS = {
    "hr_search": lambda a: highrise.search(a["term"]),
    "hr_list_databases": lambda a: highrise.list_databases(),
    "hr_list_tables": lambda a: highrise.list_tables(a["database"]),
    "hr_describe_table": lambda a: highrise.describe(a["database"], a["table"]),
    "hr_query": lambda a: highrise.query(a["database"], a["sql"], a.get("max_rows")),
}


def data_tools():
    """Company-data tools that are configured: MySQL and/or HighRise."""
    return (DATA_TOOLS if db.enabled() else []) + (HR_TOOLS if highrise.enabled() else [])


DATA_HANDLERS = {
    "db_search": lambda a: db.search(a["term"]),
    "db_list_tables": lambda a: db.list_tables(a.get("schema")),
    "db_describe_table": lambda a: db.describe(a["table"]),
    "db_query": lambda a: db.query(a["sql"], a.get("max_rows")),
}


def _clip(text):
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + " ... [truncated]"


def run(name, args):
    """Returns (text_for_the_model, is_error)."""
    fn = HANDLERS.get(name)
    if name in DATA_HANDLERS:
        if not db.enabled():
            return "Company data is not configured", True
        fn = DATA_HANDLERS[name]
    elif name in HR_HANDLERS:
        if not highrise.enabled():
            return "HighRise ERP is not configured", True
        fn = HR_HANDLERS[name]
    if fn is None or (name == "server_faults" and not config.FAULTS_URL):
        return "Unknown tool: " + name, True
    if not isinstance(args, dict):
        return "Tool input must be an object", True
    t0 = time.time()
    try:
        result = fn(args)
        text = _clip(json.dumps(result, default=str, ensure_ascii=False))
        log.info("tool %s ok in %.1fs (%d chars)", name, time.time() - t0, len(text))
        return text, False
    except highrise.HighRiseError as e:
        log.info("tool %s failed: %s", name, e)
        return "HighRise error: {0}".format(e), True
    except db.QueryRefused as e:
        log.info("tool %s refused: %s", name, e)
        return "Refused: {0}".format(e), True
    except (prom.PromError, requests.RequestException, ValueError, KeyError) as e:
        log.warning("tool %s failed: %s", name, e)
        return "Tool failed: {0}: {1}".format(type(e).__name__, str(e)[:400]), True
    except Exception as e:  # noqa: BLE001 - MySQL errors (bad column, timeout) go back to Claude to fix
        if name in DATA_HANDLERS or name in HR_HANDLERS:
            log.info("tool %s failed: %s", name, e)
            return "Query failed: {0}: {1}".format(type(e).__name__, str(e)[:400]), True
        raise
