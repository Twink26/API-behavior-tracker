"""Drop-in Flask client: reports every request of YOUR app to an API Behavior Tracker.

    from flask_middleware import track_api
    track_api(app, tracker_url="https://tracker.example.com", api_key="apt_...")

Events are buffered and sent from a background thread, so requests are never slowed
down and a tracker outage never breaks your app.
"""
import atexit
import json
import queue
import threading
import time
import urllib.request
from datetime import datetime, timezone

from flask import request


def track_api(app, tracker_url, api_key, batch_size=100, flush_seconds=2.0,
              max_buffer=10000, skip_paths=("/health",)):
    q = queue.Queue(maxsize=max_buffer)
    stop = threading.Event()

    def send(events):
        req = urllib.request.Request(
            tracker_url.rstrip("/") + "/api/ingest",
            data=json.dumps({"events": events}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": api_key},
            method="POST")
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass  # tracker down/busy: drop, never affect the host app

    def worker():
        batch, last = [], time.time()
        while not stop.is_set() or not q.empty():
            try:
                batch.append(q.get(timeout=0.5))
            except queue.Empty:
                pass
            if batch and (len(batch) >= batch_size or time.time() - last >= flush_seconds):
                send(batch)
                batch, last = [], time.time()
        if batch:
            send(batch)

    t = threading.Thread(target=worker, name="api-tracker-client", daemon=True)
    t.start()

    @app.before_request
    def _start():
        request._tracker_start = time.time()

    @app.after_request
    def _record(resp):
        if request.path in skip_paths:
            return resp
        try:
            q.put_nowait({
                # route template (e.g. /users/<id>) keeps cardinality low
                "endpoint": request.url_rule.rule if request.url_rule else "unmatched",
                "method": request.method,
                "status_code": resp.status_code,
                "latency_ms": (time.time() - getattr(request, "_tracker_start", time.time())) * 1000,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "user_agent": request.headers.get("User-Agent", "")[:500],
            })
        except queue.Full:
            pass
        return resp

    def _shutdown():
        stop.set()
        t.join(timeout=5)

    atexit.register(_shutdown)
    return app
