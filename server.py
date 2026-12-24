"""Local dashboard server. Listens on this computer only."""
import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import tracker


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, kind="application/json", filename=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        """Reject other hostnames, so a website can't reach this server via DNS tricks."""
        port = self.server.server_address[1]
        if self.headers.get("Host") in ("127.0.0.1:%d" % port, "localhost:%d" % port):
            return True
        self.reply(403, {"error": "Forbidden"})
        return False

    def do_GET(self):
        if not self.allowed():
            return
        url = urlparse(self.path)
        if url.path == "/":
            self.reply(200, (tracker.HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/report":
            query = parse_qs(url.query)
            try:
                days = min(max(int(query.get("days", ["14"])[0]), 1), 90)
                span = min(max(int(query.get("span", ["30"])[0]), 1), 731)
            except ValueError:
                days, span = 14, 30
            db = tracker.connect()
            try:
                self.reply(200, tracker.report(db, days, span=span))
            finally:
                db.close()
        elif url.path in ("/export/weekly.csv", "/export/daily.csv"):
            kind = url.path[8:-4]
            db = tracker.connect()
            try:
                self.reply(200, tracker.export_csv(db, kind).encode(), "text/csv; charset=utf-8",
                           "claude-usage-%s.csv" % kind)
            finally:
                db.close()
        else:
            self.reply(404, {"error": "Not found"})

    def do_POST(self):
        if not self.allowed():
            return
        # Requiring JSON makes browsers block cross-site posts.
        if self.path != "/api/plan" or self.headers.get("Content-Type") != "application/json":
            self.reply(400, {"error": "Bad request"})
            return
        db = tracker.connect()
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 10000)
            d = json.loads(self.rfile.read(length))
            tracker.set_fee(db, d.get("amount"))
            self.reply(200, {"ok": True})
        except (ValueError, TypeError, AttributeError) as e:
            self.reply(400, {"error": str(e)})
        finally:
            db.close()

    def log_message(self, *args):
        pass


def serve(port, open_browser=True):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d" % server.server_address[1]
    print("Dashboard: %s  (Ctrl+C to stop)" % url, flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
