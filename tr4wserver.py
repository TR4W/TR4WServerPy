#!/usr/bin/env python3
"""
TR4WSERVER - Python implementation for Raspberry Pi
A network server for the TR4W ham radio contest logging application.

Copyright 2025-2026 Thomas M. Schaefer (NY4I).
This work is a derivative of TR4WSERVER by Dmitriy Gulyaev (UA4WLI),
used under GPL v3. This work is licensed under GPL v3.
"""

import socket
import struct
import threading
import configparser
import concurrent.futures
import json
import os
import html
import signal
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from pathlib import Path
import logging

import serverstore
import wire

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('TR4WSERVER')

# Custom TRACE level, one tier below DEBUG, for the verbose raw-byte dumps
# (TRACE RX / TRACE TX) and the per-request web log line. Registered once at
# import. Setting `logging.TRACE` keeps symmetry with the built-in level
# attributes so `_resolve_log_level('TRACE')` (getattr) and
# `logging.getLevelName()` round-trip the name like DEBUG/INFO/etc.
TRACE_LEVEL = 5
logging.addLevelName(TRACE_LEVEL, 'TRACE')
logging.TRACE = TRACE_LEVEL


def _logger_trace(self, message, *args, **kwargs):
    """`logger.trace(...)` — emit at the custom TRACE level. Mirrors the stdlib
    Logger.debug/info shape, including the `isEnabledFor` guard so the message
    isn't formatted when TRACE is filtered out."""
    if self.isEnabledFor(TRACE_LEVEL):
        self._log(TRACE_LEVEL, message, args, **kwargs)


logging.Logger.trace = _logger_trace

# ----------------------------------------------------------------------------
# Resilience tuning
# ----------------------------------------------------------------------------
# All time values in seconds. Set high enough not to disconnect idle but
# legitimate contest stations, low enough to detect truly dead peers.
SOCKET_RECV_TIMEOUT      = 300   # 5 min — boots silent/dead clients
SOCKET_SEND_TIMEOUT      = 30    # send blocked >30s ⇒ slow consumer, drop it
HOSTNAME_LOOKUP_TIMEOUT  = 2     # bound on synchronous DNS during accept
PASSWORD_RECV_TIMEOUT    = 10    # initial handshake — short, not 5 min
# A computer id held by a stale session of the SAME station (same peer address,
# host name, program version and contest) is taken over by the new connection.
# If the same letter is taken over again within this many seconds, the two
# "same" stations are really two live ones sharing an address (NAT, a tunnel
# gateway): the later claim is refused as before, so they cannot evict each
# other for ever.
ID_TAKEOVER_FLAP_WINDOW  = 30
HEARTBEAT_INTERVAL       = 60    # log a one-line stats heartbeat every minute
DISPLAY_REFRESH_INTERVAL = 2     # interactive --display redraw cadence
WEB_REFRESH_INTERVAL     = 2     # browser meta-refresh cadence for --web-port
# Network protocol 5: the largest frame is a QSO message, 6 header bytes plus
# MAX_WIRE_PAYLOAD; a receive chunk is RECV_CHUNK.  A frame is consumed only when
# whole, so the buffer never holds more than one partial frame plus one chunk
# (60005 + 65536 < 131072).  Anything past this means we are out of sync.
MAX_CLIENT_BUFFER        = 131072
RECV_CHUNK               = 65536

# ============================================================================
# Protocol Constants (from VC.pas)
# ============================================================================

# Network Message IDs
NET_MESSAGESTATE_ID = 1000
NET_LOGCOMPARE_ID = 1010
NET_INTERCOMMESSAGE_ID = 1020
NET_NETWORKDXSPOT_ID = 1030
# Protocol 5 QSO messages: variable length (see WIRE_HEADER).  The protocol 4
# ids 1040 / 1050 / 1055 are deleted and are unknown ids now (RETIRED_QSO_IDS).
NET_WIRE_QSO_ID = 1041
NET_WIRE_EDIT_ID = 1051
NET_WIRE_OFFLINE_ID = 1057
# Protocol 7 (TR4W issue 407): the server's reply to one QSO, EDIT or OFFLINE
# message, naming the row's guid and what became of it.  Server to station only.
NET_WIRE_REPLY_ID = 1058
NET_THIS_QTC_WAS_SEND_ID = 1056
NET_TAKESERVERQSO_ID = 1060
NET_TIMESYN_ID = 1070
NET_PARAMETER_ID = 1080
NET_STATIONSTATUS_ID = 1090
NET_CLIENTSTATUS_ID = 1110
NET_SPOTVIANETWORK_ID = 1120
NET_COMPUTERID_ID = 1130
NET_SERVERMESSAGE_ID = 1140
NET_HELLO_ID = 1150

# Reverse map id -> short name, for the DEBUG "message received" log line.
# Display only; never used for dispatch (process_message switches on the
# numeric constants directly).
MESSAGE_NAMES = {
    NET_MESSAGESTATE_ID: 'MESSAGESTATE',
    NET_LOGCOMPARE_ID: 'LOGCOMPARE',
    NET_INTERCOMMESSAGE_ID: 'INTERCOMMESSAGE',
    NET_NETWORKDXSPOT_ID: 'NETWORKDXSPOT',
    NET_WIRE_QSO_ID: 'WIRE_QSO',
    NET_WIRE_EDIT_ID: 'WIRE_EDIT',
    NET_WIRE_OFFLINE_ID: 'WIRE_OFFLINE',
    NET_WIRE_REPLY_ID: 'WIRE_REPLY',
    NET_THIS_QTC_WAS_SEND_ID: 'THIS_QTC_WAS_SEND',
    NET_TAKESERVERQSO_ID: 'TAKESERVERQSO',
    NET_TIMESYN_ID: 'TIMESYN',
    NET_PARAMETER_ID: 'PARAMETER',
    NET_STATIONSTATUS_ID: 'STATIONSTATUS',
    NET_CLIENTSTATUS_ID: 'CLIENTSTATUS',
    NET_SPOTVIANETWORK_ID: 'SPOTVIANETWORK',
    NET_COMPUTERID_ID: 'COMPUTERID',
    NET_SERVERMESSAGE_ID: 'SERVERMESSAGE',
    NET_HELLO_ID: 'HELLO',
}
# 4-byte sentinel a client sends to ask for an updated TLogFileInformation.
# Value is verbatim from VC.pas:2644 — bytes are 50 29 9A B4 little-endian
# (NOT the ASCII string "GHTR" that an earlier version of this file claimed).
NET_LOGINFO_MESSAGE = 3030002000

# Server Message Types
SM_CLEARALLLOGS_MESSAGE = 8230
SM_SERVERLOG_CHANGED_MESSAGE = 8250
SM_DISCONECT_CLIENT_MESSAGE = 8260
SM_GETSTATUS_MESSAGE = 8270
SM_CLEAR_DUPESHEET_MESSAGE = 8280
SM_CLEAR_MULTSHEET_MESSAGE = 8290
# 8300 (RECEIVED_UPDATED_QSO) is retired with protocol 7: it named no QSO.  The
# reply is NET_WIRE_REPLY_ID.  The number is not to be reused.
SM_SERIAL_NUMBER_CHANGED = 8310
# The server will not take this station's computer id. smParam is the id that
# was refused, as the ordinal 1..26. Sent to the station that arrived second.
SM_COMPUTERID_IN_USE_MESSAGE = 8320
# The server will not speak this station's network protocol. smParam is the
# protocol version the SERVER speaks. The server closes the connection after it.
SM_PROTOCOL_MISMATCH_MESSAGE = 8330

# Network protocol 2 (TR4W 5.x). The first message after the password must be a
# HELLO; the two versions must be equal. Mirrors uNetHello.pas in the TR4W tree.
# V1 (no HELLO at all) is what 4.x stations and the `d7-protocol` tag speak.
# 3 (2026-11-12, TR4W issue 298): the QSO record carries the received year in
# bytes that were reserved. Every size is unchanged and this server stores and
# relays the record without reading them; the number moves only because the
# two ends must be equal.
# 4 (2026-11-13, TR4W issue 300): the QSO record also carries the year its
# SENDER sent (YearSentKnown at byte 327, YearSent at 328..329, from the same
# reserved bytes). Still 376 / 384 bytes, still stored and relayed whole and
# unread; the number moves because the two ends must be equal.
# 5 (2026-11-22, TR4W issues 300 and 341, design 13.7): the QSO is carried as a
# JSON row of the qso table's columns, not as a 376-byte ContestExchange; the
# three QSO messages are variable length with new ids; the server's log is a
# SQLite database; there is no backward compatibility.  A protocol 4 station is
# refused with SM_PROTOCOL_MISMATCH like any other version.
# 7 (2026-11-29, TR4W issue 407): every QSO, EDIT and OFFLINE message with a
# readable guid gets one reply naming the guid (NET_WIRE_REPLY_ID); a station
# marks a row sent only on that reply.  The 8300 message is gone.
NET_PROTOCOL_VERSION = 7

# A variable-length message: 2-byte LE id, 4-byte LE payload length, payload.
# For the QSO messages the payload is 1 sender byte (the station's ordinal, which
# the server re-stamps on relay) followed by the UTF-8 JSON row (wire.py).
WIRE_HEADER = struct.Struct('<HI')
SIZE_OF_WIRE_HEADER = WIRE_HEADER.size        # 6
MAX_WIRE_PAYLOAD = 60000
VARIABLE_MESSAGE_IDS = (NET_WIRE_QSO_ID, NET_WIRE_EDIT_ID, NET_WIRE_OFFLINE_ID,
                        NET_WIRE_REPLY_ID)
# The reply's payload (uNetFraming.BuildWireReply): the answered wire id (2 bytes
# LE), one outcome byte, then the guid in UTF-8.
WIRE_REPLY_HEAD = struct.Struct('<HB')
REPLY_STORED = 1
REPLY_ALREADY_HELD = 2
REPLY_NOT_STORED = 3
MAX_REPLY_GUID_BYTES = 100


def build_wire_reply(answered_id, outcome, guid):
   """The reply frame, or None when there is no guid a reply can name."""
   raw = guid.encode('utf-8', errors='replace')
   if not 1 <= len(raw) <= MAX_REPLY_GUID_BYTES:
      return None
   payload = WIRE_REPLY_HEAD.pack(answered_id, outcome) + raw
   return WIRE_HEADER.pack(NET_WIRE_REPLY_ID, len(payload)) + payload
# Protocol 4's fixed-size QSO ids: unknown now, but named in the log.
RETIRED_QSO_IDS = {1040: 'QSOINFO', 1050: 'EDITEDQSO', 1055: 'OFFLINEQSO'}

# The sync port: a header frame then one frame per row, each a 4-byte LE length
# and UTF-8 JSON (design 13.7).
SYNC_FRAME = struct.Struct('<I')
LOG_FILE_NAME = 'SERVERLOG' + serverstore.SERVER_LOG_EXTENSION
OLD_LOG_FILE_NAME = 'SERVERLOG.TRW'
COLUMNS_FILE_NAME = 'wire_columns.json'
META_CONTEST = 'contest'
HELLO_STRUCT = struct.Struct('<HHBB16s48s')   # id, protocol, computer id, reserved, version, contest id
SIZE_OF_HELLO = HELLO_STRUCT.size             # 70

# Server Constants
MAX_CLIENTS = 26
DEFAULT_PORT = 1061
SERVER_VERSION = "TR4WSERVER Python 1.1"
SERVER_HELLO_VERSION = "python-1.1"   # the version text in the server's HELLO (16 bytes at most)
SEND_TR4W = b'TR4W'
PASS_TR4W = b'PASS'

# ============================================================================
# Data Structures
# ============================================================================

# Default logging verbosity. Overridable via the LOG LEVEL INI key; accepts the
# standard names DEBUG / INFO / WARNING / ERROR / CRITICAL. Note that --trace-rx
# output is emitted at INFO, so a level of WARNING or above silences it.
DEFAULT_LOG_LEVEL = 'INFO'


def _resolve_log_level(name: str):
    """Map an INI LOG LEVEL name to its numeric logging level.

    Accepts the standard level names (case-insensitive). Returns None for an
    unrecognized name so the caller can warn and fall back, rather than raising
    — consistent with this module's swallow-and-default config handling. The
    isinstance check guards against logging attributes that aren't levels
    (e.g. 'getLogger'), which getattr would otherwise return."""
    level = getattr(logging, name.strip().upper(), None)
    return level if isinstance(level, int) else None


CONFIG_FILENAME = 'tr4wserver.ini'


def resolve_config_path(explicit: Optional[str]) -> str:
    """Decide which configuration file the server should use.

    An explicit --config path always wins, with no search. Otherwise search
    most-specific-first, mirroring `git config` precedence (repo-local before
    ~/.gitconfig before /etc) — the natural fit for an app deployed as a git
    checkout:

       1. <program dir>/tr4wserver.ini   — this deployment's config
       2. ~/.config/tr4wserver.ini       — account-wide fallback

    The first that exists is used. If neither exists, the program-dir path is
    returned so the default is created there and the server works out of the
    box; `*.ini` is gitignored, so `git pull` never clobbers it. Because the
    program-dir copy wins, the ~/.config copy is consulted only when no
    tr4wserver.ini sits in the program dir.

    "Program dir" is the directory of this script (not the current working
    directory), so the lookup is stable regardless of where the process was
    launched from. Under the shipped systemd unit the two coincide anyway."""
    if explicit:
        return explicit

    program_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(program_dir, CONFIG_FILENAME),
        os.path.join(os.path.expanduser('~'), '.config', CONFIG_FILENAME),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0]


class UnknownMessageError(Exception):
    """Raised when an inbound message ID isn't in self.message_sizes.

    The Delphi server falls through silently on unknown IDs, which risks an
    infinite reparse loop on layout drift. We disconnect that one client
    instead so the mismatch is visible in the logs."""


class _OfflineRun:
    """One process_buffer pass's run of OFFLINE rows (design 13.6 rule 11).
    `locked`: this pass holds log_lock and the store's held transaction.
    `replies`: (guid, outcome) owed, sent AFTER the commit.
    `failed`: the database failed; the run was rolled back, every reply owed
    says "not stored"."""
    __slots__ = ('locked', 'replies', 'failed')

    def __init__(self):
        self.locked = False
        self.replies = []
        self.failed = False


class ProtocolViolationError(Exception):
    """Raised when a connection breaks the network-protocol-2 handshake: its
    first message was not a HELLO (a 4.x station sends COMPUTERID first), or its
    HELLO names a protocol this server does not speak. The connection is closed;
    the reason is in the message and is logged."""


# Errors that mean "this one client is gone or unresponsive — drop it,
# don't propagate." Anything else is logged as unexpected.
_DEAD_CLIENT_ERRORS = (
    socket.timeout,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    OSError,  # catches "Bad file descriptor", "Transport endpoint not connected"
)


def _computer_id_ordinal(letter: str) -> int:
    """'A'..'Z' as the ordinal the wire carries (A=1 .. Z=26); 0 for anything
    else, which a client's range check then ignores."""
    if len(letter) == 1 and 'A' <= letter <= 'Z':
        return ord(letter) - ord('A') + 1
    return 0


def _cstring(buf: bytes) -> str:
    """Decode a fixed-length null-terminated C string field. TR4W writes ASCII
    callsigns/operator/name; treat anything else as garbage rather than
    raising and tearing down the connection."""
    end = buf.find(b'\x00')
    if end >= 0:
        buf = buf[:end]
    return buf.decode('ascii', errors='replace').rstrip()


class _StatusHTTPHandler(BaseHTTPRequestHandler):
    """Read-only status page for the optional embedded web server.

    Single GET / endpoint returns an HTML page with the same status text
    the terminal display renders, wrapped in <pre> with a meta-refresh
    so a browser tab (phone, tablet, another laptop on the FD LAN) gets
    a self-updating view without SSH. No auth — operator state is not
    sensitive on a closed multi-op LAN. Don't expose this to the
    public internet."""

    # server.tr4w_server is set by start_web_server() on the
    # ThreadingHTTPServer instance.
    def do_GET(self):  # noqa: N802  (stdlib API)
        tr4w = getattr(self.server, 'tr4w_server', None)
        if tr4w is None:
            self._send_plain(503, b'server not ready\n')
            return

        if self.path in ('/', '/index.html'):
            self._send_html(self._render_shell(tr4w))
        elif self.path == '/status':
            body = tr4w._format_status(tr4w.status_snapshot())
            self._send_plain(200, body.encode('utf-8'),
                             content_type='text/plain; charset=utf-8')
        else:
            self._send_plain(404, b'not found\n')

    def _send_plain(self, status: int, body: bytes,
                    content_type: str = 'text/plain; charset=utf-8'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, body: bytes):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _render_shell(self, tr4w) -> bytes:
        """The HTML shell is fetched ONCE per browser tab. After that the
        embedded JavaScript polls /status every WEB_REFRESH_INTERVAL seconds
        and replaces only the <pre> content. The page itself never
        navigates, so a server outage shows an "offline" indicator on the
        already-loaded page instead of being replaced by the browser's
        own error page — important for a kiosk display."""
        initial_text = tr4w._format_status(tr4w.status_snapshot())
        page = f"""<!DOCTYPE html>
<html><head>
<title>TR4WSERVER status</title>
<style>
body {{ font-family: monospace; background: #111; color: #eee;
       margin: 1em; font-size: 14px; }}
pre {{ margin: 0; }}
#indicator {{ margin-top: 1em; font-size: 12px; color: #888; }}
#indicator.online  {{ color: #0c0; }}
#indicator.offline {{ color: #c66; }}
</style>
</head><body>
<pre id="status">{html.escape(initial_text)}</pre>
<div id="indicator" class="online">starting...</div>
<script>
const REFRESH_MS = {WEB_REFRESH_INTERVAL * 1000};
const statusEl = document.getElementById('status');
const indEl    = document.getElementById('indicator');
async function tick() {{
  try {{
    const r = await fetch('/status', {{cache: 'no-store'}});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    statusEl.textContent = await r.text();
    indEl.className = 'online';
    indEl.textContent = 'connected - last update ' + new Date().toLocaleTimeString();
  }} catch (e) {{
    indEl.className = 'offline';
    indEl.textContent = 'server unreachable - showing last known state ('
                      + new Date().toLocaleTimeString() + ')';
  }}
}}
tick();
setInterval(tick, REFRESH_MS);
</script>
</body></html>
"""
        return page.encode('utf-8')

    def log_message(self, fmt, *args):
        # Route normal per-request lines to TRACE so journalctl isn't spammed
        # every 2 seconds by browser polling — they appear only during a trace
        # session. Surface 4xx/5xx at WARNING so accidental misconfig stays
        # visible at the default level.
        try:
            status = int(args[1])
        except (IndexError, ValueError, TypeError):
            status = 0
        level = logging.WARNING if status >= 400 else TRACE_LEVEL
        logger.log(level, "web: %s - %s", self.address_string(), fmt % args)


def _enable_vt_processing() -> bool:
    """Enable ANSI VT processing on Windows stdout so escape sequences are
    interpreted as cursor controls instead of silently dropped.

    Returns True if ANSI can be used (non-Windows always returns True;
    Windows returns True only if SetConsoleMode succeeded). When it
    returns False the caller should fall back to a `cls`-style clear."""
    if os.name != 'nt':
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # STD_OUTPUT_HANDLE = -11
        handle = kernel32.GetStdHandle(-11)
        if handle in (0, -1, None):
            return False
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        new_mode = mode.value | 0x0004
        if not kernel32.SetConsoleMode(handle, new_mode):
            return False
        return True
    except Exception:
        return False


def _raw_sendall(sock: socket.socket, data: bytes) -> bool:
    """sendall with the dead-client errors swallowed.

    Returns True on success, False if the peer is gone or too slow. Callers
    that broadcast use the False return to mark the socket for cleanup;
    callers replying to one client can ignore it.

    This is the raw sender; code paths go through `TR4WServer._safe_sendall`,
    the instance wrapper that adds optional TRACE TX dumping."""
    try:
        sock.sendall(data)
        return True
    except _DEAD_CLIENT_ERRORS:
        return False


@dataclass
class TServerMessage:
    """Server message structure (8 bytes)"""
    sm_id: int = NET_SERVERMESSAGE_ID  # Word (2 bytes)
    sm_message: int = 0  # Word (2 bytes)
    sm_param: int = 0  # Integer (4 bytes)

    def pack(self) -> bytes:
        return struct.pack('<HHi', self.sm_id, self.sm_message, self.sm_param)

    @classmethod
    def unpack(cls, data: bytes) -> 'TServerMessage':
        sm_id, sm_message, sm_param = struct.unpack('<HHi', data[:8])
        return cls(sm_id, sm_message, sm_param)


@dataclass
class TLogFileInformation:
    """Log file information packet (sent server->client on connect or LOGINFO ping).

    Wire layout from VC.pas:1492 (packed record, 19 bytes total). Field name
    'liSeverCRC32' is verbatim Delphi (typo carried from upstream)."""
    li_id: int = NET_LOGCOMPARE_ID  # Word, always NET_LOGCOMPARE_ID
    li_sever_crc32: int = 0  # Cardinal
    li_local_crc32: int = 0  # Cardinal — server always sends 0
    li_server_log_size: int = 0  # Cardinal
    li_local_log_size: int = 0  # Cardinal — server always sends 0
    li_contest: int = 0  # ContestType, 1-byte enum

    def pack(self) -> bytes:
        return struct.pack('<HIIIIB',
                           self.li_id,
                           self.li_sever_crc32,
                           self.li_local_crc32,
                           self.li_server_log_size,
                           self.li_local_log_size,
                           self.li_contest)


SIZE_OF_LOG_FILE_INFORMATION = 19  # struct.calcsize('<HIIIIB')


@dataclass
class ClientEntry:
    """Connected-client state. Most fields are populated lazily as the station
    broadcasts its TStationState packets — until then they stay at the defaults
    and render as blank in the status display."""
    conn: object = None                       # socket.socket
    ip_address: str = ""
    hostname: str = ""
    computer_id: str = ""                     # display letter A..Z
    connected_to_telnet: bool = False
    serial_number: int = 0
    serial_number_status: int = 0             # 0=Free, 1=Reserved

    # Network protocol 2. hello_seen: this connection has sent its HELLO, so
    # anything else from it is now allowed. hello: the last HELLO the server
    # ACCEPTED from it (70 bytes, b"" until there is one) — kept so a station
    # that joins later is told what everyone else announced. contest_id and
    # app_version are read from it for the log and the display only: the server
    # never judges a contest, it stores and relays the text.
    hello_seen: bool = False
    hello: bytes = b""
    contest_id: str = ""
    app_version: str = ""

    # Live status, sourced from TStationState (NET_STATIONSTATUS_ID) packets.
    name: str = ""                            # ssName  (sstComputerNameAndID)
    band: Optional[int] = None                # ssCurrentBand index (sstBandModeFreq)
    mode: Optional[int] = None                # ssCurrentMode index (sstBandModeFreq)
    freq_hz: int = 0                          # ssFreq             (sstBandModeFreq)
    qsos: int = 0                             # ssQSOTotals        (sstQSOs)
    callsign: str = ""                        # ssCallsign         (sstCallsign)
    operator: str = ""                        # ssOperator         (sstOperator)
    ptt_on: bool = False                      # bit 0 of ssStatusByte
    sp_mode: bool = False                     # bit 1 (0=CQ/Run, 1=S&P)
    dupe: bool = False                        # bit 2 (call window shows dupe)


# StationStatusType enum values (VC.pas:1360). Order matters — index = ssType byte.
SST_COMPUTER_NAME_AND_ID = 0
SST_BAND_MODE_FREQ       = 1
SST_PTT                  = 2
SST_OP_MODE              = 3
SST_QSOS                 = 4
SST_CALLSIGN             = 5
SST_OPERATOR             = 6

# Status-byte bit layout (uNet.pas:169).
STATUS_BIT_PTT          = 1 << 0
STATUS_BIT_SP_MODE      = 1 << 1
STATUS_BIT_DUPE         = 1 << 2
STATUS_BIT_PTT_LOCKOUT  = 1 << 3

# TSerialNumberType (VC.pas / tr4wserverUnit.pas:417). Values travel in the
# smParam field of NET_SERVERMESSAGE_ID packets with smMessage = SM_SERIAL_NUMBER_CHANGED.
SNT_FREE     = 0
SNT_RESERVED = 1
SNT_UNKNOWN  = 2

# Display strings for the BandType / ModeType enums. Index = enum value.
# Mirrors VC.pas:1275 (BandStringsArrayWithOutSpaces) and VC.pas:1239
# (ModeStringArray). Update if BandType in VC.pas gains entries — order is
# load-bearing because the wire format sends the raw enum index.
BAND_NAMES = [
    '160','80','40','20','15','10','30','17','12','6','2',
    '222','432','902','1GH','2GH','3GH','5GH','10G','24G','LGT','All','NON',
]
MODE_NAMES = ['CW', 'DIGI', 'SSB', 'BTH', 'NON', 'FM']


# ============================================================================
# Message size table
# ============================================================================
#
# FIXED-size messages only.  Sizes are derived from the Delphi VC.pas record
# definitions and the tr4wserver.cfg compiler switches ({$A8} alignment, {$Z1}
# 1-byte enums); all of these records are `packed`, so a size is the byte sum of
# its fields (TSpotRecord is not packed and pads to 104).  The three QSO
# messages are NOT here: they are variable length (WIRE_HEADER) and framed by
# process_buffer.  Re-verify against VC.pas after any field add.
MESSAGE_SIZES: Dict[int, int] = {
   NET_MESSAGESTATE_ID:    64,   # TMessageState (VC.pas:407)
   NET_STATIONSTATUS_ID:   46,   # TStationState (VC.pas:1362; +ssOperator from commit 6708783)
   NET_NETWORKDXSPOT_ID:  106,   # TNetDXSpot = 2 + SizeOf(TSpotRecord)=104 (FSysTime became a TDateTime, TR4W b285baf7; was 98 / 96)
   NET_TIMESYN_ID:         20,   # TNetTimeSync (VC.pas:1995)
   NET_PARAMETER_ID:      514,   # TParameterToNetwork (VC.pas:2006) = 2 + 256 + 256
   NET_INTERCOMMESSAGE_ID: 84,   # TIntercomMessage (VC.pas:2013) = 2 + 1 + 81 (Str80)
   NET_CLIENTSTATUS_ID:     3,   # TClientStatus (VC.pas:1384) = 2 + 1
   NET_SPOTVIANETWORK_ID:  48,   # TSendSpotViaNetwork (VC.pas:1475) = 2 + 46
   NET_COMPUTERID_ID:       4,   # TComputerNetID (VC.pas:1483)
   NET_SERVERMESSAGE_ID:    8,   # TServerMessage (VC.pas:2020)
   NET_HELLO_ID:     SIZE_OF_HELLO,   # THelloMessage (uNetHello.pas) = 2+2+1+1+16+48
}

# ============================================================================
# TR4W Server Implementation
# ============================================================================

class TR4WServer:
    """TR4W Network Server for multi-station ham radio logging"""

    def __init__(self, config_file: str = "tr4wserver.ini",
                 log_path: Optional[str] = None):
        """`log_path` names the server's SQLite log; None means SERVERLOG.tr4wsrv
        in the current directory (under the shipped systemd unit, the program
        directory)."""
        self.config_file = config_file
        self.port = DEFAULT_PORT
        self.password = "TR4WSERVER"
        self.allow_time_sync = False   # feature removed; kept only so an old ini loads
        self.serial_number_lockout = False
        self.log_level = logging.INFO  # overridden by LOG LEVEL in load_config
        # Raw-byte trace toggles. Set by TRACE RX / TRACE TX (INI) or
        # --trace-rx / --trace-tx (CLI). Enabling either forces the effective
        # log level to TRACE at startup so the dumps actually appear.
        self.trace_rx = False  # dump raw recv chunks + framed message IDs
        self.trace_tx = False  # dump raw bytes sent through _safe_sendall

        # Serial-number lockout state. next_serial is the SHARED counter that
        # the Delphi server keeps mirrored across all 26 per-client slots;
        # the observable behavior is identical, the per-client storage is
        # an artifact of the Delphi struct layout we don't need to replicate.
        # Guarded by clients_lock since every mutation also reads/touches
        # the client list.
        self.next_serial = 1

        # Last QSO that flowed through the server (any of WIRE_QSO / WIRE_OFFLINE
        # / WIRE_EDIT). dict with keys: when, call, band, mode, freq, sender,
        # action. None until first QSO is seen. Replaced atomically — reads
        # don't need a lock.
        self.last_qso: Optional[Dict] = None

        # Optional embedded web status page. 0 disables; otherwise binds to
        # 0.0.0.0:web_port. Set from INI (WEB PORT) and/or --web-port.
        self.web_port = 0
        self._web_httpd: Optional[ThreadingHTTPServer] = None
        self._web_thread: Optional[threading.Thread] = None

        # Optional Tailcat transport, so a station on another network can
        # connect by pasting one address (see tailcat_transport.py). Off unless
        # TAILCAT = 1 in the INI or --tailcat on the command line. An empty
        # library / key-file path means "beside the program".
        self.tailcat_enabled = False
        self.tailcat_library = ''
        self.tailcat_key_file = ''
        self._tailcat = None  # tailcat_transport.TailcatTransport once started

        self.clients: Dict[socket.socket, ClientEntry] = {}
        self.clients_lock = threading.Lock()
        self._id_takeovers: Dict[str, float] = {}   # letter -> time.monotonic() of the last takeover

        self.server_socket: Optional[socket.socket] = None
        self.sync_socket: Optional[socket.socket] = None
        self.running = False
        self._stop_event = threading.Event()  # signals heartbeat/display loops

        self.log_file_path = log_path or LOG_FILE_NAME
        # Guards the ServerStore's one write connection.  A RLOCK: a run of
        # OFFLINE rows holds it from the first row to the commit (see
        # process_buffer), and other messages in the same pass take it again.
        self.log_lock = threading.RLock()
        self.store: Optional[serverstore.ServerStore] = None
        self.codec: Optional[wire.WireCodec] = None

        self.bytes_received = 0
        self.bytes_sent = 0

        # Bounded thread pool keeps slow reverse-DNS off the accept hot path.
        self._resolver = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix='dns'
        )

        self.load_config()
        self.message_sizes = MESSAGE_SIZES
        self.init_log_file()
        # Seed next_serial from the on-disk log. Matches Delphi's
        # ScanLogForSerialsNumbers call from tr4wserver.dpr:96.
        if self.serial_number_lockout:
            self._scan_log_for_serials()

    def load_config(self):
        """Load configuration from INI file. Bad INI ⇒ log + use defaults
        rather than refusing to start; the server will at least be reachable
        on the default port."""
        if not os.path.exists(self.config_file):
            self.save_config()
            logger.info(f"Created default configuration: {self.config_file}")
            return

        config = configparser.ConfigParser()
        try:
            config.read(self.config_file)
        except configparser.Error as e:
            logger.error(f"Cannot parse {self.config_file}: {e}. Using defaults.")
            return

        section = 'TR4WSERVER'
        if section not in config:
            logger.warning(f"{self.config_file} missing [{section}] section. Using defaults.")
            return

        try:
            self.port = config.getint(section, 'PORT', fallback=DEFAULT_PORT)
            self.password = config.get(section, 'SERVER PASSWORD', fallback='TR4WSERVER')
            self.allow_time_sync = config.getint(section, 'ALLOW TIME SYNCHRONIZING', fallback=1) == 1
            self.serial_number_lockout = config.getint(section, 'SERIAL NUMBER LOCKOUT', fallback=0) == 1
            self.web_port = config.getint(section, 'WEB PORT', fallback=0)
            self.trace_rx = config.getint(section, 'TRACE RX', fallback=0) == 1
            self.trace_tx = config.getint(section, 'TRACE TX', fallback=0) == 1
            self.tailcat_enabled = config.getint(section, 'TAILCAT', fallback=0) == 1
            self.tailcat_library = config.get(section, 'TAILCAT LIBRARY', fallback='').strip()
            self.tailcat_key_file = config.get(section, 'TAILCAT KEY FILE', fallback='').strip()

            level_name = config.get(section, 'LOG LEVEL', fallback=DEFAULT_LOG_LEVEL)
            level = _resolve_log_level(level_name)
            if level is None:
                logger.warning(f"Unknown LOG LEVEL '{level_name}' in {self.config_file}; "
                               f"using {DEFAULT_LOG_LEVEL}.")
                level = _resolve_log_level(DEFAULT_LOG_LEVEL)
            self.log_level = level
            # Set the root logger so the level applies uniformly to every
            # handler (stderr/journal and any --log-file tee). This mirrors the
            # basicConfig() call at import time, which also targets root.
            logging.getLogger().setLevel(self.log_level)
        except (ValueError, configparser.Error) as e:
            logger.error(f"Bad value in {self.config_file}: {e}. Using defaults for affected keys.")

        logger.info(f"Configuration loaded from {self.config_file}")

    def save_config(self):
        """Save configuration to INI file"""
        config = configparser.ConfigParser()
        config['TR4WSERVER'] = {
            'PORT': str(self.port),
            'SERVER PASSWORD': self.password,
            'ALLOW TIME SYNCHRONIZING': '1' if self.allow_time_sync else '0',
            'SERIAL NUMBER LOCKOUT': '1' if self.serial_number_lockout else '0',
            'WEB PORT': str(self.web_port),
            'LOG LEVEL': logging.getLevelName(self.log_level),
            'TRACE RX': '1' if self.trace_rx else '0',
            'TRACE TX': '1' if self.trace_tx else '0',
            'TAILCAT': '1' if self.tailcat_enabled else '0',
            'TAILCAT LIBRARY': self.tailcat_library,
            'TAILCAT KEY FILE': self.tailcat_key_file,
        }
        with open(self.config_file, 'w') as f:
            config.write(f)

    def init_log_file(self):
        """Open the server's SQLite log (SERVERLOG.tr4wsrv), creating it when
        there is none.

        An existing SERVERLOG.TRW beside it is the protocol 4 log: it is
        REPORTED once here and left where it is, never read, never deleted
        (design 13.7: no backward compatibility, and no data destroyed).

        A file that is not this server's log (wrong application id, schema
        version or columns, or failing its integrity check) raises
        serverstore.ServerStoreError and the server does not start; it is
        never silently reused or migrated (design 13.6 rule 12)."""
        program_dir = os.path.dirname(os.path.abspath(__file__))
        columns = serverstore.load_columns(
            os.path.join(program_dir, COLUMNS_FILE_NAME))
        self.codec = wire.WireCodec(columns)
        old_log = os.path.join(
            os.path.dirname(os.path.abspath(self.log_file_path)), OLD_LOG_FILE_NAME)
        if os.path.exists(old_log):
            logger.warning(
                f"{old_log} is the protocol 4 server log. This server (protocol "
                f"{NET_PROTOCOL_VERSION}) does not read it; it is left in place. "
                f"Its QSOs are not served.")
        self.store = serverstore.ServerStore(self.log_file_path, columns)
        logger.info(f"Server log: {self.log_file_path} ({self.get_qso_count()} QSOs)")

    def get_qso_count(self) -> int:
        """Number of QSOs in the log (committed ones)."""
        with self.log_lock:
            try:
                return self.store.count()
            except Exception as e:
                logger.warning(f"get_qso_count: {e}")
                return 0

    def check_password(self, data: bytes) -> bool:
        """Verify client password"""
        # Handle HTTP-style password (GET /PASS ...)
        if len(data) > 10 and data[:4] == b'GET ' and data[6:10] == b'PASS':
            password_bytes = data[11:21]
        else:
            password_bytes = data[:10]

        expected = self.password.encode('ascii').ljust(10, b'\x00')[:10]
        return password_bytes == expected

    def start(self):
        """Start the server. Bind/listen failures are surfaced loudly so
        systemd's restart loop has something useful in journalctl."""
        try:
            self.server_socket = self._make_listener(self.port, MAX_CLIENTS)
            self.sync_socket   = self._make_listener(self.port + 1, MAX_CLIENTS)
        except OSError as e:
            logger.critical(
                f"Cannot bind to port {self.port}/{self.port + 1}: {e}. "
                f"Is another tr4wserver already running?"
            )
            raise

        self.running = True
        self._stop_event.clear()

        # Server's own IP, just for the startup banner.
        try:
            ip_address = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip_address = "0.0.0.0"

        logger.info(f"{SERVER_VERSION}")
        logger.info(f"Server IP: {ip_address}")
        logger.info(f"Listening on port {self.port} (main) and {self.port + 1} (sync)")
        logger.info(f"Log file: {self.log_file_path} ({self.get_qso_count()} QSOs)")

        threading.Thread(target=self.accept_clients,      daemon=True, name='accept-main').start()
        threading.Thread(target=self.accept_sync_clients, daemon=True, name='accept-sync').start()
        threading.Thread(target=self._heartbeat_loop,     daemon=True, name='heartbeat').start()

        if self.web_port:
            self._start_web_server(self.web_port)

        if self.tailcat_enabled:
            self._start_tailcat()

    def _start_tailcat(self):
        """Bring up the optional Tailcat transport. Never fatal: the LAN ports
        are the real service, and a missing library or a network that is not
        up yet is reported by the transport and leaves them untouched.

        The transport listens on the SAME two port numbers inside the tunnel,
        because a TR4W client finds the sync port by adding one to the main
        port and that rule must hold over either road."""
        try:
            import tailcat_transport
        except ImportError as e:
            logger.error(f"tailcat: tailcat_transport.py is missing ({e}); "
                         f"remote stations cannot connect")
            return
        program_dir = os.path.dirname(os.path.abspath(__file__))
        library = self.tailcat_library or tailcat_transport.default_library_path(program_dir)
        key_file = self.tailcat_key_file or os.path.join(
            program_dir, tailcat_transport.KEY_FILE_NAME)
        self._tailcat = tailcat_transport.TailcatTransport(
            library, key_file,
            {
                self.port:     lambda s, addr: self.handle_new_client(s, addr, hostname='tailcat'),
                self.port + 1: self.handle_sync_client,
            },
        )
        logger.info(f"tailcat: starting (library {library})")
        self._tailcat.start()

    def tailcat_state(self) -> str:
        """One word for the status displays: off / starting / ready / failed."""
        return self._tailcat.state if self._tailcat is not None else 'off'

    def tailcat_address(self) -> str:
        """The address remote stations paste into TR4W, or '' when there is
        none. IT IS A PASSWORD: print it only where the operator asked for it,
        never to the log and never on the web status page."""
        return self._tailcat.address if self._tailcat is not None else ''

    def _start_web_server(self, port: int):
        """Bring up the optional read-only HTTP status page on 0.0.0.0:port.
        Failure to bind is logged but non-fatal — the main message bus is
        the real service, the web page is just convenience."""
        if port in (self.port, self.port + 1):
            # Windows SO_REUSEADDR semantics would let this "succeed" but
            # connections get split between the two listeners, breaking both.
            logger.error(
                f"Web port {port} collides with the message ({self.port}) or "
                f"sync ({self.port + 1}) port; skipping web status page."
            )
            return
        try:
            httpd = ThreadingHTTPServer(('0.0.0.0', port), _StatusHTTPHandler)
        except OSError as e:
            logger.error(f"Web status port {port} unavailable: {e}; continuing without it")
            return
        httpd.tr4w_server = self
        self._web_httpd = httpd
        self._web_thread = threading.Thread(
            target=httpd.serve_forever, daemon=True, name='web-status',
            kwargs={'poll_interval': 0.5},  # responsiveness to shutdown()
        )
        self._web_thread.start()
        logger.info(f"Web status page on http://0.0.0.0:{port}/")

    def _stop_web_server(self):
        if self._web_httpd is None:
            return
        try:
            self._web_httpd.shutdown()
            self._web_httpd.server_close()
        except Exception as e:
            logger.warning(f"Web status shutdown error: {e}")
        self._web_httpd = None
        self._web_thread = None

    def _make_listener(self, port: int, backlog: int) -> socket.socket:
        """Create+bind+listen on a port. Caller handles OSError."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('0.0.0.0', port))
        s.listen(backlog)
        return s

    def _heartbeat_loop(self):
        """Periodic single-line stats so a hung server is visible in journalctl
        even when no clients are talking. Uses Event.wait so it exits promptly
        on shutdown."""
        while self.running:
            if self._stop_event.wait(HEARTBEAT_INTERVAL):
                return
            with self.clients_lock:
                n = len(self.clients)
            logger.info(
                f"heartbeat clients={n}/{MAX_CLIENTS} "
                f"qsos={self.get_qso_count()} "
                f"rx={self.bytes_received} tx={self.bytes_sent}"
            )

    def accept_clients(self):
        """Accept incoming client connections on main port"""
        while self.running:
            try:
                client_socket, addr = self.server_socket.accept()
                threading.Thread(
                    target=self.handle_new_client,
                    args=(client_socket, addr),
                    daemon=True,
                    name=f'client-{addr[0]}',
                ).start()
            except OSError as e:
                if self.running:
                    logger.error(f"Accept error: {e}")
                    # Brief backoff so a recurring EMFILE etc doesn't tight-loop.
                    time.sleep(0.5)

    def accept_sync_clients(self):
        """Accept incoming sync connections for log file transfer"""
        while self.running:
            try:
                client_socket, addr = self.sync_socket.accept()
                threading.Thread(
                    target=self.handle_sync_client,
                    args=(client_socket, addr),
                    daemon=True,
                    name=f'sync-{addr[0]}',
                ).start()
            except OSError as e:
                if self.running:
                    logger.error(f"Sync accept error: {e}")
                    time.sleep(0.5)

    def handle_new_client(self, client_socket: socket.socket, addr: Tuple[str, int],
                          hostname: Optional[str] = None):
        """Authenticate a new client and hand it to handle_client.

        `hostname` is given by a transport that already knows what to call the
        peer (Tailcat: its address is not in any DNS), and skips the reverse
        lookup.

        Authentication uses a short, separate timeout — we don't want a hung
        TCP-handshake-only attacker to occupy a client slot for 5 minutes.

        We deliberately receive EXACTLY the password length (10 bytes for the
        normal form, 21 if the client uses the legacy GET /PASS HTTP form).
        The Delphi server does the same. Reading more than that would drain
        the kernel TCP buffer of bytes that belong to the first post-handshake
        message — we'd silently lose them, since check_password discards
        anything past the password."""
        registered = False
        try:
            client_socket.settimeout(PASSWORD_RECV_TIMEOUT)
            time.sleep(0.2)  # mirrors the Delphi server's 200ms settle delay

            try:
                data = self._recv_exact(client_socket, 10)
            except _DEAD_CLIENT_ERRORS as e:
                logger.info(f"Client {addr[0]} disconnected during auth: {e}")
                return
            if data is None:
                return
            # Legacy "GET /PASS XXXXXXXXXX" form: pull the remaining 11 bytes.
            if data[:4] == b'GET ':
                tail = self._recv_exact(client_socket, 11)
                if tail is None:
                    return
                data += tail

            if not self.check_password(data):
                self._safe_sendall(client_socket, PASS_TR4W)
                logger.info(f"Client {addr[0]} - invalid password")
                return

            if not self._safe_sendall(client_socket, SEND_TR4W):
                return

            # Switch to operational timeouts (long recv, modest send).
            try:
                client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                # Not a TCP socket: a Tailcat connection arrives as one end of
                # a socket pair, which has no Nagle delay to switch off.
                pass
            client_socket.settimeout(SOCKET_RECV_TIMEOUT)
            self._set_send_timeout(client_socket, SOCKET_SEND_TIMEOUT)

            if hostname is None:
                hostname = self._reverse_dns(addr[0])

            with self.clients_lock:
                if len(self.clients) >= MAX_CLIENTS:
                    logger.warning(f"Max clients reached, rejecting {addr[0]}")
                    return
                self.clients[client_socket] = ClientEntry(
                    conn=client_socket, ip_address=addr[0], hostname=hostname,
                )
                registered = True
                total = len(self.clients)

            logger.info(f"Client connected: {addr[0]} ({hostname}) - Total: {total}")
            self.send_log_file_info(client_socket)
            # Mirrors tr4wserver.dpr:421-422: after sending the log info,
            # push the current next-serial to all free clients (which always
            # includes the one we just registered).
            self._send_serial_numbers_changed()
            self.handle_client(client_socket)

        except _DEAD_CLIENT_ERRORS as e:
            logger.info(f"Client {addr[0]} dropped: {e}")
        except Exception as e:
            logger.exception(f"Unexpected error handling new client {addr[0]}: {e}")
        finally:
            if registered:
                self.remove_client(client_socket)
            else:
                try:
                    client_socket.close()
                except OSError:
                    pass

    def _reverse_dns(self, ip: str) -> str:
        """Reverse-DNS lookup with a hard 2s ceiling. Slow resolvers used to
        block the per-connection thread for the full system DNS timeout
        (often 30s); this caps that without losing the hostname when it
        resolves quickly."""
        future = self._resolver.submit(socket.gethostbyaddr, ip)
        try:
            return future.result(timeout=HOSTNAME_LOOKUP_TIMEOUT)[0]
        except (concurrent.futures.TimeoutError, OSError, IndexError):
            return "?"

    @staticmethod
    def _set_send_timeout(sock: socket.socket, seconds: int):
        """Apply SO_SNDTIMEO without disturbing the recv timeout. Falls back
        silently on platforms (or platforms' Python builds) that don't expose
        the option — the recv timeout still bounds the worst case."""
        try:
            timeval = struct.pack('@ll', seconds, 0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, timeval)
        except (OSError, AttributeError):
            pass

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
        """Receive exactly n bytes or return None if the peer closed.

        Used for the password handshake where over-reading the kernel buffer
        would silently drop bytes from the first real message."""
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def handle_sync_client(self, client_socket: socket.socket, addr: Tuple[str, int]):
        """Stream the server log to a sync client (see _send_sync_stream).
        Bounded by socket timeouts so a slow consumer can't hang the thread."""
        client_socket.settimeout(PASSWORD_RECV_TIMEOUT)
        self._set_send_timeout(client_socket, SOCKET_SEND_TIMEOUT)
        try:
            time.sleep(0.05)

            try:
                data = self._recv_exact(client_socket, 10)
            except _DEAD_CLIENT_ERRORS as e:
                logger.info(f"Sync client {addr[0]} dropped during auth: {e}")
                return
            if data is None:
                return
            if data[:4] == b'GET ':
                tail = self._recv_exact(client_socket, 11)
                if tail is None:
                    return
                data += tail
            if not self.check_password(data):
                return

            if not self._send_sync_stream(client_socket, addr[0]):
                return

        except OSError as e:
            logger.error(f"Sync client {addr[0]} I/O error: {e}")
        except Exception as e:
            logger.exception(f"Unexpected sync client error for {addr[0]}: {e}")
        finally:
            try:
                client_socket.close()
            except OSError:
                pass

    def _sync_header(self, rows: int) -> bytes:
        """The sync stream's first frame: {"contest","rows","schema"}, as a
        4-byte LE length and UTF-8 JSON (design 13.7)."""
        with self.log_lock:
            contest = self.store.get_meta(META_CONTEST, '') or ''
        text = json.dumps({'contest': contest, 'rows': rows,
                           'schema': NET_PROTOCOL_VERSION},
                          ensure_ascii=False, separators=(',', ':'))
        body = text.encode('utf-8')
        return SYNC_FRAME.pack(len(body)) + body

    def _sync_row_frame(self, values: List[str]) -> bytes:
        """One row of the sync stream: 4-byte LE length and the UTF-8 JSON row
        (defaults omitted, "k" the checksum), with no sender byte."""
        body = self.codec.encode(values).encode('utf-8')
        return SYNC_FRAME.pack(len(body)) + body

    def _send_sync_stream(self, client_socket: socket.socket, peer: str) -> bool:
        """Stream the log to a sync client: the header frame, then every row
        in arrival order.  ALL the rows come from ONE read_all snapshot of what
        is committed, so a QSO arriving meanwhile is neither half-sent nor
        counted in the header and missing from the rows.  Only the header's
        `contest` is read from the write connection (briefly, under log_lock);
        the rows are read on a connection of their own, so a slow consumer
        never holds log_lock.  Returns True when the whole stream was sent."""
        rows = self.store.read_all()
        out = bytearray(self._sync_header(len(rows)))
        for values in rows:
            out += self._sync_row_frame(values)
            if len(out) >= 65536:
                if not self._safe_sendall(client_socket, bytes(out)):
                    logger.warning(f"Sync client {peer} disconnected mid-transfer")
                    return False
                self.bytes_sent += len(out)
                out.clear()
        if out:
            if not self._safe_sendall(client_socket, bytes(out)):
                logger.warning(f"Sync client {peer} disconnected before the end")
                return False
            self.bytes_sent += len(out)
        logger.info(f"Sent the log to {peer} ({len(rows)} QSOs)")
        return True

    def handle_client(self, client_socket: socket.socket):
        """Drain messages from a connected client until it disconnects, times
        out, or sends garbage. Buffer is capped — if it grows past the cap
        we're out of sync with the client and trying to recover would risk
        log corruption."""
        buffer = b''
        # Resolve the peer once per connection (cheap, one syscall) so it's
        # available for both the DEBUG per-message line and the optional
        # TRACE RX dump, regardless of whether tracing is on.
        peer = self._peer_name(client_socket)

        while self.running:
            try:
                data = client_socket.recv(RECV_CHUNK)
                if not data:
                    break  # clean FIN from peer

                self.bytes_received += len(data)
                buffer += data

                if self.trace_rx:
                    logger.trace(f"RX[{peer}] +{len(data)}B buf={len(buffer)}B "
                                 f"head: {data[:64].hex(' ')}")

                if len(buffer) > MAX_CLIENT_BUFFER:
                    raise UnknownMessageError(
                        f"buffer overflow ({len(buffer)} bytes accumulated, cap "
                        f"{MAX_CLIENT_BUFFER}); message_sizes likely out of sync"
                    )

                buffer = self.process_buffer(client_socket, buffer, peer)

            except UnknownMessageError as e:
                # Layout drift between this server and the client. Disconnect
                # rather than silently dropping bytes — a stale message_sizes
                # entry would otherwise cause an infinite reparse loop.
                logger.error(f"Disconnecting client: {e}")
                break
            except ProtocolViolationError as e:
                # Network protocol 2 handshake broken (no HELLO first, or a
                # protocol this server does not speak). Not a server fault.
                logger.warning(f"[Net] {e}")
                break
            except socket.timeout:
                logger.info(f"Client idle for >{SOCKET_RECV_TIMEOUT}s, disconnecting")
                break
            except _DEAD_CLIENT_ERRORS as e:
                logger.info(f"Client connection lost: {e}")
                break
            except Exception as e:
                logger.exception(f"Unexpected client handler error: {e}")
                break

    def _variable_frame_size(self, buffer: bytes, msg_id: int) -> Optional[int]:
        """Total size (header + payload) of the variable-length frame at the
        head of `buffer`, or None until its 6 header bytes have arrived.

        A payload over MAX_WIRE_PAYLOAD is a protocol error, refused the moment
        the length is known: the sender is disconnected (UnknownMessageError,
        logged by handle_client) rather than the buffer being left holding bytes
        that can never complete."""
        if len(buffer) < SIZE_OF_WIRE_HEADER:
            return None
        _id, length = WIRE_HEADER.unpack_from(buffer)
        if length > MAX_WIRE_PAYLOAD:
            raise UnknownMessageError(
                f"{MESSAGE_NAMES.get(msg_id, msg_id)} frame declares a payload "
                f"of {length} bytes, over the {MAX_WIRE_PAYLOAD}-byte cap; "
                f"protocol violation")
        return SIZE_OF_WIRE_HEADER + length

    def process_buffer(self, client_socket: socket.socket, buffer: bytes,
                       peer: str = '?') -> bytes:
        """Process received data buffer and return remaining data.

        A frame is consumed only when whole: a fixed message by its table
        size, a QSO message by its 6-byte header (id, payload length).

        A run of OFFLINE rows in one pass is ONE database transaction,
        committed when the pass ends (or earlier, when anything else needs
        the store); the rows' ACKs go out only after that commit (design 13.6
        rule 11).

        `peer` is the sender's IP, used only for the DEBUG/TRACE log lines."""
        run = _OfflineRun()
        try:
            while len(buffer) >= 2:
                # NET_LOGINFO_MESSAGE is a 4-byte sentinel. Check it first because
                # its low Word doesn't collide with any real message ID.
                if len(buffer) >= 4:
                    dword = struct.unpack('<I', buffer[:4])[0]
                    if dword == NET_LOGINFO_MESSAGE:
                        self._require_hello(client_socket, 'LOGINFO sentinel', peer)
                        logger.debug(f"RX LOGINFO sentinel from {peer}")
                        self.send_log_file_info(client_socket)
                        buffer = buffer[4:]
                        continue

                msg_id = struct.unpack('<H', buffer[:2])[0]
                if msg_id in VARIABLE_MESSAGE_IDS:
                    msg_size = self._variable_frame_size(buffer, msg_id)
                    if msg_size is None:
                        break  # Wait for the rest of the header
                else:
                    msg_size = self.message_sizes.get(msg_id)
                    if msg_size is None or msg_size <= 0:
                        # First 32 bytes (was 16) — gives more context for
                        # diagnosing layout drift / mid-stream desync.
                        preview = buffer[:32].hex(' ')
                        retired = RETIRED_QSO_IDS.get(msg_id)
                        why = (f"retired protocol 4 {retired} message "
                               f"(this server speaks protocol {NET_PROTOCOL_VERSION})"
                               if retired else "unknown or zero-size message")
                        raise UnknownMessageError(
                            f"{why} ID {msg_id} (0x{msg_id:04x}); "
                            f"buffer head: {preview}"
                        )

                if len(buffer) < msg_size:
                    break  # Wait for more data

                # Network protocol 2: nothing but HELLO until a HELLO has been seen.
                if msg_id != NET_HELLO_ID:
                    self._require_hello(client_socket,
                                        MESSAGE_NAMES.get(msg_id, str(msg_id)), peer)

                # DEBUG: one line per inbound message — what and from where.
                # The full byte dump is TRACE-only, gated by TRACE RX below.
                logger.debug(f"RX {MESSAGE_NAMES.get(msg_id, '?')} "
                             f"(0x{msg_id:04x}) from {peer} {msg_size}B")
                if self.trace_rx:
                    logger.trace(f"  frame id={msg_id} (0x{msg_id:04x}) size={msg_size}")

                message = buffer[:msg_size]
                buffer = buffer[msg_size:]
                self.process_message(client_socket, msg_id, message, run)
        finally:
            self._finish_offline_run(client_socket, run)

        return buffer

    def process_message(self, client_socket: socket.socket, msg_id: int, data: bytes,
                        run: Optional['_OfflineRun'] = None):
        """Process a complete message. `run` is the pass's held OFFLINE run
        (process_buffer's); a caller that has none gets a run of its own,
        finished before this returns."""
        own_run = run is None
        if own_run:
            run = _OfflineRun()
        try:
            self._dispatch_message(client_socket, msg_id, data, run)
        finally:
            if own_run:
                self._finish_offline_run(client_socket, run)

    def _dispatch_message(self, client_socket: socket.socket, msg_id: int,
                          data: bytes, run: '_OfflineRun'):
        try:
            if msg_id != NET_WIRE_OFFLINE_ID and run.locked:
                # Anything else that reads or writes the store, or relays, must
                # see the held rows committed first.
                self._finish_offline_run(client_socket, run)

            if msg_id == NET_HELLO_ID:
                self._accept_hello(client_socket, data)

            elif msg_id == NET_MESSAGESTATE_ID:
                self.broadcast_to_clients(client_socket, data, include_sender=True)

            elif msg_id == NET_STATIONSTATUS_ID:
                self._update_station_state(client_socket, data)
                self.broadcast_to_clients(client_socket, data, include_sender=True)

            elif msg_id == NET_NETWORKDXSPOT_ID:
                self.broadcast_to_clients(client_socket, data, include_sender=False)

            elif msg_id == NET_TIMESYN_ID:
                # REMOVED 2026-11-03 (TR4W): a station may not set another's
                # clock. An older station still sends the 20-byte packet, so it
                # is framed and SKIPPED here, never relayed (as the in-tree
                # server does). ALLOW TIME SYNCHRONIZING is read and ignored.
                logger.debug("time-sync packet from an older station skipped, not relayed")

            elif msg_id == NET_PARAMETER_ID:
                self.broadcast_to_clients(client_socket, data, include_sender=False)

            elif msg_id == NET_INTERCOMMESSAGE_ID:
                self.broadcast_to_clients(client_socket, data, include_sender=True)

            elif msg_id == NET_WIRE_EDIT_ID:
                self._handle_wire_edit(client_socket, data)

            elif msg_id == NET_WIRE_OFFLINE_ID:
                self._handle_wire_offline(client_socket, data, run)

            elif msg_id == NET_WIRE_QSO_ID:
                self._handle_wire_new(client_socket, data)

            elif msg_id == NET_WIRE_REPLY_ID:
                logger.warning("a station sent a server reply message - skipped")

            elif msg_id == NET_CLIENTSTATUS_ID:
                self.update_client_status(client_socket, data)

            elif msg_id == NET_SPOTVIANETWORK_ID:
                self.forward_spot_to_telnet_client(client_socket, data)

            elif msg_id == NET_COMPUTERID_ID:
                self.set_computer_id(client_socket, data)

            elif msg_id == NET_SERVERMESSAGE_ID:
                self.handle_server_message(client_socket, data)

        except ProtocolViolationError:
            raise  # the connection is closed by handle_client, not swallowed here
        except Exception as e:
            logger.error(f"Error processing message {msg_id}: {e}")

    # ------------------------------------------------------------------
    # QSO messages (protocol 5)
    # ------------------------------------------------------------------

    def _decode_wire_message(self, client_socket: socket.socket, data: bytes,
                             what: str, kind_id: int) -> Optional[List[str]]:
        """The row in a QSO message, or None after logging why it was refused.

        A row is refused -- logged, not stored, not relayed -- when its payload
        is empty, is not UTF-8, is not one JSON object, holds a numeric value
        that is not canonical digits, or carries a checksum that does not match
        its values. The link is NOT dropped for any of these: one bad row is
        not a framing error, and the frame itself was whole."""
        peer = self._peer_name(client_socket)
        if not self._has_accepted_hello(client_socket):
            logger.warning(f"{peer}: a {what} row from a connection with no accepted "
                           f"HELLO: refused, not stored, not relayed")
            return None
        payload = data[SIZE_OF_WIRE_HEADER:]
        if len(payload) < 2:
            logger.warning(f"{peer}: rejected a {what} row: the payload is "
                           f"{len(payload)} byte(s)")
            return None
        try:
            text = payload[1:].decode('utf-8')
        except UnicodeDecodeError as e:
            logger.warning(f"{peer}: rejected a {what} row: not UTF-8 ({e})")
            return None
        try:
            return self.codec.decode_verified(text)
        except wire.WireError as e:
            logger.warning(f"{peer}: rejected a {what} row: {e}")
            # When the row can still be named, its sender is told "not stored":
            # silence would look like a dead link to it.
            self.send_wire_reply(client_socket, kind_id, self._readable_guid(text),
                                 REPLY_NOT_STORED)
            return None

    def _readable_guid(self, text: str) -> str:
        """The guid of a refused row, or '' when the payload is not one JSON
        object holding a text guid."""
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return ''
        guid = obj.get('guid') if isinstance(obj, dict) else None
        return guid if isinstance(guid, str) else ''

    def _guid_of(self, values: List[str]) -> str:
        return values[self.codec.names.index('guid')]

    def _sender_ordinal(self, client_socket: socket.socket) -> int:
        """The station's computer id as the wire's sender byte (A=1 .. Z=26, 0
        when it has none): taken from the ACCEPTED hello, never from what the
        sender wrote in the frame."""
        with self.clients_lock:
            entry = self.clients.get(client_socket)
            letter = entry.computer_id if entry else ''
        return _computer_id_ordinal(letter)

    def _has_accepted_hello(self, client_socket: socket.socket) -> bool:
        """True when this connection has an ACCEPTED HELLO. A station refused
        for its computer id stays connected but unidentified; its QSO frames are
        refused (same as the in-tree server): it is not a member of the network
        and its sender byte could not be re-stamped."""
        with self.clients_lock:
            entry = self.clients.get(client_socket)
            return bool(entry and entry.hello)

    def _relay_wire_message(self, sender: socket.socket, data: bytes):
        """Send a QSO message to every OTHER station, byte for byte except the
        sender byte, which is re-stamped from the accepted HELLO. The JSON is
        relayed exactly as it arrived (it was verified, not rebuilt)."""
        frame = bytearray(data)
        frame[SIZE_OF_WIRE_HEADER] = self._sender_ordinal(sender)
        self.broadcast_to_clients(sender, bytes(frame), include_sender=False)

    def _handle_wire_new(self, client_socket: socket.socket, data: bytes):
        """NEW: stored unless its guid is held; relayed when stored, and also
        when the database refused it (issue 314); not relayed when its guid is
        already held or the row is not one of the log's schema."""
        values = self._decode_wire_message(client_socket, data, 'new-QSO',
                                           NET_WIRE_QSO_ID)
        if values is None:
            return
        with self.log_lock:
            result = self.store.insert_if_absent(values)
        outcome = {serverstore.INSERT_STORED: REPLY_STORED,
                   serverstore.INSERT_DUPLICATE: REPLY_ALREADY_HELD}.get(
                       result, REPLY_NOT_STORED)
        self.send_wire_reply(client_socket, NET_WIRE_QSO_ID, self._guid_of(values),
                             outcome)
        if result == serverstore.INSERT_STORED:
            self._relay_wire_message(client_socket, data)
            self._record_last_qso(client_socket, values, 'new')
            logger.info(f"QSO added to log. Total: {self.get_qso_count()}")
        elif result == serverstore.INSERT_DUPLICATE:
            logger.info("NEW QSO already in the server log - not stored, not relayed")
        elif result == serverstore.INSERT_FAILED:
            # The disk refused it. STILL RELAYED (TR4W issue 314, and the
            # in-tree server): withholding it would only take it from the other
            # stations' dupe and mult checks. Its sender is told "not stored",
            # keeps it owed and sends it again; stations ignore a guid they hold.
            self._relay_wire_message(client_socket, data)
            logger.error("NEW QSO could not be stored (database failure): "
                         "relayed anyway")
        else:
            logger.warning(f"NEW QSO {result}: not stored, not relayed")

    def _handle_wire_edit(self, client_socket: socket.socket, data: bytes):
        """EDIT: the newest QSO with that guid is rewritten whole, then the edit
        is relayed and answered "stored". An edit for a guid the log does not
        hold stores nothing and is still relayed and answered "stored" (design
        6.4; the station's restock sends such a row). A database failure is not
        relayed and is answered "not stored": the change is not durable."""
        values = self._decode_wire_message(client_socket, data, 'edited-QSO',
                                           NET_WIRE_EDIT_ID)
        if values is None:
            return
        with self.log_lock:
            ok = self.store.update_newest(values)
        if not ok:
            logger.warning("EDIT not stored (database failure): not relayed")
            self.send_wire_reply(client_socket, NET_WIRE_EDIT_ID,
                                 self._guid_of(values), REPLY_NOT_STORED)
            return
        self._relay_wire_message(client_socket, data)
        self._record_last_qso(client_socket, values, 'edit')
        self.send_wire_reply(client_socket, NET_WIRE_EDIT_ID, self._guid_of(values),
                             REPLY_STORED)

    def _handle_wire_offline(self, client_socket: socket.socket, data: bytes,
                             run: '_OfflineRun'):
        """OFFLINE: stored (unless its guid is held) and NEVER relayed. The row
        joins the pass's held run; its reply is owed, and sent by
        _finish_offline_run once the run is committed, or has failed."""
        values = self._decode_wire_message(client_socket, data, 'offline-QSO',
                                           NET_WIRE_OFFLINE_ID)
        if values is None:
            return
        guid = self._guid_of(values)
        if not run.locked:
            self.log_lock.acquire()
            run.locked = True
            try:
                self.store.hold()
            except sqlite3.Error as e:
                logger.error(f"cannot begin a held run: {e}")
                run.failed = True
        if run.failed:
            run.replies.append((guid, REPLY_NOT_STORED))
            return
        result = self.store.insert_if_absent(values)
        if result == serverstore.INSERT_STORED:
            run.replies.append((guid, REPLY_STORED))
            self._record_last_qso(client_socket, values, 'offline')
        elif result == serverstore.INSERT_DUPLICATE:
            # Not stored again, and answered "already held" -- after the commit,
            # because it may be held only by an earlier row of this run.
            run.replies.append((guid, REPLY_ALREADY_HELD))
            logger.info("OFFLINE QSO already in the server log - not stored")
        elif result == serverstore.INSERT_FAILED:
            # The store rolled the WHOLE run back and ended the hold: nothing
            # in it is durable.
            run.failed = True
            run.replies.append((guid, REPLY_NOT_STORED))
        else:
            logger.warning(f"OFFLINE QSO {result}: not stored")
            run.replies.append((guid, REPLY_NOT_STORED))

    def _finish_offline_run(self, client_socket: socket.socket, run: '_OfflineRun'):
        """Commit the held run, then reply for each of its rows: what was decided
        if it committed, "not stored" for every one if it did not. Releases
        log_lock. Leaves `run` empty. Never raises."""
        if not run.locked:
            return
        ok = not run.failed
        replies = run.replies
        run.locked = False
        run.replies = []
        run.failed = False
        try:
            if not self.store.release():
                ok = False
        except Exception as e:
            logger.error(f"cannot commit the held run: {e}")
            ok = False
        finally:
            self.log_lock.release()
        if not ok and replies:
            logger.error(f"{len(replies)} OFFLINE QSO(s) answered \"not stored\": "
                         f"not durable")
        for guid, outcome in replies:
            self.send_wire_reply(client_socket, NET_WIRE_OFFLINE_ID, guid,
                                 outcome if ok else REPLY_NOT_STORED)

    def _require_hello(self, client_socket: socket.socket, what: str, peer: str):
        """Network protocol 2: the first message on a connection must be a HELLO.
        Raises ProtocolViolationError (the connection is dropped) for anything
        else. A 4.x station sends COMPUTERID first, so this is also how one is
        told apart from a station that speaks this protocol."""
        with self.clients_lock:
            entry = self.clients.get(client_socket)
            ok = entry is None or entry.hello_seen
        if not ok:
            raise ProtocolViolationError(
                f"{peer}: first message was not HELLO ({what}): a 4.x client? "
                f"Connection dropped.")

    def _hello_bytes(self, computer_id: int, version: str, contest_id: str) -> bytes:
        """A HELLO as the 70 wire bytes."""
        return HELLO_STRUCT.pack(
            NET_HELLO_ID, NET_PROTOCOL_VERSION, computer_id, 0,
            version.encode('ascii', 'replace'), contest_id.encode('ascii', 'replace'))

    def _accept_hello(self, client_socket: socket.socket, data: bytes):
        """A HELLO: judged, answered, recorded and passed on. The order is
        deliberate (same as the Delphi server's AcceptHello): the protocol is
        judged first, because a station that speaks another one can be told
        nothing else; the server's own HELLO goes out BEFORE the computer id is
        judged, so a station refused for its id has already seen which protocol
        it is talking to; only an ACCEPTED hello is kept and relayed, so a
        refused station never appears to the others. The server reads no
        contest from it: it stores the text and relays it."""
        _id, protocol, computer_id, _reserved, version, contest = HELLO_STRUCT.unpack(data[:SIZE_OF_HELLO])
        version_text = version.split(b'\x00', 1)[0].decode('ascii', 'replace')
        contest_text = contest.split(b'\x00', 1)[0].decode('ascii', 'replace')

        with self.clients_lock:
            entry = self.clients.get(client_socket)
            if entry is None:
                return
            peer = entry.ip_address
            first = not entry.hello_seen

        if protocol != NET_PROTOCOL_VERSION:
            msg = TServerMessage(
                sm_id=NET_SERVERMESSAGE_ID,
                sm_message=SM_PROTOCOL_MISMATCH_MESSAGE,
                sm_param=NET_PROTOCOL_VERSION
            )
            if self._safe_sendall(client_socket, msg.pack()):
                self.bytes_sent += 8
            raise ProtocolViolationError(
                f"{peer}: refused, it speaks network protocol {protocol} "
                f"(version {version_text}) and this server speaks "
                f"{NET_PROTOCOL_VERSION}. Connection dropped.")

        with self.clients_lock:
            entry.hello_seen = True

        if first:
            reply = self._hello_bytes(0, SERVER_HELLO_VERSION, '')
            if self._safe_sendall(client_socket, reply):
                self.bytes_sent += len(reply)

        if not self._claim_computer_id(client_socket, computer_id,
                                       version_text, contest_text):
            return

        accepted = bytes(data[:SIZE_OF_HELLO])
        with self.clients_lock:
            entry.hello = accepted
            entry.contest_id = contest_text
            entry.app_version = version_text
            others = [(s, e.hello_seen, e.hello) for s, e in self.clients.items()
                      if s is not client_socket]
        logger.info(f"station {chr(ord('A') + computer_id - 1)} hello: protocol "
                    f"{protocol}, version {version_text}, contest \"{contest_text}\"")
        self._note_contest(contest_text)

        dead: List[socket.socket] = []
        for other_socket, other_seen, other_hello in others:
            if first and other_hello:
                if self._safe_sendall(client_socket, other_hello):
                    self.bytes_sent += len(other_hello)
            if other_seen:
                if self._safe_sendall(other_socket, accepted):
                    self.bytes_sent += len(accepted)
                else:
                    dead.append(other_socket)
        for s in dead:
            self.remove_client(s)

    def _peer_name(self, sock: socket.socket) -> str:
        """What to call the far end of `sock` in a log line. Never raises.

        A registered client is named by its entry, which is the only source
        that is right for every transport: a Tailcat connection is one end of
        a socket pair, and asking that for its peer yields an empty string,
        not an address. No lock is taken (a single dict lookup; callers may
        already hold clients_lock)."""
        entry = self.clients.get(sock)
        if entry is not None and entry.ip_address:
            return entry.ip_address
        try:
            name = sock.getpeername()
        except OSError:
            return '?'
        if isinstance(name, tuple) and name:
            return str(name[0])
        return '?'

    def _trace_bytes(self, direction: str, sock: socket.socket, data: bytes):
        """Dump raw bytes at TRACE level for TRACE RX / TRACE TX.

        `direction` is 'RX' or 'TX'. The peer is resolved lazily (only when a
        trace flag is on, since the dead-client path may already have torn the
        socket down) and never raises. Only the first 64 bytes are shown — a
        full QSO record is 384 bytes and dumping all of it per message would
        bury the log."""
        peer = self._peer_name(sock)
        preview = data[:64].hex(' ')
        suffix = ' ...' if len(data) > 64 else ''
        logger.trace(f"{direction}[{peer}] {len(data)}B {preview}{suffix}")

    def _safe_sendall(self, sock: socket.socket, data: bytes) -> bool:
        """Send all of `data`, dumping it first when TRACE TX is enabled.

        Thin policy wrapper over the module-level `_raw_sendall` so every send
        path (broadcasts, password replies, log-info, confirms, sync transfer)
        funnels through one optional trace point. Returns `_raw_sendall`'s
        True/False dead-peer result unchanged so existing callers are
        unaffected."""
        if self.trace_tx:
            self._trace_bytes('TX', sock, data)
        return _raw_sendall(sock, data)

    def broadcast_to_clients(self, sender: socket.socket, data: bytes, include_sender: bool = False):
        """Send `data` to every connected client (optionally including sender).

        Failed sends mark the peer for cleanup AFTER the broadcast loop —
        we don't mutate self.clients while iterating it. SOCKET_SEND_TIMEOUT
        on each socket bounds the total broadcast latency at
        N_clients * SOCKET_SEND_TIMEOUT in the worst case."""
        dead: List[socket.socket] = []
        with self.clients_lock:
            targets = [s for s in self.clients.keys()
                       if include_sender or s != sender]

        for s in targets:
            if self._safe_sendall(s, data):
                self.bytes_sent += len(data)
            else:
                dead.append(s)

        for s in dead:
            self.remove_client(s)

    def send_log_file_info(self, client_socket: socket.socket):
        """Send TLogFileInformation to client (called on connect and on each
        4-byte NET_LOGINFO_MESSAGE sentinel from a client).

        Protocol 5: the whole-log CRC32, the file size and the contest byte are
        gone with the 376-byte file. li_server_log_size now carries the
        server's ROW COUNT; every other field is 0 (the packet keeps its 19
        bytes and its id so a station's framing is unchanged)."""
        info = TLogFileInformation()
        info.li_server_log_size = self.get_qso_count()

        if self._safe_sendall(client_socket, info.pack()):
            self.bytes_sent += SIZE_OF_LOG_FILE_INFORMATION

    def _note_contest(self, contest: str):
        """Keep the contest the FIRST accepted station announced in the store's
        meta (`contest`, design 13.7 ruling 4). The server holds one contest; a
        client compares it at catch-up. Never overwritten while set, and an
        empty announcement (a station with no contest open) sets nothing."""
        if not contest:
            return
        with self.log_lock:
            if not self.store.get_meta(META_CONTEST, ''):
                if self.store.set_meta(META_CONTEST, contest):
                    logger.info(f"Server contest is \"{contest}\"")

    def send_wire_reply(self, client_socket: socket.socket, kind_id: int,
                        guid: str, outcome: int):
        """The reply to one QSO message (protocol 7), to its sender only. Nothing
        is sent when there is no guid to name."""
        frame = build_wire_reply(kind_id, outcome, guid)
        if frame is None:
            return
        if self._safe_sendall(client_socket, frame):
            self.bytes_sent += len(frame)

    def update_client_status(self, client_socket: socket.socket, data: bytes):
        """Update client status (telnet connection, etc)"""
        with self.clients_lock:
            if client_socket in self.clients:
                # TClientStatus has telnet flag
                if len(data) >= 3:
                    self.clients[client_socket].connected_to_telnet = (data[2] != 0)

    def set_computer_id(self, client_socket: socket.socket, data: bytes):
        """Handle NET_COMPUTERID_ID: the client announces its id.

        TR4W sends the ID as a small integer (1 for A, 2 for B, ...) — see
        uNet.pas:662 `ComputerNetID.ciComputerID := Char(Ord(ComputerID) -
        Ord('A') + 1)`. We translate back to the human letter so the status
        display shows 'A', not '\\x01'."""
        if len(data) < 3:
            return
        self._claim_computer_id(client_socket, data[2])

    @staticmethod
    def _same_station(claimant: ClientEntry, version: str, contest: str,
                      holder: ClientEntry) -> bool:
        """Is the claimant, as far as this server can tell, the same machine
        as `holder` (a session that may have died without the server noticing)?

        The peer address is the necessary condition. The host name, the
        program version and the contest must then not DISAGREE; a value either
        side does not have (the legacy NET_COMPUTERID path carries no version
        or contest) does not count against it. Not a proof: the HELLO carries
        no install id, so two stations behind one address that announce the
        same version and contest are indistinguishable; ID_TAKEOVER_FLAP_WINDOW
        is what keeps that from becoming a fight."""
        if not claimant.ip_address or claimant.ip_address != holder.ip_address:
            return False
        for new, old in ((claimant.hostname, holder.hostname),
                         (version, holder.app_version),
                         (contest, holder.contest_id)):
            if new and old and new != old:
                return False
        return True

    def _claim_computer_id(self, client_socket: socket.socket, n: int,
                           version: str = '', contest: str = '') -> bool:
        """May this station have computer id `n` (1..26)? True when it was
        recorded; False when refused, in which case the station has been told
        (SM_COMPUTERID_IN_USE) and is left UNIDENTIFIED but connected — the
        client latches on that message and drops itself, which is also what
        lets it say something useful to the operator. Same rule as the
        Delphi server's SetComputerID:

        - first come, first served: the station already holding the id is
          operating, the one that just arrived is not;
        - only CONNECTED stations count, and the asking station's own entry
          is excluded, so a station that re-announces the id it already
          holds (or reclaims it after a reconnect) never refuses itself;
        - an id outside 1..26 would index a client's 26-row station table
          out of range, so it is refused before uniqueness is asked.

        One exception to first come, first served: the server learns that a
        connection is dead only when it reads or writes on it, so a station
        that restarts within minutes finds its own previous session still
        holding its id. When the holder is the SAME STATION (_same_station:
        same peer address, nothing else disagreeing) it is a stale session:
        it is closed through remove_client, exactly as a disconnect, and the
        new claim is accepted. If that letter was already taken over within
        ID_TAKEOVER_FLAP_WINDOW seconds, the claim is refused as usual and a
        WARNING says two stations on one address use the same id."""
        refusal = None
        stale = None
        with self.clients_lock:
            entry = self.clients.get(client_socket)
            if entry is None:
                return False
            if not 1 <= n <= 26:
                refusal = 'not a letter A..Z'
            else:
                letter = chr(ord('A') + n - 1)
                for other_socket, other in self.clients.items():
                    if other_socket is not client_socket and other.computer_id == letter:
                        if not self._same_station(entry, version, contest, other):
                            refusal = f'already held by {other.ip_address}'
                        else:
                            last = self._id_takeovers.get(letter)
                            if last is not None and time.monotonic() - last < ID_TAKEOVER_FLAP_WINDOW:
                                refusal = (f'two stations on {other.ip_address} are using '
                                           f'the same ID; it was already taken over '
                                           f'within {ID_TAKEOVER_FLAP_WINDOW} s')
                            else:
                                stale = other_socket
                                self._id_takeovers[letter] = time.monotonic()
                                stale_ip = other.ip_address
                        break
            if refusal is None and stale is None:
                entry.computer_id = letter
                peer = entry.ip_address
        if stale is not None:
            logger.info(f"Computer ID {letter} taken over from the stale session of {stale_ip}")
            try:
                # Wake the thread blocked reading the dead session; close()
                # alone does not do that on every platform.
                stale.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.remove_client(stale)
            # The letter is free now (the takeover time is recorded, so a
            # second holder appearing meanwhile cannot be taken over too).
            return self._claim_computer_id(client_socket, n, version, contest)
        if refusal is not None:
            msg = TServerMessage(
                sm_id=NET_SERVERMESSAGE_ID,
                sm_message=SM_COMPUTERID_IN_USE_MESSAGE,
                sm_param=n
            )
            if self._safe_sendall(client_socket, msg.pack()):
                self.bytes_sent += 8
            logger.warning(f"Refused computer ID {n} ({refusal}); station left unidentified")
            return False
        logger.debug(f"Computer ID {letter} accepted for {peer}")
        return True

    def _update_station_state(self, sender: socket.socket, data: bytes):
        """Parse a TStationState broadcast and update the sender's live state.

        Each packet (46 bytes) only carries the subset of fields relevant to
        its ssType — other field positions hold stale data from the sender's
        struct and must not be trusted. Mirrors how the TR4W client itself
        handles incoming station-state packets (uNet.pas:DisplayClientStatus).

        Field offsets within the packed TStationState record:
          [0..1] ssID, [2..3] ssQSOTotals, [4] ssComputerID, [5] ssCurrentBand,
          [6] ssCurrentMode, [7] ssStatusByte, [8..11] ssFreq,
          [12..24] ssCallsign(13), [25..33] ssName(9), [34] ssType,
          [35..45] ssOperator(11)."""
        if len(data) < 46:
            return
        ss_type = data[34]
        with self.clients_lock:
            entry = self.clients.get(sender)
            if entry is None:
                return

            if ss_type == SST_COMPUTER_NAME_AND_ID:
                entry.name = _cstring(data[25:34])
                # The computer id is NOT taken from here. It is claimed by
                # NET_COMPUTERID_ID, which is where a duplicate is refused; a
                # refused station goes on to send its statuses before it has
                # read the refusal, and taking the id from them would hand it
                # the id it was just refused (and, when it then drops, clear
                # the legitimate holder's row on every client).

            elif ss_type == SST_BAND_MODE_FREQ:
                entry.band = data[5]
                entry.mode = data[6]
                entry.freq_hz = struct.unpack('<i', data[8:12])[0]

            elif ss_type in (SST_PTT, SST_OP_MODE, SST_CALLSIGN):
                # All three carry a fresh ssStatusByte.
                sb = data[7]
                entry.ptt_on = bool(sb & STATUS_BIT_PTT)
                entry.sp_mode = bool(sb & STATUS_BIT_SP_MODE)
                entry.dupe = bool(sb & STATUS_BIT_DUPE)
                if ss_type == SST_CALLSIGN:
                    entry.callsign = _cstring(data[12:25])

            elif ss_type == SST_QSOS:
                entry.qsos = struct.unpack('<H', data[2:4])[0]

            elif ss_type == SST_OPERATOR:
                entry.operator = _cstring(data[35:46])

    def _record_last_qso(self, sender: socket.socket, values: List[str], action: str):
        """Snapshot the just-arrived QSO for the status display.

        `values` is the decoded wire row (one string per column, in column
        order). Best-effort: a value that does not read leaves the previous
        last_qso in place."""
        def column(name: str) -> str:
            return values[self.codec.names.index(name)]

        try:
            callsign = column('callsign').strip()
            band_str = column('band')
            mode_str = column('mode')
            freq_text = column('freq_tx_hz')
            freq_hz = int(freq_text) if freq_text else 0
        except (ValueError, IndexError):
            return

        with self.clients_lock:
            entry = self.clients.get(sender)
            sender_id = entry.computer_id if entry else '?'

        # Atomic replace — readers (status display) always see either the
        # previous dict or this one, never a half-written mix.
        self.last_qso = {
            'when':    datetime.now().strftime('%H:%M:%S'),
            'call':    callsign,
            'band':    band_str,
            'mode':    mode_str,
            'freq':    f"{freq_hz/1000:.2f}" if freq_hz else "",
            'sender':  sender_id or '-',
            'action':  action,   # 'new' | 'edit' | 'offline'
        }

    # ------------------------------------------------------------------
    # Serial-number lockout (mirrors tr4wserverUnit.pas)
    # ------------------------------------------------------------------

    def _scan_log_for_serials(self):
        """Find the max serial_sent across the log, seed self.next_serial =
        max + 1. Equivalent to the Delphi ScanLogForSerialsNumbers
        (tr4wserverUnit.pas:1084). If the log cannot be read the counter stays
        at its current value so we never go backwards."""
        try:
            with self.log_lock:
                max_sent = self.store.max_number_sent()
        except sqlite3.Error as e:
            logger.warning(f"Serial-number scan failed: {e}; next_serial unchanged")
            return
        with self.clients_lock:
            self.next_serial = max_sent + 1
            # Reset every connected client's view to free; the next call to
            # _send_serial_numbers_changed will broadcast the seeded value.
            for entry in self.clients.values():
                entry.serial_number_status = SNT_FREE
                entry.serial_number = self.next_serial
        logger.info(f"Serial-number scan: next_serial = {max_sent + 1}")
        self._send_serial_numbers_changed()

    def _send_serial_numbers_changed(self):
        """Push the current next_serial to every connected client whose
        status is SNT_FREE. Mirrors Delphi SerialNumbersChanged."""
        if not self.serial_number_lockout:
            return
        with self.clients_lock:
            targets = [
                (sock, entry) for sock, entry in self.clients.items()
                if entry.serial_number_status == SNT_FREE
            ]
            current = self.next_serial
        msg = TServerMessage(
            sm_id=NET_SERVERMESSAGE_ID,
            sm_message=SM_SERIAL_NUMBER_CHANGED,
            sm_param=current,
        ).pack()
        dead: List[socket.socket] = []
        recipients = []
        for sock, entry in targets:
            entry.serial_number = current
            if self._safe_sendall(sock, msg):
                self.bytes_sent += len(msg)
                recipients.append(entry.computer_id or '?')
            else:
                dead.append(sock)
        for s in dead:
            self.remove_client(s)
        if recipients:
            logger.info(
                f"serial: broadcast next={current} to {len(recipients)} free "
                f"client(s) [{','.join(recipients)}]"
            )
        else:
            logger.info(f"serial: would broadcast next={current} but no free clients")

    def _update_serial_numbers_status(self, sender: socket.socket, status: int):
        """A client told us it has reserved or freed a serial number.
        Mirrors Delphi UpdateSerialNumbersStatus (tr4wserverUnit.pas:1132).
        Reservation bumps the shared counter; free just clears that client's
        state. Either way we re-broadcast to all free clients so they see
        the current next-serial."""
        if not self.serial_number_lockout:
            logger.info(
                "serial: ignoring SM_SERIAL_NUMBER_CHANGED from client "
                "(SERIAL NUMBER LOCKOUT is disabled)"
            )
            return
        with self.clients_lock:
            entry = self.clients.get(sender)
            if entry is None:
                return
            sender_id = entry.computer_id or '?'
            prev_status = entry.serial_number_status
            entry.serial_number_status = status
            if status == SNT_RESERVED:
                # Delphi bumps clSerialNumber on ALL slots; we keep one
                # shared counter that's equivalent.
                self.next_serial += 1
            new_counter = self.next_serial
        status_name = {SNT_FREE: 'FREE', SNT_RESERVED: 'RESERVED',
                       SNT_UNKNOWN: 'UNKNOWN'}.get(status, f'?{status}')
        prev_name = {SNT_FREE: 'FREE', SNT_RESERVED: 'RESERVED',
                     SNT_UNKNOWN: 'UNKNOWN'}.get(prev_status, f'?{prev_status}')
        logger.info(
            f"serial: client {sender_id} {prev_name} -> {status_name}; "
            f"counter now {new_counter}"
        )
        self._send_serial_numbers_changed()

    def forward_spot_to_telnet_client(self, sender: socket.socket, data: bytes):
        """Forward DX spot to the (one) client connected to a telnet cluster.
        Mirrors the Delphi behavior: only the first matching peer receives it."""
        target = None
        with self.clients_lock:
            for client_socket, entry in self.clients.items():
                if entry.connected_to_telnet and client_socket != sender:
                    target = client_socket
                    break
        if target is None:
            return
        if self._safe_sendall(target, data):
            self.bytes_sent += len(data)
        else:
            self.remove_client(target)

    def handle_server_message(self, client_socket: socket.socket, data: bytes):
        """Handle server control messages"""
        msg = TServerMessage.unpack(data)

        if msg.sm_message == SM_SERIAL_NUMBER_CHANGED:
            # smParam carries a TSerialNumberType (SNT_FREE / SNT_RESERVED).
            self._update_serial_numbers_status(client_socket, msg.sm_param)

        elif msg.sm_message == SM_CLEARALLLOGS_MESSAGE:
            if self.clear_server_log(client_socket):
                self.broadcast_to_clients(client_socket, data, include_sender=True)
                # Delphi ClearServerLog re-runs ScanLogForSerialsNumbers
                # (tr4wserverUnit.pas:796) — match that here.
                if self.serial_number_lockout:
                    self._scan_log_for_serials()

        elif msg.sm_message == SM_CLEAR_DUPESHEET_MESSAGE:
            # Set the clear-dupe-sheet flag in every QSO (design 13.6 rule 13)
            with self.log_lock:
                changed = self.store.clear_flags(serverstore.ACTION_SET_CLEAR_DUPESHEET)
            logger.info(f"Clear dupesheet: {'flags set' if changed else 'nothing changed'}")
            self.broadcast_to_clients(client_socket, data, include_sender=True)

        elif msg.sm_message == SM_CLEAR_MULTSHEET_MESSAGE:
            # Clear the multiplier flags in every QSO (design 13.6 rule 13)
            with self.log_lock:
                changed = self.store.clear_flags(serverstore.ACTION_CLEAR_MULTS)
            logger.info(f"Clear mults: {'flags cleared' if changed else 'nothing changed'}")
            self.broadcast_to_clients(client_socket, data, include_sender=True)

        elif msg.sm_message == SM_SERVERLOG_CHANGED_MESSAGE:
            self.broadcast_to_clients(client_socket, data, include_sender=False)

        elif msg.sm_message == SM_GETSTATUS_MESSAGE:
            self.broadcast_to_clients(client_socket, data, include_sender=False)

    def _backup_path(self) -> str:
        """A dated, unused name for a backup of the server log, beside it:
        SERVERLOG-backup-YYYYMMDD-HHMMSS.tr4wsrv (a counter on a collision)."""
        stem, ext = os.path.splitext(self.log_file_path)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        path = f"{stem}-backup-{stamp}{ext}"
        n = 1
        while os.path.exists(path):
            n += 1
            path = f"{stem}-backup-{stamp}-{n}{ext}"
        return path

    def clear_server_log(self, requester: Optional[socket.socket] = None) -> bool:
        """Clear-all-logs: copy the database to a dated backup FIRST (design
        D9), and clear only when the copy was made. An empty log is not backed
        up (nothing to lose). The server's contest is reset to the one the
        requesting station announced (or to none), so the next contest is not
        refused by a stale one. The contest is FORGOTTEN with the rows (as the
        in-tree server does): the next accepted HELLO records the new one."""
        with self.log_lock:
            try:
                if self.store.count() > 0:
                    backup = self._backup_path()
                    self.store.backup(backup)
                    logger.info(f"Server log backed up to {backup}")
                if not self.store.clear():
                    return False
                # Forget the contest with the rows (as the in-tree server): the
                # next accepted HELLO names the contest the log now holds.
                self.store.set_meta(META_CONTEST, '')
                logger.info("Server log cleared")
                return True
            except (sqlite3.Error, OSError) as e:
                logger.error(f"Clear-all-logs refused, the log is untouched: "
                             f"the backup could not be made: {e}")
                return False

    def send_disconnect_message(self, computer_id: str):
        """Notify all clients that a station disconnected.

        The parameter is the station's ORDINAL, 1..26 (A=1), the same form
        the client announced it in. It is not the ASCII letter: a client
        range-checks the value against 1..26 before it clears that station's
        row, so a letter (65..90) is silently ignored and the row of a
        station that left never clears."""
        msg = TServerMessage(
            sm_id=NET_SERVERMESSAGE_ID,
            sm_message=SM_DISCONECT_CLIENT_MESSAGE,
            sm_param=_computer_id_ordinal(computer_id)
        )
        data = msg.pack()

        with self.clients_lock:
            targets = list(self.clients.keys())
        for s in targets:
            if self._safe_sendall(s, data):
                self.bytes_sent += 8

    def remove_client(self, client_socket: socket.socket):
        """Remove client from the server. Safe to call multiple times."""
        entry = None
        with self.clients_lock:
            if client_socket in self.clients:
                entry = self.clients[client_socket]
                del self.clients[client_socket]
                remaining = len(self.clients)

        if entry is not None:
            logger.info(f"Client disconnected: {entry.ip_address} ({entry.hostname}) - Total: {remaining}")
            if entry.computer_id:
                self.send_disconnect_message(entry.computer_id)

        try:
            client_socket.close()
        except OSError:
            pass

    def stop(self):
        """Stop the server. Idempotent — safe to call from a signal handler."""
        if not self.running:
            return
        self.running = False
        self._stop_event.set()

        with self.clients_lock:
            sockets = list(self.clients.keys())
            self.clients.clear()
        for s in sockets:
            try:
                s.close()
            except OSError:
                pass

        for s in (self.server_socket, self.sync_socket):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass

        self._stop_web_server()

        if self._tailcat is not None:
            self._tailcat.stop()

        try:
            self._resolver.shutdown(wait=False)
        except Exception:
            pass

        # Last: a handler thread may still be mid-message; log_lock makes the
        # close wait for it (a held run is committed by close()).
        if self.store is not None:
            with self.log_lock:
                try:
                    self.store.close()
                except sqlite3.Error as e:
                    logger.error(f"closing the server log: {e}")

        logger.info("Server stopped")

    # ------------------------------------------------------------------
    # Status display
    # ------------------------------------------------------------------

    def status_snapshot(self) -> Dict:
        """Cheap, lock-light read of current state for the display threads.

        Renders the same per-station fields TR4W's own Network window shows
        (Name / Id / Band+Mode / Freq / St. / PTT / Qs / Callsign / D / Op),
        plus the things only the server knows (IP, hostname, telnet flag)."""
        with self.clients_lock:
            clients = []
            for e in self.clients.values():
                if e.band is not None and 0 <= e.band < len(BAND_NAMES):
                    band_str = BAND_NAMES[e.band]
                else:
                    band_str = ""
                if e.mode is not None and 0 <= e.mode < len(MODE_NAMES):
                    mode_str = MODE_NAMES[e.mode]
                else:
                    mode_str = ""
                clients.append({
                    'ip':       e.ip_address,
                    'host':     e.hostname,
                    'comp_id':  e.computer_id or '-',
                    'telnet':   'yes' if e.connected_to_telnet else 'no',
                    'name':     e.name,
                    'band_mode': (band_str + mode_str) if band_str else "",
                    'freq':     f"{e.freq_hz/1000:.2f}" if e.freq_hz else "",
                    'st':       'SP' if e.sp_mode else 'CQ',
                    'ptt':      'ON' if e.ptt_on else 'OFF',
                    'qsos':     e.qsos,
                    'call':     e.callsign,
                    'dupe':     'D' if e.dupe else '',
                    'op':       e.operator,
                })
        return {
            'port':     self.port,
            'qsos':     self.get_qso_count(),
            'rx':       self.bytes_received,
            'tx':       self.bytes_sent,
            'clients':  clients,
            'tailcat':  self.tailcat_state(),  # the state only, never the address
            'last_qso': self.last_qso,  # already an immutable dict or None
        }

    # Column widths chosen to match TR4W's Network window labels while still
    # fitting in an 80-col terminal when possible. Total width = 105.
    _STATUS_FMT = (
        "{n:<3} {id:<2} {name:<8} {bm:<6} {freq:>8} {st:<2} {ptt:<3} "
        "{qs:>4} {call:<10} {d:<1} {op:<10} {ip:<15} {host}"
    )

    def _format_status(self, snap: Dict) -> str:
        header = self._STATUS_FMT.format(
            n="#", id="Id", name="Name", bm="B/M", freq="Freq",
            st="St", ptt="PTT", qs="Qs", call="Callsign", d="D",
            op="Op", ip="IP", host="Hostname",
        )
        lq = snap.get('last_qso')
        if lq is None:
            last_line = "Last QSO: (none yet)"
        else:
            # action='edit' is the only one worth flagging; new/offline get added.
            tag = ' (edit)' if lq['action'] == 'edit' else ''
            band_mode = f"{lq['band']}{lq['mode']}" if lq['band'] else ''
            last_line = (
                f"Last QSO: {lq['when']}  {lq['call']:<10}"
                f"  {band_mode:<6}  {lq['freq']:>9}"
                f"  from {lq['sender']}{tag}"
            )

        rows = [
            f"{SERVER_VERSION}  port {snap['port']}  "
            f"clients {len(snap['clients'])}/{MAX_CLIENTS}  "
            f"qsos {snap['qsos']}  rx {snap['rx']:,}  tx {snap['tx']:,}"
            f"  tailcat {snap.get('tailcat', 'off')}",
            last_line,
            "-" * len(header),
            header,
            "-" * len(header),
        ]
        if not snap['clients']:
            rows.append("(no clients connected)")
        else:
            for i, c in enumerate(snap['clients'], 1):
                rows.append(self._STATUS_FMT.format(
                    n=i,
                    id=c['comp_id'][:2],
                    name=c['name'][:8],
                    bm=c['band_mode'][:6],
                    freq=c['freq'][:8],
                    st=c['st'],
                    ptt=c['ptt'],
                    qs=c['qsos'],
                    call=c['call'][:10],
                    d=c['dupe'],
                    op=c['op'][:10],
                    ip=c['ip'][:15],
                    host=c['host'],
                ))
        return "\n".join(rows)

    def print_status(self):
        """One-shot status print for the 's' interactive command."""
        print()
        print(self._format_status(self.status_snapshot()))
        print()

    def run_display_loop(self):
        """Refresh a status table on stdout every DISPLAY_REFRESH_INTERVAL
        seconds. Uses ANSI clear-screen when the terminal supports it,
        falls back to the platform `clear` command otherwise. Terminal-only
        — do not enable when stdout is going to journald or a pipe."""
        clear_ansi = "\x1b[2J\x1b[H"
        # On Windows the ANSI sequence is silently dropped unless VT
        # processing is explicitly enabled on the console — Python doesn't
        # always set it. _enable_vt_processing() returns True on non-Windows
        # platforms and on Windows builds where it succeeded.
        use_ansi = _enable_vt_processing()
        try:
            while self.running:
                snap = self.status_snapshot()
                if use_ansi:
                    sys.stdout.write(clear_ansi)
                else:
                    # Fallback for older Windows consoles. Slower (spawns
                    # cmd.exe each tick) but unambiguous.
                    os.system('cls' if os.name == 'nt' else 'clear')
                sys.stdout.write(self._format_status(snap))
                sys.stdout.write("\n\n(press Ctrl+C to stop the server)\n")
                sys.stdout.flush()
                if self._stop_event.wait(DISPLAY_REFRESH_INTERVAL):
                    return
        except Exception as e:
            logger.warning(f"display loop exited: {e}")


# ============================================================================
# Main Entry Point
# ============================================================================

def main():
    """Main entry point"""
    import argparse

    parser = argparse.ArgumentParser(description='TR4WSERVER - Ham Radio Logging Server for Raspberry Pi')
    parser.add_argument('-c', '--config', default=None,
                        help='Configuration file. If omitted, the server looks '
                             'for tr4wserver.ini in the program directory '
                             'first, then ~/.config/tr4wserver.ini, and creates '
                             'a default in the program directory if neither '
                             'exists. An explicit path here bypasses that search.')
    parser.add_argument('-p', '--port', type=int, help='Server port (overrides config)')
    parser.add_argument('--password', help='Server password (overrides config)')
    parser.add_argument('--display', action='store_true',
                        help='Refresh a status table on stdout every 2s. '
                             'Requires a TTY. Do not use under systemd.')
    parser.add_argument('--trace-rx', action='store_true',
                        help='Dump every recv()d byte chunk and framed message '
                             'ID at TRACE level. Overrides the TRACE RX INI key '
                             'and forces the effective log level to TRACE. '
                             'Verbose — use only for debugging a protocol '
                             'mismatch.')
    parser.add_argument('--trace-tx', action='store_true',
                        help='Dump every chunk sent to clients at TRACE level. '
                             'Overrides the TRACE TX INI key and forces the '
                             'effective log level to TRACE. Verbose — use only '
                             'for debugging a protocol mismatch.')
    parser.add_argument('--log-file', metavar='PATH',
                        help='Append all log output (heartbeat, connect/'
                             'disconnect, serial: events, --trace-rx dumps, '
                             'etc.) to this file IN ADDITION to stderr/'
                             'journalctl. Useful for capturing a debug '
                             'session for post-hoc analysis without losing '
                             'the live view.')
    parser.add_argument('--web-port', type=int, metavar='PORT',
                        help='Serve a read-only HTML status page on the given '
                             'TCP port, in addition to the journalctl output. '
                             'Overrides the WEB PORT INI key. No auth — '
                             'intended for a closed multi-op LAN.')
    parser.add_argument('--tailcat', action='store_true',
                        help='Also accept stations from other networks through '
                             'Tailcat (overrides the TAILCAT INI key). Needs '
                             'libtailcat beside the program or named by '
                             'TAILCAT LIBRARY. The address to hand out is '
                             'written to tailcat.address and printed by the '
                             "'a' console command; treat it as a password.")
    args = parser.parse_args()

    if args.log_file:
        # Attach to the root logger so EVERY logger.* call in this module
        # (and any libs) tees into the file. Append mode so a long capture
        # across restarts doesn't blow away the previous run; rotate by
        # hand if it grows too big.
        try:
            fh = logging.FileHandler(args.log_file, mode='a', encoding='utf-8')
            fh.setFormatter(logging.Formatter(
                '%(asctime)s - %(levelname)s - %(message)s'
            ))
            logging.getLogger().addHandler(fh)
            logger.info(f"Logging to file: {args.log_file}")
        except OSError as e:
            logger.error(f"Cannot open --log-file {args.log_file}: {e}")

    config_path = resolve_config_path(args.config)

    try:
        server = TR4WServer(config_path)
    except (RuntimeError, serverstore.ServerStoreError, wire.WireError, OSError) as e:
        # init_log_file refused the log file (not ours, wrong version, damaged)
        # or the column table could not be read — a clear operator-actionable
        # error. Reported here so systemd's exit code is nonzero and the
        # message lands in journalctl.
        logger.critical(str(e))
        sys.exit(2)

    if args.port:
        server.port = args.port
    if args.password:
        server.password = args.password
    if args.trace_rx:
        server.trace_rx = True
    if args.trace_tx:
        server.trace_tx = True
    if args.web_port is not None:
        server.web_port = args.web_port
    if args.tailcat:
        server.tailcat_enabled = True

    # Either trace toggle forces TRACE verbosity so the raw dumps actually
    # appear — turning on the flag is the whole knob (it overrides LOG LEVEL).
    # Done here, after both INI and CLI sources have been resolved.
    if server.trace_rx or server.trace_tx:
        logging.getLogger().setLevel(TRACE_LEVEL)
        logger.trace("TRACE level forced on by trace_rx/trace_tx")

    # systemd sends SIGTERM on stop. Without a handler Python kills the
    # process immediately, leaving partial broadcasts in flight.
    def _signal_stop(signum, frame):
        logger.info(f"Received signal {signum}, shutting down")
        server.stop()
    signal.signal(signal.SIGTERM, _signal_stop)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, _signal_stop)

    try:
        server.start()
    except OSError:
        # already logged inside start(); systemd will retry.
        sys.exit(1)

    print("\nTR4WSERVER running. Press Ctrl+C to stop.\n")
    print("Commands: 's' = status, 'a' = show the Tailcat address, 'q' = quit\n")

    if args.display and sys.stdout.isatty():
        # Display thread reads state with light locks; safe to leave as a
        # daemon thread — it'll exit when self.running flips to False.
        threading.Thread(target=server.run_display_loop, daemon=True,
                         name='display').start()
    elif args.display:
        logger.warning("--display requires a TTY; falling back to log-only output")

    try:
        while server.running:
            try:
                cmd = input().strip().lower()
                if cmd == 'q':
                    break
                elif cmd == 's':
                    server.print_status()
                elif cmd == 'a':
                    # stdout only, and only because the operator asked: the
                    # address is a password and must not reach the log.
                    address = server.tailcat_address()
                    if address:
                        print(f"\nTailcat address (a password - share it privately):\n{address}\n")
                    else:
                        print(f"\nNo Tailcat address: tailcat is {server.tailcat_state()}.\n")
            except EOFError:
                # No controlling terminal — sleep on the stop event so SIGTERM
                # wakes us immediately. Do NOT busy-poll.
                if server._stop_event.wait():
                    break
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.stop()


if __name__ == '__main__':
    main()
