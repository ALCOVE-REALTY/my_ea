"""One incoming WhatsApp event -> decide whether to answer -> answer.

Order of checks (each one can end it silently):
  1. only live, incoming text messages (not ours, not history, not re-deliveries,
     not older than 10 minutes, e.g. after an outage). Exception: when the EA is
     linked on the owner's own WhatsApp, what the owner types in "Message
     yourself" (fromMe, self-chat) is treated as the owner talking to the EA;
     the EA's own replies never are (gateway echo suppression + a sent-text guard).
  2. groups only when EA_GROUPS=1 and the message starts with the trigger word
  3. owner commands (!pause !resume !status !forget !connect !disconnect !help)
  4. paused -> nothing
  5. sender must be an owner, in EA_ALLOWED_NUMBERS ("*" = anyone), or (with
     EA_ALLOW_OFFICIAL=1) an active employee's official mobile
  6. per-sender hourly limit
  7. Claude answers (or decides it is off-topic and stays silent). Alcove data
     (read-only MySQL) tools are offered only to owners, or to every allowed
     sender when EA_DATA_FOR=allowed.
"""
import datetime
import hashlib
import logging
import re
import time

from . import agent, config, db, gateway, highrise, staff, store

log = logging.getLogger("ea.handler")
MAX_AGE_SECONDS = 600


def _digits(s):
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def _is_owner(phone):
    return bool(phone) and phone in config.EA_OWNER_NUMBERS


def _is_allowed(phone):
    if _is_owner(phone):
        return True
    allowed = config.EA_ALLOWED_NUMBERS
    if "*" in allowed or (bool(phone) and phone in allowed):
        return True
    return staff.is_official(phone)


def _age_seconds(iso_ts):
    if not iso_ts:
        return 0
    try:
        t = datetime.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()
    except ValueError:
        return 0


def _strip_trigger(text):
    """'ea is the server slow' / '@ea ...' / 'EA, ...' -> 'is the server slow'; None if not addressed."""
    trig = re.escape(config.EA_GROUP_TRIGGER)
    m = re.match(r"^\s*@?" + trig + r"\b[\s,:.\-]*(.*)$", text, re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else None


def _sent_key(text):
    return "sent:" + hashlib.sha256((text or "").strip().encode()).hexdigest()[:32]


def _is_self_chat(msg):
    """The owner typing in their own "Message yourself" chat on the linked number."""
    chat = msg.get("chat") or {}
    if not msg.get("fromMe") or chat.get("kind") == "group":
        return False
    # Only by phone: in a 1:1 chat the gateway may give sender == chat contact
    # even for our own messages, so a contactId comparison would turn the
    # owner's replies to colleagues into questions.
    chat_phone = _digits(chat.get("phone"))
    return bool(chat_phone) and chat_phone in config.EA_OWNER_NUMBERS


def _labelled(text, phone):
    """Replies to anyone but an owner start with the AI label."""
    if _is_owner(phone) or not config.EA_SIGNATURE:
        return text
    return config.EA_SIGNATURE + "\n\n" + text


def _send(to, text, wa_key, quote):
    store.put(_sent_key(text), time.time())   # so a self-chat echo of it is never answered
    try:
        gateway.send_text(to, text, "ea-reply-" + wa_key, reply_to_wa_key=wa_key if quote else None)
    except Exception as e:
        log.error("send to ...%s failed: %s", str(to)[-4:], e)
        SEND_ERRORS.update(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), error=type(e).__name__ + " " + str(
            getattr(getattr(e, "response", None), "status_code", "") or ""))


def _notify_owners(text, key, window=600):
    """At most one notice per `key` per `window` seconds."""
    last = store.get("notice:" + key, 0)
    if time.time() - last < window:
        return
    store.put("notice:" + key, time.time())
    for owner in config.EA_OWNER_NUMBERS:
        _send(owner, text, "notice-{0}-{1}-{2}".format(key, owner, int(time.time() // 600)), False)


def _may_use_data(phone):
    if not (db.enabled() or highrise.enabled()):
        return False
    return _is_owner(phone) or (config.EA_DATA_FOR == "allowed" and _is_allowed(phone))


def _owner_command(cmd, chat_key):
    cmd = cmd.strip().lower()
    if cmd == "!pause":
        store.put("paused", True)
        return "EA paused. It will not answer anyone until you send !resume."
    if cmd == "!resume":
        store.put("paused", False)
        return "EA resumed."
    if cmd == "!forget":
        store.forget_chat(chat_key)
        return "Forgot this chat's history."
    if cmd == "!status":
        rows = store.recent_answers(5)
        lines = ["EA is {0}. Model {1}, intake {2}.".format(
            "PAUSED" if store.get("paused", False) else "running", config.EA_MODEL, config.EA_INTAKE)]
        lines.append("Company data: MySQL {0}, HighRise {1} (read-only, for {2}).".format(
            "on" if db.enabled() else "off", "on" if highrise.enabled() else "off", config.EA_DATA_FOR))
        if staff.enabled():
            st = staff.STATUS
            lines.append("Official numbers: {0} loaded{1}.".format(
                st.get("count", 0), ", last error " + st["error"] if st.get("error") else ""))
        for at, sender, q, a, tl, secs, err in rows:
            lines.append("- {0} ...{1}: {2} ({3}s{4})".format(
                time.strftime("%d-%b %H:%M", time.localtime(at)), (sender or "")[-4:],
                (q or "")[:40].replace("\n", " "), secs, ", " + err if err else ""))
        return "\n".join(lines)
    if cmd == "!help":
        return "Commands: !pause  !resume  !status  !forget"
    return None


SEND_ERRORS = {}   # last failed send (error type + HTTP status only)
LAST = {}          # last message's outcome, shown (without content) on /healthz


def handle_event(event):
    """`event` is the gateway's event object (webhook body or one item from /events)."""
    try:
        outcome = _handle(event) or "done"
    except Exception as e:
        outcome = "error: " + type(e).__name__
        raise
    finally:
        LAST.update(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), outcome=locals().get("outcome", "error"))
    return outcome


def _handle(event):
    if event.get("event") != "message.received" or event.get("isHistorySync"):
        return "ignored: not a live message event"
    msg = (event.get("data") or {}).get("message") or {}
    if msg.get("isHistorySync") or msg.get("isRedelivery"):
        return "ignored: history or redelivery"
    self_chat = _is_self_chat(msg)
    if msg.get("fromMe") and not self_chat:
        return "ignored: own message outside the self-chat"
    if self_chat and time.time() - (store.get(_sent_key(msg.get("text")), 0) or 0) < 3600:
        return "ignored: echo of our own reply"
    if msg.get("numberId") and config.EA_NUMBER_ID and msg["numberId"] != config.EA_NUMBER_ID:
        return "ignored: other number"
    if _age_seconds(msg.get("waTimestamp")) > MAX_AGE_SECONDS:
        log.info("skip old message %s", msg.get("waKey"))
        return "ignored: older than 10 minutes"

    chat = msg.get("chat") or {}
    sender = msg.get("sender") or chat
    phone = _digits(sender.get("phone"))
    if self_chat and not _is_owner(phone) and config.EA_OWNER_NUMBERS:
        phone = config.EA_OWNER_NUMBERS[0]   # typed on the linked phone itself = the owner
    is_group = chat.get("kind") == "group"
    wa_key = msg.get("waKey") or event.get("waKey") or str(time.time())
    reply_to = chat.get("contactId") or chat.get("phone")
    chat_key = chat.get("contactId") or phone or "unknown"
    text = (msg.get("text") or "").strip()

    if msg.get("type") != "text" or not text:
        if not is_group and _is_allowed(phone) and msg.get("type") in ("voice", "audio"):
            _send(reply_to, _labelled("Please type your question - I can't listen to voice notes.", phone),
                  wa_key, False)
        return "ignored: not text"

    if is_group:
        if not config.EA_GROUPS:
            return "ignored: group"
        text = _strip_trigger(text)
        if not text:
            return "ignored: group message without trigger"

    if text.startswith("!") and _is_owner(phone):
        out = _owner_command(text, chat_key)
        if out:
            _send(reply_to, out, wa_key, False)
            return "owner command answered"

    if store.get("paused", False):
        return "ignored: paused"
    if not _is_allowed(phone):
        log.info("not allowed: ...%s", phone[-4:])
        return "ignored: sender not allowed"
    if not store.note_ask_and_check(phone or chat_key):
        _send(reply_to, _labelled("You've asked a lot in the last hour - please try again a little later.", phone),
              wa_key, is_group)
        return "rate limited"

    t0 = time.time()
    history = store.recent_history(chat_key)
    try:
        res = agent.answer(text, history, sender_name=sender.get("displayName"),
                           use_data=_may_use_data(phone), owner=_is_owner(phone))
    except Exception as e:
        secs = time.time() - t0
        log.exception("agent failed")
        store.log_answer(phone, text, None, [], secs, error=type(e).__name__)
        if _is_owner(phone) or config.EA_OFF_TOPIC == "reply":
            _send(reply_to, _labelled("I couldn't run the checks just now ({0}). Please try again in a minute."
                                      .format(type(e).__name__), phone), wa_key, is_group)
        _notify_owners("Ops EA error: {0}: {1}".format(type(e).__name__, str(e)[:200]), "agent-error")
        return "agent error: " + type(e).__name__

    secs = time.time() - t0
    store.log_answer(phone, text, res["text"] if not res["silent"] else "[silent]", res["tools"], secs,
                     error=res.get("error"))
    if res["silent"] or not res["text"]:
        log.info("silent (off-topic) for ...%s", phone[-4:])
        return "silent (off-topic)"
    store.add_history(chat_key, "user", text)
    store.add_history(chat_key, "assistant", res["text"])
    _send(reply_to, _labelled(res["text"], phone), wa_key, is_group)
    if res.get("admin_note"):
        # Admin-only findings from a colleague's question: privately to the owners,
        # at most once per topic per 6 h (digits ignored, so "3.1 GB" ~ "3.2 GB").
        topic = re.sub(r"[\d.,%]+", "", res["admin_note"].lower())[:80]
        _notify_owners("Ops EA - note for you (from a question by ...{0}):\n{1}".format(
            phone[-4:], res["admin_note"]), "admin-" + hashlib.sha256(topic.encode()).hexdigest()[:12],
            window=6 * 3600)
    log.info("answered ...%s in %.1fs, tools=%s", phone[-4:], secs, res["tools"])
    return "answered"
