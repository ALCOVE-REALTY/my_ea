"""Read-only Prometheus queries (prod's Prometheus, which scrapes prod, the DB
server, its MySQL and standby2). Nothing here can change anything.

Job names come from deploy/prod/prometheus/prometheus.yml in alcove-backup.
"""
import math
import time

import requests

from . import config

SERVERS = {
    "prod": {"job": "onprem-app-node",
             "about": "on-premises production app server: every app container, EDP projects, WhatsApp gateway, Caddy"},
    "db": {"job": "aws-db-node",
           "about": "AWS DB server: MySQL for all apps, the front door every user request passes through, image builder"},
    "standby": {"job": "aws-standby-node",
                "about": "AWS standby app server (standby2): powered off most of the time; being down is normal "
                         "unless prod is unhealthy"},
}
MYSQL_JOB = "aws-db-mysql"

_session = requests.Session()


class PromError(Exception):
    pass


def _auth():
    if config.PROM_USER:
        return (config.PROM_USER, config.PROM_PASSWORD)
    return None


def _call(path, params):
    try:
        r = _session.get(config.PROM_URL + path, params=params, auth=_auth(), timeout=config.HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise PromError("Prometheus unreachable: {0}: {1}".format(type(e).__name__, str(e)[:200]))
    try:
        body = r.json()
    except ValueError:
        raise PromError("Prometheus HTTP {0}: {1}".format(r.status_code, r.text[:200]))
    if body.get("status") != "success":
        raise PromError("Prometheus error: {0}".format(body.get("error") or body))
    return body["data"]


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, 2) if abs(f) < 1e6 else round(f)


def instant(query):
    """[(labels, value)] for an instant query."""
    data = _call("/api/v1/query", {"query": query})
    if data.get("resultType") == "scalar":
        return [({}, _num(data["result"][1]))]
    return [(s.get("metric", {}), _num(s["value"][1])) for s in data.get("result", [])]


def one(query):
    rows = instant(query)
    return rows[0][1] if rows else None


def by_label(query, label):
    return {m.get(label, "?"): v for m, v in instant(query)}


def range_summary(query, minutes=60, step=None):
    """min/avg/max/first/last per series over the last `minutes`, plus a few points."""
    minutes = max(5, min(int(minutes), 7 * 24 * 60))
    end = time.time()
    step = step or max(15, int(minutes * 60 / 120))
    data = _call("/api/v1/query_range", {"query": query, "start": end - minutes * 60, "end": end, "step": step})
    out = []
    for s in data.get("result", [])[:12]:
        vals = [(float(t), _num(v)) for t, v in s.get("values", [])]
        nums = [v for _, v in vals if v is not None]
        if not nums:
            continue
        peak_t = max(vals, key=lambda tv: tv[1] if tv[1] is not None else -1e18)[0]
        pts = vals[:: max(1, len(vals) // 12)]
        out.append({
            "labels": s.get("metric", {}),
            "min": min(nums), "avg": _num(sum(nums) / len(nums)), "max": max(nums),
            "first": nums[0], "last": nums[-1],
            "peak_at_ist": time.strftime("%d-%b %H:%M", time.localtime(peak_t)),
            "samples_ist": [[time.strftime("%H:%M", time.localtime(t)), v] for t, v in pts],
        })
    return {"query": query, "minutes": minutes, "series": out}


# ---------------------------------------------------------------------------
#  Canned views
# ---------------------------------------------------------------------------

_FS = 'fstype!~"tmpfs|overlay|squashfs|nsfs|ramfs|devtmpfs|fuse.*|vfat",mountpoint!~"/boot.*|/snap.*|/var/lib/docker/.+"'
_NET = 'device!~"lo|docker.*|veth.*|br-.*|virbr.*|vboxnet.*"'


def server_status(name):
    s = SERVERS[name]
    j = 'job="{0}"'.format(s["job"])
    up = one("up{%s}" % j)
    res = {"server": name, "role": s["about"], "scrape_up": up}
    if up != 1:
        res["note"] = ("Prometheus cannot reach this server's metrics. It is powered off, or the network "
                       "(VPN) to it is down, or node_exporter stopped.")
        if name == "standby":
            res["note"] += " For the standby, powered off is the normal state."
        return res
    cores = one('count(node_cpu_seconds_total{%s,mode="idle"})' % j) or 1
    modes = by_label('sum by (mode) (rate(node_cpu_seconds_total{%s}[5m])) / %s * 100' % (j, cores), "mode")
    res.update({
        "cpu_cores": cores,
        "cpu_busy_pct_5m": _num(100 - (modes.get("idle") or 0)),
        "cpu_pct_by_mode_5m": {k: v for k, v in modes.items() if k in ("user", "system", "iowait", "steal", "softirq", "irq", "nice") and v is not None},
        "cpu_busy_pct_peak_1h": one('max_over_time((100 - avg(rate(node_cpu_seconds_total{%s,mode="idle"}[2m])) * 100)[1h:1m])' % j),
        "cpu_busy_pct_avg_same_time_yesterday": one('100 - avg(rate(node_cpu_seconds_total{%s,mode="idle"}[30m] offset 1d)) * 100' % j),
        "load_1_5_15": [one("node_load1{%s}" % j), one("node_load5{%s}" % j), one("node_load15{%s}" % j)],
        "procs_running": one("node_procs_running{%s}" % j),
        "procs_blocked_on_io": one("node_procs_blocked{%s}" % j),
        "context_switches_per_s": one("rate(node_context_switches_total{%s}[5m])" % j),
        "memory_total_gb": one("node_memory_MemTotal_bytes{%s} / 1e9" % j),
        "memory_available_pct": one("100 * node_memory_MemAvailable_bytes{%s} / node_memory_MemTotal_bytes{%s}" % (j, j)),
        "swap_used_gb": one("(node_memory_SwapTotal_bytes{%s} - node_memory_SwapFree_bytes{%s}) / 1e9" % (j, j)),
        "swap_in_out_pages_per_s": one("rate(node_vmstat_pswpin{%s}[5m]) + rate(node_vmstat_pswpout{%s}[5m])" % (j, j)),
        "pressure_pct_waiting": {
            "cpu": one("rate(node_pressure_cpu_waiting_seconds_total{%s}[5m]) * 100" % j),
            "io": one("rate(node_pressure_io_waiting_seconds_total{%s}[5m]) * 100" % j),
            "memory": one("rate(node_pressure_memory_waiting_seconds_total{%s}[5m]) * 100" % j),
        },
        "disk_used_pct_by_mount": by_label("100 * (1 - node_filesystem_avail_bytes{%s,%s} / node_filesystem_size_bytes{%s,%s})" % (j, _FS, j, _FS), "mountpoint"),
        "disk_free_gb_by_mount": by_label("node_filesystem_avail_bytes{%s,%s} / 1e9" % (j, _FS), "mountpoint"),
        "disk_busy_pct_by_device_5m": by_label('rate(node_disk_io_time_seconds_total{%s,device!~"loop.*|sr.*|ram.*"}[5m]) * 100' % j, "device"),
        "network_mbit_in_by_device": by_label("rate(node_network_receive_bytes_total{%s,%s}[5m]) * 8 / 1e6" % (j, _NET), "device"),
        "network_mbit_out_by_device": by_label("rate(node_network_transmit_bytes_total{%s,%s}[5m]) * 8 / 1e6" % (j, _NET), "device"),
        "uptime_hours": one("(time() - node_boot_time_seconds{%s}) / 3600" % j),
    })
    # Drop empty / unavailable figures so the model is not distracted by nulls.
    res["pressure_pct_waiting"] = {k: v for k, v in res["pressure_pct_waiting"].items() if v is not None}
    return {k: v for k, v in res.items() if v not in (None, {}, [])}


def mysql_status():
    j = 'job="{0}"'.format(MYSQL_JOB)
    up = one("up{%s}" % j)
    res = {"scrape_up": up, "mysql_up": one("mysql_up{%s}" % j)}
    if up != 1:
        res["note"] = "The MySQL exporter on the DB server is not answering Prometheus."
        return res
    res.update({
        "threads_connected": one("mysql_global_status_threads_connected{%s}" % j),
        "max_connections": one("mysql_global_variables_max_connections{%s}" % j),
        "threads_running": one("mysql_global_status_threads_running{%s}" % j),
        "threads_running_peak_1h": one("max_over_time(mysql_global_status_threads_running{%s}[1h])" % j),
        "queries_per_s": one("rate(mysql_global_status_questions{%s}[5m])" % j),
        "slow_queries_per_min": one("rate(mysql_global_status_slow_queries{%s}[5m]) * 60" % j),
        "row_lock_waits_per_min": one("rate(mysql_global_status_innodb_row_lock_waits{%s}[5m]) * 60" % j),
        "row_lock_time_avg_ms": one("mysql_global_status_innodb_row_lock_time_avg{%s}" % j),
        "aborted_connects_per_min": one("rate(mysql_global_status_aborted_connects{%s}[5m]) * 60" % j),
        "connection_errors_max_conn_per_min": one('rate(mysql_global_status_connection_errors_total{%s,error="max_connections"}[5m]) * 60' % j),
        "buffer_pool_hit_pct": one("100 * (1 - rate(mysql_global_status_innodb_buffer_pool_reads{%s}[5m]) / "
                                   "rate(mysql_global_status_innodb_buffer_pool_read_requests{%s}[5m]))" % (j, j)),
        "uptime_hours": one("mysql_global_status_uptime{%s} / 3600" % j),
    })
    return {k: v for k, v in res.items() if v is not None}


def targets_overview():
    """Every scrape target and whether it is up, so 'is X down' has a direct answer."""
    return [{"job": m.get("job"), "instance": m.get("instance"), "server": m.get("server"), "up": v}
            for m, v in instant("up")]
