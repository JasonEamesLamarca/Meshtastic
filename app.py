"""Meshtastic listener with auto-reply and a read-only web log."""
import csv
import io
import ipaddress
import json
import logging
import os
import pathlib
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from control import ControlServer, make_control
from radio import Radio
from store import COLS, PUBLIC_COLS, Store

PAGE = (pathlib.Path(__file__).parent / "index.html").read_bytes()
CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"


def csv_safe(v):
    """Radio text is untrusted: stop spreadsheets from running it as a formula."""
    return "'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" and v else v


def to_csv(rows, cols):
    f = io.StringIO()
    w = csv.writer(f)
    w.writerow(cols)
    w.writerows([csv_safe(r[k]) for k in cols] for r in rows)
    return f.getvalue().encode()


PUBLIC_STATUS = ("connected", "name", "preset", "channel_use")
PUBLIC_NODE = ("id", "name", "last_heard", "snr", "hops")
PUBLIC_EXPORT_ROWS = 5000


class LimitedServer(ThreadingHTTPServer):
    """Limits simultaneous requests, so visitors cannot starve the radio."""
    def __init__(self, *a):
        self.slots = threading.BoundedSemaphore(32)
        super().__init__(*a)

    def process_request(self, request, client_address):
        if self.slots.acquire(blocking=False):
            super().process_request(request, client_address)
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class VisitorLimit:
    """Requests per visitor: a burst, then a steady rate. The page itself needs about 24 a minute."""
    def __init__(self, per_min=120, burst=60, clock=time.monotonic):
        self.rate, self.burst, self.clock = per_min / 60, burst, clock
        self.seen, self.lock = {}, threading.Lock()

    def allow(self, who, cost=1):
        now = self.clock()
        with self.lock:
            left, last = self.seen.get(who, (self.burst, now))
            left = min(self.burst, left + (now - last) * self.rate)
            ok = left >= cost
            self.seen[who] = (left - cost if ok else left, now)
            if len(self.seen) > 5000:   # forget visitors whose allowance is full again
                full = self.burst / self.rate
                self.seen = {k: v for k, v in self.seen.items() if now - v[1] < full}
            return ok


def visitor(address):
    """One household usually has one IPv4 address, or one IPv6 /64."""
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return "unknown"
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else str(ip)


def make_handler(store, radio, public=False, hosts=None, limit=None):
    """hosts: accepted Host headers. Stops DNS rebinding, where a hostile website points its own
    name at this server so that a browser at home lets it read the answers."""
    class Handler(BaseHTTPRequestHandler):
        timeout = 5 if public else 30
        server_version, sys_version = "meshweb", ""

        def do_GET(self):
            try:
                if hosts and (self.headers.get("Host") or "").lower() not in hosts:
                    return self.send(b"unknown host name; use the IP address", "text/plain", 421)
                try:
                    u = urlsplit(self.path)
                    q = {k: v[0] for k, v in parse_qs(u.query).items()}
                except ValueError:
                    return self.send(b"bad address", "text/plain", 400)
                # The NAS always writes the address it saw into X-Real-IP, whatever the visitor sent.
                if limit and not limit.allow(visitor(self.headers.get("X-Real-IP")), 10 if u.path == "/export.csv" else 1):
                    return self.send(b"too many requests, wait a minute", "text/plain", 429)
                if u.path == "/":
                    return self.send(PAGE, "text/html; charset=utf-8")
                if u.path == "/api/status":
                    st = radio.status
                    if public:
                        st = {k: st.get(k) for k in PUBLIC_STATUS}
                    return self.json({**st, "auto_reply": radio.auto_reply, "public": public})
                if u.path == "/api/nodes":
                    nodes = radio.nodes()
                    return self.json([{k: n[k] for k in PUBLIC_NODE} for n in nodes] if public else nodes)
                if u.path in ("/api/packets", "/export.csv"):
                    export = u.path == "/export.csv"
                    try:
                        before = int(q["before"]) if "before" in q else None
                        count = min(500, max(1, int(q.get("limit", 100))))
                        if before is not None and not 0 < before < 2**63:
                            raise ValueError
                    except ValueError:
                        return self.send(b"bad number", "text/plain", 400)
                    if export:
                        count = PUBLIC_EXPORT_ROWS if public else -1
                    rows = [] if public and not radio.open_channel else store.query(
                        q.get("kind", "messages"), q.get("q", "")[:100], before, count, public)
                    if export:
                        return self.send(to_csv(rows, PUBLIC_COLS if public else COLS), "text/csv; charset=utf-8", name="meshtastic-log.csv")
                    return self.json(rows)
                self.send(b"not found", "text/plain", 404)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def json(self, obj):
            self.send(json.dumps(obj).encode(), "application/json")

        def send(self, body, ctype, code=200, name=None):
            self.send_response(code)
            for k, v in (("Content-Type", ctype), ("Content-Length", len(body)), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                         ("Content-Security-Policy", CSP)):
                self.send_header(k, str(v))
            if name:
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    return Handler


def prune_forever(store, days):
    while True:
        try:
            n = store.prune(time.time() - days * 86400)
            if n:
                logging.info("deleted %d packets older than %d days", n, days)
        except Exception:
            logging.exception("cleaning the log failed")
        time.sleep(86400)


def main():
    # While the library opens the port, it can become our controlling terminal. If the radio
    # vanishes right then, Linux sends SIGHUP, which would end the service.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    store = Store(os.environ["MESHWEB_DB"])
    radio = Radio(store, os.environ["MESHWEB_PORT"], os.environ.get("MESHWEB_AUTO_REPLY", "1") == "1",
                  os.environ.get("MESHWEB_PUBLIC_URL"))
    days = int(os.environ.get("MESHWEB_KEEP_DAYS", "0"))
    if days > 0:
        threading.Thread(target=prune_forever, args=(store, days), daemon=True).start()
    for var, public in (("MESHWEB_LISTEN", False), ("MESHWEB_PUBLIC_LISTEN", True)):
        if var in os.environ:
            host, port = os.environ[var].rsplit(":", 1)
            hosts = None if public else {os.environ[var].lower(), *os.environ.get("MESHWEB_HOSTS", "").lower().split()}
            s = LimitedServer((host, int(port)), make_handler(store, radio, public, hosts, VisitorLimit() if public else None))
            threading.Thread(target=s.serve_forever, daemon=True).start()
    if "MESHWEB_CONTROL" in os.environ:
        control = ControlServer(os.environ["MESHWEB_CONTROL"], make_control(store, radio), os.environ.get("MESHWEB_CONTROL_GROUP"))
        threading.Thread(target=control.serve_forever, daemon=True).start()
    radio.run()


if __name__ == "__main__":
    main()
