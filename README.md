# TR4WSERVER (Python)

A Python port of the Delphi `TR4WSERVER` — the network multi-station server for the
[TR4W](https://tr4w.net/) ham radio contest logging program. Designed to run
headlessly on a Raspberry Pi (or any Linux box) as the central hub for a
multi-op station, accepting connections from TR4W clients on the local network
so they can share QSO logs, DX spots, time sync, and intercom messages.

Copyright 2026 Thomas M. Schaefer NY4I
Original Delphi TR4WServer server copyright Dmitriy Gulyaev UA4WLI 2015.
GPL v3 (same as TR4W itself).

---

## Quick start

### Run it locally

Requires Python 3.7 or newer. No third-party dependencies — standard library only.

```sh
python3 tr4wserver.py
```

That's it. On first run it creates `tr4wserver.ini` (default config) and
`SERVERLOG.tr4wsrv` (an empty SQLite database) in the current directory, then
listens on TCP port **1061** (main message bus) and **1062** (log-sync transfers).
Default password is `TR4WSERVER` — change it before exposing the server outside
your LAN (see [The INI file](#the-ini-file) below).

Interactive commands while it's running:
- `s` — print a one-shot status snapshot
- `q` — quit cleanly
- `Ctrl+C` — also quits cleanly

### Run it as a service on a Raspberry Pi

Clone or copy the repo to `/home/pi/tr4wserverpy` (any path works — the installer
patches the unit file). Then:

```sh
chmod +x install.sh
./install.sh
```

This rewrites the bundled `tr4wserver.service` to point at the current
directory, installs it to `/etc/systemd/system/`, enables it for boot, and
starts it. The unit runs as user `pi` with `Restart=always`.

Useful follow-ups:

```sh
sudo systemctl status tr4wserver       # is it up?
sudo systemctl restart tr4wserver      # after editing the INI
sudo journalctl -u tr4wserver -f       # live logs
```

Connect/disconnect events and a once-per-minute heartbeat (`heartbeat
clients=N/26 qsos=M rx=… tx=…`) appear in the journal, so a stuck server is
visible without manual polling.

If you're running outside the default `/home/pi/tr4wserverpy`, edit
`tr4wserver.service` after install to fix the `User=` and `WorkingDirectory=`
lines (the installer only patches the path on its first run).

---

## Command-line options

```
python3 tr4wserver.py [-h] [-c CONFIG] [-p PORT] [--password PASSWORD]
                      [--display] [--trace-rx] [--trace-tx] [--log-file PATH]
                      [--web-port PORT] [--tailcat]
```

| Flag | Purpose |
|------|---------|
| `-c, --config FILE` | Path to the INI file. Defaults to `tr4wserver.ini` in the current directory. Created with defaults if it doesn't exist. |
| `-p, --port PORT` | Override the main listening port from the INI. The sync port is always `PORT + 1`. |
| `--password PW` | Override the password from the INI. Useful for one-off testing. |
| `--display` | Redraw a per-station status table on stdout every 2 seconds. Mirrors the columns TR4W's own Network window shows (Name, Id, Band+Mode, Freq, St, PTT, Qs, Callsign, D, Op) plus the IP and hostname. Requires a TTY — has no effect when stdout goes to systemd's journal. |
| `--trace-rx` | Verbose protocol debug: dump every `recv()` chunk in hex plus every framed message ID, at TRACE level. Overrides the `TRACE RX` INI key and **forces the effective log level to TRACE**. Leave off in normal use. |
| `--trace-tx` | Same as `--trace-rx` but for transmitted data — dumps every chunk sent to clients (broadcasts, replies, sync transfer). Overrides the `TRACE TX` INI key and forces TRACE level. |
| `--log-file PATH` | Append all log output to `PATH` in addition to stderr/journalctl. Useful for capturing a `--trace-rx`/`--trace-tx` session for later analysis without losing the live view. |
| `--web-port PORT` | Serve a read-only HTML status page on `0.0.0.0:PORT`, in addition to the normal stdout/journalctl logging. Page auto-refreshes every 2 seconds. No auth — intended for a closed multi-op LAN. Overrides the `WEB PORT` INI key. |
| `--tailcat` | Also accept stations from other networks through Tailcat. Overrides the `TAILCAT` INI key. See [Stations on another network (Tailcat)](#stations-on-another-network-tailcat). |

The `s` interactive command produces the same per-station table as `--display`,
just as a one-shot snapshot instead of refreshing. The `a` command prints the
Tailcat address (see below); it is a password, so it goes to the terminal only.

---

## The INI file

`tr4wserver.ini` is plain key/value; all keys live under a `[TR4WSERVER]`
section. The repo ships a documented template, `tr4wserver.ini.sample` — copy
it to `tr4wserver.ini` and edit, or just let the server generate one on first
run.

**Where the server looks for it** (when `--config` is not given): the program
directory first, then `~/.config/tr4wserver.ini`. The first that exists is used
— most-specific-first, the same precedence `git config` uses. If neither
exists, a default is created in the program directory. Because the program-dir
copy wins, `~/.config/tr4wserver.ini` is consulted only when no `tr4wserver.ini`
sits in the program directory. `*.ini` is gitignored, so your edits are never
clobbered by `git pull`. Pass `--config PATH` to bypass the search and use an
explicit file.

```ini
[TR4WSERVER]
PORT = 1061
SERVER PASSWORD = TR4WSERVER
ALLOW TIME SYNCHRONIZING = 1
SERIAL NUMBER LOCKOUT = 0
WEB PORT = 0
LOG LEVEL = INFO
TRACE RX = 0
TRACE TX = 0
TAILCAT = 0
TAILCAT LIBRARY =
TAILCAT KEY FILE =
```

| Key | Default | What it does |
|-----|---------|--------------|
| `PORT` | `1061` | TCP port for the main message bus. The log-sync port is always `PORT + 1`, so the server binds two ports total. |
| `SERVER PASSWORD` | `TR4WSERVER` | 10-byte ASCII password. Every connecting TR4W client must send exactly this string. **Change it from the default if you can — anyone on your network who knows the default can join the server.** |
| `ALLOW TIME SYNCHRONIZING` | ignored | Time synchronisation was REMOVED from TR4W (2026-11-03): a station may not set another's clock. A `NET_TIMESYN` packet from an older station is framed and skipped, never relayed, whatever this says. |
| `SERIAL NUMBER LOCKOUT` | `0` | Enables shared-serial coordination across multiple stations. When `1`, the server asks its log (`SERVERLOG.tr4wsrv`) for the highest `serial_sent` at startup and seeds the next-serial counter to `max + 1`. Each connecting client is told the current next-serial; when any client reserves it (operator starts typing a callsign), the counter is bumped and every other free client is notified. Only matters in serial-exchange contests run as a multi-op with more than one station issuing serials at the same time. |
| `LOG RECORD SIZE` | — | **Gone with protocol 5.** The log is no longer a file of 376-byte records; a `LOG RECORD SIZE` left in an old INI is ignored. |
| `WEB PORT` | `0` (off) | If non-zero, bring up a read-only HTML status page on this TCP port (bound to all interfaces). Auto-refreshes every 2 seconds. Convenient for watching activity from a phone or tablet during a contest without SSH. No authentication — only enable on a closed LAN. Must not equal `PORT` or `PORT+1`. |
| `LOG LEVEL` | `INFO` | Logging verbosity. One of `TRACE`, `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` (case-insensitive). An unrecognized value logs a warning and falls back to `INFO`. `DEBUG` adds one line per inbound message (id + sender). `TRACE` is the most verbose tier (raw byte dumps + per-request web logs). Note: this gates the **whole** log stream, so `WARNING` or above also hides the INFO startup banner (Server IP, listening ports). |
| `TRACE RX` | `0` (off) | When `1`, dump every received `recv()` chunk in hex plus each framed message ID, at TRACE level. **Protocol-debug only**, very verbose. Enabling it forces the effective log level to TRACE so the dumps appear regardless of `LOG LEVEL`. Overridable with `--trace-rx`. |
| `TRACE TX` | `0` (off) | Same as `TRACE RX` but for transmitted data — every chunk sent to clients (broadcasts, replies, sync transfer). Forces TRACE level. Overridable with `--trace-tx`. |
| `TAILCAT` | `0` (off) | When `1`, also accept stations from other networks through Tailcat. Overridable with `--tailcat`. |
| `TAILCAT LIBRARY` | empty | Path to `libtailcat.so` (`.dylib` on macOS, `libtailcat.dll` on Windows). Empty means "beside `tr4wserver.py`". |
| `TAILCAT KEY FILE` | empty | Where the server's Tailcat key is kept. Empty means `tailcat.key.json` beside `tr4wserver.py`. The address is written next to it as `tailcat.address`. |

### Stations on another network (Tailcat)

[Tailcat](https://github.com/tailscale/tailcat) carries a TCP connection over
WireGuard, gets through home routers by itself, and needs no account. With it a
TR4W station anywhere can join this server by pasting **one string** into TR4W;
nothing has to be forwarded in a router. Stations on the LAN keep connecting
exactly as before, at the same time.

**What you need:** the Tailcat C library, `libtailcat.so`, beside
`tr4wserver.py`. It is not a Python package and this server still has no
third-party Python dependency. Build it once on a machine with Go and a C
compiler, from the Tailcat repository:

```sh
CGO_ENABLED=1 go build -buildmode=c-shared -o libtailcat.so ./cmd/libtailcat
```

**Turn it on:** set `TAILCAT = 1` in the INI (or start with `--tailcat`) and
restart. The log shows `tailcat: ready on ports 1061, 1062 ...`. If the
library is missing the log says so and the server carries on serving the LAN.
If the network is not up yet it tries again every 30 seconds.

**Get the address to hand out:** it is in the file `tailcat.address` beside the
key file (readable by the server's account only), and the `a` console command
prints it. It is deliberately **not** in the log or on the web status page.

```sh
cat ~/tr4wserverpy/tailcat.address
```

**The address is a password.** It contains a WireGuard pre-shared key, and
anyone who holds it can reach the server's two ports (they still need the
`SERVER PASSWORD`, which is a weak second check - change it from the default).
Send it privately.

**It stays the same across restarts.** The key, the pre-shared key and the
relay the address names are saved in `tailcat.key.json`, so an address you
handed out keeps working.

**To withdraw every address ever handed out:** stop the server, delete
`tailcat.key.json`, start it again. A new key means a new address, and the old
one is dead. Stations already connected are dropped by the restart.

**What a remote station sets in TR4W:** the address, and the same port number
(`1061` by default) the server uses. The sync port is the main port plus one
over the tunnel as well.

**In the client list** a Tailcat station appears as `tc:xxxx:xxxx` with the
host name `tailcat`: the last part of its address inside the tunnel, which is
distinct per station.

**Relays.** Stations first meet through one of Tailscale's free relays and
then normally switch to a direct path. Those relays carry no uptime promise.
For a setup that must not depend on them, run your own relay (`derper`) and
see the Tailcat README, "Bring your own DERP relay".

**Testing without TR4W support:** the stock `tailcat` program can stand in
for either end. On a station, `tailcat forward <address> 1061 1062` and point
TR4W at `127.0.0.1`. (Instead of `TAILCAT = 1`, the server machine can also
simply run `tailcat serve 1061,1062` beside an unmodified server.)

### Changing the password

Edit `tr4wserver.ini`, set `SERVER PASSWORD` to whatever you want (up to 10
ASCII characters), and restart the server:

```sh
sudo systemctl restart tr4wserver
```

Then update the matching `Server password` field in each TR4W client's network
settings to the same value. Clients that present the wrong password are
disconnected immediately — the server logs `Client <ip> - invalid password`.

You can also override the password at the command line with `--password PW`
without editing the file, useful when you're trying something temporarily.

---

## TR4W version compatibility

This server is a **protocol-compatible reimplementation** of the Delphi
`TR4WSERVER`, not a fork tied to any particular TR4W release. What matters for
compatibility is the wire format the TR4W clients speak: the fixed-size records
in `VC.pas` for everything but the QSO, and, since protocol 5, the QSO row
described below.

**This server speaks network protocol 9 (TR4W issues 300, 341, 361, 407, the ARRL 10 /MM region and the PCC club-member flag, 2026-12-16), and only that. There is no backward compatibility:** the QSO is no longer a 376-byte `ContestExchange`, so a protocol-4 TR4W is refused with `SM_PROTOCOL_MISMATCH` (the server's log names the protocol it spoke, and the station tells its operator which end to update), and stations on different protocol versions cannot share a network. A 5.x station's
first message is a `HELLO` (protocol version, computer id, program version and
the id of the contest it is running); the server answers with its own, tells a
newcomer what every other station announced, and relays any change. A TR4W
4.x (Delphi 7) station does not send one, is refused with `first message was
not HELLO ... a 4.x client?` in the log, and cannot join: **a 4.x station never
joins a 5.x network.** To serve a 4.x network, check out the git tag
`d7-protocol`, the last version of this server that spoke the 4.x wire. A 5.x
station and this server on different protocol versions refuse each other, and
the station tells its operator which end to update.

### The QSO on the wire (protocol 5)

The three QSO messages (new, edited, offline) are **variable length**: a 2-byte
little-endian id, a 4-byte little-endian payload length, then the payload, which
is one sender byte (the station's computer id, A=1; the server re-stamps it on
relay from the accepted HELLO) and a UTF-8 JSON object. The ids are `1041` (new),
`1051` (edited) and `1057` (offline); the old `1040` / `1050` / `1055` are
deleted, are unknown ids, are logged (`retired protocol 4 …`) and the sender is
disconnected. A payload over **60000** bytes is a protocol error: the sender is
disconnected and the reason logged. Every other message keeps its fixed size, and
the HELLO is still a fixed 70 bytes, parsed first.

The JSON is the `qso` table's columns by name (`wire_columns.json`: name, whether
numeric, default), a field left out when it equals its column's default (absent
means the default, never "unchanged"), and a member `k`: the CRC-32 of the whole
row as 8 hex digits. `wire.py` is the codec; `tests/test_wire.py` checks it byte
for byte against the golden vectors the TR4W tree's independent
`make_vectors.py` produced.

A row whose JSON does not parse, whose checksum does not match, or whose numeric
column holds anything but canonical digits is **rejected**: logged, not stored,
not relayed, and the link is NOT dropped. If its guid can still be read it is
answered "not stored".

**The reply** (protocol 7, id `1058`, server to station only): the same 6-byte
header, then the id of the message answered (2 bytes, little-endian), one outcome
byte (1 stored, 2 already held, 3 not stored) and the row's guid in UTF-8. Every
new, edited and offline message from an accepted station gets one, to its sender
only. A station marks a row sent only on this reply.

What the server does with a QSO:

| message | stored | relayed to the other stations | reply to the sender |
|---------|--------|-------------------------------|---------------------|
| new | unless its `guid` is already held | when it was stored, and when the disk refused it | stored, already held, or not stored |
| edited | the newest row with that `guid` is rewritten whole | when the database accepted it (also for a `guid` not held, which stores nothing) | stored, or not stored when the database failed |
| offline | unless its `guid` is already held; a run of them in one pass is one transaction | never | after the commit: stored or already held; not stored for the whole run if it failed |

**The sync port** (`PORT + 1`) streams the log to a station that joins late: a
header frame `{"contest":"<id>","rows":N,"schema":7}`, then N row frames, each a
4-byte little-endian length and the UTF-8 JSON row (no sender byte), in arrival
order, all from one snapshot. `contest` is the contest id the first accepted
station announced in its HELLO (kept in the database's `meta` table). The 19-byte
log-info packet a station gets on connect now carries the **row count** in its
server-size field; its checksum and contest fields are 0.

**Clear all logs** copies the database to `SERVERLOG-backup-YYYYMMDD-HHMMSS.tr4wsrv`
beside it first, and refuses to clear if the copy cannot be made. The server's
contest is then reset to the requesting station's.

If the log's file cannot be used (not a TR4W server database, another schema
version, damaged) the server **refuses to start** and says why; it never reuses
or migrates one.

---

## Files generated at runtime

| File | Purpose |
|------|---------|
| `SERVERLOG.tr4wsrv` | The shared QSO log: a SQLite database (WAL, `synchronous = FULL`) of the wire's columns, in arrival order. A station that joins late is streamed it on the sync port. `-wal` and `-shm` files appear beside it while it is open. Design: `docs/TR4WSERVER_SQLITE_DESIGN.md` in the TR4W repository, section 13.6 (`serverstore.py`). |
| `SERVERLOG-backup-<date>-<time>.tr4wsrv` | A copy of the log taken just before Clear all logs. An ordinary server database; keep or delete it. |
| `SERVERLOG.TRW` | **Not used any more.** An old protocol-4 log is reported once at startup and left where it is, never read and never deleted. |
| `tr4wserver.ini` | Server configuration. Created with defaults if missing. |
| `tr4wserver.log` | Not used by this Python port — the Delphi server writes one, but here all logging goes to stdout (and therefore systemd's journal). |

| `tailcat.key.json` | Only with `TAILCAT = 1`. The server's Tailcat key, pre-shared key and relay. **Secret.** Deleting it changes the address. |
| `tailcat.address` | Only with `TAILCAT = 1`. The address to give remote stations. **Secret.** Rewritten at each start. |

All of these are gitignored so they're never committed.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `Cannot bind to port 1061: …` at startup | Another `tr4wserver` is already running on the box, or another process is using the port | `sudo systemctl status tr4wserver`; kill any stray instance |
| The server will not start: `… is not a TR4W server log` / `has schema_version …` / `failed its integrity check` | `SERVERLOG.tr4wsrv` is not this server's database, or another version of it, or damaged | Move it aside (it is left untouched) and restart for a new empty log |
| `rejected a … row: bad checksum` (or `not JSON`, `numeric`) | A station sent a QSO row that does not verify; it was not stored or relayed | Update the station; the link stays up |
| `frame declares a payload of N bytes, over the 60000-byte cap` | A station is out of sync or on another protocol | The station is disconnected; capture with `--trace-rx` |
| `Client <ip> - invalid password` | Client's `Server password` doesn't match `SERVER PASSWORD` in the INI | Sync the values |
| A station is dropped at once, `first message was not HELLO` | It is a TR4W 4.x (Delphi 7) station, or something else that does not speak network protocol 2 | Use TR4W 5.x on every station, or run the `d7-protocol` tag of this server for a 4.x network |
| A station is dropped at once, `refused, it speaks network protocol N` | Station and server are on different protocol versions | Update the older of the two (the station says which) |
| Connect-then-disconnect loop from a single client, `Disconnecting client: unknown or zero-size message ID …` | This server's per-message size table doesn't match what the client is sending | Capture a session with `--trace-rx` and check the message IDs / hex against `VC.pas` |
| Server feels hung, no heartbeat in `journalctl` | Genuine wedge — should not happen, please report | `sudo systemctl restart tr4wserver` and capture logs |

For deeper protocol debugging, run interactively with `--trace-rx`. Don't leave
it on in production; it's verbose.
