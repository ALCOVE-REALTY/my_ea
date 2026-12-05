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
EA_MAX_TOOL_ROUNDS = _int("EA_MAX_TOOL_ROUNDS", 12)       # data questions take a few SQL rounds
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
# Also allow every active employee's official mobile (employee_master.Mobile_Official,
# STATUS <> 'INACTIVE'), read live with a SELECT-only MySQL login (EA_DB_*).
EA_ALLOW_OFFICIAL = _bool("EA_ALLOW_OFFICIAL", False)
EA_DB_HOST = _get("EA_DB_HOST", "10.10.0.1")
EA_DB_PORT = _int("EA_DB_PORT", 3306)
EA_DB_USER = _get("EA_DB_USER")
EA_DB_PASSWORD = _get("EA_DB_PASSWORD")
EA_GROUPS = _bool("EA_GROUPS", False)                  # answer in groups (only when addressed)
EA_GROUP_TRIGGER = _get("EA_GROUP_TRIGGER", "ea").lower()
EA_OFF_TOPIC = _get("EA_OFF_TOPIC", "silent").lower()  # silent | reply
EA_RATE_PER_HOUR = _int("EA_RATE_PER_HOUR", 20)        # questions per sender per hour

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

# --- Alcove data through the company MCP server (optional) --------------------------
# Same sign-in as the Executive Workspace assistant: OAuth as ONE mailbox, whose
# role in alcove_mcp_server/policy.yaml decides what can be read. Enabled when
# MCP_EMAIL, EA_PUBLIC_URL and EA_SECRET_KEY are all set.
MCP_BASE_URL = _get("MCP_BASE_URL", "https://togetherwecan.alcoverealty.in").rstrip("/")
MCP_PATH = _get("MCP_PATH", "/mcp")
MCP_EMAIL = _get("MCP_EMAIL").lower()                  # the mailbox the EA signs in as
EA_PUBLIC_URL = _get("EA_PUBLIC_URL").rstrip("/")      # https://employees.alcoverealty.in/p/<slug>
EA_SECRET_KEY = _get("EA_SECRET_KEY")                  # encrypts the stored MCP token
# Who may get answers from Alcove data: owners (default) | allowed (everyone the EA answers)
EA_MCP_FOR = _get("EA_MCP_FOR", "owners").lower()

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
    if MCP_EMAIL and not (EA_PUBLIC_URL and EA_SECRET_KEY):
        out.append("MCP_EMAIL is set but EA_PUBLIC_URL / EA_SECRET_KEY are not: Alcove data is off")
    if EA_ALLOW_OFFICIAL and not EA_DB_USER:
        out.append("EA_ALLOW_OFFICIAL=1 but EA_DB_USER is not set: official numbers are not allowed")
    if EA_MCP_FOR not in ("owners", "allowed"):
        out.append("EA_MCP_FOR must be owners or allowed")
    return out
