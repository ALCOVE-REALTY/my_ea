"""Alcove Ops EA: answers WhatsApp questions about the WhatsApp gateway, server
status and slowness. Runs as an Employee Deploy Platform project.

Routes (the platform serves them under /p/<slug>/ and strips that prefix):
  GET  /          tiny status page (no details, it is public)
  GET  /healthz   JSON for the platform's health check
  POST /webhook   the WhatsApp gateway's signed webhook (EA_INTAKE=webhook)
"""
import json
import logging

from flask import Flask, jsonify, request

from ea import config, db, gateway, handler, highrise, staff, store, worker

VERSION = "2026-12-05.6"

logging.basicConfig(level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ea.app")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

for p in config.problems():
    log.warning("config: %s", p)
worker.start()


@app.get("/")
def index():
    ok = not config.problems()
    return ("Alcove Ops EA is running." if ok else "Alcove Ops EA is running but is not fully configured "
            "(see the container log)."), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/healthz")
def healthz():
    # Diagnostics without content: no text, numbers or keys, only states and error types.
    return jsonify({"ok": True, "version": VERSION, "configured": not config.problems(),
                    "intake": config.EA_INTAKE, "paused": bool(store.get("paused", False)),
                    "poll": worker.POLL, "last_message": handler.LAST, "last_send_error": handler.SEND_ERRORS,
                    "company_data": ("on for " + config.EA_DATA_FOR) if db.enabled() else "off",
                    "highrise": ("on for " + config.EA_DATA_FOR) if highrise.enabled() else "off",
                    "official_numbers": staff.STATUS if staff.enabled() else "off"})


@app.post("/webhook")
def webhook():
    raw = request.get_data(cache=False)
    if not gateway.verify_signature(raw, request.headers.get("X-Wa-Signature", "")):
        log.warning("webhook: bad or missing signature")
        return jsonify({"error": "bad_signature"}), 401
    try:
        event = json.loads(raw)
    except ValueError:
        return jsonify({"error": "bad_json"}), 400
    event_id = request.headers.get("X-Wa-Event-Id") or event.get("eventId")
    if not event_id:
        return jsonify({"error": "no_event_id"}), 400
    if event.get("event") != "message.received":
        return jsonify({"ok": True, "ignored": True})
    if not store.claim_event(event_id):
        return jsonify({"ok": True, "duplicate": True})
    if not worker.enqueue(event):
        return jsonify({"error": "busy"}), 503      # the gateway retries later
    return jsonify({"ok": True})


if __name__ == "__main__":
    import os
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
