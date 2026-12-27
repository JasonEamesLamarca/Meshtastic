"""Pure rules for the auto-reply: whether to answer a packet, and with what."""
import time

MAX_BYTES = 200          # below Meshtastic's 233-byte payload limit
PREFIX = "Auto-reply"
MAX_AGE_S = 600          # don't answer messages the radio stored long ago
COOLDOWN_S = 60          # per sender
PER_SENDER_DAY = 20      # stops two bots answering each other forever
CONVERSATION_S = 1800    # no auto-reply to a private answer this soon after the owner wrote
# Failures that mean the two radios do not have each other's current encryption key.
KEY_ERRORS = {"NO_CHANNEL", "PKI_FAILED", "PKI_UNKNOWN_PUBKEY", "PKI_SEND_FAIL_PUBLIC_KEY"}
GLOBAL_HOUR = 20         # keeps airtime far below the EU868 10% limit


def text_of(packet):
    d = packet.get("decoded") or {}
    if d.get("portnum") != "TEXT_MESSAGE_APP":
        return None
    if isinstance(d.get("text"), str):
        return d["text"]
    p = d.get("payload")
    return p.decode("utf-8", "replace") if isinstance(p, bytes) else ""


def skip_reason(packet, my_num, now, *, duplicate, last_reply, sender_day, global_hour,
                last_manual=None):
    """None means: answer it. Otherwise why not (saved in the log)."""
    text = text_of(packet)
    if text is None:
        return "not a text message"
    if not packet.get("from") or packet["from"] == my_num:
        return "own message"
    if packet.get("viaMqtt"):
        return "arrived via internet (MQTT), not radio"
    if packet["decoded"].get("emoji"):
        return "reaction"
    if text.lstrip().lower().startswith(PREFIX.lower()):
        return "looks like another auto-reply"
    if duplicate:
        return "duplicate"
    if packet.get("rxTime") and now - packet["rxTime"] > MAX_AGE_S:
        return "too old"
    if last_manual is not None and packet.get("to") == my_num and now - last_manual < CONVERSATION_S:
        return "you are in conversation with this sender"
    if last_reply is not None and now - last_reply < COOLDOWN_S:
        return "cooldown for this sender"
    if sender_day >= PER_SENDER_DAY:
        return "daily limit for this sender"
    if global_hour >= GLOBAL_HOUR:
        return "hourly limit reached"
    return None


def hops(packet):
    if "hopStart" not in packet:
        return None
    return max(0, packet["hopStart"] - packet.get("hopLimit", 0))


def compose(packet, my_name, preset, now, url=None):
    """Reception details, as measured by our radio. Too long a text is cut before the last line, to keep the link whole."""
    h = hops(packet)
    out = [f"{PREFIX} from {my_name}: received " + time.strftime("%H:%M:%S %Z", time.localtime(now))]
    sig = []
    if packet.get("rxRssi"):
        # protobuf JSON leaves out zero values, so a missing SNR next to an RSSI is 0
        sig = [f"RSSI {packet['rxRssi']} dBm", f"SNR {packet.get('rxSnr', 0):g} dB"]
    if h == 0:
        out.append("direct, " + ", ".join(sig) if sig else "direct")
    elif h:
        relay = f" via ..{packet['relayNode'] & 0xff:02x}" if packet.get("relayNode") else ""
        out.append(f"{h} hop{'s' if h > 1 else ''}{relay}" + (", last hop " + ", ".join(sig) if sig else ""))
    elif sig:
        out.append(", ".join(sig))
    out.append(f"{preset}, {len(text_of(packet).encode())} B")
    last = f"Logged. Public messages: {url}" if url else "Logged; broadcasts are shown on the web."
    head = "\n".join(out).encode()[:max(0, MAX_BYTES - len(last.encode()) - 1)].decode("utf-8", "ignore")
    return f"{head}\n{last}"
