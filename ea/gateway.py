"""Client for the Alcove WhatsApp Gateway (togetherwecan.alcoverealty.in/whatsapp).

API reference: WhatsApp_Gateway/docs/API.md in the alcove-backup repo.
The key needs: messages:read, messages:send, numbers:read, webhooks:manage
(webhooks:manage only for `python cli.py register-webhook`).
"""
import hashlib
import hmac
import time

import requests

from . import config

_session = requests.Session()


def _headers(extra=None):
    h = {"Authorization": "Bearer " + config.WA_API_KEY, "User-Agent": "alcove-ops-ea/1.0"}
    if extra:
        h.update(extra)
    return h


def _url(path):
    return config.WA_BASE_URL + path


def send_text(to, text, idempotency_key, reply_to_wa_key=None):
    body = {"to": to, "type": "text", "text": text}
    if reply_to_wa_key:
        body["replyToWaKey"] = reply_to_wa_key
    r = _session.post(_url("/v1/numbers/{0}/messages".format(config.EA_NUMBER_ID)),
                      json=body, timeout=config.HTTP_TIMEOUT,
                      headers=_headers({"Idempotency-Key": idempotency_key[:200]}))
    r.raise_for_status()
    return r.json()


def events(after, limit=100):
    r = _session.get(_url("/v1/numbers/{0}/events".format(config.EA_NUMBER_ID)),
                     params={"after": after, "limit": limit, "types": "message.received"},
                     headers=_headers(), timeout=config.HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


def register_webhook(url):
    r = _session.post(_url("/v1/webhooks"), headers=_headers(), timeout=config.HTTP_TIMEOUT,
                      json={"url": url, "eventTypes": ["message.received"],
                            "numberIds": [config.EA_NUMBER_ID]})
    r.raise_for_status()
    return r.json()


def list_webhooks():
    r = _session.get(_url("/v1/webhooks"), headers=_headers(), timeout=config.HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


def verify_signature(raw_body, header, secret=None, now=None):
    """X-Wa-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>."""
    secret = secret if secret is not None else config.WA_WEBHOOK_SECRET
    if not secret or not header:
        return False
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t, v1 = parts["t"], parts["v1"]
        ts = int(t)
    except (KeyError, ValueError):
        return False
    if abs((now or time.time()) - ts) > 300:
        return False
    want = hmac.new(secret.encode(), t.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, v1)


# ---------------------------------------------------------------------------
#  Health, for the "is WhatsApp working?" question
# ---------------------------------------------------------------------------

def _timed_get(path, auth=True):
    t0 = time.time()
    try:
        r = _session.get(_url(path), headers=_headers() if auth else {"User-Agent": "alcove-ops-ea/1.0"},
                         timeout=config.HTTP_TIMEOUT)
        ms = int((time.time() - t0) * 1000)
        try:
            body = r.json()
        except ValueError:
            body = r.text[:300]
        return {"http": r.status_code, "ms": ms, "body": body}
    except requests.RequestException as e:
        return {"http": None, "ms": int((time.time() - t0) * 1000), "error": type(e).__name__ + ": " + str(e)[:200]}


def health_report():
    """Everything the gateway tells us about itself and the numbers this key sees.

    /healthz needs no key; /v1/numbers and /health list only the numbers the
    EA's API key may see (give it numbers:read on all numbers for a full picture).
    """
    service = _timed_get("/healthz", auth=False)
    numbers = _timed_get("/v1/numbers")
    health = _timed_get("/health")
    labels = {}
    if isinstance(numbers.get("body"), dict):
        for n in numbers["body"].get("numbers", []):
            labels[n.get("numberId")] = {
                "label": n.get("label"),
                "phone_last4": str(n.get("phone") or "")[-4:] or None,
                "statusReason": n.get("statusReason"),
                "disconnectedSince": n.get("disconnectedSince"),
            }
    per_number = []
    if isinstance(health.get("body"), dict):
        for h in health["body"].get("numbers", [])[:25]:
            row = dict(labels.get(h.get("numberId"), {}))
            row.update(h)
            per_number.append(row)
    return {
        "checked_at_ist": time.strftime("%d-%b %H:%M:%S"),
        "service_healthz": service,
        "numbers_call": {k: v for k, v in numbers.items() if k != "body"},
        "health_call": {k: v for k, v in health.items() if k != "body"},
        "numbers": per_number,
        "how_to_read": "service_healthz http 200 = the gateway web service is up. Per number: "
                       "connected=false or status relink_required/disabled = that number cannot send or "
                       "receive; queue.size/oldestSeconds growing = sends are stuck; incomingBacklog or "
                       "webhookBacklog growing = received messages are not reaching apps; "
                       "lastHour.decryptionFailures high = 'Waiting for this message' on phones; "
                       "runningOn = which server holds the WhatsApp session (prod or standby).",
    }
