"""Try the web pages without a radio: python3 docs/demo.py
Runs invented packets through the real logging and auto-reply code. Nothing is transmitted.
Full page: http://127.0.0.1:18080   Public page: http://127.0.0.1:18081"""
import pathlib
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import LimitedServer, make_handler
from radio import Radio
from store import Store

ME, ALL = 0xA0000001, 0xFFFFFFFF
NODES = [  # number, name, short name, hardware, hops, SNR, battery, minutes since heard
    (ME, "Demo Base", "BASE", "T_ECHO", 0, None, 101, 0),
    (0xA0000002, "Alice Mobile", "ALCE", "TRACKER_T1000_E", 0, 7.5, 84, 2),
    (0xA0000003, "Hilltop Router", "HILL", "RAK4631", 0, 9.25, 100, 5),
    (0xA0000004, "Bob Bike", "BOB", "HELTEC_V3", 2, -3.5, 61, 9),
    (0xA0000005, "Harbour Weather", "WX01", "TBEAM", 1, 2.0, 97, 14),
    (0xA0000006, "Forest Cabin", "CABN", "T_DECK", 3, -11.75, 42, 31),
]
PACKETS = [  # minutes ago, sender, receiver, type, text, RSSI, SNR, hops
    (47, 0xA0000006, ALL, "TEXT_MESSAGE_APP", "Snow at the cabin, road still open", -118, -11.75, 3),
    (31, 0xA0000006, ALL, "NODEINFO_APP", None, -117, -11.5, 3),
    (24, 0xA0000004, ALL, "TEXT_MESSAGE_APP", "Radio check from the bike path, anyone there?", -109, -3.5, 2),
    (14, 0xA0000005, ALL, "TELEMETRY_APP", None, -101, 2.0, 1),
    (9, 0xA0000004, ALL, "POSITION_APP", None, -110, -4.0, 2),
    (6, 0xA0000002, ME, "TEXT_MESSAGE_APP", "Did my test message arrive?", -72, 7.5, 0),
    (5, 0xA0000003, ALL, "TELEMETRY_APP", None, -64, 9.25, 0),
    (2, 0xA0000002, ALL, "TEXT_MESSAGE_APP", "Hello mesh! First day with this tracker \U0001F44B", -75, 7.25, 0),
]


class FakeRadio:
    def __init__(self, now):
        self.sent = 0x100
        self.nodesByNum = {n: {"num": n, "user": {"id": f"!{n:08x}", "longName": name, "shortName": short, "hwModel": hw},
                               "hopsAway": hops, "snr": snr, "lastHeard": int(now - ago * 60), "deviceMetrics": {"batteryLevel": bat}}
                           for n, name, short, hw, hops, snr, bat, ago in NODES}
        self.nodes = {v["user"]["id"]: v for v in self.nodesByNum.values()}

    def sendText(self, *a, **k):
        self.sent += 1
        return types.SimpleNamespace(id=self.sent)


def fill(store, radio, now):
    for i, (ago, sender, to, port, text, rssi, snr, hops) in enumerate(PACKETS, 1):
        t = now - ago * 60
        decoded = {"portnum": port, **({"text": text} if text else {})}
        radio.handle({"id": i, "from": sender, "to": to, "fromId": f"!{sender:08x}", "toId": "^all" if to == ALL else f"!{to:08x}",
                      "decoded": decoded, "rxTime": int(t), "rxRssi": rssi, "rxSnr": snr, "hopStart": 3, "hopLimit": 3 - hops,
                      "pkiEncrypted": to != ALL}, t)
        with store.db() as c:   # replies are saved with the current time; move them to the invented one
            c.execute("UPDATE packets SET time=?, status='delivered' WHERE direction='out' AND time>?", (t + 3, now - 1))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        now = time.time()
        store = Store(tmp + "/demo.db")
        radio = Radio(store, "none")
        radio.iface, radio.my_num = FakeRadio(now), ME
        radio.preset, radio.open_channel = "LongFast EU_868", True
        radio.status = {"connected": True, "name": "Demo Base", "short": "BASE", "id": f"!{ME:08x}", "preset": radio.preset, "channel_use": 3.4}
        fill(store, radio, now)
        for port, public in ((18080, False), (18081, True)):
            server = LimitedServer(("127.0.0.1", port), make_handler(store, radio, public))
            threading.Thread(target=server.serve_forever, daemon=True).start()
        print("Full page: http://127.0.0.1:18080\nPublic page: http://127.0.0.1:18081\nCtrl+C stops the demo.", flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
