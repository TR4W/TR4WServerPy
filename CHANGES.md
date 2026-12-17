# TR4WSERVER (Python) Change Log

> Python port of the Delphi TR4WSERVER for TR4W contest logging
> Repository: [github.com/TR4W/TR4WServerPy](https://github.com/TR4W/TR4WServerPy)
> Generated: 2026-05-16

## Contributors

| Call | GitHub | Commits |
|------|--------|---------|
| NY4I — Tom Schaefer | [@ny4i](https://github.com/ny4i) | (port + ongoing) |
| UA4WLI — Dmitriy Gulyaev | | (original Delphi TR4WSERVER author) |

---

### Unreleased — NY4I

#### Network protocol 9: one more wire column, store schema 4 (TR4W PCC club-member flag)

- **`NET_PROTOCOL_VERSION` 8 -> 9.** TR4W 5.1.18 adds `rcvd_is_club_member` (numeric, empty default; 1 when the PCC station sent the club member's mark) to the QSO row: 93 columns, appended LAST (tag 93), so a protocol-8 station and this server refuse each other.
- **`wire_columns.json`, `tests/data/columns.json` and `tests/data/golden_vectors.json`** are copied byte for byte from TR4W's `tr4w/test/wire`.
- **Store schema 4** (was 3), as in the in-tree server (`WIRE_STORE_SCHEMA_VERSION` 4). **An existing `SERVERLOG.tr4wsrv` made by a protocol-8 server (schema 3) is refused untouched at open; move it aside to start a new log.**
- Tests pin the protocol, the 93 columns, a club-member row through the codec and the store, and the refusal of a schema-3 file: 189 tests OK.

#### Network protocol 8: one more wire column, store schema 3 (TR4W ARRL 10 Meter /MM region)

- **`NET_PROTOCOL_VERSION` 7 -> 8.** A TR4W built since 2026-12-16 (TR4W-D12 043073722) adds `rcvd_itu_region` (numeric, empty default, the ITU region 1..3 a /MM station sent) to the QSO row: 92 columns, appended LAST (tag 92, index 91), so no earlier tag moved. The checksum covers every column in order, so a protocol-7 station and this server refuse each other at HELLO (`SM_PROTOCOL_MISMATCH`, both ways). The sync header's `schema` follows the protocol (8).
- **`wire_columns.json`, `tests/data/columns.json` and `tests/data/golden_vectors.json`** are the TR4W tree's `tr4w/test/wire/columns.json` and `golden_vectors.json` (the vectors regenerated there by `make_vectors.py`, copied byte for byte). `wire.py` is unchanged: it is driven by the column list.
- **Store schema 3** (was 2), as in the in-tree server. The qso table is built from `wire_columns.json`, so a new file gets `rcvd_itu_region INTEGER` last. **An existing `SERVERLOG.tr4wsrv` made by a protocol-7 server (schema 2, 91 columns) is refused with a message naming the schema, never opened for writing and never altered** (pinned by `test_a_schema_2_file_is_refused_untouched`); move it aside and restart for a new empty log. There is no in-place upgrade, as for schema 2.
- Tests pin the protocol, the 92 columns, a region-3 row through the codec and the store, and the refusal of a schema-2 file.

#### Network protocol 7: the server confirms each row by name (TR4W issue 407)

- **`NET_PROTOCOL_VERSION` 6 → 7** (the sync stream's `schema` too). Both ends must be 7.
- **New reply message 1058** (`build_wire_reply`): 6-byte wire header, then the answered id (2 bytes LE: 1041, 1051 or 1057), one outcome byte (1 stored, 2 already held, 3 not stored) and the guid in UTF-8. Every new, edited and offline message from an accepted station with a readable guid gets exactly one, to its sender only. A row refused for its checksum or a number is answered "not stored"; a payload that is not one JSON object gets none.
- **The 8300 message is removed.** A station marks a row sent only on the reply.
- An offline run's replies go after the commit; if it failed, every one says "not stored" (before, nothing was sent).
- A new row the disk refuses is still relayed and is answered "not stored", so its sender offers it again.
- An edit for a guid the log does not hold is still relayed and answered "stored" (nothing is stored); a failed edit is not relayed and is answered "not stored".

#### A restarted station takes its computer id back from its own dead session

The server learns a connection is dead only when it reads or writes on it, so a station restarted within minutes (or reaching the server through a tunnel) was refused its own id ("another station is already using it"). `_claim_computer_id` now treats a holder of the letter as a STALE SESSION OF THE SAME STATION when the peer address is equal and the host name, program version and contest do not disagree (a value one side lacks does not count). The old connection is shut down and removed through `remove_client`, exactly as a disconnect (INFO `Computer ID A taken over from the stale session of <ip>`), and the new claim is accepted. A different address is refused exactly as before. **Flap guard:** a second takeover of the same letter within `ID_TAKEOVER_FLAP_WINDOW` (30 s) is refused with a WARNING (`two stations on <ip> are using the same ID`), so two live stations sharing an address cannot evict each other for ever. The HELLO has no install id, so this is by address, not proof. Tests: `TestComputerIdTakeover`.

#### Network protocol 6: two more wire columns (TR4W issue 361)

- **`NET_PROTOCOL_VERSION` 5 → 6.** A TR4W built since the ALL JA change adds `my_prefecture` and `my_power_class` to the QSO row (91 columns, appended last). The record checksum covers every column in order, so a protocol 5 station and a protocol 6 server refuse each other at HELLO.
- **`wire_columns.json` and the test copies** (`tests/data/columns.json`, `golden_vectors.json`) are the TR4W tree's `tr4w/test/wire/columns.json` and `golden_vectors.json` as of TR4W-D12 7d2737d7a.
- **Store schema 2** (was 1), as in the in-tree server: a `.tr4wsrv` made with 89 columns is refused with a message naming the schema, never opened and never altered.

#### Three parity fixes with the in-tree server (`tr4wserver.py`)

- **Clear-all forgets the contest** (it kept the requester's old one, so a new contest's HELLO was never recorded): the next accepted HELLO records it in `meta` and in the sync header.
- **A station with no accepted HELLO has its QSO frames refused** (not stored, not relayed, logged, the link kept). A station refused for its computer id stays connected and used to be able to push rows.
- **Time sync is removed** (TR4W, 2026-11-03: a station may not set another's clock). `NET_TIMESYN` (1070, 20 bytes) is framed and skipped, never relayed; `ALLOW TIME SYNCHRONIZING` is read and ignored (default off).

#### A NEW row the disk refused is still relayed (`tr4wserver.py`)

Same as the in-tree server (TR4W issue 314): no packet acknowledges a QSO, so withholding one only takes it from the other stations. A duplicate guid and a row that is not of the log's schema are still not relayed. Test: `test_a_new_row_the_disk_refused_is_still_relayed`.

#### Network protocol 5: the QSO is a JSON row, the log is SQLite (`tr4wserver.py`, `wire.py`, `serverstore.py`, `wire_columns.json`)

TR4W issues 300 and 341, design `docs/TR4WSERVER_SQLITE_DESIGN.md` sections 13.1, 13.6 and 13.7 in the TR4W repository (W3 and W5 together). **No backward compatibility: a protocol-4 TR4W is refused with `SM_PROTOCOL_MISMATCH` (parameter 5) and logged, and the old log file is ignored.**

- **`NET_PROTOCOL_VERSION` is 5.** The HELLO is unchanged (a fixed 70 bytes, parsed first), so a protocol-4 station is still refused readably.
- **Three variable-length QSO messages**, ids `NET_WIRE_QSO_ID` 1041, `NET_WIRE_EDIT_ID` 1051, `NET_WIRE_OFFLINE_ID` 1057: 2-byte LE id, 4-byte LE payload length, payload = 1 sender byte + UTF-8 JSON (defaults omitted, member `k` the record CRC-32 as hex). Payload cap 60000; larger disconnects the sender with the reason logged. The server re-stamps the sender byte on relay from the accepted HELLO. Receive buffers are 131072 bytes (`MAX_CLIENT_BUFFER`) and a frame is consumed only when whole. The old 1040 / 1050 / 1055 are unknown ids: logged (`retired protocol 4 ...`) and the client disconnected, never left in the buffer.
- **`wire.py` (new)**: the canonical stream, record checksum and JSON codec, with numeric validation as `serverstore` does it and NUL read as blank. `tests/test_wire.py` reproduces `golden_vectors.json` (made by the TR4W tree's `make_vectors.py`) byte for byte in both directions.
- **The log is a `ServerStore` (`SERVERLOG.tr4wsrv`)**, not `SERVERLOG.TRW`. Deleted: `LOG RECORD SIZE`, the `CE_*` byte-offset readers (`_qso_key`, `_record_last_qso`, `get_contest_type`, the serial scan's `CE_NUMBER_SENT_OFFSET`), the whole-log CRC32, the `(ceQSOID1, ceQSOID2)` set and the 376-byte message size table entries. An existing `SERVERLOG.TRW` is reported once at startup and left in place (never read, never deleted).
- **New** is stored and relayed; **edit** rewrites the newest row with the guid, is relayed and acknowledged (also for a guid not held, which stores nothing); **offline** is stored, never relayed, and acknowledged only after the commit of its run (one transaction per pass); a duplicate guid is neither stored nor relayed (an offline duplicate is acknowledged). A row with a bad checksum, unparsable JSON or a non-canonical number is rejected and logged and the link is kept.
- **Clear all logs** copies the database to `SERVERLOG-backup-<date>-<time>.tr4wsrv` first and refuses to clear when the copy fails (design D9); the server's contest is reset to the requesting station's. **Clear dupesheet / clear mults** now change the rows (`ServerStore.clear_flags`); before, the server only relayed them. The serial scan uses `max_number_sent`.
- **The contest**: the first accepted HELLO's contest id is kept in the database's `meta` (`contest`) and sent in the sync header; the server judges no row.
- **The sync port** streams `{"contest","rows","schema":5}` as a 4-byte-LE-length frame, then one 4-byte-LE-length JSON frame per row, from one `read_all` snapshot. The 19-byte log-info packet carries the row count in `liServerLogSize` (the checksum and contest fields are 0).
- **`serverstore.py`** gained `get_meta`, `set_meta`, `backup` (SQLite online backup), and `release()` now returns False after a failed commit (the run is rolled back, nothing is acknowledged).
- `TR4WServer(config, log_path=None)` takes the log's path; `log_lock` is now an `RLock` (a run of offline rows holds it from the first row to the commit).
- Tests: `tests/test_wire.py`, `tests/test_server.py` (framing split at every byte, 30 back to back, oversize, old ids, bad checksum, the store wiring, the sync stream), `tests/test_serverstore_w3.py`. Run `python -I -m unittest discover -s tests` (the tests use Python 3.10 or newer).
- Not touched here: `tools/netprobe` in the TR4W repository, which still speaks protocol 4.

#### Network protocol 4 (`tr4wserver.py`)

`NET_PROTOCOL_VERSION` is 4, to match TR4W from issue 300 (2026-11-13): the QSO record now also carries the licence year its SENDER sent (a boolean at byte 327 and a Word at 328, carved from the same reserved bytes), so a peer's row records the year the peer sent. The record is still 376 bytes and the packet 384; the server stores and relays the record whole, reads none of it, and needs no other change. The number moves because the two ends must be equal: **a TR4W built before that change (protocol 3) is refused by this server with `SM_PROTOCOL_MISMATCH` (parameter 4), and a protocol-4 TR4W is refused by a protocol-3 server.** An older `SERVERLOG.TRW` needs no conversion: the bytes it holds there are zero, which reads as "no year".

#### Network protocol 3 (`tr4wserver.py`)

`NET_PROTOCOL_VERSION` is 3, to match TR4W from issue 298 (2026-11-12): the QSO record now carries the received year in bytes that were reserved. No size changed and the server neither reads nor alters those bytes; the number moves because the server and a station must name the same protocol, so **a TR4W built before that change is refused by this server, and this server's predecessor refuses a TR4W built after it.** Everything the documents below say about "network protocol 2" (HELLO first, the refusal messages) holds for 3.

#### Optional Tailcat transport: stations on another network (`tailcat_transport.py`, `tr4wserver.py`, `README.md`)

TR4W issue 293. With `TAILCAT = 1` (or `--tailcat`) the server also listens inside a [Tailcat](https://github.com/tailscale/tailcat) tunnel, so a station on another network joins by pasting one address. Off by default; the LAN ports are unchanged and serve at the same time.

- **New module `tailcat_transport.py`**: a `ctypes` binding to the Tailcat C library (`libtailcat`, ABI 1) and a transport that joins each tunnel connection to the existing `handle_new_client` / `handle_sync_client` through a `socket.socketpair()`. The protocol code is not forked and no new local listener is opened. Still no third-party Python dependency.
- **The address is a password and is never logged.** It is written to `tailcat.address` (mode 0600) and printed by the new `a` console command. The web status page shows only the state (`off` / `starting` / `ready` / `failed`).
- **The address survives a restart**: key, pre-shared key and relay region are saved in `tailcat.key.json`. Deleting that file is how every address handed out is withdrawn.
- **A missing library or a network that is not up is not fatal**: the first is reported once, the second retried every 30 s.
- `handle_new_client` takes an optional `hostname` and no longer assumes a TCP socket (`TCP_NODELAY` on a socket pair is refused); log lines name a client through the new `_peer_name`, because a socket pair has no peer address.

#### Network protocol 2: HELLO first (`tr4wserver.py`, `CLAUDE.md`, `README.md`)

**Wire-protocol change. This server now speaks only TR4W 5.x ("network protocol 2"); a 4.x (Delphi 7) station never joins a 5.x network.** The tag `d7-protocol` is the last server that spoke the 4.x wire (98-byte DX spot, letter-coded disconnect, COMPUTERID first, no duplicate-id refusal).

- **`NET_HELLO_ID` (1150), 70 bytes, must be the first message after the password**: protocol version (2), computer id, program version (16) and contest id (48). Anything else first is logged (`first message was not HELLO ... a 4.x client?`) and the connection is dropped. A HELLO naming another protocol gets `SM_PROTOCOL_MISMATCH` (8330, parameter = this server's protocol) and is dropped.
- **The server answers a first HELLO with its own** (computer id 0), stores each accepted HELLO per client, sends a newcomer every other station's, and relays a station's HELLO (including a contest change) to the rest. It never judges a contest.
- The computer id is claimed by the HELLO, with the same first-come-first-served refusal as below. It is no longer taken from `TStationState`.

#### A QSO sent twice is stored and relayed once (`tr4wserver.py`, `CLAUDE.md`)

A TR4W station that was disconnected sends again what it logged meanwhile, and one that crashed before noting what it had sent sends some of it twice. A QSO is told from another by the pair `(ceQSOID1, ceQSOID2)` (offsets 8 and 12 of the record - the same key `update_qso_in_log` already finds an edit by).

- **`NET_QSOINFO_ID` for a pair the log already holds is neither stored nor relayed.** The first copy reached the other stations; each ignores a second anyway.
- **`NET_OFFLINEQSO_ID` for a held pair is not stored but is still acknowledged** (`SM_RECEIVED_UPDATED_QSO`), so the sender is told the server has it. An OFFLINEQSO is still never relayed; the TR4W client now resends offline work as QSOINFO so the other stations get it.
- **`NET_EDITEDQSO_ID` is unchanged**: always applied and relayed, the same change however often it is sent.
- **The pair (0, 0) identifies nothing** (it is what a QSO that did not go through the network path carries) and is stored and relayed every time, as before.
- The set of held pairs is built from `SERVERLOG.TRW` the first time it is asked and kept in step by the server's own appends. **The file is the authority**: the set remembers the size of the file it was built from and is rebuilt when the file is another size (cleared, replaced).
- Checked with `tools/netprobe` `--case resend` in the TR4W repository (a QSO, again as QSOINFO and as OFFLINEQSO, an unseen OFFLINEQSO, two (0, 0) QSOs, an edit, and a burst of 30 or 200 sent twice).

#### Parity with the Delphi `tr4wserver` (`tr4wserver.py`)

- **`NET_NETWORKDXSPOT_ID` is 106 bytes (was 98).** TR4W's `TSpotRecord.FSysTime` became an 8-byte `TDateTime` on 2026-08-25, making the spot 106; this server kept framing 98, so the first cluster spot a connected TR4W sent desynchronised the stream and the client was dropped (measured 2026-10-27 with `tools/netprobe`).
- **`SM_DISCONECT_CLIENT` carries the station's ordinal 1..26** (A=1), as the client announced it, instead of the ASCII letter (65..90). A client ignores anything outside 1..26, so the row of a station that left never cleared.
- **A duplicate computer id is refused** with `SM_COMPUTERID_IN_USE` (8320, parameter = the refused id), exactly as the Delphi server does: first come first served, the asking station's own entry and stations that have disconnected do not count, an id outside 1..26 is refused. The refused station is left connected but unidentified (the client drops itself).

#### Logging improvements

The logging improvements below carry **no wire-protocol or on-disk-format changes.**

#### Custom TRACE level + structured message logging (`tr4wserver.py`, `CLAUDE.md`)

- **New `TRACE` level (5, below `DEBUG`)** registered at import (`logging.addLevelName` + `logging.TRACE` + a `Logger.trace` method). `LOG LEVEL = TRACE` is now valid and round-trips through `_resolve_log_level`/`getLevelName`.
- **`DEBUG` now logs one line per inbound message** — `RX <NAME> (0x….) from <peer> <N>B` — via a new `MESSAGE_NAMES` id→name map, emitted in `process_buffer`. The peer is resolved once per connection in `handle_client` (previously computed only when tracing).
- **HTTP `log_message`**: normal per-request lines moved from `DEBUG` to `TRACE` (browser polls every 2s); `status >= 400` moved from `INFO` to `WARNING` so misconfig stays visible at the default level.

#### Configurable RX/TX tracing (`tr4wserver.py`, `tr4wserver.ini.sample`, `README.md`)

- **`TRACE RX` / `TRACE TX` INI keys** (bool, default `0`) plus a new `--trace-tx` CLI flag mirroring `--trace-rx`. `trace_rx` was previously CLI-only; both are now settings and overridable from the CLI.
- **Raw byte dumps now emit at `TRACE`** (were `INFO`). Enabling either flag (INI or CLI) **forces the effective log level to TRACE** in `main()` so the dumps appear regardless of `LOG LEVEL` — the flag is the whole knob.
- **TX tracing added** at `_safe_sendall`, now an instance method wrapping the module-level `_raw_sendall`, so every send path (broadcasts, password replies, log-info, confirms, sync transfer) funnels through one trace point.

### 1.1 (2026-06-13) — NY4I

Post-1.0 changes. **No wire-protocol or on-disk-format changes** — interoperability with unmodified TR4W clients is unaffected.

#### Repository move to the TR4W organization

- Repository transferred from `ny4i/TR4WServer` to **`TR4W/TR4WServerPy`** (GitHub ownership transfer — history and redirects preserved). Repository URL updated in `CHANGES.md`.
- **Deploy directory renamed** `/home/pi/tr4wserver` → `/home/pi/tr4wserverpy` across `tr4wserver.service` (`WorkingDirectory`/`ExecStart`), `install.sh` (the `sed` placeholder it rewrites at install time — must match the unit file exactly or the path would be corrupted), `README.md`, and `CLAUDE.md`. The systemd service name, the `tr4wserver.py` filename, and `SyslogIdentifier` are intentionally unchanged.

#### Configurable log level (`tr4wserver.py`, `README.md`)

- **`LOG LEVEL` INI key (default `INFO`)** sets logging verbosity — `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`, case-insensitive (`_resolve_log_level`). Applied to the **root** logger so it governs the stderr/journal stream and any `--log-file` tee uniformly, mirroring the import-time `basicConfig`. Unknown values log a warning and fall back to `INFO`. Note: `WARNING` or above also hides the INFO startup banner and `--trace-rx` output (which is emitted at INFO).

#### Config file search path + template (`tr4wserver.py`, `tr4wserver.ini.sample`, `.gitignore`, `README.md`, `CLAUDE.md`)

- **Two-location config search** (`resolve_config_path`): when `--config` is not given, the server looks in the program directory first, then `~/.config/tr4wserver.ini` — most-specific-first, the same precedence `git config` uses. An explicit `--config PATH` bypasses the search. If neither exists, the default is created in the program directory (program-dir copy wins, so `~/.config` is the fallback only when no program-dir ini exists). "Program dir" is the script's own directory (`__file__`), not CWD.
- **`tr4wserver.ini.sample`** added as a tracked, documented template; `.gitignore` broadened from `tr4wserver.ini` to `*.ini` so a per-developer local config is never clobbered by `git pull` (the `.sample` template stays tracked because it isn't a `*.ini`).

### 1.0 (2026-05-16) — NY4I

First versioned release. Establishes baseline parity with the Delphi `tr4wserver.exe` wire protocol as of TR4W log format **v1.7** (`SizeOf(ContestExchange) = 376`), plus operational hardening for unattended Raspberry Pi deployment.

#### Wire-format reconciliation with current `VC.pas` (`tr4wserver.py`, `CLAUDE.md`)

- **Corrected `NET_LOGINFO_MESSAGE = 3030002000`** (verbatim from `VC.pas:2644`). The prior value `0x52544847` (claimed in a comment to be `'GHTR'`) was fabricated and never matched any byte sequence TR4W actually sends — the log-info re-poll path was dead code.
- **Rewrote `TLogFileInformation`** to match the Delphi packed-record layout (6 fields, 19 bytes: `liID`, `liSeverCRC32`, `liLocalCRC32`, `liServerLogSize`, `liLocalLogSize`, `liContest`). Previous 4-field, 14-byte form silently misrendered every field clients tried to read.
- **Rebuilt `MESSAGE_SIZES`** from current `VC.pas` records under `{$A8}` alignment + `{$Z1}` enum size. Notable corrections: `NET_STATIONSTATUS_ID 36→46` (operator field added in TR4W commit `6708783`), `NET_NETWORKDXSPOT_ID 82→98`, `NET_PARAMETER_ID 516→514`, `NET_INTERCOMMESSAGE_ID 128→84`, `NET_CLIENTSTATUS_ID 4→3`, `NET_SPOTVIANETWORK_ID 64→48`, QSO messages `242→384`.
- **`LOG RECORD SIZE` INI key (default 376)** validates `SERVERLOG.TRW` at startup, refusing to run on size mismatch — matches Delphi `tr4wserver.dpr:70-83`. Future `ContestExchange` field adds fail loud instead of silently corrupting the log.
- **Critical handshake fix**: password reads were `recv(50)`; Delphi reads exactly 10 bytes. When TR4W coalesced password + first post-handshake message into one TCP write, the over-read silently dropped the message bytes, causing first-connect failures (`unknown message ID 0x0000`). Now uses `_recv_exact(sock, 10)` matching the Delphi server exactly.

#### Resilience hardening (`tr4wserver.py`)

- **Socket timeouts** on every accepted client: `SOCKET_RECV_TIMEOUT=300s` and `SOCKET_SEND_TIMEOUT=30s` via `SO_SNDTIMEO`. Slow/dead clients no longer freeze broadcast threads.
- **`_safe_sendall()` helper** with `sendall()` everywhere (was `.send()` with no partial-send handling). Dead-peer errors (`BrokenPipe`, `ConnectionReset`, `socket.timeout`, `OSError`) collapse to a "drop this client" path; broadcasts mark dead sockets for cleanup *after* the iteration completes.
- **Reverse DNS off the accept hot path** — moved to a 2-thread `concurrent.futures.ThreadPoolExecutor` with a 2-second hard timeout. Was a 30-second blocker per connection on bad resolvers.
- **Bounded per-client recv buffer** (`MAX_CLIENT_BUFFER = 8192`); overflow disconnects that one client with a diagnostic preview rather than an infinite reparse loop.
- **Unknown message IDs disconnect cleanly** via `UnknownMessageError` instead of the Delphi silent fall-through, which would have stuck a tight reparse loop on layout drift.
- **SIGTERM / SIGHUP handlers** call `server.stop()` so systemd's clean stop completes in-flight broadcasts. `stop()` is idempotent.
- **Streaming chunked CRC32** (was reading the whole log into memory).
- **60-second heartbeat line** (`heartbeat clients=N/26 qsos=M rx=X tx=Y`) so a hung server is visible in `journalctl` even with no client activity.
- **Bind/listen failures** logged via `logger.critical` and re-raised so systemd's retry has clear context in the journal.

#### Live status display (`tr4wserver.py`)

- **`--display` mode**: ANSI clear-screen refresh every 2 seconds in a TTY, with a TR4W-style per-station table (Name, Id, Band+Mode, Freq, St, PTT, Qs, Callsign, D, Op) parsed live from the `TStationState` packets the server already relays. Auto-falls-back to `os.system('cls')` on Windows builds where `ENABLE_VIRTUAL_TERMINAL_PROCESSING` can't be enabled.
- **Last-QSO line** between the header and the table — timestamp, callsign, band+mode, freq, sender computer ID, with `(edit)` tag for `NET_EDITEDQSO_ID`.
- **`s` interactive command** prints the same table once.
- **`--web-port PORT` flag** (and matching `WEB PORT` INI key): opt-in embedded HTML status page on `0.0.0.0:PORT`, no auth, intended for closed multi-op LAN. **Kiosk-friendly**: JavaScript `fetch()` polling against a `/status` plain-text endpoint instead of `<meta http-equiv="refresh">`, so a temporary server outage doesn't replace the browser tab with a chrome error page. Stale data stays visible with a red "offline" indicator until the server comes back. Collision guard refuses to bind on `PORT` or `PORT+1` (the message-bus and sync ports).

#### Serial-number lockout (`tr4wserver.py`, `tr4wserver.ini`)

- **Full implementation** of the Delphi `tr4wserverUnit.pas` state machine when `SERIAL NUMBER LOCKOUT = 1`:
  - Startup scan of `SERVERLOG.TRW` reads `NumberSent` at `CE_NUMBER_SENT_OFFSET=204` from every record, seeds `self.next_serial = max + 1`.
  - On each client connect: `_send_serial_numbers_changed()` pushes the current `next_serial` via `SM_SERIAL_NUMBER_CHANGED` to every `SNT_FREE` client.
  - On inbound `sntReserved` from a client: bumps the shared counter, re-broadcasts to remaining free clients. Mirrors `UpdateSerialNumbersStatus` (`tr4wserverUnit.pas:1132`).
  - On `SM_CLEARALLLOGS_MESSAGE`: re-scans the log, matching `ClearServerLog`'s call.
- **Simplification noted**: uses a single `self.next_serial` rather than the Delphi struct's 26-element per-client mirror — observable behavior is identical (all 26 slots stay in lockstep in the original).
- **Diagnostic logging**: `serial:` log line on every event (scan result, reservation/release with previous and new state, per-broadcast recipient list). Always on when lockout is enabled — made it possible to diagnose a "both stations got serial 4" report from log alone (lockout was disabled in the INI, which in turn disabled the TR4W client-side reservation send via `uNet.pas:1147` `if ServerSerialNumber = 0 then Exit`).
- **Known limitation**: single global counter shared across all bands. CQ WPX Multi-Unlimited requires separate sequences per band — that's a protocol + client + server change, filed upstream as TR4W issue [#913](https://github.com/n4af/TR4W/issues/913).

#### Contest type derivation (`tr4wserver.py`)

- **`get_contest_type()`** now reads `ceContest` at `CE_CONTEST_OFFSET=265` from the first QSO record (matches Delphi `SendLogFileInformation` at `tr4wserverUnit.pas:778-781`) instead of always returning `DUMMYCONTEST`. The "Difference in logs" dialog on TR4W clients now shows the real contest name.

#### Observability (`tr4wserver.py`)

- **`--trace-rx` flag** dumps every `recv()` chunk in hex and every framed message ID. For diagnosing wire-format mismatch.
- **`--log-file PATH` flag** attaches a `FileHandler` to the root logger so heartbeat, connect/disconnect, `serial:`, `--trace-rx`, etc. all tee into the file in addition to stderr/journalctl. Append mode; useful for capturing a diagnostic session for post-hoc analysis.
- **Connect/disconnect events** log to stdout regardless of `--display`, so they always reach journald.

#### Documentation

- **`README.md`**: quick-start (local + Raspberry Pi systemd), CLI flag table, INI key table including the password-change procedure, TR4W version compatibility section explaining when and how to update `LOG RECORD SIZE`, troubleshooting table.
- **`CLAUDE.md`**: source-of-truth pointers into the Delphi tree at `c:\TR4W\tr4w`, verified message-size table with `VC.pas` line refs for every entry, `{$A8}` + `{$Z1}` compiler-switch context, `ContestExchange` field offsets used by the QSO/serial logic, "things to be careful with" section covering known quirks.
- **`c:\TR4W\docs\NETWORK_LOG_AUTO_SYNC.md`** (in the TR4W repo, not this one): feature request for the TR4W client to skip the log-mismatch dialog and auto-synchronize.

---
