"""Owns the USB connection: logs every packet and sends the auto-replies."""
import base64
import concurrent.futures
import logging
import queue
import threading
import time

import replies
from store import raw_json

log = logging.getLogger("radio")
MAX_TEXT = 200                     # bytes
TEXT_PORT = 1                      # portnums_pb2.PortNum.TEXT_MESSAGE_APP
TEXT_GAP_S = 2.5                   # the firmware drops a text that follows another within 2 s


class SendError(Exception):
    """Message for the owner explaining why nothing was sent."""


ERRORS = (Exception, SystemExit)   # the library calls sys.exit() for some errors


class Radio:
    def __init__(self, store, port, auto_reply=True, public_url=None):
        self.store, self.port, self.auto_reply, self.public_url = store, port, auto_reply, public_url
        self.iface = None
        self.my_num = None
        self.events = queue.Queue()
        self.lost = threading.Event()
        self.status = {"connected": False}
        self.preset = "?"
        self.text_gap, self.last_text = TEXT_GAP_S, None
        self.open_channel = False   # does channel 0 use the well-known default key?

    # -- connection -----------------------------------------------------------
    def run(self):
        from pubsub import pub
        # References are kept on self; pubsub holds listeners weakly.
        pub.subscribe(self.on_receive, "meshtastic.receive")
        pub.subscribe(self.on_lost, "meshtastic.connection.lost")
        threading.Thread(target=self.work, daemon=True).start()
        while True:
            try:
                self.connect()
                while not self.lost.wait(5):
                    self.refresh()
                log.warning("radio connection lost")
            except ERRORS as e:
                log.warning("radio not available: %s", e)
            self.status = {**self.status, "connected": False}
            iface, self.iface = self.iface, None
            if iface:
                try:
                    iface.close()
                except ERRORS as e:
                    log.warning("close failed: %s", e)
            time.sleep(10)

    def connect(self):
        from meshtastic.serial_interface import SerialInterface
        self.lost.clear()
        self.iface = SerialInterface(devPath=self.port)
        self.my_num = self.iface.myInfo.my_node_num
        lora = self.iface.localNode.localConfig.lora
        f = lora.DESCRIPTOR.fields_by_name
        region = f["region"].enum_type.values_by_number[lora.region].name
        preset = f["modem_preset"].enum_type.values_by_number[lora.modem_preset].name
        self.preset = f"{preset.title().replace('_', '')} {region}" if lora.use_preset else region
        self.open_channel = len(self.iface.localNode.channels[0].settings.psk) <= 1
        self.iface.localNode.setTime()   # as the phone apps do; the radio has no network time
        self.refresh()
        log.info("connected to %s, %s", self.status["name"], self.preset)

    def refresh(self):
        me = self.iface.getMyNodeInfo() or {}
        m = me.get("deviceMetrics", {})
        self.status = {
            "connected": True, "name": me.get("user", {}).get("longName"),
            "short": me.get("user", {}).get("shortName"), "id": me.get("user", {}).get("id"),
            "preset": self.preset, "battery": m.get("batteryLevel"),
            "channel_use": m.get("channelUtilization"), "tx_air": m.get("airUtilTx"),
            "firmware": self.iface.metadata.firmware_version if self.iface.metadata else None}

    def on_lost(self, interface):
        if interface is self.iface:
            self.lost.set()

    def nodes(self):
        iface = self.iface
        if not iface or not iface.nodes:
            return []
        return [{"id": n.get("user", {}).get("id"), "name": n.get("user", {}).get("longName"),
                 "short": n.get("user", {}).get("shortName"),
                 "model": n.get("user", {}).get("hwModel"), "last_heard": n.get("lastHeard"),
                 "snr": n.get("snr"), "hops": n.get("hopsAway"),
                 "battery": n.get("deviceMetrics", {}).get("batteryLevel")}
                for n in list(iface.nodes.values())]

    # -- packets --------------------------------------------------------------
    def on_receive(self, packet, interface):
        self.events.put((time.time(), packet))

    def work(self):
        """One thread handles packets in order, so a delivery report can never
        be processed before the reply it belongs to has been saved."""
        while True:
            t, packet = self.events.get()
            if callable(packet):   # an owner message; reports its own errors
                packet()
                continue
            try:
                self.handle(packet, t)
            except ERRORS:
                log.exception("packet handling failed")

    def handle(self, p, now):
        d = p.get("decoded") or {}
        port = d.get("portnum") or ("ENCRYPTED" if "encrypted" in p else "UNKNOWN")
        own = p.get("from") == self.my_num
        text = replies.text_of(p)
        duplicate = self.store.seen(p.get("from"), p.get("id"), now - 3600)
        row = self.store.add(
            time=now, direction="own" if own else "in", packet_id=p.get("id"), from_num=p.get("from"),
            from_id=p.get("fromId") or f"!{p.get('from', 0):08x}", from_name=self.name(p.get("from")),
            to_id=p.get("toId") or f"!{p.get('to', 0):08x}", channel=p.get("channel", 0), portnum=port,
            text=text, rssi=p.get("rxRssi"), snr=p.get("rxSnr", 0 if p.get("rxRssi") else None),
            hops=replies.hops(p), raw=raw_json(p), pki=int(bool(p.get("pkiEncrypted"))))
        if port == "ROUTING_APP" and d.get("requestId"):
            self.on_routing(d, own, p.get("from"), now)
        if text is None:
            return
        sender = f"!{p.get('from', 0):08x}"
        reason = replies.skip_reason(p, self.my_num, now, duplicate=duplicate,
                                     **self.store.reply_stats(sender, now))
        if reason is None and not self.auto_reply:
            reason = "auto-reply is switched off"
        if reason:
            self.store.set_status(row, "no reply: " + reason)
            return
        self.reply(p, sender, row, now)

    def on_routing(self, d, own, sender, now):
        err = (d.get("routing") or {}).get("errorReason", "NONE")
        if err != "NONE":
            status = "failed: " + err
        else:   # our own radio reports only that a neighbour repeated the packet
            status = "relayed, not confirmed" if own else "delivered"
        self.store.ack(d["requestId"], status)
        if err in replies.KEY_ERRORS:
            self.reply_in_public(d["requestId"], own, sender, now)

    def reply_in_public(self, packet_id, own, sender, now):
        """The firmware always encrypts direct messages with the receiver's own key. Without the right key, a
        newcomer would hear nothing, so repeat the reply once where the question was asked: on the channel."""
        o = self.store.failed_public_reply(packet_id)
        if not o or not (own or o["to_id"] == f"!{sender or 0:08x}") or now - o["asked_at"] > replies.MAX_AGE_S:
            return
        if self.store.reply_stats("^all", now)["global_hour"] >= replies.GLOBAL_HOUR:
            log.info("no public reply: hourly limit reached")
            return
        row = dict(time=time.time(), direction="out", from_num=self.my_num, from_id=self.status.get("id"),
                   from_name=self.status.get("name"), to_id="^all", channel=o["channel"],
                   portnum="TEXT_MESSAGE_APP", text=o["text"], reply_to=o["reply_to"], raw="{}")
        try:
            sent = self.transmit(self.iface.sendText, o["text"], destinationId=0xFFFFFFFF, wantAck=True,
                                 channelIndex=o["channel"], replyId=o["asked_packet"])
        except ERRORS as e:
            log.exception("public reply failed")
            self.store.add(**row, status=f"failed: {type(e).__name__}")
            return
        self.store.add(**row, packet_id=sent.id, status="sent, waiting")

    def transmit(self, send, *args, **kw):
        """Every text goes through here, on the one worker thread, so that the radio accepts it."""
        if self.last_text is not None:
            wait = self.last_text + self.text_gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        try:
            return send(*args, **kw)
        finally:
            self.last_text = time.monotonic()

    def reply(self, p, sender, row, now):
        text = replies.compose(p, self.status.get("short") or "?", self.preset, now, self.public_url)
        base = dict(time=time.time(), direction="out", from_num=self.my_num, from_id=self.status.get("id"),
                    from_name=self.status.get("name"), to_id=sender, channel=p.get("channel", 0),
                    portnum="TEXT_MESSAGE_APP", text=text, reply_to=row, raw="{}")
        try:
            sent = self.transmit(self.iface.sendText, text, destinationId=p["from"], wantAck=True,
                                 channelIndex=p.get("channel", 0), replyId=p.get("id"))
        except ERRORS as e:
            log.exception("reply failed")
            self.store.add(**base, status=f"failed: {type(e).__name__}")
            self.store.set_status(row, "reply failed")
            return
        self.store.add(**base, packet_id=sent.id, status="sent, waiting")
        self.store.set_status(row, "replied")

    # -- messages written by the owner ------------------------------------------
    def send(self, text, to=None, answer=None, timeout=20):
        """Broadcast, or send to a node, or answer a logged message the way it came. Returns the saved row."""
        fut = concurrent.futures.Future()

        def job():
            if not fut.set_running_or_notify_cancel():
                return
            try:
                fut.set_result(self._send(text, to, answer))
            except SendError as e:
                fut.set_exception(e)
            except ERRORS as e:
                log.exception("send failed")
                fut.set_exception(SendError(f"the radio refused it ({type(e).__name__})"))
        self.events.put((time.time(), job))
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError:
            if fut.cancel():
                raise SendError("the radio is busy; nothing was sent") from None
            raise SendError("no answer from the radio in time; it may or may not have been sent") from None

    def _send(self, text, to, answer):
        text = (text or "").strip()
        size = len(text.encode())
        if not text:
            raise SendError("the message is empty")
        if size > MAX_TEXT:
            raise SendError(f"too long: {size} bytes, the limit is {MAX_TEXT}")
        if not self.iface or not self.status["connected"]:
            raise SendError("the radio is not connected")
        dest, channel, reply_id = "^all", 0, None
        if answer is not None:
            row = self.store.get(answer)
            if not row or row["direction"] != "in":
                raise SendError("the message you are answering is not in the log")
            channel, reply_id = row["channel"], row["packet_id"]
            if row["to_id"] != "^all":
                dest = f"!{row['from_num']:08x}"
        elif to is not None:
            dest = self.find(to)
        num = 0xFFFFFFFF if dest == "^all" else int(dest[1:], 16)
        kw = dict(destinationId=num, wantAck=True, replyId=reply_id)
        if dest == "^all":
            sent = self.transmit(self.iface.sendText, text, channelIndex=channel, **kw)
        else:
            # Without this the radio may fall back to the channel key, which everybody has.
            key = self.public_key(num)
            if not key:
                raise SendError("no encryption key is known for that radio, so it would not be private")
            channel = 0
            sent = self.transmit(self.iface.sendData, text.encode(), portNum=TEXT_PORT, pkiEncrypted=True,
                                 publicKey=key, **kw)
        row = self.store.add(time=time.time(), direction="out", packet_id=sent.id, from_num=self.my_num,
                             from_id=self.status.get("id"), from_name=self.status.get("name"), to_id=dest,
                             channel=channel, portnum="TEXT_MESSAGE_APP", text=text, status="sent, waiting", raw="{}",
                             pki=int(dest != "^all"))
        return {"id": row, "to": dest, "to_name": None if dest == "^all" else self.name(num), "channel": channel}

    def find(self, who):
        """A node by !id or short name. Never guesses between two nodes with the same name."""
        known = [n for n in self.nodes() if n["id"]]
        hits = [n["id"] for n in known if n["id"].lower() == who.lower()] or \
               [n["id"] for n in known if (n["short"] or "").lower() == who.lower()]
        if not hits:
            raise SendError(f"no known radio called {who}")
        if len(hits) > 1:
            raise SendError(f"several radios are called {who}; use one of these IDs: {', '.join(hits[:5])}")
        if int(hits[0][1:], 16) == self.my_num:
            raise SendError("that is this radio")
        return hits[0]

    def user(self, num):
        iface = self.iface
        n = (iface.nodesByNum or {}).get(num) if iface else None
        return (n or {}).get("user", {})

    def name(self, num):
        return self.user(num).get("longName")

    def public_key(self, num):
        try:
            key = base64.b64decode(self.user(num).get("publicKey") or "", validate=True)
        except ValueError:
            return None
        return key if len(key) == 32 else None
