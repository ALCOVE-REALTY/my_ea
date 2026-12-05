import datetime
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_tmp = tempfile.mkdtemp()
os.environ.update({
    "EA_ENV_FILE": os.path.join(_tmp, "none.env"), "DATA_DIR": _tmp, "ANTHROPIC_API_KEY": "x",
    "WA_API_KEY": "wag_test", "EA_NUMBER_ID": "num-1", "WA_WEBHOOK_SECRET": "s3cret",
    "EA_OWNER_NUMBERS": "919800000001", "EA_ALLOWED_NUMBERS": "919800000002",
    "EA_GROUPS": "1", "EA_RATE_PER_HOUR": "3",
    "MCP_EMAIL": "ops-ea@alcoverealty.in", "EA_PUBLIC_URL": "https://employees.example/p/ea",
    "EA_SECRET_KEY": "k" * 32, "MCP_BASE_URL": "https://mcp.example",
})

from ea import agent, config, gateway, handler, mcp, prom, staff, store, tools  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "ea.sqlite3"))
    store.init()


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(gateway, "send_text",
                        lambda to, text, key, reply_to_wa_key=None: out.append((to, text, key)))
    return out


@pytest.fixture
def fake_agent(monkeypatch):
    calls = []

    def answer(q, history=None, sender_name=None, use_data=False):
        calls.append((q, history, use_data))
        silent = "lunch" in q
        return {"text": "" if silent else "All good: " + q, "silent": silent, "tools": ["probe_websites"],
                "rounds": 2, "error": None}
    monkeypatch.setattr(agent, "answer", answer)
    return calls


def _now_iso(delta=0):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=delta)).isoformat()


def ev(text, phone="919800000002", group=False, **msg):
    m = {"waKey": "false_x_" + str(time.time_ns()), "numberId": "num-1", "fromMe": False, "type": "text",
         "text": text, "waTimestamp": _now_iso(), "isHistorySync": False, "isRedelivery": False,
         "chat": {"contactId": "grp1" if group else "c-" + phone, "kind": "group" if group else "user",
                  "phone": None if group else phone},
         "sender": {"contactId": "c-" + phone, "phone": phone, "displayName": "Tester"}}
    m.update(msg)
    return {"event": "message.received", "eventId": "num-1:1", "data": {"message": m}}


# --- signature ---------------------------------------------------------------

def _sign(body, secret="s3cret", t=None):
    t = str(int(t or time.time()))
    return "t={0},v1={1}".format(t, hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest())


def test_signature_ok_and_bad():
    body = b'{"a":1}'
    assert gateway.verify_signature(body, _sign(body))
    assert not gateway.verify_signature(body, _sign(body, secret="other"))
    assert not gateway.verify_signature(body + b" ", _sign(body))
    assert not gateway.verify_signature(body, _sign(body, t=time.time() - 1000))
    assert not gateway.verify_signature(body, "garbage")
    assert not gateway.verify_signature(body, "")


# --- handler filters ------------------------------------------------------------

def test_allowed_sender_gets_answer(sent, fake_agent):
    handler.handle_event(ev("is the server slow?"))
    assert len(sent) == 1 and sent[0][1] == "All good: is the server slow?"
    assert sent[0][2].startswith("ea-reply-")


def test_unknown_sender_ignored(sent, fake_agent):
    handler.handle_event(ev("is the server slow?", phone="919999999999"))
    assert sent == [] and fake_agent == []


def test_own_history_redelivery_and_old_ignored(sent, fake_agent):
    handler.handle_event(ev("x", fromMe=True))
    handler.handle_event(ev("x", isHistorySync=True))
    handler.handle_event(ev("x", isRedelivery=True))
    handler.handle_event(ev("x", waTimestamp=_now_iso(-3600)))
    handler.handle_event(ev("x", numberId="other-number"))
    assert sent == [] and fake_agent == []


def test_off_topic_stays_silent(sent, fake_agent):
    handler.handle_event(ev("lunch at 2?"))
    assert len(fake_agent) == 1 and sent == []


def test_group_needs_trigger(sent, fake_agent):
    handler.handle_event(ev("is whatsapp working", group=True))
    assert sent == []
    handler.handle_event(ev("@EA, is whatsapp working", group=True))
    assert len(sent) == 1 and fake_agent[-1][0] == "is whatsapp working"
    assert sent[0][0] == "grp1"


def test_strip_trigger():
    assert handler._strip_trigger("ea is it down") == "is it down"
    assert handler._strip_trigger("EA: is it down") == "is it down"
    assert handler._strip_trigger("each server") is None
    assert handler._strip_trigger("hello ea") is None


def test_owner_pause_resume(sent, fake_agent):
    handler.handle_event(ev("!pause", phone="919800000001"))
    assert "paused" in sent[-1][1].lower()
    handler.handle_event(ev("is it down?"))
    assert fake_agent == []
    handler.handle_event(ev("!resume", phone="919800000001"))
    handler.handle_event(ev("is it down?"))
    assert len(fake_agent) == 1


def test_non_owner_cannot_pause(sent, fake_agent):
    handler.handle_event(ev("!pause"))
    assert store.get("paused", False) is False


def test_rate_limit(sent, fake_agent):
    for _ in range(3):
        handler.handle_event(ev("status?"))
    handler.handle_event(ev("status?"))
    assert len(fake_agent) == 3 and "a lot" in sent[-1][1]


def test_history_passed_back(sent, fake_agent):
    handler.handle_event(ev("is it slow?"))
    handler.handle_event(ev("since when?"))
    hist = fake_agent[-1][1]
    assert [h["role"] for h in hist] == ["user", "assistant"] and hist[0]["content"] == "is it slow?"


def test_agent_error_notifies_owner_not_asker(sent, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("api down")
    monkeypatch.setattr(agent, "answer", boom)
    handler.handle_event(ev("is it slow?"))
    assert [s[0] for s in sent] == ["919800000001"]


# --- store ------------------------------------------------------------------------

def test_claim_event_once():
    assert store.claim_event("n:1") and not store.claim_event("n:1")


# --- webhook route --------------------------------------------------------------------

def test_webhook_route(monkeypatch):
    import app as app_mod
    queued = []
    monkeypatch.setattr(app_mod.worker, "enqueue", lambda e: queued.append(e) or True)
    c = app_mod.app.test_client()
    body = json.dumps(ev("is it up?")).encode()
    h = {"X-Wa-Signature": _sign(body), "X-Wa-Event-Id": "num-1:77", "Content-Type": "application/json"}
    assert c.post("/webhook", data=body, headers=h).status_code == 200
    r = c.post("/webhook", data=body, headers=h)
    assert r.get_json().get("duplicate") and len(queued) == 1
    assert c.post("/webhook", data=body, headers={**h, "X-Wa-Signature": "t=1,v1=00"}).status_code == 401
    assert c.get("/healthz").get_json()["ok"]


# --- agent loop with a fake Claude ------------------------------------------------------

def _resp(stop, blocks):
    return SimpleNamespace(stop_reason=stop, content=blocks)


def test_agent_tool_loop(monkeypatch):
    replies = [
        _resp("tool_use", [SimpleNamespace(type="tool_use", id="t1", name="probe_websites", input={})]),
        _resp("end_turn", [SimpleNamespace(type="text", text="Yes, all sites are up.")]),
    ]
    seen = []

    def create(messages, tool_defs=None, data=False):
        seen.append([dict(m) for m in messages])
        return replies.pop(0)
    monkeypatch.setattr(agent, "_create", create)
    monkeypatch.setattr(tools, "run", lambda name, args: ('{"results": []}', False))
    res = agent.answer("are sites up?")
    assert res["text"] == "Yes, all sites are up." and res["tools"] == ["probe_websites"]
    assert seen[1][-1]["content"][0]["tool_use_id"] == "t1"


def test_agent_silent_and_refusal(monkeypatch):
    monkeypatch.setattr(agent, "_create", lambda m, *a: _resp("end_turn", [SimpleNamespace(type="text", text=agent.SILENT)]))
    assert agent.answer("hi")["silent"]
    monkeypatch.setattr(agent, "_create", lambda m, *a: _resp("refusal", []))
    r = agent.answer("x")
    assert r["error"] == "refusal" and r["text"]


# --- tools / prom ---------------------------------------------------------------------

def test_unknown_tool_and_faults_disabled():
    assert tools.run("rm_rf", {})[1]
    assert tools.run("server_faults", {})[1]


def test_server_status_down_server(monkeypatch):
    monkeypatch.setattr(prom, "_call", lambda path, params: {"resultType": "vector", "result": []})
    r = prom.server_status("standby")
    assert r["scrape_up"] is None and "normal" in r["note"]


def test_prom_error_is_tool_error(monkeypatch):
    def fail(path, params):
        raise prom.PromError("Prometheus unreachable: ConnectTimeout")
    monkeypatch.setattr(prom, "_call", fail)
    text, err = tools.run("mysql_status", {})
    assert err and "unreachable" in text


# --- Alcove data (MCP) ------------------------------------------------------------------

@pytest.fixture
def fake_mcp_server(monkeypatch):
    """Stands in for alcove_mcp_server's OAuth + streamable HTTP endpoints."""
    state = {"who": "ops-ea@alcoverealty.in", "calls": [], "refresh_ok": True}
    meta = {"registration_endpoint": "https://mcp.example/register", "authorization_endpoint":
            "https://mcp.example/authorize", "token_endpoint": "https://mcp.example/token",
            "revocation_endpoint": "https://mcp.example/revoke"}

    class R:
        def __init__(self, body, status=200, headers=None):
            self.body, self.status_code, self.headers = body, status, headers or {"Content-Type": "application/json"}
            self.text = json.dumps(body)

        def json(self):
            return self.body

        def raise_for_status(self):
            assert self.status_code < 400

    def get(url, **k):
        return R(meta)

    def post(url, json=None, data=None, headers=None, **k):
        if url.endswith("/register"):
            return R({"client_id": "cid", "client_secret": "csec"})
        if url.endswith("/token"):
            if data["grant_type"] == "refresh_token" and not state["refresh_ok"]:
                return R({"error": "invalid_grant"}, 400)
            return R({"access_token": "at-" + data["grant_type"], "refresh_token": "rt", "expires_in": 3600})
        if url.endswith("/revoke"):
            return R({})
        method = json["method"]
        if method == "initialize":
            return R({"jsonrpc": "2.0", "id": json["id"], "result": {}}, headers={
                "Content-Type": "application/json", "Mcp-Session-Id": "sid"})
        if method.startswith("notifications/"):
            return R({}, 202)
        if method == "tools/list":
            return R({"jsonrpc": "2.0", "id": json["id"], "result": {"tools": [
                {"name": "run_query", "description": "SELECT only", "inputSchema": {
                    "type": "object", "title": "x", "properties": {"sql": {"type": "string"}}}},
                {"name": "whoami", "description": "who", "inputSchema": {"type": "object", "properties": {}}}]}})
        if method == "tools/call":
            p = json["params"]
            state["calls"].append((p["name"], p["arguments"], headers["Authorization"]))
            out = {"email": state["who"]} if p["name"] == "whoami" else {"rows": [[42]]}
            sse = "event: message\ndata: " + __import__("json").dumps(
                {"jsonrpc": "2.0", "id": json["id"], "result": {"structuredContent": out}}) + "\n\n"
            r = R(None, headers={"Content-Type": "text/event-stream"})
            r.text = sse
            return r
        raise AssertionError(url)

    monkeypatch.setattr(mcp.requests, "get", get)
    monkeypatch.setattr(mcp.requests, "post", post)
    monkeypatch.setattr(mcp.requests, "delete", lambda *a, **k: R({}))
    mcp._meta.clear()
    mcp._tools_cache.clear()
    return state


def _connect():
    link = mcp.new_connect_link()
    nonce = link.split("t=")[1]
    url = mcp.begin_connect(nonce)
    st = url.split("state=")[1].split("&")[0]
    return nonce, mcp.finish_connect(st, "code1")


def test_mcp_connect_and_tools(fake_mcp_server):
    nonce, email = _connect()
    assert email == "ops-ea@alcoverealty.in" and mcp.connection()["email"] == email
    with pytest.raises(mcp.MCPError):            # one-time link
        mcp.begin_connect(nonce)
    defs = mcp.claude_tools()
    assert [d["name"] for d in defs] == ["alcove_run_query", "alcove_whoami"]
    assert "title" not in defs[0]["input_schema"]
    text, err = tools.run("alcove_run_query", {"sql": "SELECT 42"})
    assert not err and "42" in text
    assert fake_mcp_server["calls"][-1][:2] == ("run_query", {"sql": "SELECT 42"})
    # token at rest is encrypted
    assert "at-authorization_code" not in json.dumps(store.get("mcp:token"))


def test_mcp_wrong_mailbox_refused(fake_mcp_server):
    fake_mcp_server["who"] = "someone.else@alcoverealty.in"
    with pytest.raises(mcp.MCPError):
        _connect()
    assert mcp.connection() is None


def test_mcp_signed_out_tells_claude_and_owner(fake_mcp_server, sent):
    _connect()
    tok = store.get("mcp:token")
    tok["expires_at"] = 0
    store.put("mcp:token", tok)
    fake_mcp_server["refresh_ok"] = False
    text, err = tools.run("alcove_run_query", {"sql": "SELECT 1"})
    assert err and "lapsed" in text and mcp.connection() is None
    assert [s[0] for s in sent] == ["919800000001"] and "!connect" in sent[0][1]


def test_mcp_only_for_owners_by_default(sent, fake_agent):
    handler.handle_event(ev("open FMS tasks?"))
    handler.handle_event(ev("open FMS tasks?", phone="919800000001"))
    assert [c[2] for c in fake_agent] == [False, True]


def test_connect_command_and_routes(fake_mcp_server, sent):
    handler.handle_event(ev("!connect", phone="919800000001"))
    link = sent[-1][1].split("\n")[-1]
    assert link.startswith("https://employees.example/p/ea/mcp/connect?t=")
    import app as app_mod
    c = app_mod.app.test_client()
    r = c.get("/mcp/connect?t=" + link.split("t=")[1])
    assert r.status_code == 302 and r.headers["Location"].startswith("https://mcp.example/authorize")
    st = r.headers["Location"].split("state=")[1].split("&")[0]
    assert c.get("/mcp/connect?t=" + link.split("t=")[1]).status_code == 400   # used up
    r = c.get("/mcp/callback?state={0}&code=abc".format(st))
    assert r.status_code == 200 and b"Connected" in r.data
    assert c.get("/mcp/callback?state={0}&code=abc".format(st)).status_code == 400  # replay


def test_agent_offers_data_tools_only_when_asked(monkeypatch):
    monkeypatch.setattr(mcp, "claude_tools", lambda: [{"name": "alcove_run_query", "description": "d",
                                                       "input_schema": {"type": "object"}}])
    seen = []
    monkeypatch.setattr(agent, "_create", lambda m, defs, data: seen.append((len(defs), data)) or
                        _resp("end_turn", [SimpleNamespace(type="text", text="ok")]))
    agent.answer("q")
    agent.answer("q", use_data=True)
    n = len(tools.TOOLS)
    assert seen == [(n, False), (n + 1, True)]
    assert "alcove_" in agent.system_prompt(True) and "alcove_" not in agent.system_prompt(False)


def test_self_chat_owner_commands_and_no_echo_loop(sent, fake_agent):
    me = "919800000001"
    selfmsg = dict(fromMe=True, chat={"contactId": "c-" + me, "kind": "user", "phone": me},
                   sender={"contactId": "c-" + me, "phone": me, "displayName": "Me"})
    handler.handle_event(ev("!status", phone=me, **selfmsg))
    assert sent and sent[-1][0] == "c-" + me and "EA is" in sent[-1][1]
    handler.handle_event(ev("is the server slow?", phone=me, **selfmsg))
    assert fake_agent[-1][0] == "is the server slow?" and fake_agent[-1][2] is True   # owner -> data tools
    n_sent, n_asked = len(sent), len(fake_agent)
    handler.handle_event(ev(sent[-1][1], phone=me, **selfmsg))       # our reply echoed back
    assert len(sent) == n_sent and len(fake_agent) == n_asked
    # fromMe in someone else's chat (the owner replying to a colleague) is never answered
    handler.handle_event(ev("is it slow?", phone=me, fromMe=True,
                            chat={"contactId": "c-x", "kind": "user", "phone": "919800000002"}))
    assert len(fake_agent) == n_asked


def test_normalise_official_numbers():
    assert staff.normalise("98318 56505") == "919831856505"
    assert staff.normalise(9831856505.0) == "919831856505"
    assert staff.normalise("9.831856505E9") == "919831856505"
    assert staff.normalise("+91-98318-56505") == "919831856505"
    assert staff.normalise("033 2222 3333") is None
    assert staff.all_numbers("9064462417 / 9598587481") == {"919064462417", "919598587481"}


def test_official_numbers_allowed(monkeypatch, sent, fake_agent):
    monkeypatch.setattr(config, "EA_ALLOW_OFFICIAL", True)
    monkeypatch.setattr(config, "EA_DB_USER", "ops_ea")
    staff._cache.update(at=0.0, numbers=frozenset(), tried=0.0)
    monkeypatch.setattr(staff, "_fetch", lambda: {"919777000001"})
    handler.handle_event(ev("is the server slow?", phone="919777000001"))
    handler.handle_event(ev("is the server slow?", phone="919777000009"))
    assert len(fake_agent) == 1 and fake_agent[0][2] is False      # staff: no company data
    # MySQL down later: the last good list is kept
    def down():
        raise OSError("db down")
    monkeypatch.setattr(staff, "_fetch", down)
    staff._cache.update(at=0.0, tried=0.0)
    assert staff.is_official("919777000001") and staff.STATUS["error"] == "OSError"
