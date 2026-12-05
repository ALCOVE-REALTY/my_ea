"""Who counts as "an Alcove official number": the live employee master.

alcovedb_2024.employee_master.Mobile_Official of every employee whose STATUS is
not INACTIVE -- the same rule the sign-in code uses (sms_otp). Read every 15
minutes with a SELECT-only MySQL login that sees just those two columns, so
joiners are allowed and leavers dropped without touching the EA.

If MySQL cannot be reached, the last good list is kept (it is also saved in
the EA's SQLite, so a restart during a DB outage does not lock everyone out).
"""
import logging
import re
import threading
import time
from decimal import Decimal

from . import config, store

log = logging.getLogger("ea.staff")

REFRESH_SECONDS = 900
_K = "staff:official"          # {"at": epoch, "numbers": [...]}
_lock = threading.Lock()
_cache = {"at": 0.0, "numbers": frozenset(), "tried": 0.0}
STATUS = {}                    # for /healthz: count, refreshed_at, error (type only)


def enabled():
    return bool(config.EA_ALLOW_OFFICIAL and config.EA_DB_USER)


# -- number clean-up: same as New Intrasite V2/sms_otp.py mobile() ----------------

def _one(d):
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    elif len(d) == 11 and d.startswith("0"):
        d = d[1:]
    return "91" + d if (len(d) == 10 and d[0] in "6789") else None


def normalise(raw):
    """An employee_master number field -> '91XXXXXXXXXX' or None. Handles two
    numbers in one field and Excel-mangled values (9.06E9, 9064462417.0)."""
    if raw is None:
        return None
    if isinstance(raw, (float, Decimal)):
        raw = int(raw) if raw == int(raw) else raw
    s = str(raw).strip()
    if re.fullmatch(r"\d+(\.\d+)?[eE]\+?\d+", s):
        try:
            s = str(int(float(s)))
        except ValueError:
            pass
    s = re.sub(r"(?<=\d)\.0+$", "", s)

    def digits(v):
        return re.sub(r"\D", "", v)

    m = _one(digits(s))
    if m:
        return m
    for part in re.split(r"[/,;|&]|\s+(?=\+?\d{10,})", s):
        m = _one(digits(part))
        if m:
            return m
    d = digits(s)
    if len(d) > 12 and len(d) % 10 == 0:
        for i in range(0, len(d), 10):
            m = _one(d[i:i + 10])
            if m:
                return m
    return None


def all_numbers(raw):
    """Every valid mobile in a field (a field can hold two)."""
    out = set()
    if raw is None:
        return out
    first = normalise(raw)
    if first:
        out.add(first)
    for part in re.split(r"[/,;|&\s]+", str(raw)):
        m = normalise(part)
        if m:
            out.add(m)
    return out


# -- loading -------------------------------------------------------------------------

def _fetch():
    import pymysql
    conn = pymysql.connect(host=config.EA_DB_HOST, port=config.EA_DB_PORT, user=config.EA_DB_USER,
                           password=config.EA_DB_PASSWORD, connect_timeout=8, read_timeout=20,
                           charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT Mobile_Official FROM alcovedb_2024.employee_master "
                        "WHERE STATUS <> 'INACTIVE' AND Mobile_Official IS NOT NULL")
            nums = set()
            for (raw,) in cur.fetchall():
                nums |= all_numbers(raw)
            return nums
    finally:
        conn.close()


def _refresh():
    try:
        nums = _fetch()
    except Exception as e:  # noqa: BLE001 - keep the last good list
        log.warning("official numbers: refresh failed: %s", e)
        STATUS.update(error=type(e).__name__, error_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        return
    if not nums:
        log.warning("official numbers: query returned none; keeping the previous list")
        STATUS.update(error="empty result", error_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        return
    _cache.update(at=time.time(), numbers=frozenset(nums))
    store.put(_K, {"at": _cache["at"], "numbers": sorted(nums)})
    STATUS.update(count=len(nums), refreshed_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), error=None)
    log.info("official numbers: %d loaded", len(nums))


def numbers():
    """The current set (refreshing when stale; at most one try a minute while MySQL is down)."""
    if not enabled():
        return frozenset()
    with _lock:
        if not _cache["numbers"]:
            saved = store.get(_K)
            if saved:
                _cache.update(at=saved["at"], numbers=frozenset(saved["numbers"]))
                STATUS.setdefault("count", len(saved["numbers"]))
        now = time.time()
        if now - _cache["at"] > REFRESH_SECONDS and now - _cache["tried"] > 60:
            _cache["tried"] = now
            _refresh()
        return _cache["numbers"]


def is_official(phone):
    return bool(phone) and phone in numbers()
