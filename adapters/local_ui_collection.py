"""Cookie-authorized SSE proxy; bearer never enters browser frames."""

import json
import time


def stream_collection(handler, page, backend=None, inventory=None):
    if not handler.server.stream_slots.acquire(blocking=False):
        return handler.send(503, {"error": "collection stream capacity reached"})
    lease = None
    headers = False
    backend = backend if backend is not None else handler.server.backend
    inventory = inventory if inventory is not None else handler.server.inventory
    try:
        lease = backend.collection_activity({"action": "open", "overview_page": page})
        if not handler.read_capability_valid():
            return handler.send(401, {"error": "login required"})
        if page==0:
            with inventory.lock:
                inventory.rows=None
                inventory.loaded=0
        handler.send_response(200)
        for key, value in {
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Accel-Buffering": "no",
            "Connection": "close",
        }.items():
            handler.send_header(key, value)
        handler.end_headers()
        headers = True
        deadline = time.monotonic() + 45
        frame = lease
        while True:
            if not handler.read_capability_valid():
                frame = {"version": "collection-stream-v1", "kind": "revoked"}
            raw = json.dumps(frame, separators=(",", ":")).encode()
            if len(raw) > 96000:
                raise ValueError("stream frame budget")
            handler.wfile.write(b"data: " + raw + b"\n\n")
            handler.wfile.flush()
            if frame.get("kind") == "revoked" or time.monotonic() >= deadline:
                break
            frame = backend.collection_activity(
                {"action": "poll", "subscription_id": lease["subscription_id"]}
            )
            if frame.get('inventory_resync'):
                with inventory.lock:
                    inventory.rows=None
                    inventory.loaded=0
            if isinstance(frame.get("graph"), dict):
                inventory.observe_graph(frame["graph"])
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception:
        if headers:
            try:
                handler.wfile.write(
                    b'data: {"version":"collection-stream-v1","kind":"error"}\n\n'
                )
                handler.wfile.flush()
            except OSError:
                pass
        else:
            handler.send(503, {"error": "collection streaming unavailable"})
    finally:
        if lease is not None:
            try:
                backend.collection_activity(
                    {"action": "close", "subscription_id": lease["subscription_id"]}
                )
            except Exception:
                pass
        handler.close_connection = True
        handler.server.stream_slots.release()
