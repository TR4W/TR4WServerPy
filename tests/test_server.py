"""Tests for tr4wserver.py's protocol 5 QSO path (stage W3+W5, Python half):
the framed parse, the store wiring, the sync stream.

Stations are one end of a socket pair each, registered by hand with a HELLO
already accepted, so the tests drive process_buffer / handle_client directly and
read what the server wrote to the other end.

Run from the repository root, isolated from the current directory:

   python -I -m unittest discover -s tests -v
"""

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import serverstore  # noqa: E402
import tr4wserver as srv  # noqa: E402
import wire  # noqa: E402

COLUMNS = serverstore.load_columns(os.path.join(ROOT, 'wire_columns.json'))
CODEC = wire.WireCodec(COLUMNS)
NAMES = CODEC.names
GUID_AT = NAMES.index('guid')


def row(**overrides):
   values = CODEC.default_values()
   for name, value in overrides.items():
      values[NAMES.index(name)] = value
   return values


def qso(n, **overrides):
   """A distinct row: guid number n."""
   fields = dict(guid='%032x' % n, callsign='K%dABC' % n, qso_at=str(1780000000 + n),
                 band='20', mode='CW', freq_tx_hz='14025000', serial_sent=str(n))
   fields.update(overrides)
   return row(**fields)


def frame(msg_id, values, sender=0x63, text=None):
   """A protocol 5 QSO message; `text` overrides the JSON (to break it)."""
   if text is None:
      text = CODEC.encode(values)
   body = bytes([sender]) + text.encode('utf-8')
   return srv.WIRE_HEADER.pack(msg_id, len(body)) + body


def new_frame(n, **overrides):
   return frame(srv.NET_WIRE_QSO_ID, qso(n, **overrides))


def edit_frame(n, **overrides):
   return frame(srv.NET_WIRE_EDIT_ID, qso(n, **overrides))


def offline_frame(n, **overrides):
   return frame(srv.NET_WIRE_OFFLINE_ID, qso(n, **overrides))


def split_frames(data):
   """Whole QSO frames in a byte string: [(id, sender, json_text)]."""
   out = []
   at = 0
   while at < len(data):
      msg_id, length = srv.WIRE_HEADER.unpack_from(data, at)
      payload = data[at + 6:at + 6 + length]
      out.append((msg_id, payload[0], payload[1:].decode('utf-8')))
      at += 6 + length
   return out


class Station:
   """A station: the server's end (registered as a client) and the test's end."""

   def __init__(self, server, letter, hello=True):
      self.server_end, self.peer = socket.socketpair()
      self.peer.settimeout(0.2)
      self.letter = letter
      # A station with a HELLO has an ACCEPTED one on file (the server refuses
      # QSO frames from a connection without).
      accepted = b''
      if hello:
         accepted = srv.HELLO_STRUCT.pack(srv.NET_HELLO_ID, srv.NET_PROTOCOL_VERSION,
                                          ord(letter) - 64, 0, b'test', b'')
      entry = srv.ClientEntry(conn=self.server_end, ip_address='station-' + letter,
                              hostname='x', computer_id=letter, hello_seen=hello,
                              hello=accepted)
      with server.clients_lock:
         server.clients[self.server_end] = entry

   def received(self):
      """Everything the server has sent so far (until a short quiet)."""
      data = b''
      while True:
         try:
            chunk = self.peer.recv(1 << 20)
         except socket.timeout:
            return data
         if not chunk:
            return data
         data += chunk

   def close(self):
      for s in (self.server_end, self.peer):
         try:
            s.close()
         except OSError:
            pass


class ServerCase(unittest.TestCase):
   def setUp(self):
      self.tmp = tempfile.TemporaryDirectory()
      self.addCleanup(self.tmp.cleanup)
      self.log_path = os.path.join(self.tmp.name, srv.LOG_FILE_NAME)
      self.server = srv.TR4WServer(os.path.join(self.tmp.name, 'tr4wserver.ini'),
                                   log_path=self.log_path)
      self.addCleanup(self.server.store.close)
      self.stations = []
      self.a = self.station('A')
      self.b = self.station('B')

   def station(self, letter, hello=True):
      s = Station(self.server, letter, hello)
      self.stations.append(s)
      self.addCleanup(s.close)
      return s

   def feed(self, station, data):
      """One buffer through process_buffer; returns what is left."""
      return self.server.process_buffer(station.server_end, data, 'test')

   def stored(self):
      return self.server.store.read_all()

   def guids(self):
      return [r[GUID_AT] for r in self.stored()]

   def replies(self, data):
      """The reply frames in a byte string: [(answered id, outcome, guid)]."""
      out = []
      at = 0
      while at < len(data):
         msg_id, length = srv.WIRE_HEADER.unpack_from(data, at)
         self.assertEqual(msg_id, srv.NET_WIRE_REPLY_ID)
         kind, outcome = srv.WIRE_REPLY_HEAD.unpack_from(data, at + 6)
         out.append((kind, outcome, data[at + 9:at + 6 + length].decode('utf-8')))
         at += 6 + length
      return out


class TestFraming(ServerCase):
   def test_split_at_every_byte(self):
      data = new_frame(1)
      buffer = b''
      for i in range(len(data)):
         buffer = self.feed(self.a, buffer + data[i:i + 1])
         if i < len(data) - 1:
            self.assertEqual(self.guids(), [], 'stored before the frame was whole')
      self.assertEqual(buffer, b'')
      self.assertEqual(self.guids(), ['%032x' % 1])

   def test_split_in_the_header(self):
      data = new_frame(1)
      for cut in range(0, srv.SIZE_OF_WIRE_HEADER + 1):
         with self.subTest(cut):
            rest = self.feed(self.a, data[:cut])
            self.assertEqual(rest, data[:cut])
            self.assertEqual(self.stored(), [])

   def test_thirty_back_to_back(self):
      data = b''.join(new_frame(n) for n in range(1, 31))
      self.assertEqual(self.feed(self.a, data), b'')
      self.assertEqual(self.guids(), ['%032x' % n for n in range(1, 31)])
      got = split_frames(self.b.received())
      self.assertEqual([g[0] for g in got], [srv.NET_WIRE_QSO_ID] * 30)

   def test_a_fixed_message_between_qso_frames(self):
      intercom = struct.pack('<H', srv.NET_INTERCOMMESSAGE_ID) + b'\x00' * 82
      data = new_frame(1) + intercom + new_frame(2)
      self.assertEqual(self.feed(self.a, data), b'')
      self.assertEqual(len(self.stored()), 2)

   def test_the_largest_frame_waits_for_its_payload(self):
      head = srv.WIRE_HEADER.pack(srv.NET_WIRE_QSO_ID, srv.MAX_WIRE_PAYLOAD)
      self.assertEqual(self.feed(self.a, head + b'x' * 100), head + b'x' * 100)

   def test_oversize_disconnects_as_soon_as_the_header_is_known(self):
      head = srv.WIRE_HEADER.pack(srv.NET_WIRE_QSO_ID, srv.MAX_WIRE_PAYLOAD + 1)
      with self.assertRaisesRegex(srv.UnknownMessageError, 'over the 60000-byte cap'):
         self.feed(self.a, head)

   def test_oversize_is_logged_and_the_link_closed(self):
      self.server.running = True
      head = srv.WIRE_HEADER.pack(srv.NET_WIRE_EDIT_ID, 4000000000)
      self.a.peer.sendall(head)
      with self.assertLogs('TR4WSERVER', 'ERROR') as logs:
         t = threading.Thread(target=self.server.handle_client, args=(self.a.server_end,))
         t.start()
         t.join(5)
      self.assertFalse(t.is_alive())
      self.assertTrue(any('over the 60000-byte cap' in m for m in logs.output))

   def test_old_qso_ids_are_unknown(self):
      for old, name in ((1040, 'QSOINFO'), (1050, 'EDITEDQSO'), (1055, 'OFFLINEQSO')):
         with self.subTest(old):
            data = struct.pack('<H', old) + b'\x00' * 382
            with self.assertRaisesRegex(srv.UnknownMessageError,
                                        'retired protocol 4 ' + name):
               self.feed(self.a, data)
      self.assertEqual(self.stored(), [])

   def test_an_old_id_closes_the_link_and_is_logged(self):
      self.server.running = True
      self.a.peer.sendall(struct.pack('<H', 1040) + b'\x00' * 382)
      with self.assertLogs('TR4WSERVER', 'ERROR') as logs:
         t = threading.Thread(target=self.server.handle_client, args=(self.a.server_end,))
         t.start()
         t.join(5)
      self.assertFalse(t.is_alive())
      self.assertTrue(any('retired protocol 4 QSOINFO' in m for m in logs.output))

   def test_a_qso_message_before_hello_is_a_violation(self):
      c = self.station('C', hello=False)
      with self.assertRaises(srv.ProtocolViolationError):
         self.feed(c, new_frame(1))
      self.assertEqual(self.stored(), [])

   def test_the_buffer_cap_holds_a_whole_frame_and_a_chunk(self):
      self.assertGreater(srv.MAX_CLIENT_BUFFER,
                         srv.SIZE_OF_WIRE_HEADER + srv.MAX_WIRE_PAYLOAD + srv.RECV_CHUNK)


class TestRejectedRows(ServerCase):
   """A bad row is logged and dropped; the link and the pass carry on."""

   def mutated(self, n, fn):
      obj = json.loads(CODEC.encode(qso(n)))
      fn(obj)
      return frame(srv.NET_WIRE_QSO_ID, None,
                   text=json.dumps(obj, ensure_ascii=False, separators=(',', ':')))

   def check_rejected(self, bad):
      data = bad + new_frame(99)
      with self.assertLogs('TR4WSERVER', 'WARNING'):
         self.assertEqual(self.feed(self.a, data), b'')
      # The good frame after it was processed; the bad one was not stored.
      self.assertEqual(self.guids(), ['%032x' % 99])
      relayed = split_frames(self.b.received())
      self.assertEqual(len(relayed), 1)

   def test_bad_checksum(self):
      self.check_rejected(self.mutated(1, lambda o: o.update(k='DEADBEEF')))

   def test_no_checksum(self):
      self.check_rejected(self.mutated(1, lambda o: o.pop('k')))

   def test_changed_value_under_the_old_checksum(self):
      self.check_rejected(self.mutated(1, lambda o: o.update(callsign='OTHER')))

   def test_unparsable_json(self):
      self.check_rejected(frame(srv.NET_WIRE_QSO_ID, None, text='{"guid":'))

   def test_not_an_object(self):
      self.check_rejected(frame(srv.NET_WIRE_QSO_ID, None, text='[1,2]'))

   def test_bad_number(self):
      self.check_rejected(self.mutated(1, lambda o: o.update(freq_tx_hz=14.025)))

   def test_bad_number_as_text(self):
      self.check_rejected(self.mutated(2, lambda o: o.update(freq_tx_hz='0x1F')))

   def test_not_utf8(self):
      body = bytes([1]) + b'{"callsign":"\xff\xfe"}'
      self.check_rejected(srv.WIRE_HEADER.pack(srv.NET_WIRE_QSO_ID, len(body)) + body)

   def test_empty_payload(self):
      self.check_rejected(srv.WIRE_HEADER.pack(srv.NET_WIRE_QSO_ID, 0))

   def test_a_rejected_row_is_not_relayed_or_acknowledged(self):
      with self.assertLogs('TR4WSERVER', 'WARNING'):
         self.feed(self.a, self.mutated(1, lambda o: o.update(k='00000000')))
      self.assertEqual(self.b.received(), b'')
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_QSO_ID, srv.REPLY_NOT_STORED, '%032x' % 1)])

   def test_an_unreadable_offline_row_is_not_answered(self):
      bad = frame(srv.NET_WIRE_OFFLINE_ID, None, text='nope')
      with self.assertLogs('TR4WSERVER', 'WARNING'):
         self.feed(self.a, bad + offline_frame(1))
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_OFFLINE_ID, srv.REPLY_STORED, '%032x' % 1)])


class TestNewAndEdit(ServerCase):
   def test_new_is_stored_and_relayed_to_the_others_only(self):
      self.feed(self.a, new_frame(1))
      self.assertEqual(self.guids(), ['%032x' % 1])
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_QSO_ID, srv.REPLY_STORED, '%032x' % 1)])
      got = split_frames(self.b.received())
      self.assertEqual(len(got), 1)
      self.assertEqual(got[0][0], srv.NET_WIRE_QSO_ID)
      # The relayed JSON is the sender's, verified and unchanged.
      self.assertEqual(got[0][2], CODEC.encode(qso(1)))

   def test_the_relay_restamps_the_sender_byte_from_the_hello(self):
      self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, qso(1), sender=0x63))
      got = split_frames(self.b.received())
      self.assertEqual(got[0][1], 1)    # station A
      self.a.received()                 # A's own reply
      self.feed(self.b, frame(srv.NET_WIRE_QSO_ID, qso(2), sender=1))
      got = split_frames(self.a.received())
      self.assertEqual(got[0][1], 2)    # station B, whatever it wrote

   def test_the_stored_row_holds_every_column_as_sent(self):
      values = qso(1, rcvd_name='José', notes='x' * 1000, my_call='NY4I', radio_nr='2')
      self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, values))
      self.assertEqual(self.stored(), [values])

   def test_a_duplicate_guid_is_neither_stored_nor_relayed(self):
      self.feed(self.a, new_frame(1))
      self.b.received()
      self.feed(self.a, new_frame(1))
      self.assertEqual(len(self.stored()), 1)
      self.assertEqual(self.b.received(), b'')

   def test_a_duplicate_from_another_station_is_not_relayed(self):
      self.feed(self.a, new_frame(1))
      self.a.received()
      self.feed(self.b, new_frame(1))
      self.assertEqual(len(self.stored()), 1)
      self.assertEqual(self.a.received(), b'')

   def test_qso_frames_from_a_station_with_no_accepted_hello_are_refused(self):
      # A station refused for its computer id stays connected but unidentified.
      c = self.station('C', hello=False)
      c.letter = ''
      for kind in (srv.NET_WIRE_QSO_ID, srv.NET_WIRE_EDIT_ID, srv.NET_WIRE_OFFLINE_ID):
         with self.assertLogs('TR4WSERVER', 'WARNING') as logs:
            with self.server.clients_lock:
               self.server.clients[c.server_end].hello_seen = True    # it did send a HELLO
            left = self.feed(c, frame(kind, qso(1)))
         self.assertEqual(left, b'')                                  # frame consumed, link kept
         self.assertTrue(any('no accepted HELLO' in m for m in logs.output))
      self.assertEqual(self.stored(), [])
      self.assertEqual(self.a.received(), b'')
      self.assertEqual(self.b.received(), b'')
      self.assertEqual(c.received(), b'')

   def test_an_empty_guid_is_stored_every_time(self):
      self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, qso(1, guid='')))
      self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, qso(1, guid='')))
      self.assertEqual(len(self.stored()), 2)

   def test_edit_rewrites_relays_and_acknowledges(self):
      self.feed(self.a, new_frame(1))
      self.b.received()
      self.feed(self.a, edit_frame(1, callsign='K1NEW'))
      self.assertEqual(self.stored()[0][NAMES.index('callsign')], 'K1NEW')
      got = split_frames(self.b.received())
      self.assertEqual([g[0] for g in got], [srv.NET_WIRE_EDIT_ID])
      self.assertEqual(self.replies(self.a.received())[-1],
                       (srv.NET_WIRE_EDIT_ID, srv.REPLY_STORED, '%032x' % 1))

   def test_edit_is_a_whole_snapshot_an_omitted_field_is_its_default(self):
      self.feed(self.a, new_frame(1, rcvd_name='Bob'))
      self.feed(self.a, edit_frame(1))      # no rcvd_name now
      self.assertEqual(self.stored()[0][NAMES.index('rcvd_name')], '')

   def test_edit_for_an_unheld_guid_is_relayed_and_acknowledged_not_stored(self):
      self.feed(self.a, edit_frame(7))
      self.assertEqual(self.stored(), [])
      self.assertEqual(len(split_frames(self.b.received())), 1)
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_EDIT_ID, srv.REPLY_STORED, '%032x' % 7)])

   def test_edit_changes_only_the_newest_copy(self):
      self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, qso(1, guid='')))
      self.feed(self.a, new_frame(5))
      self.feed(self.a, edit_frame(5, callsign='K9NEW'))
      calls = [r[NAMES.index('callsign')] for r in self.stored()]
      self.assertEqual(calls, ['K1ABC', 'K9NEW'])

   def test_an_edit_that_fails_in_the_database_is_not_relayed_or_acked(self):
      self.feed(self.a, new_frame(1))
      self.b.received()
      self.a.received()
      self.server.store.update_newest = lambda values: False
      self.feed(self.a, edit_frame(1))
      self.assertEqual(self.b.received(), b'')
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_EDIT_ID, srv.REPLY_NOT_STORED, '%032x' % 1)])

   def test_a_new_row_the_disk_refused_is_still_relayed(self):
      # TR4W issue 314: withholding it would only take it from the other
      # stations. Same as the in-tree server. Its sender keeps it owed.
      self.server.store.insert_if_absent = lambda values: serverstore.INSERT_FAILED
      self.feed(self.a, new_frame(1))
      got = split_frames(self.b.received())
      self.assertEqual([g[0] for g in got], [srv.NET_WIRE_QSO_ID])
      self.assertEqual(got[0][2], CODEC.encode(qso(1)))
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_QSO_ID, srv.REPLY_NOT_STORED, '%032x' % 1)])

   def test_every_new_row_is_answered_by_name(self):
      self.feed(self.a, new_frame(1) + new_frame(1) + new_frame(2))
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_QSO_ID, srv.REPLY_STORED, '%032x' % 1),
                        (srv.NET_WIRE_QSO_ID, srv.REPLY_ALREADY_HELD, '%032x' % 1),
                        (srv.NET_WIRE_QSO_ID, srv.REPLY_STORED, '%032x' % 2)])

   def test_a_bad_checksum_is_answered_not_stored_and_bad_json_not_at_all(self):
      payload = b'\x01' + CODEC.encode(qso(1)).replace('K1ABC', 'K1ABD').encode()
      bad = srv.WIRE_HEADER.pack(srv.NET_WIRE_QSO_ID, len(payload)) + payload
      junk = srv.WIRE_HEADER.pack(srv.NET_WIRE_QSO_ID, 4) + b'\x01{{{'
      self.feed(self.a, bad + junk)
      self.assertEqual(self.stored(), [])
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_QSO_ID, srv.REPLY_NOT_STORED, '%032x' % 1)])

   def test_the_reply_frame_bytes(self):
      # The same bytes uNetFraming.BuildWireReply makes.
      self.assertEqual(srv.build_wire_reply(srv.NET_WIRE_EDIT_ID,
                                            srv.REPLY_NOT_STORED, 'guid-9'),
                       bytes([0x22, 0x04, 9, 0, 0, 0, 0x1B, 0x04, 3]) + b'guid-9')
      self.assertIsNone(srv.build_wire_reply(srv.NET_WIRE_EDIT_ID, 1, ''))

   def test_the_status_display_reads_the_decoded_row(self):
      self.feed(self.a, new_frame(1, callsign='N0CALL'))
      last = self.server.last_qso
      self.assertEqual((last['call'], last['band'], last['mode'], last['freq'],
                        last['sender'], last['action']),
                       ('N0CALL', '20', 'CW', '14025.00', 'A', 'new'))


class TestOffline(ServerCase):
   def test_offline_is_stored_never_relayed_and_acknowledged(self):
      data = b''.join(offline_frame(n) for n in range(1, 6))
      self.feed(self.a, data)
      self.assertEqual(len(self.stored()), 5)
      self.assertEqual(self.b.received(), b'')
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_OFFLINE_ID, srv.REPLY_STORED, '%032x' % n)
                        for n in range(1, 6)])

   def test_the_ack_goes_out_only_after_the_commit(self):
      seen = []
      real = self.server.send_wire_reply

      def spy(*args):
         # read_all is a snapshot of what is COMMITTED.
         seen.append(len(self.server.store.read_all()))
         real(*args)

      self.server.send_wire_reply = spy
      self.feed(self.a, b''.join(offline_frame(n) for n in range(1, 4)))
      self.assertEqual(seen, [3, 3, 3])

   def test_nothing_is_committed_while_the_run_is_still_being_read(self):
      # The run is one transaction: a second connection sees nothing until the
      # pass ends. Split the pass: the first row alone commits at its end, so
      # observe from inside a hook on the third row instead.
      committed_during = []
      real = self.server.store.insert_if_absent

      def spy(values):
         committed_during.append(len(self.server.store.read_all()))
         return real(values)

      self.server.store.insert_if_absent = spy
      self.feed(self.a, b''.join(offline_frame(n) for n in range(1, 4)))
      self.assertEqual(committed_during, [0, 0, 0])
      self.assertEqual(len(self.stored()), 3)

   def test_an_offline_duplicate_is_acknowledged_and_not_stored_again(self):
      self.feed(self.a, new_frame(1))
      self.a.received()
      self.feed(self.a, offline_frame(1))
      self.assertEqual(len(self.stored()), 1)
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_OFFLINE_ID, srv.REPLY_ALREADY_HELD, '%032x' % 1)])

   def test_a_commit_failure_answers_every_row_not_stored(self):
      self.server.store.release = lambda: False
      with self.assertLogs('TR4WSERVER', 'ERROR'):
         self.feed(self.a, b''.join(offline_frame(n) for n in range(1, 4)))
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_OFFLINE_ID, srv.REPLY_NOT_STORED, '%032x' % n)
                        for n in range(1, 4)])

   def test_a_database_failure_in_the_run_rolls_the_whole_run_back(self):
      real = self.server.store.insert_if_absent
      calls = []

      def failing(values):
         calls.append(1)
         if len(calls) == 3:
            self.server.store._fail(RuntimeError('disk full'), 'store a QSO')
            return serverstore.INSERT_FAILED
         return real(values)

      self.server.store.insert_if_absent = failing
      self.feed(self.a, b''.join(offline_frame(n) for n in range(1, 6)))
      self.assertEqual(self.stored(), [])
      self.assertEqual(self.replies(self.a.received()),
                       [(srv.NET_WIRE_OFFLINE_ID, srv.REPLY_NOT_STORED, '%032x' % n)
                        for n in range(1, 6)])
      self.assertEqual(len(calls), 3, 'rows after the failure are not attempted')
      # The store is usable again afterwards.
      self.server.store.insert_if_absent = real
      self.feed(self.a, offline_frame(9))
      self.assertEqual(self.guids(), ['%032x' % 9])

   def test_a_new_row_after_offline_rows_sees_them_committed_first(self):
      self.feed(self.a, offline_frame(1) + new_frame(2))
      self.assertEqual(self.guids(), ['%032x' % 1, '%032x' % 2])
      self.assertEqual(len(split_frames(self.b.received())), 1)   # only the NEW
      self.assertFalse(self.server.store._held)

   def test_the_lock_is_released_after_the_pass(self):
      self.feed(self.a, offline_frame(1))
      self.assertTrue(self.server.log_lock.acquire(blocking=False))
      self.server.log_lock.release()

   def test_a_pass_that_raises_still_commits_and_releases(self):
      data = offline_frame(1) + struct.pack('<H', 1040) + b'\x00' * 10
      with self.assertRaises(srv.UnknownMessageError):
         self.feed(self.a, data)
      self.assertEqual(len(self.stored()), 1)
      self.assertEqual(len(self.replies(self.a.received())), 1)
      self.assertTrue(self.server.log_lock.acquire(blocking=False))
      self.server.log_lock.release()


class TestHelloAndContest(ServerCase):
   def hello(self, station, protocol, computer_id, contest):
      data = srv.HELLO_STRUCT.pack(srv.NET_HELLO_ID, protocol, computer_id, 0,
                                   b'5.0.99', contest.encode('ascii'))
      return self.feed(station, data)

   def test_the_version_is_6(self):
      self.assertEqual(srv.NET_PROTOCOL_VERSION, 9)

   def test_a_protocol_4_client_is_refused_and_logged(self):
      c = self.station('C', hello=False)
      c.letter = ''
      # process_buffer re-raises the violation; handle_client logs it (the next
      # test).
      with self.assertRaises(srv.ProtocolViolationError) as ctx:
         self.hello(c, 4, 3, 'CQ-WW-CW')
      self.assertIn('network protocol 4', str(ctx.exception))
      data = c.received()
      msg = struct.unpack('<HHi', data[-8:])
      self.assertEqual(msg, (srv.NET_SERVERMESSAGE_ID,
                             srv.SM_PROTOCOL_MISMATCH_MESSAGE, 9))
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST, ''), '')

   def test_a_protocol_4_client_through_handle_client_is_dropped(self):
      self.server.running = True
      c = self.station('C', hello=False)
      c.peer.sendall(srv.HELLO_STRUCT.pack(srv.NET_HELLO_ID, 4, 3, 0, b'5.0.40', b'X'))
      with self.assertLogs('TR4WSERVER', 'WARNING') as logs:
         t = threading.Thread(target=self.server.handle_client, args=(c.server_end,))
         t.start()
         t.join(5)
      self.assertFalse(t.is_alive())
      self.assertTrue(any('speaks network protocol 4' in m for m in logs.output))

   def test_the_first_accepted_hello_sets_the_contest_and_it_is_kept(self):
      c = self.station('C', hello=False)
      d = self.station('D', hello=False)
      self.hello(c, 9, 3, 'ARRL-FD')
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST), 'ARRL-FD')
      self.hello(d, 9, 4, 'CQ-WW-CW')
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST), 'ARRL-FD')

   def test_a_refused_id_does_not_set_the_contest(self):
      c = self.station('C', hello=False)
      self.hello(c, 9, 1, 'ARRL-FD')     # id 1 is held by station A
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST, ''), '')

   def test_a_hello_with_no_contest_sets_nothing(self):
      c = self.station('C', hello=False)
      self.hello(c, 9, 3, '')
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST, ''), '')

   def test_the_contest_survives_a_restart(self):
      c = self.station('C', hello=False)
      self.hello(c, 9, 3, 'ARRL-FD')
      self.server.store.close()
      again = serverstore.ServerStore(self.log_path, COLUMNS)
      self.addCleanup(again.close)
      self.assertEqual(again.get_meta(srv.META_CONTEST), 'ARRL-FD')


class TestComputerIdTakeover(ServerCase):
   """A restarted station finds its own dead session holding its id."""

   def setUp(self):
      super().setUp()
      with self.server.clients_lock:
         e = self.server.clients[self.a.server_end]
         e.ip_address, e.hostname, e.app_version = '10.0.0.5', 'x', '5.0.99'

   def claimant(self, ip='10.0.0.5', hostname='x'):
      c = self.station('C', hello=False)
      c.letter = ''
      with self.server.clients_lock:
         e = self.server.clients[c.server_end]
         e.ip_address, e.hostname = ip, hostname
      return c

   def hello(self, station, computer_id=1, version=b'5.0.99', contest=b'ARRL-FD'):
      return self.feed(station, srv.HELLO_STRUCT.pack(
         srv.NET_HELLO_ID, srv.NET_PROTOCOL_VERSION, computer_id, 0, version, contest))

   def holder(self, letter='A'):
      with self.server.clients_lock:
         return [s for s, e in self.server.clients.items() if e.computer_id == letter]

   def refused(self, station):
      data = station.received()
      return struct.pack('<HHi', srv.NET_SERVERMESSAGE_ID,
                         srv.SM_COMPUTERID_IN_USE_MESSAGE, 1) in data

   def test_the_same_address_takes_over_and_the_old_entry_is_gone(self):
      c = self.claimant()
      with self.assertLogs('TR4WSERVER', 'INFO') as logs:
         self.hello(c)
      self.assertEqual(self.holder(), [c.server_end])
      with self.server.clients_lock:
         self.assertNotIn(self.a.server_end, self.server.clients)
      self.assertFalse(self.refused(c))
      self.assertTrue(any('Computer ID A taken over from the stale session of 10.0.0.5'
                          in m for m in logs.output))

   def test_a_different_address_is_refused_as_before(self):
      c = self.claimant(ip='10.0.0.6')
      self.hello(c)
      self.assertEqual(self.holder(), [self.a.server_end])
      self.assertTrue(self.refused(c))

   def test_a_second_takeover_within_the_window_is_refused(self):
      c = self.claimant()
      self.hello(c)
      d = self.claimant()
      with self.assertLogs('TR4WSERVER', 'WARNING') as logs:
         self.hello(d)
      self.assertEqual(self.holder(), [c.server_end])
      self.assertTrue(self.refused(d))
      self.assertTrue(any('two stations on 10.0.0.5' in m for m in logs.output))

   def test_a_takeover_after_the_window_is_accepted(self):
      c = self.claimant()
      self.hello(c)
      self.server._id_takeovers['A'] -= srv.ID_TAKEOVER_FLAP_WINDOW + 1
      d = self.claimant()
      self.hello(d)
      self.assertEqual(self.holder(), [d.server_end])

   def test_a_different_version_hostname_or_contest_is_another_station(self):
      with self.server.clients_lock:
         self.server.clients[self.a.server_end].contest_id = 'ARRL-FD'
      for kwargs, hello_kwargs in (({}, {'version': b'5.0.98'}),
                                   ({'hostname': 'other'}, {}),
                                   ({}, {'contest': b'CQ-WW-CW'})):
         c = self.claimant(**kwargs)
         self.hello(c, **hello_kwargs)
         self.assertEqual(self.holder(), [self.a.server_end], (kwargs, hello_kwargs))
         self.assertTrue(self.refused(c))

   def test_a_station_never_refuses_itself(self):
      self.hello(self.a)
      self.assertEqual(self.holder(), [self.a.server_end])
      self.assertFalse(self.refused(self.a))
      self.assertEqual(self.server._id_takeovers, {})

   def test_an_id_out_of_range_is_refused_before_anything_else(self):
      c = self.claimant()
      self.hello(c, computer_id=27)
      self.assertEqual(self.holder(), [self.a.server_end])
      self.assertEqual(self.server._id_takeovers, {})


class TestServerMessages(ServerCase):
   def message(self, which):
      return srv.TServerMessage(srv.NET_SERVERMESSAGE_ID, which, 0).pack()

   def hello(self, station, protocol, computer_id, contest):
      data = srv.HELLO_STRUCT.pack(srv.NET_HELLO_ID, protocol, computer_id, 0,
                                   b'5.0.99', contest.encode('ascii'))
      return self.feed(station, data)

   def column(self, name):
      i = NAMES.index(name)
      return [r[i] for r in self.stored()]

   def test_clear_all_backs_up_first_then_clears(self):
      self.feed(self.a, b''.join(new_frame(n, qso_at=str(n)) for n in range(1, 4)))
      before = self.stored()
      self.server.store.set_meta(srv.META_CONTEST, 'OLD')
      self.feed(self.a, self.message(srv.SM_CLEARALLLOGS_MESSAGE))
      self.assertEqual(self.stored(), [])
      backups = [f for f in os.listdir(self.tmp.name) if '-backup-' in f]
      self.assertEqual(len(backups), 1)
      self.assertTrue(backups[0].startswith('SERVERLOG-backup-'))
      self.assertTrue(backups[0].endswith(serverstore.SERVER_LOG_EXTENSION))
      # The backup is an ordinary server log holding what was there.
      copy = serverstore.ServerStore(os.path.join(self.tmp.name, backups[0]), COLUMNS)
      self.addCleanup(copy.close)
      self.assertEqual(copy.read_all(), before)
      # The contest is forgotten with the rows.
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST), '')

   def test_clear_all_forgets_the_contest_and_the_next_hello_records_the_new_one(self):
      c = self.station('C', hello=False)
      self.hello(c, 9, 3, 'OLD-CONTEST')
      self.feed(self.a, new_frame(1))
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST), 'OLD-CONTEST')
      # Station C (whose HELLO named the old contest) asks for the clear: the
      # requester's old contest must NOT survive it.
      self.feed(c, self.message(srv.SM_CLEARALLLOGS_MESSAGE))
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST), '')
      self.hello(c, 9, 3, 'NEW-CONTEST')
      self.assertEqual(self.server.store.get_meta(srv.META_CONTEST), 'NEW-CONTEST')
      self.assertIn(b'"contest":"NEW-CONTEST"', self.server._sync_header(0))

   def test_a_time_sync_packet_is_framed_skipped_and_never_relayed(self):
      sync = struct.pack('<H', srv.NET_TIMESYN_ID) + b'\x00' * 18
      self.assertEqual(len(sync), 20)
      self.assertFalse(self.server.allow_time_sync)      # off by default
      for allow in (False, True):
         self.server.allow_time_sync = allow     # the old ini key changes nothing
         self.feed(self.a, sync + new_frame(10 + int(allow)))
         got = split_frames(self.b.received())
         self.assertEqual([g[0] for g in got], [srv.NET_WIRE_QSO_ID])    # only the row behind it

   def test_clear_all_is_broadcast_to_everyone(self):
      self.feed(self.a, new_frame(1))
      self.a.received()
      self.b.received()
      self.feed(self.a, self.message(srv.SM_CLEARALLLOGS_MESSAGE))
      for s in (self.a, self.b):
         data = s.received()
         self.assertEqual(struct.unpack('<HHi', data[:8])[:2],
                          (srv.NET_SERVERMESSAGE_ID, srv.SM_CLEARALLLOGS_MESSAGE))

   def test_clear_all_with_a_failed_backup_leaves_the_log_alone(self):
      self.feed(self.a, new_frame(1))
      self.b.received()

      def boom(path):
         raise OSError('disk full')

      self.server.store.backup = boom
      with self.assertLogs('TR4WSERVER', 'ERROR'):
         self.feed(self.a, self.message(srv.SM_CLEARALLLOGS_MESSAGE))
      self.assertEqual(len(self.stored()), 1)
      self.assertEqual(self.b.received(), b'', 'a refused clear is not announced')

   def test_clear_all_on_an_empty_log_makes_no_backup(self):
      self.feed(self.a, self.message(srv.SM_CLEARALLLOGS_MESSAGE))
      self.assertEqual([f for f in os.listdir(self.tmp.name) if '-backup-' in f], [])

   def test_two_clears_in_one_second_make_two_backups(self):
      for n in (1, 2):
         self.feed(self.a, new_frame(n))
         self.feed(self.a, self.message(srv.SM_CLEARALLLOGS_MESSAGE))
      self.assertEqual(len([f for f in os.listdir(self.tmp.name) if '-backup-' in f]), 2)

   def test_clear_dupesheet_sets_the_flag_on_every_qso(self):
      self.feed(self.a, new_frame(1) + new_frame(2))
      self.feed(self.a, self.message(srv.SM_CLEAR_DUPESHEET_MESSAGE))
      self.assertEqual(self.column('clear_dupe_sheet'), ['1', '1'])

   def test_clear_mults_clears_the_flags(self):
      flags = dict(mult_domestic='1', mult_dx='1', mult_prefix='1', mult_zone='1')
      self.feed(self.a, new_frame(1, **flags))
      self.feed(self.a, self.message(srv.SM_CLEAR_MULTSHEET_MESSAGE))
      for name in ('mult_domestic', 'mult_dx', 'mult_prefix', 'mult_zone'):
         self.assertEqual(self.column(name), ['0'])
      self.assertEqual(self.column('clear_mult_sheet'), ['1'])

   def test_the_serial_scan_uses_the_stores_maximum(self):
      self.server.serial_number_lockout = True
      self.feed(self.a, new_frame(1, serial_sent='41') + new_frame(2, serial_sent='7'))
      self.server._scan_log_for_serials()
      self.assertEqual(self.server.next_serial, 42)

   def test_the_serial_scan_of_an_empty_log(self):
      self.server.serial_number_lockout = True
      self.server._scan_log_for_serials()
      self.assertEqual(self.server.next_serial, 1)


class TestLogInfoAndSync(ServerCase):
   def test_the_log_info_packet_carries_the_row_count(self):
      self.feed(self.a, b''.join(new_frame(n) for n in range(1, 8)))
      self.b.received()
      self.server.send_log_file_info(self.b.server_end)
      data = self.b.received()
      self.assertEqual(len(data), srv.SIZE_OF_LOG_FILE_INFORMATION)
      fields = struct.unpack('<HIIIIB', data)
      self.assertEqual(fields, (srv.NET_LOGCOMPARE_ID, 0, 0, 7, 0, 0))

   def test_the_sentinel_asks_for_the_log_info(self):
      self.feed(self.a, new_frame(1))
      self.a.received()
      self.feed(self.a, struct.pack('<I', srv.NET_LOGINFO_MESSAGE))
      fields = struct.unpack('<HIIIIB', self.a.received())
      self.assertEqual(fields[3], 1)

   def read_stream(self, data):
      """(header, [rows' JSON]) from a sync stream, checking its framing."""
      frames = []
      at = 0
      while at < len(data):
         (length,) = srv.SYNC_FRAME.unpack_from(data, at)
         frames.append(data[at + 4:at + 4 + length].decode('utf-8'))
         at += 4 + length
      self.assertEqual(at, len(data), 'a frame ran past the end of the stream')
      return json.loads(frames[0]), frames[1:]

   def sync(self):
      """Run a sync connection end to end: password in, whole stream out."""
      server_end, client = socket.socketpair()
      self.addCleanup(client.close)
      client.sendall(b'TR4WSERVER')
      chunks = []

      def reader():
         while True:
            chunk = client.recv(65536)
            if not chunk:
               return
            chunks.append(chunk)

      t = threading.Thread(target=reader)
      t.start()
      self.server.handle_sync_client(server_end, ('test', 0))
      t.join(10)
      self.assertFalse(t.is_alive())
      return b''.join(chunks)

   def test_the_header_of_an_empty_log(self):
      header, rows = self.read_stream(self.sync())
      self.assertEqual(header, {'contest': '', 'rows': 0, 'schema': 9})
      self.assertEqual(rows, [])

   def test_the_header_text_is_exactly_the_contract(self):
      self.server.store.set_meta(srv.META_CONTEST, 'ARRL-FD')
      data = self.sync()
      (length,) = srv.SYNC_FRAME.unpack_from(data)
      self.assertEqual(data[4:4 + length],
                       b'{"contest":"ARRL-FD","rows":0,"schema":9}')

   def test_every_row_in_arrival_order_as_a_checked_json_frame(self):
      self.server.store.set_meta(srv.META_CONTEST, 'ARRL-FD')
      sent = [qso(n, rcvd_name='José %d' % n) for n in range(1, 21)]
      for values in sent:
         self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, values))
      header, rows = self.read_stream(self.sync())
      self.assertEqual(header, {'contest': 'ARRL-FD', 'rows': 20, 'schema': 9})
      self.assertEqual([CODEC.decode_verified(r) for r in rows], sent)
      # No sender byte: each row frame is the JSON object itself.
      self.assertTrue(all(r.startswith('{') for r in rows))

   def test_a_large_log_streams_whole(self):
      sent = [qso(n, notes='n' * 900) for n in range(1, 301)]    # over 270 KB
      for values in sent:
         self.server.store.insert_if_absent(values)
      data = self.sync()
      self.assertGreater(len(data), 2 * 65536)
      header, rows = self.read_stream(data)
      self.assertEqual(header['rows'], 300)
      self.assertEqual([CODEC.decode_verified(r) for r in rows], sent)

   def test_the_stream_is_one_snapshot(self):
      # A row stored after read_all is not in the header's count or the rows.
      for n in range(1, 4):
         self.server.store.insert_if_absent(qso(n))
      real = self.server.store.read_all

      def read_then_write():
         rows = real()
         self.server.store.insert_if_absent(qso(50))
         return rows

      self.server.store.read_all = read_then_write
      header, rows = self.read_stream(self.sync())
      self.assertEqual(header['rows'], 3)
      self.assertEqual(len(rows), 3)

   def test_a_wrong_password_gets_nothing(self):
      server_end, client = socket.socketpair()
      self.addCleanup(client.close)
      client.sendall(b'WRONGWRONG')
      self.server.handle_sync_client(server_end, ('test', 0))
      client.settimeout(1)
      self.assertEqual(client.recv(100), b'')

   def test_a_row_survives_the_whole_road(self):
      # Live message in, stored, relayed to B, and streamed to a late joiner:
      # the three carry the same row.
      values = qso(1, rcvd_name='山田太郎', rcvd_qth='üßåø€', notes='73 \U0001F600')
      self.feed(self.a, frame(srv.NET_WIRE_QSO_ID, values))
      relayed = CODEC.decode_verified(split_frames(self.b.received())[0][2])
      _, rows = self.read_stream(self.sync())
      self.assertEqual(relayed, values)
      self.assertEqual(CODEC.decode_verified(rows[0]), values)


class TestStartup(unittest.TestCase):
   def make(self, tmp, log_path=None):
      return srv.TR4WServer(os.path.join(tmp, 'tr4wserver.ini'),
                            log_path=log_path or os.path.join(tmp, srv.LOG_FILE_NAME))

   def test_the_default_file_name(self):
      self.assertEqual(srv.LOG_FILE_NAME, 'SERVERLOG.tr4wsrv')

   def test_an_old_trw_is_reported_once_and_left_in_place(self):
      with tempfile.TemporaryDirectory() as tmp:
         old = os.path.join(tmp, 'SERVERLOG.TRW')
         with open(old, 'wb') as f:
            f.write(b'v1.7\x00 \r\n' + b'\x00' * 400)
         with self.assertLogs('TR4WSERVER', 'WARNING') as logs:
            server = self.make(tmp)
         server.store.close()
         notes = [m for m in logs.output if 'SERVERLOG.TRW' in m]
         self.assertEqual(len(notes), 1)
         self.assertIn('left in place', notes[0])
         with open(old, 'rb') as f:
            self.assertEqual(f.read(), b'v1.7\x00 \r\n' + b'\x00' * 400)
         self.assertTrue(os.path.exists(os.path.join(tmp, srv.LOG_FILE_NAME)))

   def test_no_trw_no_warning(self):
      with tempfile.TemporaryDirectory() as tmp:
         with self.assertNoLogs('TR4WSERVER', 'WARNING'):
            server = self.make(tmp)
         server.store.close()

   def test_a_file_that_is_not_a_server_log_stops_startup(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = os.path.join(tmp, srv.LOG_FILE_NAME)
         with open(path, 'wb') as f:
            f.write(b'this is not a database' * 10)
         with self.assertRaises(serverstore.ServerStoreError):
            self.make(tmp, path)

   def test_rows_survive_a_restart(self):
      with tempfile.TemporaryDirectory() as tmp:
         first = self.make(tmp)
         first.store.insert_if_absent(qso(1))
         first.store.close()
         second = self.make(tmp)
         self.assertEqual(second.get_qso_count(), 1)
         second.store.close()

   def test_the_old_sizes_and_offsets_are_gone(self):
      for name in ('CE_NUMBER_SENT_OFFSET', 'CE_CONTEST_OFFSET', 'CE_BAND_OFFSET',
                   'DEFAULT_LOG_RECORD_SIZE', 'NET_QSOINFO_ID', 'NET_EDITEDQSO_ID',
                   'NET_OFFLINEQSO_ID', '_build_message_sizes'):
         self.assertFalse(hasattr(srv, name), name)
      for name in ('_qso_key', 'get_contest_type', 'qso_in_log', 'add_qso_to_log',
                   'update_qso_in_log', 'calculate_log_crc32', 'get_log_size'):
         self.assertFalse(hasattr(srv.TR4WServer, name), name)
      for old in (1040, 1050, 1055):
         self.assertNotIn(old, srv.MESSAGE_SIZES)

   def test_the_new_ids_are_the_contract(self):
      self.assertEqual((srv.NET_WIRE_QSO_ID, srv.NET_WIRE_EDIT_ID, srv.NET_WIRE_OFFLINE_ID),
                       (1041, 1051, 1057))
      self.assertEqual((srv.SIZE_OF_WIRE_HEADER, srv.MAX_WIRE_PAYLOAD, srv.MAX_CLIENT_BUFFER),
                       (6, 60000, 131072))
      self.assertEqual(srv.SIZE_OF_HELLO, 70)


if __name__ == '__main__':
   unittest.main()
