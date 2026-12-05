"""Background threads: a small queue of events to answer, and (EA_INTAKE=poll)
the loop that reads new events from the gateway.

The webhook route only verifies, de-duplicates and enqueues, then returns 200
at once: Claude plus tool calls can take longer than the gateway's 15 s
webhook timeout.
"""
import datetime
import logging
import queue
import threading
import time

from . import config, gateway, handler, store

log = logging.getLogger("ea.worker")
_q = queue.Queue(maxsize=500)
_started = False
_start_lock = threading.Lock()
WORKERS = 3


def enqueue(event):
    try:
        _q.put_nowait(event)
        return True
    except queue.Full:
        log.error("queue full, dropping event %s", event.get("eventId"))
        return False


def _work():
    while True:
        ev = _q.get()
        try:
            handler.handle_event(ev)
        except Exception:
            log.exception("handling event %s failed", ev.get("eventId"))
        finally:
            _q.task_done()


POLL = {}   # last poll ok / error, for /healthz


def _initial_cursor():
    """First start: skip to the end of the feed without answering anything, so
    old messages are never answered. (The gateway's `since` falls back to the
    very first event when nothing is newer, so it cannot be used for this.)"""
    after = 0
    for _ in range(2000):                       # 2000 x 500 events is far more than exists
        body = gateway.events(after, limit=500)
        after = body.get("nextAfter", after)
        if not body.get("hasMore"):
            break
    log.info("poll starts after seq %s", after)
    return after


def _poll():
    cursor = store.get("poll_after")
    backoff = config.EA_POLL_SECONDS
    while True:
        try:
            if cursor is None:
                cursor = _initial_cursor()
                store.put("poll_after", cursor)
            body = gateway.events(cursor)
            for ev in body.get("events", []):
                if store.claim_event(ev.get("eventId") or str(ev.get("seq"))):
                    enqueue(ev)
            cursor = body.get("nextAfter", cursor)
            store.put("poll_after", cursor)
            POLL.update(ok_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), cursor=cursor,
                        events=POLL.get("events", 0) + len(body.get("events", [])))
            backoff = config.EA_POLL_SECONDS
            if body.get("hasMore"):
                continue
        except Exception as e:
            log.warning("poll failed: %s", e)
            POLL.update(error_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), error=type(e).__name__ + " " + str(
                getattr(getattr(e, "response", None), "status_code", "") or ""))
            backoff = min(backoff * 2, 60)
        time.sleep(backoff)


def _housekeeping():
    from . import staff
    while True:
        try:
            store.prune()
        except Exception:
            log.exception("prune failed")
        try:
            staff.numbers()          # load / refresh the official-number list
        except Exception:
            log.exception("official numbers failed")
        time.sleep(staff.REFRESH_SECONDS)


def start():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    store.init()
    for i in range(WORKERS):
        threading.Thread(target=_work, name="ea-worker-%d" % i, daemon=True).start()
    threading.Thread(target=_housekeeping, name="ea-housekeeping", daemon=True).start()
    if config.EA_INTAKE == "poll":
        threading.Thread(target=_poll, name="ea-poll", daemon=True).start()
    log.info("EA started: intake=%s model=%s workers=%d", config.EA_INTAKE, config.EA_MODEL, WORKERS)
