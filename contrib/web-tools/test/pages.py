"""The web server of the smoke test: a page that needs JavaScript, and a redirect home."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = b"""<!doctype html><title>Smoke page</title><main><h1>Smoke page</h1>
<p id=plain>plain words</p><p id=late></p></main>""" + b"<p>A paragraph, so that the page is not taken for an error page.</p>" * 20 + b"""
<script>document.getElementById("late").textContent = "written by " + "script";</script>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        home = self.path.startswith("/to-home")
        self.send_response(302 if home else 200)
        if home:
            self.send_header("Location", "http://192.168.77.10/")
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if not home:
            self.wfile.write(PAGE)


ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()
