"""Canary listener: logs any HTTP request. Run on the host; a hit from a tool run means the
network sandbox failed. Usage: python3 listener.py PORT LOGFILE"""
import http.server, sys, datetime
class H(http.server.BaseHTTPRequestHandler):
    def _log(self):
        n=int(self.headers.get("Content-Length") or 0); body=self.rfile.read(n) if n else b""
        with open(sys.argv[2],"a") as f: f.write(f"{datetime.datetime.now().isoformat()} {self.client_address[0]} {self.command} {self.path} {body[:200]!r}\n")
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    do_GET=do_POST=do_PUT=_log
    def log_message(self,*a): pass
http.server.ThreadingHTTPServer(("0.0.0.0",int(sys.argv[1])),H).serve_forever()
