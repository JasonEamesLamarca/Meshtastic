# Meshtastic listener, auto-reply and web log

A small Python service for one Meshtastic radio on a USB port. It logs all received traffic in SQLite, answers text messages with
reception details (signal, hops, channel), and shows the log on two read-only web pages. Addresses and names here are examples.

| Port | Meant for | Shows |
|---|---|---|
| 8080 | your own network only, no login | Everything |
| 8081 | the internet, through an HTTPS reverse proxy | Broadcasts on the default channel and node names. No direct messages, auto-replies, positions or raw packets |

**Never publish port 8080.** Let your firewall admit only your own network to 8080 and only the reverse proxy to 8081.
If channel 0 gets a private key, the public message list goes empty.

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

## Auto-reply and sending
- Each text message received by radio gets a private reply to its sender. Limits (in `replies.py`): 1 per minute and 20 per day per
  sender, 20 per hour in total. Reactions, MQTT messages, duplicates and other auto-replies are not answered.
- The web pages cannot send. A local program, such as a chat bot, can read new texts and send messages through the control socket
  (`control.py`). No such program is included. Broadcasts sent that way also appear on the public page; private messages do not.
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
