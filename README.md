# Meshtastic listener, auto-reply and web log

**Turn one USB-connected [Meshtastic](https://meshtastic.org) radio and a small Linux server into a listening post for your local LoRa
mesh:** it logs every packet, answers people who test their radio with real reception details, and shows the traffic on a web page that is
safe to publish.

[![Live example](https://img.shields.io/badge/live_example-meshtastic.xydirect.com-17643f)](https://meshtastic.xydirect.com)
![Python 3.13](https://img.shields.io/badge/python-3.13-3776ab)
![meshtastic 2.7.11](https://img.shields.io/badge/meshtastic_library-2.7.11-67ea94)
![Linux with systemd](https://img.shields.io/badge/linux-systemd-444444)
[![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/full-dark.png">
  <img src="docs/images/full-light.png" alt="Log page with received messages, telemetry and automatic answers, with signal strength and hops" width="800">
</picture>

<sub>Screenshots show invented demo data.</sub>

## Live example
**https://meshtastic.xydirect.com** is the public page of a running installation: a LILYGO T-Echo on LongFast EU_868. It is read-only and
needs no login. How much you see there depends on who is on the air nearby.

## Why
You send "test" with a new Meshtastic radio and hear nothing. Did it work? With this service in range, you get an answer like this:

```
Auto-reply from BASE: received 19:02:14 CET
2 hops, last hop RSSI -109 dBm, SNR -3.5 dB
LongFast EU_868, 45 B
Logged; broadcasts are shown on the web.
```

## Features
- **Logs everything the radio receives**: text, telemetry, positions, node information and routing, with RSSI, SNR, hops and the full packet
- **Answers text messages** with reception details, with strict limits to keep airtime low
- **Two web pages**: a full one for your own network and a filtered one for the internet, with search, CSV download, light and dark mode
- **Sending for local programs** through a Unix socket, for example a chat bot. The web pages cannot send
- **Small**: one Python process, SQLite, one HTML file. No web framework, no build step, no cloud, no MQTT
- **Locked down**: no root rights, no outgoing internet, pinned packages with checksums

## Try it without a radio
Needs only Python on Linux or macOS. It runs invented packets through the real logging and auto-reply code and transmits nothing:
```
git clone https://github.com/JasonEamesLamarca/Meshtastic.git
cd Meshtastic
python3 docs/demo.py
```
Then open http://127.0.0.1:18080 (full page) or http://127.0.0.1:18081 (public page).

## Architecture
```mermaid
flowchart TB
    mesh(("LoRa mesh")) <-->|radio| dev["Meshtastic radio"]
    dev <-->|USB serial| radio

    subgraph server["Linux server: one Python process"]
        radio["radio.py<br>connection and packet queue"]
        replies["replies.py<br>answer or not, and with what"]
        db[("store.py<br>SQLite log")]
        full["app.py, port 8080<br>full page"]
        public["app.py, port 8081<br>filtered page"]
        control["control.py<br>Unix socket"]
        radio <--> replies
        radio --> db
        db --> full
        db -->|"open-channel broadcasts only"| public
        control -->|"send"| radio
        db --> control
    end

    full --> lan["Browsers on your own network"]
    public --> proxy["HTTPS reverse proxy"] --> web["Internet visitors"]
    bot["Optional local program,<br>such as a chat bot"] <--> control
```

| File | Job |
|---|---|
| `radio.py` | Owns the USB port, handles packets one at a time in order, reconnects by itself, sends |
| `replies.py` | Pure rules: whether to answer a message and what to say |
| `store.py` | SQLite log, search, and the filter for the public page |
| `app.py` | Both web pages, the JSON data behind them, visitor limits, cleaning up old entries |
| `control.py` | Unix socket for local programs that read or send messages |
| `index.html` | The whole user interface |

### What happens to a message
```mermaid
sequenceDiagram
    participant S as Someone's radio
    participant R as Your radio
    participant P as radio.py
    participant D as SQLite log
    participant W as Web page
    S->>R: "Radio check, anyone there?"
    R->>P: Packet with RSSI, SNR and hops
    P->>D: Save it
    P->>P: Check the reply rules
    alt Answer allowed
        P->>R: Reception details, to the sender
        R->>S: Auto-reply
        P->>D: Save the answer and its delivery status
        opt Private answer fails for lack of the right key, question was public
            P->>R: Same answer once, on the channel
        end
    else Limit, duplicate, reaction, MQTT or another auto-reply
        P->>D: Save the reason for not answering
    end
    W->>D: Ask for news every 5 seconds
```

### What each page shows
| | Full page (8080) | Public page (8081) |
|---|---|---|
| Meant for | your own network only, no login | the internet, through an HTTPS reverse proxy |
| Broadcasts on the default channel | yes | yes |
| Direct messages, including private auto-replies | yes | no |
| Positions, telemetry values, full packets | yes | no, only that such a packet was heard |
| Radios heard (nodes) | yes, with battery and hardware | name, ID, signal, hops and last contact |

**Never publish port 8080.** Let your firewall admit only your own network to 8080 and only the reverse proxy to 8081.
If channel 0 gets a private key, the public message list goes empty.

<details>
<summary>More screenshots: public page and node list</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/public-dark.png">
  <img src="docs/images/public-light.png" alt="Public page with broadcasts only" width="800">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/nodes-dark.png">
  <img src="docs/images/nodes-light.png" alt="List of radios heard, with hops, signal, battery and hardware" width="800">
</picture>

</details>

## Status
In use with one LILYGO T-Echo (firmware 2.7.26, EU_868). Other radios supported by the Meshtastic Python library should work over USB
but are not tested. Tested over the air with a LILYGO T-Deck: receiving, the private auto-reply and the public fallback all arrive.

## Install
Needs Linux with systemd and Python 3.13 (the version it is tested with). As root, in this folder:
```
groupadd --system meshctl
mkdir -p /opt/meshweb/app
cp *.py index.html /opt/meshweb/app/
python3 -m venv /opt/meshweb/venv
/opt/meshweb/venv/bin/python -m pip install --upgrade 'pip>=26.2'
/opt/meshweb/venv/bin/python -m pip install --require-hashes --no-deps -r requirements.txt
cp deploy/meshweb.service /etc/systemd/system/     # then put in your own values
systemctl daemon-reload && systemctl enable --now meshweb
```
Update `pip` first, also when rebuilding: a new environment starts with the older version that comes with Python (25.1.1 on Debian 13),
which has known vulnerabilities. The packages have exact versions and checksums. `deploy/meshtastic.caddy` is an example for the public page.

If your radio appears as `/dev/ttyUSB0` instead of `/dev/ttyACM0`, change `DeviceAllow=char-ttyACM` to `char-ttyUSB` in the unit file. The
addresses and names in `deploy/` are examples.

## Settings (in the unit file)
| Variable | Meaning |
|---|---|
| `MESHWEB_DB` | SQLite log file |
| `MESHWEB_PORT` | The radio's serial device |
| `MESHWEB_LISTEN` | Address and port of the full page |
| `MESHWEB_HOSTS` | Other host names the full page answers to, with port |
| `MESHWEB_PUBLIC_LISTEN` | Address and port of the filtered page |
| `MESHWEB_CONTROL`, `MESHWEB_CONTROL_GROUP` | Unix socket for sending, and the group that may use it |
| `MESHWEB_KEEP_DAYS` | Days to keep the log; 0 keeps everything |
| `MESHWEB_AUTO_REPLY` | 1 on, 0 off |
| `MESHWEB_PUBLIC_URL` | Optional: web address of the public page, added to every auto-reply. Keep it short: a reply is at most 200 bytes |

## Auto-reply and sending
- Each text message received by radio gets a private reply to its sender. If that fails because the two radios do not have each other's current
  encryption key, the reply is repeated once on the channel, but only when the message was sent to everyone. That copy is public. Limits (in `replies.py`): 1 per minute and 20 per day per
  sender, 20 per hour in total. Reactions, MQTT messages, duplicates and other auto-replies are not answered.
- The web pages cannot send. A local program, such as a chat bot, can read new texts and send messages through the control socket
  (`control.py`). No such program is included. Broadcasts sent that way also appear on the public page; private messages do not.
- The first reply to a new radio may appear on the channel. Later ones are private, once both radios have exchanged their keys.
- A radio in licensed amateur (ham) mode cannot get private replies: that mode turns off encrypted private messages. It gets the public copy
  instead. Another sign is that both radios show each other as "Meshtastic" plus four characters instead of a name.
- No auto-reply is sent to a private message within 30 minutes of the owner writing to that person.

## Security
- The full page answers only to its own address or a name in `MESHWEB_HOSTS`, against DNS rebinding. It has no login.
- Private messages from the owner are sent only with the receiver's own key, never with the public channel key. Received private
  messages that were not encrypted that way are marked, because the sender may be faked.
- The public page allows each visitor a burst of 60 requests, then 120 a minute. It relies on `X-Real-IP`, which your proxy must
  always overwrite.
- The unit runs without root rights and cannot connect to the internet, only to the network in `IPAddressAllow`.
- Python packages checked against the OSV database on 2026-12-26: no known vulnerabilities in the 14 pinned packages or in `pip` 26.3.1.

## Use
- Tests, in the Python environment: `python -m unittest tests/test_meshweb.py` (no radio needed)
- Update: copy `*.py` and `index.html` to `/opt/meshweb/app`, then `systemctl restart meshweb`
- Service log: `journalctl -u meshweb`
- To use the `meshtastic` command over USB, stop the service first: only one program can use the port.

## License
[MIT](LICENSE). The packages in `requirements.txt` are installed separately and keep their own licenses; the `meshtastic` library is GPL-3.0.

---
Independent project, not affiliated with or endorsed by Meshtastic. Check your local radio rules, such as duty cycle and power, before transmitting.
