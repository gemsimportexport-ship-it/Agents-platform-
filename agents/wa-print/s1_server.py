"""wa-print :: s1_server -- the small web service the S1 print station talks to.

S1 asks "is there a job for me?", downloads the print-ready PDF, shows its popup, prints,
and reports the result. All state lives in the agent (agent.py); this file only carries
the messages. It listens on its own port and has its own secret token, so it is separate
from every other service on the VPS.

  GET  /ping
  GET  /next?worker=S1&problem=<text>   -> the next job to show on S1 (204 when none)
  GET  /file/<job_id>?o=portrait|landscape -> the PDF to print
  GET  /helper                          -> the current S1 helper program (so S1 can install/update itself)
  POST /status/<job_id>   {"status": "printing", "orientation": "portrait"|"landscape"}
  POST /result/<job_id>   {"ok": true} | {"ok": false, "error": "...", "cancelled": false}
"""
import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def make_server(agent, host, port, token):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # quiet; the agent keeps its own audit log
            pass

        def _auth(self):
            given = self.headers.get("X-Token", "")
            return bool(token) and hmac.compare_digest(given.encode(), token.encode())

        def _send(self, code, body=b"", ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception:
                return {}

        def do_GET(self):
            u = urlparse(self.path)
            if not self._auth():
                return self._send(401, {"error": "bad token"})
            try:
                if u.path == "/ping":
                    return self._send(200, {"ok": True})
                if u.path == "/next":
                    q = parse_qs(u.query)
                    with agent.lock:
                        job = agent.s1_next(q.get("worker", ["S1"])[0], q.get("problem", [""])[0])
                    return self._send(200, job) if job else self._send(204)
                if u.path == "/helper":
                    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "s1", "s1_print_helper.py"), "rb") as f:
                        return self._send(200, f.read(), "text/x-python")
                if u.path.startswith("/file/"):
                    with agent.lock:
                        orient = parse_qs(u.query).get("o", ["portrait"])[0]
                        data = agent.s1_file(u.path[len("/file/"):], orient)
                    return self._send(200, data, "application/pdf") if data is not None else self._send(404, {"error": "no file"})
            except Exception as e:
                return self._send(500, {"error": repr(e)})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            u = urlparse(self.path)
            if not self._auth():
                return self._send(401, {"error": "bad token"})
            body = self._json_body()
            try:
                with agent.lock:
                    if u.path.startswith("/status/"):
                        ok = agent.s1_status(u.path[len("/status/"):], body.get("status", ""), body)
                    elif u.path.startswith("/result/"):
                        ok = agent.s1_result(u.path[len("/result/"):], body)
                    else:
                        return self._send(404, {"error": "not found"})
                return self._send(200 if ok else 409, {"ok": bool(ok)})
            except Exception as e:
                return self._send(500, {"error": repr(e)})

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def start(agent, host, port, token):
    srv = make_server(agent, host, port, token)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv
