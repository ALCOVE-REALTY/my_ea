"""All settings, from environment variables only.

The EA has its OWN env (uploaded in the Employee Deploy Platform's env form for
this project). It does not read master.env.enc and SOPS is not involved. For
local runs, a file named `ea.env` beside app.py is loaded if present (values
already in the environment win).
"""
import os

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_local_env_file():
    path = os.environ.get("EA_ENV_FILE") or os.path.join(_HERE, "ea.env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            os.environ.setdefault(key, value)


_load_local_env_file()


def _get(name, default=""):
    return os.environ.get(name, default).strip()


def _bool(name, default=False):
    v = _get(name, "1" if default else "0").lower()
    return v in ("1", "true", "yes", "on")


def _int(name, default):
    try:
        return int(_get(name, str(default)))
    except ValueError:
        return default


def _phones(name):
    out = []
    for p in _get(name).split(","):
        p = p.strip()
        if p == "*":
            out.append("*")
            continue
        digits = "".join(ch for ch in p if ch.isdigit())
        if digits:
            out.append(digits)
    return out


# --- Claude -------------------------------------------------------------------
ANTHROPIC_API_KEY = _get("ANTHROPIC_API_KEY")          # read by the SDK from the env too
EA_MODEL = _get("EA_MODEL", "claude-opus-5-5")
EA_EFFORT = _get("EA_EFFORT", "medium")                # low | medium | high
EA_FALLBACKS = _bool("EA_FALLBACKS", True)             # server-side refusal fallback
EA_MAX_TOOL_ROUNDS = _int("EA_MAX_TOOL_ROUNDS", 16)       # broad data questions take several SQL rounds
EA_HISTORY_TURNS = _int("EA_HISTORY_TURNS", 6)         # past Q/A pairs kept per chat
EA_HISTORY_MINUTES = _int("EA_HISTORY_MINUTES", 30)    # older turns are forgotten

# --- WhatsApp gateway ------------------------------------------------------------
WA_BASE_URL = _get("WA_BASE_URL", "https://togetherwecan.alcoverealty.in/whatsapp").rstrip("/")
WA_API_KEY = _get("WA_API_KEY")                        # wag_... from the gateway portal
EA_NUMBER_ID = _get("EA_NUMBER_ID")                    # the linked number the EA answers on
WA_WEBHOOK_SECRET = _get("WA_WEBHOOK_SECRET")          # shown once when the webhook is created
EA_INTAKE = _get("EA_INTAKE", "webhook").lower()       # webhook | poll
EA_POLL_SECONDS = _int("EA_POLL_SECONDS", 4)

# --- Who may talk to it ----------------------------------------------------------
EA_OWNER_NUMBERS = _phones("EA_OWNER_NUMBERS")         # can send !pause / !resume / !status
EA_ALLOWED_NUMBERS = _phones("EA_ALLOWED_NUMBERS")     # "*" = anyone; empty = owners only
# Read-only MySQL login (alcove_mcp_ro): company-data questions and the official-number
# list. EA_ALLOW_OFFICIAL=1 also lets every active employee's official mobile ask
# (employee_master.Mobile_Official, STATUS <> 'INACTIVE').
EA_ALLOW_OFFICIAL = _bool("EA_ALLOW_OFFICIAL", False)
EA_DB_HOST = _get("EA_DB_HOST", "10.10.0.1")
EA_DB_PORT = _int("EA_DB_PORT", 3306)
EA_DB_USER = _get("EA_DB_USER")
EA_DB_PASSWORD = _get("EA_DB_PASSWORD")
EA_GROUPS = _bool("EA_GROUPS", False)                  # answer in groups (only when addressed)
EA_GROUP_TRIGGER = _get("EA_GROUP_TRIGGER", "ea").lower()
EA_OFF_TOPIC = _get("EA_OFF_TOPIC", "silent").lower()  # silent | reply
EA_RATE_PER_HOUR = _int("EA_RATE_PER_HOUR", 20)        # questions per sender per hour
# First line of every reply to someone who is not an owner, so nobody mistakes
# the EA for the person whose WhatsApp it runs on. Empty = no label.
EA_SIGNATURE = os.environ.get("EA_SIGNATURE", "🤖 *Swattik's AI EA* (automated reply)").strip()

# --- Monitoring sources ------------------------------------------------------------
PROM_URL = _get("PROM_URL", "http://10.10.0.2:9090").rstrip("/")
PROM_USER = _get("PROM_USER")
PROM_PASSWORD = _get("PROM_PASSWORD")
# Optional: prod's alcove-faults JSON (crash loops, failed units). Today only the
# DB server may read /_alcove/faults; leave empty until that is widened.
FAULTS_URL = _get("FAULTS_URL")
PROBE_URLS = [u.strip() for u in _get(
    "PROBE_URLS",
    "Intranet|https://togetherwecan.alcoverealty.in/,"
    "WhatsApp gateway|https://togetherwecan.alcoverealty.in/whatsapp/healthz,"
    "Employee Deploy Platform|https://employees.alcoverealty.in/login",
).split(",") if u.strip()]
HTTP_TIMEOUT = _int("EA_HTTP_TIMEOUT", 15)

# --- Company data (read-only MySQL, the alcove_mcp_ro login; EA_DB_* above) ---------
# Who gets answers from company data: owners (default) | allowed (everyone the EA answers)
EA_DATA_FOR = _get("EA_DATA_FOR", "owners").lower()
# HighRise ERP (SQL Server on the SQL VM) with its read-only login alcove_mcp_ro.
# Optional: unset HR_DB_HOST = no ERP tools. Offered to the same people as EA_DATA_FOR.
HR_DB_HOST = _get("HR_DB_HOST")
HR_DB_PORT = _int("HR_DB_PORT", 1433)
HR_DB_USER = _get("HR_DB_USER")
HR_DB_PASSWORD = _get("HR_DB_PASSWORD")

# --- Storage -----------------------------------------------------------------------
DATA_DIR = _get("DATA_DIR") or os.path.join(_HERE, "state")
DB_PATH = os.path.join(DATA_DIR, "ea.sqlite3")

LOG_LEVEL = _get("EA_LOG_LEVEL", "INFO")


def problems():
    """Settings that stop the EA from working, as human-readable lines."""
    out = []
    if not ANTHROPIC_API_KEY:
        out.append("ANTHROPIC_API_KEY is not set")
    if not WA_API_KEY:
        out.append("WA_API_KEY is not set")
    if not EA_NUMBER_ID:
        out.append("EA_NUMBER_ID is not set")
    if EA_INTAKE == "webhook" and not WA_WEBHOOK_SECRET:
        out.append("WA_WEBHOOK_SECRET is not set (needed for EA_INTAKE=webhook)")
    if EA_INTAKE not in ("webhook", "poll"):
        out.append("EA_INTAKE must be webhook or poll")
    if not EA_OWNER_NUMBERS:
        out.append("EA_OWNER_NUMBERS is empty: nobody can pause the EA")
    if EA_ALLOW_OFFICIAL and not EA_DB_USER:
        out.append("EA_ALLOW_OFFICIAL=1 but EA_DB_USER is not set: official numbers are not allowed")
    if EA_DATA_FOR not in ("owners", "allowed"):
        out.append("EA_DATA_FOR must be owners or allowed")
    return out
