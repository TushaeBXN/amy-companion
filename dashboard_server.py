#!/usr/bin/env python3
"""
Amy Dashboard Server
--------------------
Serves /dashboard and /dashboard/data while Amy's Telegram service is running.
Reads from the same event_log, agent_comms, and agent_state she uses.

Run:
    cd ~/ava-companion && source venv/bin/activate && python3 dashboard_server.py

Then open:  http://localhost:3001/dashboard
"""
import http.server
import json
import os
import sys
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PORT = int(os.environ.get("DASHBOARD_PORT", "3001"))


def _build_payload():
    import event_log as _el
    import agent_comms as _ac

    events = _el.recent(limit=60, since_hours=24)
    agents = _ac.get_inbox(unread_only=False, limit=20)

    goals_active, goals_rest = [], []
    try:
        import agent_state as _gs
        for g in _gs.list_goals():
            if g.get("status") in ("active", "pending", "blocked"):
                goals_active.append(g)
            else:
                goals_rest.append(g)
    except Exception:
        pass

    last_seen = {src: None for src in ("companion", "telegram", "worker", "agent_comms")}
    for e in events:
        src = e.get("source")
        if src in last_seen and last_seen[src] is None:
            last_seen[src] = e.get("ts", "")

    return {
        "events":             events,
        "goals":              goals_active + goals_rest,
        "goals_active_count": len(goals_active),
        "agents":             agents,
        "commitments":        _el.pending_commitments(),
        "tunnel_url":         None,
        "last_seen":          last_seen,
    }


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # silence access log

    def _send(self, status=200, ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_OPTIONS(self):
        self._send()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/dashboard/data":
            try:
                payload = _build_payload()
                body = json.dumps(payload, default=str).encode()
                self._send(200, "application/json")
                self.wfile.write(body)
            except Exception as e:
                self._send(500, "application/json")
                self.wfile.write(json.dumps({"error": str(e)}).encode())

        elif path in ("/dashboard", "/dashboard/", "/"):
            try:
                with open(os.path.join(HERE, "dashboard.html"), encoding="utf-8") as f:
                    html = f.read()
                # Inject current snapshot so first paint is instant
                try:
                    payload = _build_payload()
                    blob = json.dumps(payload, default=str).replace("</", "<\\/")
                    html = html.replace("__PAYLOAD_JSON__", blob)
                except Exception:
                    pass
                body = html.encode()
                self._send(200, "text/html; charset=utf-8")
                self.wfile.write(body)
            except Exception as e:
                self._send(500, "text/plain")
                self.wfile.write(str(e).encode())

        else:
            self._send(404, "application/json")
            self.wfile.write(b'{"error":"not found"}')


if __name__ == "__main__":
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), DashboardHandler)
    print(f"Amy dashboard → http://localhost:{PORT}/dashboard")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
