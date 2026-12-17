# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Python port of the Delphi `TR4WSERVER` — the network multi-station server for the TR4W ham radio contest logging program (original by Dmitriy Gulyaev UA4WLI, GPL v3). It is intended to run headless on a Raspberry Pi, accepting connections from TR4W client stations on the local network so they can share QSO logs, DX spots, time sync, and intercom messages.

The wire protocol and on-disk log file format are dictated by the existing TR4W Delphi clients. **This server is a protocol-compatible reimplementation, not a redesign.** Any change that alters byte layout, field offsets, or message sizing will break interoperability with unmodified TR4W clients in the field.

**PROTOCOL 5 (2026-11-22, TR4W issues 300 and 341) CHANGED THIS: the QSO is no longer a 376-byte `ContestExchange`.** The three QSO messages are variable length (ids 1041 / 1051 / 1057, 2-byte id + 4-byte length + sender byte + UTF-8 JSON, `wire.py`), the log is a SQLite database (`SERVERLOG.tr4wsrv`, `serverstore.py`), and there is no backward compatibility. Wherever the sections below describe `ContestExchange` offsets, `LOG RECORD SIZE`, `SERVERLOG.TRW`, the whole-log CRC32 or the 384-byte QSO messages, they describe protocol 4 and are history: the design is `docs/TR4WSERVER_SQLITE_DESIGN.md` sections 13.1, 13.6 and 13.7 in the TR4W repository, `README.md` ("The QSO on the wire") and `CHANGES.md` are current. `tests/` holds the suite (`python -I -m unittest discover -s tests`).

**This server speaks network protocol 9, and only that (9 added the last wire column, rcvd_is_club_member, 2026-12-16; 8 added rcvd_itu_region; TR4W issue 407 was protocol 7: every QSO, edit and offline message is answered by a reply naming its guid, message id 1058; the 8300 message is gone, so wherever the history below says "acknowledged" read that reply). Protocol 5 was the first of the QSO-as-JSON wire 6 added two columns and 8 and 9 one each, see CHANGES.md.** The first message after the password must be a `NET_HELLO_ID` (see *Network protocol 2* below, still true); a D7 (4.x) station sends `NET_COMPUTERID_ID` first and is refused and dropped — a 4.x station never joins a 5.x network. **The git tag `d7-protocol` is the last server that spoke the D7 wire** (98-byte DX spot, letter-coded disconnect, no HELLO, no duplicate-id refusal); check it out to serve a 4.x network.

## Source-of-truth: the Delphi project

The protocol and record layouts live in the Delphi sources at:

- `c:\TR4W\tr4w\src\VC.pas` — all message records, all `NET_*`/`SM_*` constants, `ContestExchange`, `TLogHeader`, log version string. **Always reconcile against this file when changing wire format constants.**
- `c:\TR4W\tr4w\tr4wserver\src\tr4wserverUnit.pas` — the Delphi server unit (helper procs only — no message dispatch).
- `c:\TR4W\tr4w\tr4wserver\tr4wserver.dpr` — the Delphi server's `WM_SOCK_NET_RX` handler, which is the actual message dispatch loop. The Python `process_buffer` / `process_message` mirror its semantics.
- `c:\TR4W\tr4w\tr4wserver\tr4wserver.cfg` — Delphi compiler switches. The two that affect on-wire sizes are **`-$A8` (8-byte alignment, applies to non-`packed` records like `ContestExchange` and `TSpotRecord`)** and **`-$Z1` (`{$MINENUMSIZE 1}`, all enums are 1 byte)**.

The TR4W repo at `c:\TR4W` is a git checkout — `git -C c:\TR4W log -- tr4w/src/VC.pas` is the authoritative history of layout changes that this port must track.

## Run / develop / deploy

There is no build and no dependency file — the server uses only the Python 3 standard library (`sqlite3` included). Tests: `python -I -m unittest discover -s tests` (Python 3.10+). `wire_columns.json` is the wire's column table, a copy of `tr4w/test/wire/columns.json` in the TR4W tree (a test pins it to `tests/data/columns.json`).

- Run locally for development: `python3 tr4wserver.py`
- Override config from CLI: `python3 tr4wserver.py -c <ini> -p <port> --password <pw>`
- Interactive console while running: `s` prints status, `q` quits.
- Deploy on Raspberry Pi: `./install.sh` rewrites `tr4wserver.service` to point at the current directory, copies it to `/etc/systemd/system/`, enables, and starts it. The unit file as committed hard-codes `User=pi` and `/home/pi/tr4wserverpy` — `install.sh` only patches the path, not the user.
- Service logs: `sudo journalctl -u tr4wserver -f`

Runtime artifacts (`SERVERLOG.TRW`, `tr4wserver.ini`) are gitignored (`*.ini` and `SERVERLOG.TRW`) and created on first run. The repo tracks a documented template, `tr4wserver.ini.sample`.

**Config resolution** (`resolve_config_path` in `tr4wserver.py`): an explicit `-c/--config` path wins outright; otherwise the server searches most-specific-first — `<program dir>/tr4wserver.ini`, then `~/.config/tr4wserver.ini` — mirroring `git config` precedence. The first that exists is used; if neither exists the default is created in the **program directory** (the script's own directory, via `__file__`, not necessarily CWD). `SERVERLOG.TRW` is still created relative to CWD; under the shipped systemd unit (`WorkingDirectory` = program dir) the two coincide.

## Optional Tailcat transport (`tailcat_transport.py`, TR4W issue 293)

Off unless `TAILCAT = 1` / `--tailcat`. A second module, deliberately: `tr4wserver.py` stays the protocol, `tailcat_transport.py` is a `ctypes` binding to the Tailcat C library (`libtailcat`, ABI 1, built from `cmd/libtailcat` in tailscale/tailcat; the header `tailcat.h` there is the source of truth for every signature) plus a transport that listens on `PORT` and `PORT + 1` **inside the tunnel**.

- **One protocol implementation.** Each tunnel connection is joined to one end of a `socket.socketpair()` and the other end is handed to the SAME `handle_new_client` / `handle_sync_client` a LAN connection gets. Do not add a second handler, and do not replace the socket pair with a loopback listener (that would open a port any local process could reach).
- **A handler's socket is therefore not always TCP.** On Linux a socket pair is `AF_UNIX`: `TCP_NODELAY` is refused and `getpeername()` returns an empty string, not a tuple. Name a client with `_peer_name`, never `getpeername()[0]`.
- **The address is a password.** It must never reach the log, an exception message, the web status page or a test fixture. It goes to `tailcat.address` (0600) and to stdout on the `a` console command, nowhere else.
- **Address stability is three saved things**: private key, pre-shared key, and the relay `region` exactly as `tc_address_parse` reports it. Dropping any one changes the address every station holds. A key file that exists but cannot be read is an error, never a reason to mint a new key.
- The library embeds a Go runtime and stays loaded for the life of the process. Every string it returns is released with `tc_free`; handles are closed with `tc_close`, and closing the server closes its whole tree, which is how `stop()` unblocks every accept and read.
- **Not yet run on Linux/aarch64** (written and tested on Windows x64, 2026-11-12): the `AF_UNIX` path and SIGTERM handling with the Go runtime loaded are the things to check first on the Pi.

## Architecture

Single file, single class (`TR4WServer` in `tr4wserver.py`). The shape is:

- **Two listening sockets**, both opened in `start()`:
   - `port` (default 1061) — the main message bus. Clients authenticate with a 10-byte password, then exchange fixed-size binary records.
   - `port + 1` — the "sync" port. A client connects, sends the password, receives a 4-byte little-endian log size followed by the raw `SERVERLOG.TRW` bytes. Used by clients to bulk-download the server's log on join or after a CRC mismatch.
- **Thread-per-connection**: `accept_clients` / `accept_sync_clients` spawn daemon threads (`handle_new_client`, `handle_sync_client`). Up to `MAX_CLIENTS = 26`. Shared state is guarded by `clients_lock` (the client dict) and `log_lock` (file I/O on `SERVERLOG.TRW`).
- **Message dispatch**: `handle_client` -> `process_buffer` -> `process_message`. The parser reads a 2-byte little-endian message ID, looks up the fixed size in `self.message_sizes`, waits for that many bytes, then dispatches. Most message types are simply rebroadcast to other clients; `NET_QSOINFO_ID` / `NET_OFFLINEQSO_ID` / `NET_EDITEDQSO_ID` also mutate the log file. **A QSO whose `(ceQSOID1, ceQSOID2)` the log already holds is stored and relayed once** (`qso_in_log`; an OFFLINEQSO for a held pair is acknowledged but not stored; an edit is always applied and relayed; the pair (0, 0) is never a duplicate). The set of held pairs is rebuilt from the log whenever the file's size is not the one it was built from.
- **Special framing case**: a 4-byte `NET_LOGINFO_MESSAGE` sentinel is detected before the 2-byte ID lookup and triggers `send_log_file_info`. This is checked inside the same loop, so don't reorder that block. The Delphi version checks this *between* messages rather than before each one — both work because no real message ID's low word collides with the sentinel's low word.
- **Log file** (`SERVERLOG.TRW`): a fixed-size header (same byte size as `ContestExchange`) followed by N packed `ContestExchange` records. The header begins `v1.7\0 \r\n` (`LOGVERSION1..4` from `VC.pas:187`). CRC32 of the whole file is sent to clients on connect and recomputed lazily via the `server_crc32_changed` flag.

## Wire-format constants — verified values

All sizes below are derived from the current `VC.pas` and `tr4wserver.cfg`, treating each record's compiler-determined size (packed records = byte-summed; `ContestExchange` and `TSpotRecord` = field-aligned to multiples of 4 under `{$A8}`). Any change in `VC.pas` to one of these records must be re-reconciled here.

| ID                       | Size | Delphi type & alignment notes |
|--------------------------|-----:|-------------------------------|
| `NET_MESSAGESTATE_ID`    |   64 | `TMessageState` (packed): 2+2+1+59 |
| `NET_STATIONSTATUS_ID`   |   46 | `TStationState` (packed): 2+2+1+1+1+1+4+13+9+1+11. Was 35 before commit `6708783` added `ssOperator: OperatorType` (Issue #770, 2026-04-17). |
| `NET_NETWORKDXSPOT_ID`   |  106 | `TNetDXSpot` (packed): 2 + `SizeOf(TSpotRecord)`=104. `TSpotRecord` is a non-packed `record` that pads to 104 (its `FSysTime` became an 8-byte `TDateTime` in TR4W commit `b285baf7`, 2026-08-25; it was 96, so the spot was 98). This server kept 98 until 2026-10-27 and dropped any client that sent a spot. |
| `NET_TIMESYN_ID`         |   20 | `TNetTimeSync` (packed): 2 + 16 (`SYSTEMTIME`) + 1 + 1 |
| `NET_PARAMETER_ID`       |  514 | `TParameterToNetwork` (packed): 2 + 256 + 256 (`ShortString` = length byte + 255 chars) |
| `NET_INTERCOMMESSAGE_ID` |   84 | `TIntercomMessage` (packed): 2 + 1 + 81 (`Str80` = length byte + 80 chars) |
| `NET_EDITEDQSO_ID`       |  384 | `TNetQSOInformation` (packed): 2 + 376 + 4 + 1 + 1 |
| `NET_OFFLINEQSO_ID`      |  384 | same |
| `NET_QSOINFO_ID`         |  384 | same |
| `NET_CLIENTSTATUS_ID`    |    3 | `TClientStatus` (packed): 2 + 1 |
| `NET_SPOTVIANETWORK_ID`  |   48 | `TSendSpotViaNetwork` (packed): 2 + 46 |
| `NET_COMPUTERID_ID`      |    4 | `TComputerNetID` (packed): 2 + 1 + 1 |
| `NET_SERVERMESSAGE_ID`   |    8 | `TServerMessage` (packed): 2 + 2 + 4 |
| `NET_HELLO_ID` (1150)    |   70 | `THelloMessage` (packed, `uNetHello.pas`): 2 (id) + 2 (protocol) + 1 (computer id, 0 = the server's own) + 1 (reserved) + 16 (program version) + 48 (contest id), the two text fields NUL padded. `HELLO_STRUCT = '<HHBB16s48s'`. |

The sizes are checked from outside by `tools/netprobe/netprobe.py` in the TR4W repository (`python tools/netprobe/netprobe.py --port <port>`), an independent client with its own table; run it against this server after any change here. TR4W's `tr4w/test/unit/uTestNetWireSizes.pas` pins what the TR4W tree sends — when it fails, this table is what has to follow.

## Network protocol 2 (2026-10-27)

- **`NET_HELLO_ID` is the first message.** `process_buffer` calls `_require_hello` for every other message (and the 4-byte `NET_LOGINFO_MESSAGE` sentinel) until the connection has sent one; a violation raises `ProtocolViolationError`, which `handle_client` logs and turns into a dropped connection (`first message was not HELLO ... a 4.x client?`).
- **The two protocol versions must be equal** (`NET_PROTOCOL_VERSION = 4` since 2026-11-13, TR4W issue 300: the QSO record also carries the year its sender sent, in bytes that were reserved (3, 2026-11-12, issue 298, was the received year); no size changed and nothing else here did -- the server stores and relays the 376-byte record without reading those bytes). A HELLO naming another gets `SM_PROTOCOL_MISMATCH_MESSAGE` (8330, `sm_param` = this server's protocol) and the connection is dropped. The client turns that into a message saying which end to update.
- **`_accept_hello` order is deliberate and mirrors the Delphi server's `AcceptHello`:** judge the protocol; send this server's own HELLO (computer id 0, `SERVER_HELLO_VERSION`, no contest) on the first one; judge the computer id (`_claim_computer_id`, the same first-come-first-served rule `NET_COMPUTERID_ID` uses); only then store the HELLO (`ClientEntry.hello`), send every other station's stored HELLO to a newcomer, and relay this one to the others. A station refused for its id is therefore never announced.
- **The server never judges a contest.** It stores the 70 bytes and relays them; stations agree on a contest by the id string in the HELLO, and a contest change is just another HELLO. (Contest ids are printable ASCII, 48 characters at most.)
- **Duplicate id exception: a stale session of the SAME station is taken over** (`_same_station`: same peer address, host name / version / contest not disagreeing; old entry removed through `remove_client`; second takeover of a letter within `ID_TAKEOVER_FLAP_WINDOW` = 30 s refused with a WARNING). Tunnel (Tailcat) stations are labelled `tc:<last two address groups>` by `_peer_label`, one per tunnel peer, host name `tailcat`.
- **The computer id comes from the HELLO (or a legacy `NET_COMPUTERID_ID`), never from `TStationState`.** A refused station goes on to send its statuses before it has read the refusal; taking the id from them handed it the id it had been refused.
- `SM_DISCONECT_CLIENT_MESSAGE`'s parameter is the station's **ordinal 1..26**, not the ASCII letter (the client range-checks it and ignores anything else, so the row of a station that left never cleared).
- `TNetQSOInformation`'s first reserved byte is now `qiSenderID`, the sending station's ordinal. The server relays and stores it untouched.

**`SizeOf(ContestExchange) = 376` bytes** under `{$A8}`. This is the on-disk record size in `SERVERLOG.TRW`. Verified against the deployed `c:\TR4W\tr4w\tr4wserver\SERVERLOG.TRW` (2256 bytes = 6 records). The Python port exposes this as the configurable `LOG RECORD SIZE` INI key (defaulting to 376) and validates it against the existing log file at startup, refusing to run on mismatch — same behavior as Delphi at `tr4wserver.dpr:70`.

**`NET_LOGINFO_MESSAGE = 3030002000`** (= `0xB49A2950`, bytes `50 29 9A B4` little-endian). From `VC.pas:2644`. **Not** the ASCII string `'GHTR'` — the prior Python comment claiming that was incorrect.

**`TLogFileInformation`** (sent by the server to every client on connect, packed, 19 bytes):
1. `liID: Word` (= `NET_LOGCOMPARE_ID = 1010`)
2. `liSeverCRC32: Cardinal`  *(sic, "Sever" not "Server" — verbatim from VC.pas:1494)*
3. `liLocalCRC32: Cardinal`  (server sends 0)
4. `liServerLogSize: Cardinal`
5. `liLocalLogSize: Cardinal`  (server sends 0)
6. `liContest: ContestType`  (1-byte enum, read from first QSO record)

## Things to be careful with

- **Sizes are derived, not invented.** Every entry in the `MESSAGE_SIZES` table maps to a concrete record in `VC.pas`. If you change one, comment the `VC.pas` line you reconciled against. Don't add fudge factors to make a number "feel right."
- **`ContestExchange` is not `packed`**, so `{$A8}` alignment matters. Field offsets within it (used by `update_qso_in_log` to find `ceQSOID1`/`ceQSOID2`, and by `_scan_log_for_serials` to find `NumberSent`) are:
   - `tSysTime`(0..5) + `Band`(6) + `Mode`(7) + `ceQSOID1`(8..11) + `ceQSOID2`(12..15) — tightly packed because `ceQSOID1` lands on a natural 4-byte boundary;
   - `NumberSent`(204..207) — the `CE_NUMBER_SENT_OFFSET` constant. A walk of every preceding field is documented in the constant's comment; any TR4W release that adds or reorders fields **before** `NumberSent` shifts this and must be re-derived.
  Do not assume the same kind of "no padding" elsewhere in the record.
- **All multi-byte fields are little-endian** (`<` in `struct` format strings). Delphi on x86 produces little-endian packed records; do not switch to network byte order anywhere.
- **Bare `except:` clauses are widespread** (especially around socket sends and file I/O). They mirror the original Delphi swallow-and-continue behavior so one dead client doesn't kill broadcasts. Don't tighten these without thinking about which exceptions you actually want to surface — but new code should prefer narrow `except OSError:` over bare except.
- **No graceful shutdown of the accept threads.** `stop()` closes the sockets, which raises in `accept()`; the daemon threads then exit when the process does. This is fine for the systemd `Restart=always` model but means there's no clean unit-test teardown story.
- **`forward_spot_to_telnet_client` only sends to the first client with `connected_to_telnet=True`** — that's intentional (the spot is forwarded to the one station that has the upstream telnet/cluster connection), not a bug to "fix" by broadcasting.
- **Unknown message IDs disconnect the offending client** (rather than silently break out of parsing). This is more aggressive than the Delphi server, which falls through silently — but the Delphi behavior risks an infinite reparse loop, and a noisy disconnect here makes layout drift visible immediately.

## Logging scheme

- **Custom `TRACE` level (5, below `DEBUG`)** is registered process-wide at import: `logging.addLevelName`, `logging.TRACE = 5` (so the `LOG LEVEL` key round-trips it), and a `logging.Logger.trace` method is monkeypatched on. The monkeypatch is a deliberate process-global side effect — fine for a single-purpose script, but be aware it affects every logger in the process.
- **Level tiers**: `INFO` = lifecycle/banner; `DEBUG` = one line per inbound message (id + sender, via `MESSAGE_NAMES`) in `process_buffer`; `TRACE` = raw byte dumps + per-request web logs.
- **`trace_rx` / `trace_tx`** (INI `TRACE RX`/`TRACE TX`, or `--trace-rx`/`--trace-tx`) gate the raw hex dumps. Enabling either **forces the effective log level to TRACE** in `main()` after config + CLI are resolved — the flag is the whole knob. RX dumps live in `handle_client`/`process_buffer`; TX dumps live in `_safe_sendall`, the instance wrapper every send funnels through (raw send is the module-level `_raw_sendall`).
- **HTTP `log_message`** logs normal requests at TRACE (browser polls every 2s) and `status >= 400` at WARNING.

## Coding standards (from user globals)

Python: 3-space indentation, spaces only. Readability over brevity. The existing file uses 4-space indentation throughout — match the surrounding style when editing existing functions; apply the 3-space rule to new files only, and flag any larger reformat as a separate change rather than mixing it into a feature edit.
