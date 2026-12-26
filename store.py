"""SQLite log of all traffic. One connection per call: used from several threads."""
import base64
import contextlib
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS packets(
  id INTEGER PRIMARY KEY, time REAL NOT NULL, direction TEXT NOT NULL,
  packet_id INTEGER, from_num INTEGER, from_id TEXT, from_name TEXT, to_id TEXT,
  channel INTEGER, portnum TEXT, text TEXT, rssi INTEGER, snr REAL, hops INTEGER,
  reply_to INTEGER, status TEXT, raw TEXT NOT NULL, pki INTEGER);
CREATE INDEX IF NOT EXISTS packets_time ON packets(time);
CREATE INDEX IF NOT EXISTS packets_pid ON packets(from_num, packet_id);
"""
COLS = ("time direction packet_id from_num from_id from_name to_id channel portnum text "
        "rssi snr hops reply_to status raw pki").split()   # pki: 1 = encrypted with the radios' own keys


# What the internet may see: broadcasts on the default channel, whose key is the same on
# every Meshtastic device. No direct messages, and nothing that could hold a position.
PUBLIC_COLS = "id time direction from_id from_name to_id channel portnum text rssi snr hops status".split()


def clean(v):
    """JSON-safe copy without the library's protobuf objects."""
    if isinstance(v, dict):
        return {str(k): clean(x) for k, x in v.items() if k != "raw"}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if isinstance(v, bytes):
        return base64.b64encode(v).decode()
    return v if isinstance(v, (str, int, float, bool, type(None))) else str(v)


def raw_json(packet):
    p = clean(packet)
    d = p.get("decoded")
    if d and d.get("portnum") == "ADMIN_APP":   # can carry keys and settings
        p["decoded"] = {"portnum": "ADMIN_APP", "note": "content not saved"}
    return json.dumps(p, ensure_ascii=False)


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            if "pki" not in [r["name"] for r in c.execute("PRAGMA table_info(packets)")]:
                c.execute("ALTER TABLE packets ADD COLUMN pki INTEGER")   # databases from before 2026-12-26

    @contextlib.contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def add(self, **row):
        with self.db() as c:
            return c.execute(f"INSERT INTO packets({','.join(COLS)}) VALUES({','.join('?' * len(COLS))})",
                             [row.get(k) for k in COLS]).lastrowid

    def set_status(self, row_id, status):
        with self.db() as c:
            c.execute("UPDATE packets SET status=? WHERE id=?", (status, row_id))

    def ack(self, packet_id, status):
        """Delivery result for something we sent. 'delivered' is final."""
        with self.db() as c:
            c.execute("UPDATE packets SET status=? WHERE direction='out' AND packet_id=? "
                      "AND status!='delivered'", (status, packet_id))

    def failed_public_reply(self, packet_id):
        """The private auto-reply with this packet number, if it failed, the message it answers was public,
        and it was not repeated in public yet. asked_at is the time of that message."""
        with self.db() as c:
            r = c.execute("SELECT o.*, i.time AS asked_at, i.packet_id AS asked_packet FROM packets o JOIN packets i ON i.id=o.reply_to "
                          "WHERE o.direction='out' AND o.packet_id=? AND o.to_id!='^all' AND o.status LIKE 'failed:%' "
                          "AND i.to_id='^all' AND NOT EXISTS(SELECT 1 FROM packets p WHERE p.reply_to=o.reply_to "
                          "AND p.direction='out' AND p.to_id='^all') ORDER BY o.id DESC LIMIT 1", (packet_id,)).fetchone()
            return dict(r) if r else None

    def seen(self, from_num, packet_id, since):
        with self.db() as c:
            return c.execute("SELECT 1 FROM packets WHERE direction='in' AND from_num=? AND packet_id=? "
                             "AND time>? LIMIT 1", (from_num, packet_id, since)).fetchone() is not None

    def get(self, row_id):
        with self.db() as c:
            r = c.execute("SELECT * FROM packets WHERE id=?", (row_id,)).fetchone()
            return dict(r) if r else None

    def prune(self, before):
        """Deletes everything older than this time. Returns how many rows."""
        with self.db() as c:
            return c.execute("DELETE FROM packets WHERE time<?", (before,)).rowcount

    def last_id(self):
        with self.db() as c:
            return c.execute("SELECT COALESCE(MAX(id),0) FROM packets").fetchone()[0]

    def texts_after(self, row_id, limit=50):
        with self.db() as c:
            return [dict(r) for r in c.execute(
                "SELECT id,time,from_id,from_name,to_id,channel,text,rssi,snr,hops,status,pki FROM packets "
                "WHERE id>? AND direction='in' AND portnum='TEXT_MESSAGE_APP' ORDER BY id LIMIT ?", (row_id, limit))]

    # Auto-replies have reply_to set; messages the owner sends do not.
    def reply_stats(self, to_id, now):
        with self.db() as c:
            last, day = c.execute("SELECT MAX(time), COUNT(CASE WHEN time>? THEN 1 END) FROM packets "
                                  "WHERE direction='out' AND reply_to IS NOT NULL AND to_id=?",
                                  (now - 86400, to_id)).fetchone()
            hour = c.execute("SELECT COUNT(*) FROM packets WHERE direction='out' AND reply_to IS NOT NULL "
                             "AND time>?", (now - 3600,)).fetchone()[0]
            manual = c.execute("SELECT MAX(time) FROM packets WHERE direction='out' AND reply_to IS NULL "
                               "AND to_id=?", (to_id,)).fetchone()[0]
        return {"last_manual": manual, "last_reply": last, "sender_day": day, "global_hour": hour}

    def query(self, kind="messages", q="", before=None, limit=100, public=False):
        where, args = [], []
        if public:
            where.append("channel=0 AND to_id='^all' AND direction!='own'")
        if kind == "messages":
            where.append("portnum='TEXT_MESSAGE_APP'")
        elif kind == "radio":
            where.append("direction!='own'")
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(text LIKE ? ESCAPE '\\' OR from_name LIKE ? ESCAPE '\\' OR from_id LIKE ? ESCAPE '\\' "
                         "OR to_id LIKE ? ESCAPE '\\' OR portnum LIKE ? ESCAPE '\\')")
            args += [like] * 5
        if before:
            where.append("id<?")
            args.append(before)
        sql = f"SELECT {','.join(PUBLIC_COLS) if public else '*'} FROM packets" + (" WHERE " + " AND ".join(where) if where else "")
        with self.db() as c:
            return [dict(r) for r in c.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit])]
