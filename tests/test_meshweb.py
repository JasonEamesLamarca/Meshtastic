import base64, json, pathlib, sys, tempfile, threading, types, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import replies
from app import LimitedServer, VisitorLimit, csv_safe, make_handler, visitor
from radio import TEXT_GAP_S, Radio
from store import Store

ME, BOB, NOW = 1, 0xAB12CD34, 1_800_000_000
KEY = b"k" * 32


def msg(text="hello", pid=7, **kw):
    return {"from": BOB, "to": 0xFFFFFFFF, "fromId": "!ab12cd34", "toId": "^all", "id": pid,
            "rxRssi": -97, "rxSnr": 6.25, "hopStart": 7, "hopLimit": 5, "relayNode": 0x4C4, "rxTime": NOW,
            "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": text, "payload": text.encode()}, **kw}


class FakeIface:
    nodesByNum = {BOB: {"user": {"longName": "Bob", "publicKey": base64.b64encode(KEY).decode()}}, 5: {"user": {"longName": "NoKey"}}}
    def __init__(self): self.sent = []; self.fail = None
    def sendText(self, text, **kw):
        if self.fail: raise self.fail
        self.sent.append((text, kw)); return types.SimpleNamespace(id=1000 + len(self.sent))
    def sendData(self, data, **kw): return self.sendText(data.decode(), **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name + "/t.db")
        self.r = Radio(self.store, "none"); self.r.my_num = ME; self.r.iface = FakeIface()
        self.r.status = {"connected": True, "short": "TST1", "id": "!00000001", "name": "Me"}
        self.r.preset = "LongFast EU_868"; self.r.text_gap = 0   # no waiting; test_radio_accepts_the_texts uses the real gap
    def out(self): return [x for x in self.store.query("all") if x["direction"] == "out"]
    def last_in(self): return [x for x in self.store.query("all") if x["direction"] == "in"][0]


class Compose(unittest.TestCase):
    def test_details(self):
        t = replies.compose(msg(), "TST1", "LongFast EU_868", NOW)
        for s in ("RSSI -97 dBm", "SNR 6.25 dB", "2 hops via ..c4", "LongFast EU_868", "5 B", "Logged"): self.assertIn(s, t)
    def test_direct_and_zero_snr(self):
        p = msg(hopLimit=7); del p["rxSnr"]
        t = replies.compose(p, "X", "P", NOW); self.assertIn("direct", t); self.assertIn("SNR 0 dB", t)
    def test_missing_hop_limit_means_zero(self):
        p = msg(); del p["hopLimit"]; self.assertEqual(replies.hops(p), 7)
    def test_unknown_hops(self):
        p = msg(); del p["hopStart"]; t = replies.compose(p, "X", "P", NOW)
        self.assertNotIn("direct", t); self.assertNotIn("hop", t)
    def test_size_limit(self):
        self.assertLessEqual(len(replies.compose(msg(), "📡" * 90, "P", NOW).encode()), 200)
    def test_link_to_the_public_page(self):
        url = "https://mesh.example.org"
        self.assertTrue(replies.compose(msg(), "X", "P", NOW, url).endswith("\nLogged. Public messages: " + url))
        self.assertNotIn("http", replies.compose(msg(), "X", "P", NOW))
        for name in ("CG47", "📡" * 90):   # the longest details, and too long a name: never cut the link
            t = replies.compose(msg("x" * 200, rxRssi=-120, rxSnr=-12.25), name, "LongModerate EU_868", NOW, url)
            self.assertTrue(t.endswith(url)); self.assertLessEqual(len(t.encode()), 200)
        self.assertIn("LongModerate EU_868, 200 B", replies.compose(msg("x" * 200, rxRssi=-120, rxSnr=-12.25), "CG47", "LongModerate EU_868", NOW, url))
    def test_replies_carry_the_link(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            r = Radio(Store(d + "/t.db"), "none", public_url="https://mesh.example.org"); r.my_num = ME; r.iface = FakeIface()
            r.handle(msg(), NOW); self.assertIn("https://mesh.example.org", r.iface.sent[0][0])


class Replying(Base):
    def test_broadcast_answered_privately_to_sender(self):
        self.r.handle(msg(), NOW)
        text, kw = self.r.iface.sent[0]
        self.assertEqual((kw["destinationId"], kw["replyId"], kw["wantAck"]), (BOB, 7, True))
        self.assertEqual(self.last_in()["status"], "replied"); self.assertEqual(self.last_in()["from_name"], "Bob")
    def test_not_answered(self):
        react = msg("👍"); react["decoded"]["emoji"] = 1
        tele = msg(); tele["decoded"] = {"portnum": "TELEMETRY_APP", "payload": b"\x01"}
        for p in (msg(**{"from": ME}), msg(viaMqtt=True), msg("auto-reply from Z"), msg(rxTime=NOW - 601), react, tele,
                  {"from": BOB, "to": ME, "id": 5, "encrypted": "xx"}):
            self.r.handle(p, NOW)
        self.assertEqual(self.r.iface.sent, []); self.assertEqual(len(self.store.query("all")), 7)
    def test_duplicate_and_cooldown(self):
        import time; t = time.time()
        self.r.handle(msg(rxTime=t), t); self.r.handle(msg(rxTime=t), t + 100); self.r.handle(msg(pid=8, rxTime=t), t + 5)
        self.assertEqual(len(self.r.iface.sent), 1); self.assertIn("cooldown", self.last_in()["status"])
        self.r.handle(msg(pid=9, rxTime=t + 100), t + 100); self.assertEqual(len(self.r.iface.sent), 2)
    def test_limits(self):
        k = dict(duplicate=False, last_reply=None, sender_day=0, global_hour=0)
        self.assertIsNone(replies.skip_reason(msg(), ME, NOW, **k))
        self.assertIn("daily", replies.skip_reason(msg(), ME, NOW, **{**k, "sender_day": 20}))
        self.assertIn("hourly", replies.skip_reason(msg(), ME, NOW, **{**k, "global_hour": 20}))
    def test_switched_off(self):
        self.r.auto_reply = False; self.r.handle(msg(), NOW)
        self.assertEqual(self.r.iface.sent, []); self.assertIn("switched off", self.last_in()["status"])
    def test_send_failure_recorded(self):
        for i, e in enumerate((OSError("unplugged"), SystemExit(1))):   # the library may call sys.exit()
            self.r.iface.fail = e
            with self.assertLogs("radio"): self.r.handle(msg(pid=50 + i), NOW + 100 * i)
            self.assertEqual(self.out()[0]["status"], "failed: " + type(e).__name__)


class Delivery(Base):
    def ack(self, frm, err="NONE"):
        self.r.handle({"from": frm, "to": ME, "id": 99, "decoded": {"portnum": "ROUTING_APP", "requestId": 1001,
                       "routing": {"errorReason": err}, "payload": b""}}, NOW)
        return self.out()[0]["status"]
    def test_states(self):
        self.r.handle(msg(), NOW); self.assertEqual(self.out()[0]["status"], "sent, waiting")
        self.assertEqual(self.ack(ME), "relayed, not confirmed"); self.assertEqual(self.ack(BOB), "delivered")
        self.assertEqual(self.ack(ME, "MAX_RETRANSMIT"), "delivered")
    def test_failure(self):
        self.r.handle(msg(), NOW); self.assertEqual(self.ack(ME, "MAX_RETRANSMIT"), "failed: MAX_RETRANSMIT")


class PublicFallback(Base):
    """A private auto-reply that fails because of keys is repeated once on the channel, if the question was public."""
    def nak(self, frm, err, now=NOW + 5, request=1001):
        self.r.handle({"from": frm, "to": ME, "id": 99, "decoded": {"portnum": "ROUTING_APP", "requestId": request,
                       "routing": {"errorReason": err}, "payload": b""}}, now)
    def test_key_problem_is_answered_on_the_channel(self):
        # the first is our own radio refusing to send, the others are the receiver's answer
        for i, (frm, err) in enumerate(((ME, "PKI_SEND_FAIL_PUBLIC_KEY"), (ME, "PKI_FAILED"), (BOB, "NO_CHANNEL"), (BOB, "PKI_UNKNOWN_PUBKEY"))):
            with self.subTest(err):
                self.setUp(); self.r.handle(msg(channel=2), NOW); self.nak(frm, err)
                (first, _), (text, kw) = self.r.iface.sent
                self.assertEqual((kw["destinationId"], kw["channelIndex"], kw["replyId"]), (0xFFFFFFFF, 2, 7)); self.assertEqual(text, first)
                new, old = self.out()
                self.assertEqual((new["to_id"], new["channel"], new["reply_to"], new["status"]), ("^all", 2, old["reply_to"], "sent, waiting"))
                self.assertEqual(old["status"], "failed: " + err)
    def test_radio_accepts_the_texts(self):
        """The firmware silently drops a text that follows another within 2 s, as after its own immediate refusal."""
        self.r.text_gap = TEXT_GAP_S; clock = [100.0]; dropped = []; last = [None]; real = self.r.iface.sendText
        def send(text, **kw):
            if last[0] is not None and clock[0] - last[0] < 2: dropped.append(text)
            last[0] = clock[0]; return real(text, **kw)
        self.r.iface.sendText = send
        with mock.patch("radio.time.monotonic", lambda: clock[0]), mock.patch("radio.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            self.r.handle(msg(), NOW); self.nak(ME, "PKI_SEND_FAIL_PUBLIC_KEY")   # private, then public
            self.r._send("hello", None, None)                                      # owner, to everyone
            self.r.iface.nodes = {"b": {"user": {"id": "!ab12cd34"}}}
            self.r._send("hi", "!ab12cd34", None)                                  # owner, to one radio
            self.r.handle(msg(id=8, **{"from": 5}), NOW + 9)                       # reply to somebody else
            self.assertEqual((len(self.r.iface.sent), dropped), (5, []))
            clock[0] += 60; before = clock[0]; self.r._send("later", None, None)
            self.assertEqual(clock[0], before)                                     # no needless wait
    def test_only_once(self):
        self.r.handle(msg(), NOW)
        for frm in (ME, BOB, BOB): self.nak(frm, "NO_CHANNEL")
        self.nak(ME, "NO_CHANNEL", request=1002)   # the public reply itself fails
        self.assertEqual(len(self.r.iface.sent), 2)
    def test_other_failures_stay_private(self):
        self.r.handle(msg(), NOW)
        for frm, err in ((ME, "MAX_RETRANSMIT"), (BOB, "NONE"), (BOB, "NO_CHANNEL")): self.nak(frm, err)
        self.assertEqual(len(self.r.iface.sent), 1)   # the last came after "delivered"
    def test_another_radio_cannot_trigger_it(self):
        self.r.handle(msg(), NOW); self.nak(5, "NO_CHANNEL"); self.assertEqual(len(self.r.iface.sent), 1)
    def test_private_question_never_answered_in_public(self):
        self.r.handle(msg(to=ME, toId="!00000001"), NOW); self.nak(BOB, "NO_CHANNEL")
        self.assertEqual(len(self.r.iface.sent), 1)
    def test_owner_message_never_repeated_in_public(self):
        self.r.iface.nodes = {"b": {"user": {"id": "!ab12cd34"}}}
        self.r._send("secret", "!ab12cd34", None); self.nak(BOB, "NO_CHANNEL")
        self.assertEqual(len(self.r.iface.sent), 1)
    def test_too_late_or_hourly_limit(self):
        import time
        self.r.handle(msg(), NOW); self.nak(BOB, "NO_CHANNEL", NOW + 601); self.assertEqual(len(self.r.iface.sent), 1)
        self.setUp(); t = time.time(); self.r.handle(msg(rxTime=t), t)
        for _ in range(19): self.store.add(time=t, direction="out", to_id="!1", reply_to=1, raw="{}")
        self.nak(BOB, "NO_CHANNEL", t + 5); self.assertEqual(len(self.r.iface.sent), 1)
    def test_send_failure_recorded(self):
        self.r.handle(msg(), NOW); self.r.iface.fail = OSError("unplugged")
        with self.assertLogs("radio"): self.nak(BOB, "NO_CHANNEL")
        self.assertEqual((self.out()[0]["to_id"], self.out()[0]["status"]), ("^all", "failed: OSError"))
        self.assertEqual(self.last_in()["portnum"], "ROUTING_APP")


class Web(Base):
    def setUp(self):
        super().setUp()
        s = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, self.r))
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close); self.addCleanup(s.shutdown); self.url = f"http://127.0.0.1:{s.server_port}"
    def get(self, p): return urllib.request.urlopen(self.url + p, timeout=5).read().decode()
    def test_pages(self):
        self.r.handle(msg("=1+1 100%"), NOW)
        self.assertIn("<title>", self.get("/")); self.assertTrue(json.loads(self.get("/api/status"))["connected"])
        self.assertEqual(len(json.loads(self.get("/api/packets"))), 2)
        self.assertEqual(len(json.loads(self.get("/api/packets?q=100%25"))), 1)
        self.assertIn("'=1+1", self.get("/export.csv")); self.assertEqual(csv_safe(""), "")
    def test_errors_and_read_only(self):
        for req, code in ((self.url + "/api/packets?before=x", 400), (self.url + "/etc/passwd", 404),
                          (urllib.request.Request(self.url + "/api/packets", data=b"x"), 501)):
            with self.assertRaises(urllib.error.HTTPError) as c: urllib.request.urlopen(req, timeout=5)
            self.assertEqual(c.exception.code, code); c.exception.close()


class Public(Base):
    def setUp(self):
        super().setUp(); self.r.open_channel = True
        self.r.status.update(battery=50, firmware="9.9")
        self.r.iface.nodes = {"a": {"user": {"id": "!1", "longName": "N", "hwModel": "HW"}, "position": {"latitude": 41.5}}}
        self.r.handle(msg("open hello"), NOW)                                   # also creates a private reply
        self.r.handle(msg("SECRET dm", pid=20, to=ME, toId="!00000001"), NOW)
        self.r.handle(msg("SECRET ch", pid=21, channel=1), NOW)
        self.r.handle({**msg(pid=22), "decoded": {"portnum": "POSITION_APP", "payload": b"SECRET",
                       "position": {"latitude": 41.5}}}, NOW)
        self.s = LimitedServer(("127.0.0.1", 0), make_handler(self.store, self.r, True))
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
        self.addCleanup(self.s.server_close); self.addCleanup(self.s.shutdown); self.url = f"http://127.0.0.1:{self.s.server_port}"
    get = Web.get
    def test_private_things_never_leave(self):
        for p in ("/api/packets", "/export.csv"):
            for a in ("", "?kind=all", "?kind=radio", "?kind=zzz", "?q=SECRET", "?kind=all&q=SECRET", "?kind=all&public=0", "?kind=all&q=Auto"):
                t = self.get(p + a)
                for bad in ("SECRET", "41.5", "Auto-reply", '"raw"', "payload"): self.assertNotIn(bad, t, p + a)
        self.assertIn("open hello", self.get("/api/packets")); self.assertIn("POSITION_APP", self.get("/api/packets?kind=radio"))
        t = self.get("/api/nodes") + self.get("/api/status")
        for bad in ("41.5", "HW", "9.9", "battery"): self.assertNotIn(bad, t)
    def test_private_channel_key_hides_everything(self):
        self.r.open_channel = False; self.assertEqual(json.loads(self.get("/api/packets?kind=all")), [])
    def test_full_server_refuses_then_recovers(self):
        for _ in range(32): self.s.slots.acquire()
        with self.assertRaises(Exception): self.get("/api/status")
        for _ in range(32): self.s.slots.release()
        self.assertIn("connected", self.get("/api/status"))


class Owner(Base):
    """Messages the owner writes, through the control socket."""
    def setUp(self):
        super().setUp()
        import control
        self.r.iface.nodes = {i: {"user": {"id": i, "shortName": s, "longName": s}} for i, s in
                              (("!ab12cd34", "BOB"), ("!00000002", "DUP"), ("!00000003", "dup"), ("!00000001", "TST1"), ("!00000005", "NOKEY"))}
        self.path = self.tmp.name + "/c.sock"
        self.s = control.ControlServer(self.path, control.make_control(self.store, self.r))
        for t in (self.s.serve_forever, self.r.work): threading.Thread(target=t, daemon=True).start()
        self.addCleanup(self.s.server_close); self.addCleanup(self.s.shutdown)
    def call(self, path, body=None):
        import http.client, socket
        c = http.client.HTTPConnection("x"); c.sock = socket.socket(socket.AF_UNIX); c.sock.connect(self.path)
        c.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body))
        r = c.getresponse(); d = json.loads(r.read()); c.close(); return r.status, d
    def test_socket_is_private(self):
        import os; self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
    def test_broadcast_dm_and_result(self):
        code, d = self.call("/send", {"text": "hi all"}); self.assertEqual((code, d["to"]), (200, "^all"))
        self.assertEqual(self.r.iface.sent[0][1]["destinationId"], 0xFFFFFFFF)
        code, d = self.call("/send", {"text": "hi", "to": "bob"}); self.assertEqual((d["to"], d["to_name"]), ("!ab12cd34", "Bob"))
        self.r.handle({"from": BOB, "to": ME, "id": 99, "decoded": {"portnum": "ROUTING_APP", "requestId": 1002,
                       "routing": {}, "payload": b""}}, NOW)
        self.assertEqual(self.call(f"/result?id={d['id']}")[1]["status"], "delivered")
    def test_answer_goes_back_the_way_it_came(self):
        self.r.auto_reply = False
        for m, dest, ch in ((msg(pid=1, channel=2), 0xFFFFFFFF, 2), (msg(pid=2, to=ME, toId="!00000001"), BOB, 0)):
            self.r.handle(m, NOW); row = self.call("/texts?after=0")[1][-1]["id"]
            self.assertEqual(self.call("/send", {"text": "re", "answer": row})[0], 200); k = self.r.iface.sent[-1][1]
            self.assertEqual((k["destinationId"], k.get("channelIndex", 0), k["replyId"]), (dest, ch, m["id"]))
            self.assertEqual((k.get("pkiEncrypted"), k.get("publicKey")), (True, KEY) if dest == BOB else (None, None))
    def test_refusals_send_nothing(self):
        for b, part in (({"text": " "}, "empty"), ({"text": "é" * 101}, "too long"), ({"text": "x", "to": "nobody"}, "no known"),
                        ({"text": "x", "to": "DUP"}, "several"), ({"text": "x", "to": "TST1"}, "this radio"), ({"text": "x", "to": "NOKEY"}, "no encryption key"),
                        ({"text": "x", "answer": 999}, "not in the log"), ({}, "bad request"), ([1], "bad request")):
            code, d = self.call("/send", b); self.assertIn(code, (400, 409)); self.assertIn(part, d["error"])
        self.r.status["connected"] = False; self.assertIn("not connected", self.call("/send", {"text": "x"})[1]["error"])
        self.assertEqual(self.r.iface.sent, [])
    def test_encryption_of_received_messages_is_reported(self):
        self.r.auto_reply = False
        for i, kw in enumerate(({}, {"pkiEncrypted": True})):
            self.r.handle(msg(pid=30 + i, to=ME, toId="!00000001", **kw), NOW)
        self.assertEqual([x["pki"] for x in self.call("/texts?after=0")[1]], [0, 1])
    def test_huge_numbers_and_group(self):
        import control, grp, os
        self.assertEqual(self.call("/texts?after=" + "9" * 30)[0], 400); self.assertEqual(self.call("/send", {"text": "x", "answer": 10**30})[0], 409)
        s = control.ControlServer(self.tmp.name + "/g.sock", None, grp.getgrgid(os.getgid()).gr_name); self.addCleanup(s.server_close)
        self.assertEqual(os.stat(self.tmp.name + "/g.sock").st_mode & 0o777, 0o660)
    def test_owner_messages_do_not_use_up_auto_replies(self):
        for _ in range(25): self.call("/send", {"text": "x"})
        self.assertEqual(self.store.reply_stats("!ab12cd34", NOW)["global_hour"], 0)
    def test_no_auto_reply_inside_a_conversation(self):
        import time; t = time.time(); self.call("/send", {"text": "hi", "to": "BOB"})
        self.r.handle(msg(pid=5, to=ME, toId="!00000001", rxTime=t), t + 5); self.assertIn("conversation", self.last_in()["status"])
        self.r.handle(msg(pid=6, rxTime=t), t + 6); self.assertEqual(self.last_in()["status"], "replied")
    def test_not_available_on_the_web(self):
        for public in (False, True):
            s = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, self.r, public))
            threading.Thread(target=s.serve_forever, daemon=True).start(); u = f"http://127.0.0.1:{s.server_port}/"
            for req in (u + "texts?after=0", u + "cursor", urllib.request.Request(u + "send", data=b'{"text":"x"}')):
                with self.assertRaises(urllib.error.HTTPError) as c: urllib.request.urlopen(req, timeout=5)
                c.exception.close()
            s.shutdown(); s.server_close()
        self.assertEqual(self.r.iface.sent, [])


class Hardening(Base):
    def serve(self, *a):
        s = LimitedServer(("127.0.0.1", 0), make_handler(self.store, self.r, *a))
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close); self.addCleanup(s.shutdown); return s.server_port
    def get(self, port, path="/", **headers):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()}); r = c.getresponse(); r.read(); c.close(); return r.status
    def test_foreign_host_names_are_refused(self):
        p = self.serve(False, {"192.0.2.10:8080", "meshweb:8080"})
        for h, code in (("192.0.2.10:8080", 200), ("MESHWEB:8080", 200), ("evil.example", 421), ("evil.example:8080", 421), ("", 421)):
            for path in ("/", "/api/packets", "/export.csv"): self.assertEqual(self.get(p, path, Host=h), code, h)
    def test_bad_numbers_are_refused_cleanly(self):
        p = self.serve(True)
        for v in ("9" * 30, "-1", "0", "9" * 5000, "x"): self.assertEqual(self.get(p, "/api/packets?before=" + v), 400)
        self.assertEqual(self.get(p, "/api/packets?before=" + str(2**63 - 1)), 200)
    def test_one_visitor_cannot_use_everything(self):
        now = [0.0]; p = self.serve(True, None, VisitorLimit(120, 30, lambda: now[0]))
        codes = [self.get(p, "/api/status", X_Real_IP="203.0.113.5") for _ in range(40)]
        self.assertEqual((codes.count(200), codes.count(429)), (30, 10))
        self.assertEqual(self.get(p, X_Real_IP="203.0.113.6"), 200)
        now[0] = 5; self.assertEqual([self.get(p, "/export.csv", X_Real_IP="203.0.113.5") for _ in range(2)], [200, 429])
    def test_visitor_limit_memory_and_names(self):
        now = [0.0]; v = VisitorLimit(clock=lambda: now[0])
        for i in range(5000): v.allow(i)
        now[0] = 100; v.allow("x"); self.assertEqual(len(v.seen), 1)
        self.assertEqual(visitor("2001:db8::1"), visitor("2001:db8::ffff")); self.assertEqual(visitor("junk"), visitor(None))
    def test_old_packets_are_deleted(self):
        self.r.handle(msg(pid=1), NOW - 400 * 86400); self.r.handle(msg(pid=2), NOW)
        self.store.prune(NOW - 365 * 86400); self.assertNotIn(1, [x["packet_id"] for x in self.store.query("all")]); self.assertIn(2, [x["packet_id"] for x in self.store.query("all")])
    def test_old_database_is_upgraded(self):
        import sqlite3; p = self.tmp.name + "/old.db"; c = sqlite3.connect(p)
        import store; c.executescript(store.SCHEMA.replace(", pki INTEGER", "")); c.execute("INSERT INTO packets(time,direction,raw) VALUES(1,'in','{}')"); c.commit(); c.close()
        for _ in range(2): self.assertIsNone(Store(p).query("all")[0]["pki"])


class Saving(Base):
    def test_admin_content_never_saved(self):
        self.r.handle({"from": ME, "to": ME, "id": 3, "decoded": {"portnum": "ADMIN_APP", "payload": b"KEY",
                       "admin": {"secret": "KEY"}}}, NOW)
        self.assertNotIn("KEY", self.store.query("all")[0]["raw"].replace("note", ""))


if __name__ == "__main__": unittest.main()
