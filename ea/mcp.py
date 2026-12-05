"""Read-only Alcove data through alcove_mcp_server (the company MCP server).

Same approach as Tathagata's Executive Workspace assistant
(Executive_Workspace/mcp_client.py): the MCP server only trusts PEOPLE, so
the EA connects the way Claude Desktop does -- dynamic client registration,
authorization code + PKCE, refresh token -- as ONE mailbox (MCP_EMAIL), whose
role in the MCP server's policy.yaml decides what it may read. Every query is
audited on the MCP server under that mailbox.

Differences from the Workspace version:
  * one identity for the whole EA (not one per web user);
  * the connect link is one-time and only handed out to an owner on WhatsApp
    (!connect), so a stranger who finds /mcp/connect cannot start a sign-in;
  * token, registration and pending sign-ins live in the EA's own SQLite
    (/data), the tokens Fernet-encrypted with EA_SECRET_KEY;
  * MCP tools are offered to Claude with the prefix "alcove_".

The MCP server keeps OAuth state in memory: after it restarts, the refresh
token is dead. Calls then raise NotConnected, the tool tells Claude so, and
the owners get a WhatsApp nudge to send !connect.
"""
import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from urllib.parse import urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken

from . import config, store

log = logging.getLogger("ea.mcp")

PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 60
PREFIX = "alcove_"
SCOPE = "alcove:read"
CONNECT_TTL = 600          # one-time connect link / pending sign-in, seconds

_K_TOKEN = "mcp:token"     # {email, access, refresh, expires_at, connected_at} (access/refresh encrypted)
_K_REG = "mcp:client"      # {redirect_uri, client_id, client_secret}


class NotConnected(Exception):
    """No usable MCP token: an owner must send !connect and sign in again."""


class MCPError(Exception):
    pass


def enabled():
    return bool(config.MCP_EMAIL and config.EA_PUBLIC_URL and config.EA_SECRET_KEY)


# -- encryption -------------------------------------------------------------------

def _fernet():
    key = hashlib.sha256(("ea-mcp-token:" + config.EA_SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _enc(s):
    return _fernet().encrypt(s.encode()).decode() if s else None


def _dec(s):
    try:
        return _fernet().decrypt(s.encode()).decode() if s else None
    except InvalidToken:
        return None


# -- discovery / registration ---------------------------------------------------------

_meta = {}


def _resource():
    return config.MCP_BASE_URL + config.MCP_PATH


def server_metadata():
    if "m" not in _meta:
        r = requests.get(config.MCP_BASE_URL + "/.well-known/oauth-authorization-server", timeout=15)
        r.raise_for_status()
        _meta["m"] = r.json()
    return _meta["m"]


def redirect_uri():
    return config.EA_PUBLIC_URL + "/mcp/callback"


def _registration(force=False):
    """client_id/secret for the EA. The MCP server forgets registrations when it
    restarts, so a new sign-in always registers again (force=True)."""
    reg = store.get(_K_REG)
    if reg and not force and reg.get("redirect_uri") == redirect_uri():
        return reg
    r = requests.post(server_metadata()["registration_endpoint"], json={
        "client_name": "Alcove Ops EA (WhatsApp)",
        "redirect_uris": [redirect_uri()],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
        "scope": SCOPE,
    }, timeout=15)
    r.raise_for_status()
    body = r.json()
    reg = {"redirect_uri": redirect_uri(), "client_id": body["client_id"],
           "client_secret": body.get("client_secret") or ""}
    store.put(_K_REG, reg)
    return reg


# -- connect flow -------------------------------------------------------------------------

def new_connect_link():
    """One-time link an owner opens in a browser (valid 10 minutes)."""
    nonce = secrets.token_urlsafe(24)
    store.put("mcp:nonce:" + nonce, time.time() + CONNECT_TTL)
    return config.EA_PUBLIC_URL + "/mcp/connect?t=" + nonce


def begin_connect(nonce):
    """Consumes the one-time nonce; returns the MCP server's authorize URL."""
    exp = store.get("mcp:nonce:" + (nonce or ""))
    store.put("mcp:nonce:" + (nonce or ""), None)
    if not exp or exp < time.time():
        raise MCPError("This connect link has expired or was already used. Send !connect on WhatsApp for a new one.")
    reg = _registration(force=True)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    store.put("mcp:flow:" + state, {"verifier": verifier, "client_id": reg["client_id"],
                                     "exp": time.time() + CONNECT_TTL})
    return server_metadata()["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": reg["client_id"],
        "redirect_uri": redirect_uri(),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": SCOPE,
        "resource": _resource(),
    })


def finish_connect(state, code):
    """Exchanges the code, checks whoami == MCP_EMAIL, stores the token.
    Returns the confirmed email; raises MCPError with a readable reason."""
    flow = store.get("mcp:flow:" + (state or ""))
    store.put("mcp:flow:" + (state or ""), None)
    if not flow or flow["exp"] < time.time():
        raise MCPError("The sign-in expired. Send !connect on WhatsApp and try again.")
    reg = store.get(_K_REG)
    if not reg or reg["client_id"] != flow["client_id"]:
        raise MCPError("The sign-in expired. Send !connect on WhatsApp and try again.")
    r = requests.post(server_metadata()["token_endpoint"], data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(),
        "client_id": reg["client_id"], "client_secret": reg["client_secret"],
        "code_verifier": flow["verifier"], "resource": _resource(),
    }, timeout=20)
    if r.status_code != 200:
        raise MCPError("The Alcove data server refused the sign-in ({0}).".format(r.status_code))
    tok = r.json()
    who = _call_raw(tok["access_token"], "whoami", {})
    email = (who.get("email") if isinstance(who, dict) else "") or ""
    email = email.strip().lower()
    if email != config.MCP_EMAIL:
        _revoke(tok["access_token"], reg)
        raise MCPError("You signed in as {0}, but the EA may only connect as {1}.".format(
            email or "an unknown address", config.MCP_EMAIL))
    _save(email, tok)
    _tools_cache.clear()
    return email


def _save(email, tok, keep_refresh=None):
    store.put(_K_TOKEN, {
        "email": email,
        "access": _enc(tok["access_token"]),
        "refresh": _enc(tok.get("refresh_token") or keep_refresh),
        "expires_at": time.time() + float(tok.get("expires_in") or 3600) - 60,
        "connected_at": store.get(_K_TOKEN, {}).get("connected_at") if keep_refresh else time.time(),
    })


def _revoke(access, reg):
    try:
        requests.post(server_metadata()["revocation_endpoint"], data={
            "token": access, "client_id": reg["client_id"], "client_secret": reg["client_secret"]}, timeout=10)
    except Exception:  # noqa: BLE001
        pass


def disconnect():
    row, reg = store.get(_K_TOKEN), store.get(_K_REG)
    if row and reg and _dec(row.get("access")):
        _revoke(_dec(row["access"]), reg)
    store.put(_K_TOKEN, None)
    _tools_cache.clear()


def connection():
    """{email, connected_at} or None."""
    row = store.get(_K_TOKEN)
    return {"email": row["email"], "connected_at": row.get("connected_at")} if row else None


_refresh_lock = threading.Lock()


def _access_token():
    # One refresh at a time: refresh tokens may rotate, and two threads using
    # the same one would sign the EA out.
    with _refresh_lock:
        row = store.get(_K_TOKEN)
        if not row:
            raise NotConnected()
        if row["expires_at"] > time.time():
            tok = _dec(row["access"])
            if tok:
                return tok
        refresh, reg = _dec(row.get("refresh")), store.get(_K_REG)
        if not refresh or not reg:
            store.put(_K_TOKEN, None)
            raise NotConnected()
        r = requests.post(server_metadata()["token_endpoint"], data={
            "grant_type": "refresh_token", "refresh_token": refresh,
            "client_id": reg["client_id"], "client_secret": reg["client_secret"]}, timeout=20)
        if r.status_code != 200:
            # Refresh expired (14 days), mailbox removed from policy.yaml, or the
            # MCP server restarted and forgot it: a new sign-in is needed.
            log.warning("MCP refresh refused (%s): signed out", r.status_code)
            store.put(_K_TOKEN, None)
            raise NotConnected()
        tok = r.json()
        _save(row["email"], tok, keep_refresh=refresh)
        return tok["access_token"]


# -- MCP over streamable HTTP ---------------------------------------------------------------

def _parse(resp):
    """A JSON-RPC reply sent as JSON or as an SSE stream."""
    if "text/event-stream" in resp.headers.get("Content-Type", ""):
        last = None
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                msg = json.loads(line[5:].strip())
                if "result" in msg or "error" in msg:
                    last = msg
        if last is None:
            raise MCPError("Empty reply from the Alcove data server.")
        return last
    return resp.json()


class _Session:
    def __init__(self, token):
        self.token, self.sid, self.n = token, None, 0
        self.url = _resource()

    def _post(self, payload, notify=False):
        h = {"Authorization": "Bearer " + self.token, "Accept": "application/json, text/event-stream",
             "Content-Type": "application/json", "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        r = requests.post(self.url, json=payload, headers=h, timeout=TIMEOUT)
        if r.status_code == 401:
            raise NotConnected()
        if r.status_code >= 400 and not notify:
            raise MCPError("Alcove data server error {0}: {1}".format(r.status_code, r.text[:300]))
        if r.headers.get("Mcp-Session-Id"):
            self.sid = r.headers["Mcp-Session-Id"]
        return None if notify else _parse(r)

    def request(self, method, params=None):
        self.n += 1
        msg = self._post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        if "error" in msg:
            raise MCPError(msg["error"].get("message", "MCP error"))
        return msg["result"]

    def __enter__(self):
        self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                    "clientInfo": {"name": "alcove-ops-ea", "version": "1.0"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, notify=True)
        return self

    def __exit__(self, *exc):
        if self.sid:
            try:
                requests.delete(self.url, headers={"Authorization": "Bearer " + self.token,
                                                   "Mcp-Session-Id": self.sid}, timeout=5)
            except Exception:  # noqa: BLE001
                pass


def _payload(result):
    """structuredContent when present, else the text blocks (JSON-decoded if JSON)."""
    if result.get("structuredContent") is not None:
        out = result["structuredContent"]
    else:
        joined = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        try:
            out = json.loads(joined)
        except ValueError:
            out = joined
    if isinstance(out, dict) and set(out) == {"result"}:
        out = out["result"]
    if result.get("isError"):
        raise MCPError(out if isinstance(out, str) else json.dumps(out)[:500])
    return out


def _call_raw(token, name, args):
    with _Session(token) as s:
        return _payload(s.request("tools/call", {"name": name, "arguments": args}))


_tools_cache = {}
_NAME_OK = re.compile(r"[^a-zA-Z0-9_-]")


def claude_tools():
    """The MCP server's tools as Claude tool definitions (cached 10 min), sorted
    so the request prefix stays cacheable. [] when not enabled or not connected."""
    if not enabled():
        return []
    hit = _tools_cache.get("t")
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        with _Session(_access_token()) as s:
            raw = s.request("tools/list").get("tools", [])
    except NotConnected:
        return []
    except Exception as e:  # noqa: BLE001 - MCP down: still answer the ops questions
        log.warning("MCP tools/list failed: %s", e)
        return []
    out = []
    for t in sorted(raw, key=lambda t: t["name"]):
        schema = dict(t.get("inputSchema") or {"type": "object", "properties": {}})
        schema.pop("title", None)
        schema.pop("$schema", None)
        schema.setdefault("type", "object")
        out.append({
            "name": _NAME_OK.sub("_", PREFIX + t["name"])[:64],
            "description": ("[Alcove business data, read-only, via the company MCP server] "
                            + (t.get("description") or ""))[:4000],
            "input_schema": schema,
        })
    _tools_cache["t"] = (time.time() + 600, out)
    _tools_cache["names"] = {d["name"]: t["name"] for d, t in zip(out, sorted(raw, key=lambda t: t["name"]))}
    return out


def call(prefixed_name, args):
    """Runs one MCP tool. Raises NotConnected / MCPError."""
    name = (_tools_cache.get("names") or {}).get(prefixed_name) or prefixed_name[len(PREFIX):]
    return _call_raw(_access_token(), name, args)
