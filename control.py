"""Local control API for the owner's Telegram bot: read incoming texts and send messages.
Served only on a Unix socket: for this service, root and, if set, one system group (the bot's radio part)."""
import json
import grp
import os
import socketserver
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

from radio import SendError


class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path, handler, group=None):
        if os.path.exists(path):
            os.unlink(path)
        super().__init__(path, handler)
        os.chmod(path, 0o600)
        if group:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
            os.chmod(path, 0o660)


def make_control(store, radio):
    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/cursor":
                    return self.reply({"id": store.last_id()})
                if u.path == "/texts":
                    return self.reply(store.texts_after(int(q["after"])))
                if u.path == "/result":
                    row = store.get(int(q["id"]))
                    return self.reply({"status": row["status"] if row else None})
                if u.path == "/nodes":
                    return self.reply({"status": radio.status, "nodes": radio.nodes()})
            except (KeyError, ValueError, OverflowError):
                return self.reply({"error": "bad request"}, 400)
            self.reply({"error": "not found"}, 404)

        def do_POST(self):
            try:
                if self.path != "/send":
                    return self.reply({"error": "not found"}, 404)
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 20000)))
                self.reply(radio.send(body["text"], body.get("to"), body.get("answer")))
            except SendError as e:
                self.reply({"error": str(e)}, 409)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                self.reply({"error": "bad request"}, 400)

        def reply(self, obj, code=200):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    return Handler
