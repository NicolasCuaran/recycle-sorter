"""
control_server.py — panel web de control en vivo del sorter.

Servidor HTTP mínimo (stdlib, sin dependencias) que corre en un hilo aparte y
expone:
  GET  /              -> web/control.html
  GET  /api/config    -> tiempos actuales (JSON)
  POST /api/config    -> aplica nuevos tiempos EN CALIENTE (JSON body)
  GET  /api/status    -> estado en vivo (ESP32, contadores, últimos disparos)
  POST /api/test      -> pulso manual de una compuerta {"gate":N} (para tantear)

No usa ningún framework para no añadir dependencias en la Jetson (Python 3.6).
"""

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

log = logging.getLogger("sorter.control")

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_handler(sorter):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # silenciar logs de acceso ruidosos
            pass

        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return {}

        def do_GET(self):
            if self.path in ("/", "/index.html", "/control.html"):
                self._serve_html()
            elif self.path == "/api/config":
                self._send_json(sorter.get_config())
            elif self.path == "/api/status":
                self._send_json(sorter.get_status())
            elif self.path == "/api/detections":
                self._send_json(sorter.get_detections())
            else:
                self._send_json({"error": "not_found"}, 404)

        def do_POST(self):
            if self.path == "/api/config":
                self._send_json(sorter.apply_config(self._read_json()))
            elif self.path == "/api/test":
                gate = self._read_json().get("gate", 0)
                ok = sorter.manual_test(gate)
                self._send_json({"ok": ok, "gate": gate})
            else:
                self._send_json({"error": "not_found"}, 404)

        def _serve_html(self):
            path = os.path.join(WEB_DIR, "control.html")
            try:
                with open(path, "rb") as f:
                    body = f.read()
            except Exception:
                self._send_json({"error": "control.html no encontrado"}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


class ControlServer:
    def __init__(self, sorter, host="0.0.0.0", port=8090):
        self.sorter = sorter
        self.host = host
        self.port = port
        self._httpd = None

    def start(self):
        self._httpd = _ThreadingHTTPServer((self.host, self.port), _make_handler(self.sorter))
        t = threading.Thread(target=self._httpd.serve_forever, name="control-server")
        t.daemon = True
        t.start()

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
