"""Alcove Ops EA: answers WhatsApp questions about the WhatsApp gateway, server
status and slowness. Runs as an Employee Deploy Platform project.

Routes (the platform serves them under /p/<slug>/ and strips that prefix):
  GET  /          tiny status page (no details, it is public)
  GET  /healthz   JSON for the platform's health check
  POST /webhook   the WhatsApp gateway's signed webhook (EA_INTAKE=webhook)
  GET  /mcp/connect?t=<one-time>   starts the Alcove data sign-in (link from !connect)
  GET  /mcp/callback               where the MCP server sends the browser back
"""
import html
import json
import logging

from flask import Flask, jsonify, redirect, request

from ea import config, gateway, handler, mcp, staff, store, worker

VERSION = "2026-12-05.4"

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
                    "mcp_connected": bool(mcp.enabled() and mcp.connection()),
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


def _page(title, body, status=200):
    doc = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
           "<title>Ops EA</title><body style='font-family:system-ui;max-width:32rem;margin:3rem auto;"
           "padding:0 1rem'><h2>{0}</h2><p>{1}</p>").format(html.escape(title), html.escape(body))
    return doc, status, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                         "Referrer-Policy": "no-referrer"}


@app.get("/mcp/connect")
def mcp_connect():
    if not mcp.enabled():
        return _page("Not configured", "Alcove data is not configured for this EA.", 404)
    try:
        return redirect(mcp.begin_connect(request.args.get("t", "")))
    except mcp.MCPError as e:
        return _page("Link not valid", str(e), 400)
    except Exception as e:  # noqa: BLE001
        log.exception("mcp connect failed")
        return _page("Could not reach the data server", type(e).__name__, 502)


@app.get("/mcp/callback")
def mcp_callback():
    if not mcp.enabled():
        return _page("Not configured", "Alcove data is not configured for this EA.", 404)
    if request.args.get("error"):
        return _page("Sign-in cancelled", request.args.get("error_description") or request.args["error"], 400)
    try:
        email = mcp.finish_connect(request.args.get("state", ""), request.args.get("code", ""))
    except mcp.MCPError as e:
        return _page("Not connected", str(e), 400)
    except Exception as e:  # noqa: BLE001
        log.exception("mcp callback failed")
        return _page("Could not reach the data server", type(e).__name__, 502)
    log.info("MCP connected as %s", email)
    return _page("Connected", "The Ops EA can now read Alcove data as {0}. You can close this page.".format(email))


if __name__ == "__main__":
    import os
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
