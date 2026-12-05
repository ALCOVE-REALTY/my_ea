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
    "EA_DB_USER": "alcove_mcp_ro", "EA_DB_PASSWORD": "x",
})

from ea import agent, config, db, gateway, handler, highrise, prom, staff, store, tools  # noqa: E402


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

    def answer(q, history=None, sender_name=None, use_data=False, owner=True):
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
    assert len(sent) == 1 and sent[0][1] == config.EA_SIGNATURE + "\n\nAll good: is the server slow?"
    assert "AI EA" in sent[0][1]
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

    def create(messages, tool_defs=None, data=False, owner=True):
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


# --- company data (read-only MySQL) ---------------------------------------------------

def test_query_guard():
    ok = ["SELECT COUNT(*) FROM fms_x.tasks WHERE status = 'password reset'",
          "with t as (select 1) select * from t", "SHOW TABLES FROM fms_x", "explain select 1"]
    for q in ok:
        db.check(q)
    bad = ["SELECT Password FROM alcovedb_2024.employee_master",
           "select `Mobile_Official` from alcovedb_2024.employee_master",
           "SELECT 1; DROP TABLE x", "UPDATE t SET a=1", "DELETE FROM t",
           "SELECT * FROM mysql.user", "SELECT LOAD_FILE('/etc/passwd')", "SELECT SLEEP(10)",
           "SELECT monthly_gross_salary FROM fms_hr.x", "SELECT * FROM alcovedb_2024.login_otp",
           "SELECT a INTO OUTFILE '/tmp/x' FROM t", "SELECT pan_no FROM fms_s.c", "SELECT EmpEmailId_Official FROM e"]
    for q in bad:
        with pytest.raises(db.QueryRefused):
            db.check(q)


def test_select_star_blanks_restricted_columns(monkeypatch):
    class Cur:
        description = [("Emp_Code",), ("Password",), ("Contact_number",), ("STATUS",)]
        def execute(self, sql, args=None): pass
        def fetchmany(self, n): return [("AR1", "hunter2", "9831856505", "ACTIVE")]
        def __enter__(self): return self
        def __exit__(self, *a): pass
    class Conn:
        def cursor(self): return Cur()
    monkeypatch.setattr(db, "_conn", lambda: Conn())
    r = db.query("SELECT * FROM alcovedb_2024.employee_master")
    assert r["rows"] == [["AR1", "<hidden>", "<hidden>", "ACTIVE"]]
    assert set(r["hidden_columns"]) == {"Password", "Contact_number"}


def test_data_tool_refusal_goes_back_to_claude():
    text, err = tools.run("db_query", {"sql": "SELECT Password FROM alcovedb_2024.employee_master"})
    assert err and text.startswith("Refused")


def test_data_tools_only_for_owners(sent, fake_agent):
    handler.handle_event(ev("open FMS tasks?"))
    handler.handle_event(ev("open FMS tasks?", phone="919800000001"))
    assert [c[2] for c in fake_agent] == [False, True]


def test_agent_offers_data_tools_only_when_asked(monkeypatch):
    seen = []
    monkeypatch.setattr(agent, "_create", lambda m, defs, data, owner: seen.append((len(defs), data)) or
                        _resp("end_turn", [SimpleNamespace(type="text", text="ok")]))
    agent.answer("q")
    agent.answer("q", use_data=True)
    n = len(tools.TOOLS)
    assert seen == [(n, False), (n + len(tools.data_tools()), True)]
    assert "db_query" in agent.system_prompt(True) and "db_query" not in agent.system_prompt(False)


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


def test_highrise_guard():
    ok = ["SELECT TOP 10 [Booking Amount], booking_date FROM dbo.V_Sale_MIS WHERE booking_date >= '2026-01-01'",
          "WITH x AS (SELECT 1 AS a) SELECT a FROM x"]
    for q in ok:
        highrise.check(q, "ControlPanel")
    bad = [("SELECT Customer_Name FROM dbo.V_Sale_MIS", "ControlPanel"),
           ("SELECT [Customer Name] FROM dbo.V_Sale_MIS", "ControlPanel"),
           ("SELECT UserPwd FROM dbo.Users", "ControlPanel"),
           ("SELECT * INTO dbo.x FROM dbo.y", "ControlPanel"),
           ("SELECT 1 EXEC xp_cmdshell 'dir'", "ControlPanel"),
           ("UPDATE dbo.x SET a = 1", "ControlPanel"),
           ("SELECT name FROM sys.tables", "ControlPanel"),
           ("SELECT * FROM master.dbo.sysdatabases", "ControlPanel"),
           ("SELECT * FROM dbo.Employee", "H2KHR"),
           ("SELECT * FROM H2KHR.dbo.Salary", "ControlPanel"),
           ("SELECT * FROM dbo.x WITH (TABLOCKX)", "ControlPanel"),
           ("SELECT SUSER_SNAME()", "ControlPanel"),
           ("SELECT * FROM OPENROWSET('SQLNCLI', 'x', 'y')", "ControlPanel"),
           ("SELECT @@VERSION", "ControlPanel")]
    for q, d in bad:
        with pytest.raises(db.QueryRefused):
            highrise.check(q, d)


def test_admin_note_goes_to_owner_not_colleague(monkeypatch, sent):
    reply = "Yes, the server is fine right now.\n[[ADMIN]]\nDB server disk 90% full, 3.1 GB free."
    monkeypatch.setattr(agent, "_create", lambda m, *a: _resp("end_turn", [SimpleNamespace(type="text", text=reply)]))
    r = agent.answer("is it slow?", owner=False)
    assert r["text"] == "Yes, the server is fine right now." and "3.1 GB" in r["admin_note"]
    r = agent.answer("is it slow?", owner=True)
    assert "3.1 GB" in r["text"] and "[[ADMIN]]" not in r["text"] and not r["admin_note"]
    # through the handler: colleague gets the short answer, owner gets the note once
    handler.handle_event(ev("is it slow?"))
    handler.handle_event(ev("is it slow again?"))
    to_colleague = [t for to, t, k in sent if to == "c-919800000002"]
    to_owner = [t for to, t, k in sent if to == "919800000001"]
    assert to_colleague == [config.EA_SIGNATURE + "\n\nYes, the server is fine right now."] * 2
    assert len(to_owner) == 1 and "3.1 GB" in to_owner[0]
    assert "[[ADMIN]]" not in agent.system_prompt(owner=True) and "[[ADMIN]]" in agent.system_prompt(owner=False)


def test_owner_replies_have_no_label(sent, fake_agent):
    handler.handle_event(ev("is it slow?", phone="919800000001"))
    assert sent[-1][1] == "All good: is it slow?"
