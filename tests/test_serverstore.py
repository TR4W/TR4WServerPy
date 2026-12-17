"""Tests for serverstore.py (stage W2, Python half).

Run from the repository root, isolated from the current directory:

   python -I -m unittest discover -s tests -v
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import serverstore  # noqa: E402

DATA_DIR = os.path.join(HERE, 'data')
COLUMNS_PATH = os.path.join(DATA_DIR, 'columns.json')
VECTORS_PATH = os.path.join(DATA_DIR, 'golden_vectors.json')
TREE_WIRE_DIR = r'C:\tr4w-d12\tr4w\test\wire'


def load_json(path):
   with open(path, 'r', encoding='utf-8') as f:
      return json.load(f)


COLUMNS = load_json(COLUMNS_PATH)
NAMES = [c['name'] for c in COLUMNS]
VECTORS = load_json(VECTORS_PATH)
GUID_AT = NAMES.index('guid')


def row(**overrides):
   """A row of defaults with some columns set, as wire strings."""
   values = [c['def'] for c in COLUMNS]
   for name, value in overrides.items():
      values[NAMES.index(name)] = value
   return values


class StoreCase(unittest.TestCase):
   def setUp(self):
      self.tmp = tempfile.TemporaryDirectory()
      self.addCleanup(self.tmp.cleanup)
      self.path = os.path.join(self.tmp.name, 'log' + serverstore.SERVER_LOG_EXTENSION)
      self.store = serverstore.ServerStore(self.path, COLUMNS)
      self.addCleanup(self.store.close)


class TestDataCopies(unittest.TestCase):
   def _same_as_tree(self, name):
      tree = os.path.join(TREE_WIRE_DIR, name)
      if not os.path.exists(tree):
         self.skipTest('the TR4W tree is not on this machine: %s' % tree)
      with open(tree, 'rb') as a, open(os.path.join(DATA_DIR, name), 'rb') as b:
         self.assertEqual(a.read(), b.read(), '%s differs from the tree copy' % name)

   def test_columns_copy_matches_tree(self):
      self._same_as_tree('columns.json')

   def test_vectors_copy_matches_tree(self):
      self._same_as_tree('golden_vectors.json')

   def test_shapes(self):
      self.assertEqual(len(COLUMNS), 93)
      self.assertEqual(VECTORS['columns'], 93)
      self.assertEqual(len(VECTORS['rows']), 14)


class TestSchema(StoreCase):
   def test_ddl_matches_columns_json(self):
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      info = conn.execute('PRAGMA table_info(qso)').fetchall()
      self.assertEqual(info[0][1], 'seq')
      self.assertEqual(info[0][5], 1)  # primary key
      self.assertEqual([r[1] for r in info[1:]], NAMES)
      for column, r in zip(COLUMNS, info[1:]):
         self.assertEqual(r[2], 'INTEGER' if column['num'] else 'TEXT', column['name'])
         default = column['def']
         if default == '':
            expected = None            # rule 3: no DEFAULT clause at all
         elif column['num']:
            expected = default
         else:
            expected = "'%s'" % default
         self.assertEqual(r[4], expected, column['name'])
      sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'qso'").fetchone()[0]
      self.assertIn('AUTOINCREMENT', sql)

   def test_identity_index_is_not_unique(self):
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      indexes = conn.execute("PRAGMA index_list(qso)").fetchall()
      identity = [i for i in indexes if i[1] == 'idx_qso_guid']
      self.assertEqual(len(identity), 1)
      self.assertEqual(identity[0][2], 0)  # unique flag
      cols = [r[2] for r in conn.execute('PRAGMA index_info(idx_qso_guid)')]
      self.assertEqual(cols, ['guid'])

   def test_pragmas(self):
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      self.assertEqual(conn.execute('PRAGMA application_id').fetchone()[0],
                       serverstore.SERVER_APPLICATION_ID)
      self.assertNotEqual(serverstore.SERVER_APPLICATION_ID, 0x54523457)
      self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
      self.assertEqual(conn.execute(
         "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0],
         serverstore.SCHEMA_VERSION)
      # synchronous is a connection setting; ours must be FULL (2).
      self.assertEqual(self.store._conn.execute('PRAGMA synchronous').fetchone()[0], 2)


class TestOpen(unittest.TestCase):
   def _path(self, tmp):
      return os.path.join(tmp, 'x.tr4wsrv')

   def test_reopen_keeps_rows(self):
      with tempfile.TemporaryDirectory() as tmp:
         s = serverstore.ServerStore(self._path(tmp), COLUMNS)
         s.append(row(guid='g1', callsign='K1ABC'))
         s.close()
         s = serverstore.ServerStore(self._path(tmp), COLUMNS)
         self.assertEqual(s.count(), 1)
         s.close()

   def test_wrong_application_id_refused(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         conn = sqlite3.connect(path)
         conn.execute('PRAGMA application_id = %d' % 0x54523457)  # a station log
         conn.execute('CREATE TABLE qso (id INTEGER)')
         conn.commit()
         conn.close()
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, COLUMNS)

   def test_foreign_file_with_no_id_refused(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         conn = sqlite3.connect(path)
         conn.execute('CREATE TABLE other (x)')
         conn.commit()
         conn.close()
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, COLUMNS)

   def test_wrong_schema_version_refused(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         serverstore.ServerStore(path, COLUMNS).close()
         conn = sqlite3.connect(path)
         conn.execute("UPDATE meta SET value = 99 WHERE key = 'schema_version'")
         conn.commit()
         conn.close()
         with self.assertRaises(serverstore.ServerStoreError) as ctx:
            serverstore.ServerStore(path, COLUMNS)
         self.assertIn('99', str(ctx.exception))

   def test_a_schema_3_file_is_refused_untouched(self):
      # Protocol 9 added rcvd_is_club_member: a file made by a protocol-8 server
      # (92 columns, schema 3) is another shape and is never opened or altered.
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         serverstore.ServerStore(path, COLUMNS).close()
         conn = sqlite3.connect(path)
         conn.execute("UPDATE meta SET value = 3 WHERE key = 'schema_version'")
         conn.commit()
         conn.close()
         with open(path, 'rb') as f:
            before = f.read()
         with self.assertRaises(serverstore.ServerStoreError) as ctx:
            serverstore.ServerStore(path, COLUMNS)
         self.assertIn('schema_version', str(ctx.exception))
         self.assertIn('needs 4', str(ctx.exception))
         with open(path, 'rb') as f:
            self.assertEqual(f.read(), before)

   def test_different_columns_refused(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         serverstore.ServerStore(path, COLUMNS).close()
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, COLUMNS[:-1])

   def test_empty_file_is_initialised(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         open(path, 'wb').close()
         s = serverstore.ServerStore(path, COLUMNS)
         self.assertEqual(s.count(), 0)
         s.close()

   @staticmethod
   def _directory_image(tmp):
      """The database file(s) in the directory, by name, with their bytes.

      Opening a WAL-mode database even read-only makes SQLite create the empty
      -wal and -shm companions; they hold no data, so they are not part of the
      image, but a -wal that is not empty would mean something was written.
      """
      image = {}
      for name in sorted(os.listdir(tmp)):
         path = os.path.join(tmp, name)
         with open(path, 'rb') as f:
            data = f.read()
         if name.endswith('-wal'):
            assert data == b'', 'a refused file grew a non-empty -wal'
         elif not name.endswith('-shm'):
            image[name] = data
      return image

   def test_refusals_leave_the_directory_byte_identical(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         s = serverstore.ServerStore(path, COLUMNS)
         for i in range(5):
            s.append(row(guid='g%d' % i))
         s.close()
         conn = sqlite3.connect(path)
         conn.execute("UPDATE meta SET value = 99 WHERE key = 'schema_version'")
         conn.commit()
         conn.close()
         before = self._directory_image(tmp)
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, COLUMNS)
         self.assertEqual(self._directory_image(tmp), before)

   def test_wrong_application_id_leaves_file_byte_identical(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         conn = sqlite3.connect(path)
         conn.execute('PRAGMA application_id = %d' % 0x54523457)
         conn.execute('CREATE TABLE qso (id INTEGER)')
         conn.commit()
         conn.close()
         before = self._directory_image(tmp)
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, COLUMNS)
         self.assertEqual(self._directory_image(tmp), before)

   def test_different_columns_leave_file_byte_identical(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         serverstore.ServerStore(path, COLUMNS).close()
         before = self._directory_image(tmp)
         swapped = COLUMNS[:]
         swapped[3], swapped[4] = swapped[4], swapped[3]   # same set, other order
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, swapped)
         self.assertEqual(self._directory_image(tmp), before)

   def test_failed_integrity_check_is_refused_and_untouched(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         s = serverstore.ServerStore(path, COLUMNS)
         for i in range(300):
            s.append(row(guid='g%d' % i, callsign='K%dABC' % i))
         s.close()
         with open(path, 'rb') as f:
            data = bytearray(f.read())
         page = 4096
         self.assertGreater(len(data), 6 * page)
         # Wreck a data page in the middle of the file; page 1 (the header and
         # the schema) stays intact so the earlier checks pass and it is the
         # integrity check that has to catch it.
         for i in range(3 * page, 4 * page):
            data[i] = 0xFF
         with open(path, 'wb') as f:
            f.write(data)
         before = self._directory_image(tmp)
         with self.assertRaises(serverstore.ServerStoreError) as ctx:
            serverstore.ServerStore(path, COLUMNS)
         self.assertIn('integrity', str(ctx.exception))
         self.assertEqual(self._directory_image(tmp), before)

   def test_not_a_database_is_refused(self):
      with tempfile.TemporaryDirectory() as tmp:
         path = self._path(tmp)
         with open(path, 'wb') as f:
            f.write(b'this is not a database file, it is just text' * 20)
         before = self._directory_image(tmp)
         with self.assertRaises(serverstore.ServerStoreError):
            serverstore.ServerStore(path, COLUMNS)
         self.assertEqual(self._directory_image(tmp), before)


def reference_create_table(columns):
   """Rule 3, written out again here from the rule's text, not from serverstore.

   seq, then each column in file order: name, INTEGER if num else TEXT, and a
   DEFAULT only when def is not '' -- unquoted when numeric, single-quoted with
   quotes doubled when text.  No other constraint.
   """
   pieces = ['seq INTEGER PRIMARY KEY AUTOINCREMENT']
   for c in columns:
      piece = c['name'] + (' INTEGER' if c['num'] else ' TEXT')
      if c['def'] != '':
         if c['num']:
            piece += ' DEFAULT ' + c['def']
         else:
            piece += " DEFAULT '" + c['def'].replace("'", "''") + "'"
      pieces.append(piece)
   return 'CREATE TABLE qso (' + ', '.join(pieces) + ')'


def build_reference_database(path, rows):
   """A database made ONLY from rules 1-4 and 8, with plain sqlite3."""
   conn = sqlite3.connect(path, isolation_level=None)
   conn.execute('PRAGMA journal_mode = WAL')
   conn.execute('PRAGMA application_id = %d' % 0x54523453)
   conn.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value)')
   conn.execute("INSERT INTO meta VALUES ('schema_version', 4)")
   conn.execute(reference_create_table(COLUMNS))
   conn.execute('CREATE INDEX idx_qso_guid ON qso(guid)')
   marks = ','.join('?' * len(COLUMNS))
   sql = 'INSERT INTO qso (%s) VALUES (%s)' % (','.join(NAMES), marks)
   for values in rows:
      bound = []
      for column, value in zip(COLUMNS, values):
         if value == '':
            bound.append(None)                 # rule 8: '' is NULL everywhere
         elif column['num']:
            bound.append(int(value))
         else:
            bound.append(value)
      conn.execute(sql, bound)
   conn.close()


def dump(path):
   """Schema text, pragmas and every cell with its storage class."""
   conn = sqlite3.connect(path)
   try:
      schema = dict(conn.execute("SELECT name, sql FROM sqlite_master "
                                 "WHERE name NOT LIKE 'sqlite_%'").fetchall())
      app_id = conn.execute('PRAGMA application_id').fetchone()[0]
      meta = conn.execute('SELECT key, value FROM meta').fetchall()
      select = ', '.join('%s, typeof(%s)' % (n, n) for n in NAMES)
      cells = conn.execute('SELECT seq, %s FROM qso ORDER BY seq' % select).fetchall()
      return schema, app_id, meta, cells
   finally:
      conn.close()


class TestCrossCheckAgainstPascalRules(unittest.TestCase):
   """The same golden ingest, compared with a database built from the rules."""

   def setUp(self):
      self.tmp = tempfile.TemporaryDirectory()
      self.addCleanup(self.tmp.cleanup)
      self.rows = [r['values'] for r in VECTORS['rows']]

   def test_python_file_equals_the_reference_file(self):
      mine = os.path.join(self.tmp.name, 'mine.tr4wsrv')
      ref = os.path.join(self.tmp.name, 'ref.tr4wsrv')
      s = serverstore.ServerStore(mine, COLUMNS)
      for values in self.rows:
         self.assertEqual(s.append(values), serverstore.INSERT_STORED)
      s.close()
      build_reference_database(ref, self.rows)
      mine_dump, ref_dump = dump(mine), dump(ref)
      self.assertEqual(mine_dump[0]['qso'], ref_dump[0]['qso'])
      self.assertEqual(mine_dump[0], ref_dump[0])          # qso, meta, index text
      self.assertEqual(mine_dump[1:3], ref_dump[1:3])      # application_id, meta rows
      self.assertEqual(mine_dump[3], ref_dump[3])          # every cell and its type

   def test_python_opens_a_reference_file_and_reads_it_back(self):
      ref = os.path.join(self.tmp.name, 'ref.tr4wsrv')
      build_reference_database(ref, self.rows)
      s = serverstore.ServerStore(ref, COLUMNS)
      self.addCleanup(s.close)
      self.assertEqual(s.read_all(), self.rows)
      self.assertEqual(s.append(row(guid='new')), serverstore.INSERT_STORED)

   def test_ddl_text_is_exactly_rule_3(self):
      self.assertEqual(serverstore.build_create_table(COLUMNS),
                       reference_create_table(COLUMNS))
      self.assertTrue(reference_create_table(COLUMNS).startswith(
         'CREATE TABLE qso (seq INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, '
         'exchange_id TEXT, '))
      self.assertIn(' record_kind TEXT DEFAULT \'QSO\',', reference_create_table(COLUMNS))
      self.assertIn(' is_split INTEGER DEFAULT 0,', reference_create_table(COLUMNS))


class TestGolden(StoreCase):
   def test_every_golden_row_round_trips_in_order(self):
      rows = VECTORS['rows']
      for r in rows:
         self.assertEqual(self.store.append(r['values']), serverstore.INSERT_STORED)
      back = self.store.read_all()
      self.assertEqual(len(back), len(rows))
      for r, got in zip(rows, back):
         self.assertEqual(got, r['values'], r['label'])

   def test_an_itu_region_is_stored_as_an_integer_and_read_back(self):
      self.store.append(row(guid='r', rcvd_itu_region='3'))
      self.store.append(row(guid='n'))
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      got = conn.execute("SELECT typeof(rcvd_itu_region), rcvd_itu_region "
                         "FROM qso WHERE guid = 'r'").fetchone()
      self.assertEqual(got, ('integer', 3))
      none = conn.execute("SELECT typeof(rcvd_itu_region) FROM qso "
                          "WHERE guid = 'n'").fetchone()
      self.assertEqual(none, ('null',))
      back = self.store.read_all()
      self.assertEqual(back[0][NAMES.index('rcvd_itu_region')], '3')
      self.assertEqual(back[1][NAMES.index('rcvd_itu_region')], '')

   def test_a_club_member_flag_is_stored_as_an_integer_and_read_back(self):
      self.store.append(row(guid='m', rcvd_is_club_member='1'))
      self.store.append(row(guid='n'))
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      got = conn.execute("SELECT typeof(rcvd_is_club_member), "
                         "rcvd_is_club_member FROM qso "
                         "WHERE guid = 'm'").fetchone()
      self.assertEqual(got, ('integer', 1))
      back = self.store.read_all()
      self.assertEqual(back[0][NAMES.index('rcvd_is_club_member')], '1')
      self.assertEqual(back[1][NAMES.index('rcvd_is_club_member')], '')

   def test_null_and_zero_stay_distinct(self):
      self.store.append(row(guid='n'))                       # mult_domestic default 0
      self.store.append(row(guid='z', rst_sent='0'))         # 0 in a nullable column
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      null_row = conn.execute(
         "SELECT rst_sent, mult_domestic FROM qso WHERE guid = 'n'").fetchone()
      zero_row = conn.execute(
         "SELECT rst_sent FROM qso WHERE guid = 'z'").fetchone()
      self.assertEqual(null_row, (None, 0))
      self.assertEqual(zero_row, (0,))

   def test_empty_text_is_null_and_text_zero_stays_text(self):
      # Rule 8: every '' is NULL, in text columns too; the string "0" is text.
      self.store.append(row(guid='t', exchange_received='0'))
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      got = conn.execute("SELECT typeof(callsign), typeof(exchange_received), "
                         "exchange_received, typeof(rst_sent), typeof(is_split) "
                         "FROM qso").fetchone()
      self.assertEqual(got, ('null', 'text', '0', 'null', 'integer'))
      back = self.store.read_all()[0]
      self.assertEqual(back[NAMES.index('callsign')], '')

   def test_numeric_is_bound_as_an_integer(self):
      self.store.append(row(guid='i', qso_at='1780000000', serial_received='-1'))
      conn = sqlite3.connect(self.path)
      self.addCleanup(conn.close)
      got = conn.execute("SELECT typeof(qso_at), qso_at, serial_received "
                         "FROM qso").fetchone()
      self.assertEqual(got, ('integer', 1780000000, -1))
      # Read back as canonical digits (a leading zero does not survive).
      self.store.append(row(guid='j', qso_at='007'))
      self.assertEqual(self.store.read_all()[1][NAMES.index('qso_at')], '7')

   def test_non_canonical_numbers_are_rejected_before_any_write(self):
      for bad in ('$1F', '0x1F', '14.025', ' 5', '5 ', '+5', '1_0', '-', 'abc',
                  '٥', str(2 ** 63), str(-2 ** 63 - 1)):
         self.assertEqual(self.store.append(row(qso_at=bad)),
                          serverstore.INSERT_REJECTED, repr(bad))
         self.assertEqual(self.store.insert_if_absent(row(guid='x', qso_at=bad)),
                          serverstore.INSERT_REJECTED, repr(bad))
      self.assertEqual(self.store.count(), 0)
      for good in (str(2 ** 63 - 1), str(-2 ** 63), '-5', '0'):
         self.assertEqual(self.store.append(row(qso_at=good)),
                          serverstore.INSERT_STORED, good)

   def test_wrong_width_and_unknown_column(self):
      self.assertEqual(self.store.append(['x']), serverstore.INSERT_REJECTED)
      with self.assertRaises(ValueError):
         self.store.append({'nope': '1'})
      self.assertEqual(self.store.count(), 0)

   def test_dict_input_takes_defaults(self):
      self.store.append({'guid': 'd', 'callsign': 'K1ABC'})
      got = self.store.read_all()[0]
      self.assertEqual(got, row(guid='d', callsign='K1ABC'))



class TestOperations(StoreCase):
   def test_duplicate_identity_not_stored_twice(self):
      stored = serverstore.INSERT_STORED
      self.assertEqual(self.store.insert_if_absent(row(guid='g1', callsign='A')), stored)
      self.assertEqual(self.store.insert_if_absent(row(guid='g1', callsign='B')),
                       serverstore.INSERT_DUPLICATE)
      self.assertEqual(self.store.count(), 1)
      self.assertEqual(self.store.read_all()[0][NAMES.index('callsign')], 'A')
      self.assertTrue(self.store.holds('g1'))
      self.assertFalse(self.store.holds('g2'))

   def test_empty_identity_is_stored_every_time(self):
      stored = serverstore.INSERT_STORED
      self.assertEqual(self.store.insert_if_absent(row(callsign='A')), stored)
      self.assertEqual(self.store.insert_if_absent(row(callsign='A')), stored)
      self.assertEqual(self.store.count(), 2)
      self.assertFalse(self.store.holds(''))

   def test_update_newest_changes_only_the_newest_copy(self):
      self.store.append(row(guid='g1', callsign='OLD1'))
      self.store.append(row(guid='g2', callsign='OTHER'))
      self.store.append(row(guid='g1', callsign='OLD2'))   # a repeat, kept
      self.assertTrue(self.store.update_newest(row(guid='g1', callsign='NEW')))
      calls = [r[NAMES.index('callsign')] for r in self.store.read_all()]
      self.assertEqual(calls, ['OLD1', 'OTHER', 'NEW'])

   def test_update_is_a_whole_row_snapshot(self):
      self.store.append(row(guid='g1', callsign='A', rst_sent='599', rcvd_name='Bob'))
      self.store.update_newest(row(guid='g1', callsign='A'))
      got = self.store.read_all()[0]
      self.assertEqual(got, row(guid='g1', callsign='A'))

   def test_update_for_unheld_identity_stores_nothing_and_is_not_a_failure(self):
      self.assertTrue(self.store.update_newest(row(guid='nope', callsign='X')))
      self.assertEqual(self.store.count(), 0)

   def test_edit_with_empty_guid_changes_nothing_and_returns_true(self):
      self.store.append(row(callsign='A'))                 # empty guid, stored
      self.store.append(row(guid='g', callsign='B'))
      self.assertTrue(self.store.update_newest(row(callsign='CHANGED')))
      self.assertEqual([r[NAMES.index('callsign')] for r in self.store.read_all()],
                       ['A', 'B'])

   def test_edit_that_is_not_a_row_of_this_schema_is_not_a_failure(self):
      self.store.append(row(guid='g', callsign='B'))
      self.assertTrue(self.store.update_newest(row(guid='g', qso_at='0x10')))
      self.assertTrue(self.store.update_newest(['short']))
      self.assertEqual(self.store.read_all()[0][NAMES.index('callsign')], 'B')

   def test_hold_release_is_one_transaction(self):
      self.store.hold()
      stored = serverstore.INSERT_STORED
      for i in range(5):
         self.assertEqual(self.store.insert_if_absent(row(guid='h%d' % i)), stored)
      self.assertEqual(self.store.insert_if_absent(row(guid='h0')),
                       serverstore.INSERT_DUPLICATE)
      self.assertTrue(self.store.holds('h4'))          # visible to the writer
      self.assertEqual(self.store.count(), 5)
      self.assertTrue(self.store._conn.in_transaction)
      # Another connection sees nothing until the run is released.
      other = sqlite3.connect(self.path)
      self.addCleanup(other.close)
      self.assertEqual(other.execute('SELECT COUNT(*) FROM qso').fetchone()[0], 0)
      self.assertEqual(self.store.read_all(), [])
      self.store.release()
      self.assertFalse(self.store._conn.in_transaction)
      self.assertEqual(other.execute('SELECT COUNT(*) FROM qso').fetchone()[0], 5)
      self.assertEqual(len(self.store.read_all()), 5)
      self.store.release()                               # no hold: does nothing

   def test_not_held_each_write_commits(self):
      self.store.append(row(guid='a'))
      self.assertFalse(self.store._conn.in_transaction)
      other = sqlite3.connect(self.path)
      self.addCleanup(other.close)
      self.assertEqual(other.execute('SELECT COUNT(*) FROM qso').fetchone()[0], 1)

   def test_rejected_row_in_a_held_run_leaves_the_run_alone(self):
      self.store.hold()
      self.store.append(row(guid='a'))
      self.assertEqual(self.store.append(row(guid='b', qso_at='x')),
                       serverstore.INSERT_REJECTED)
      self.store.append(row(guid='c'))
      self.store.release()
      self.assertEqual([r[GUID_AT] for r in self.store.read_all()], ['a', 'c'])

   def test_failed_write_in_a_held_run_rolls_back_the_whole_run(self):
      reasons = []
      self.store.on_write_failed = reasons.append
      self.store.append(row(guid='before'))                # committed, not in the run
      self.store.hold()
      for g in ('a', 'b', 'c'):
         self.assertEqual(self.store.append(row(guid=g)), serverstore.INSERT_STORED)
      # Make the next write fail inside the run: the table vanishes (and the
      # rollback brings it back with the run's rows gone).
      self.store._conn.execute('DROP TABLE qso')
      self.assertEqual(self.store.append(row(guid='d')), serverstore.INSERT_FAILED)
      self.assertEqual(len(reasons), 1)
      self.assertFalse(self.store._held)                   # the hold has ended
      self.assertFalse(self.store._conn.in_transaction)
      self.assertEqual([r[GUID_AT] for r in self.store.read_all()], ['before'])
      # The store works again afterwards.
      self.assertEqual(self.store.append(row(guid='after')), serverstore.INSERT_STORED)
      self.assertEqual(self.store.count(), 2)

   def test_failed_single_write_rolls_back_and_reports(self):
      reasons = []
      self.store.on_write_failed = reasons.append
      self.store.append(row(guid='a'))
      self.store._conn.execute('ALTER TABLE qso RENAME TO qso_gone')
      self.assertEqual(self.store.append(row(guid='b')), serverstore.INSERT_FAILED)
      self.assertEqual(len(reasons), 1)
      self.assertFalse(self.store._conn.in_transaction)

   def test_clear(self):
      self.store.append(row(guid='a'))
      self.store.append(row(guid='b'))
      self.store.clear()
      self.assertEqual(self.store.count(), 0)
      self.assertEqual(self.store.read_all(), [])
      self.assertFalse(self.store.holds('a'))
      self.store.append(row(guid='c'))                     # still usable
      self.assertEqual(self.store.count(), 1)

   def test_clear_flags_dupesheet(self):
      self.assertFalse(self.store.clear_flags(serverstore.ACTION_SET_CLEAR_DUPESHEET))
      self.store.append(row(guid='a', mult_domestic='1', mult_dx='1'))
      self.store.append(row(guid='b', record_kind='QTC'))
      self.assertTrue(self.store.clear_flags(serverstore.ACTION_SET_CLEAR_DUPESHEET))
      a, b = self.store.read_all()
      i = NAMES.index('clear_dupe_sheet')
      self.assertEqual((a[i], b[i]), ('1', '0'))           # only record kind QSO
      self.assertEqual(a[NAMES.index('mult_domestic')], '1')  # mults untouched

   def test_clear_flags_mults(self):
      self.store.append(row(guid='a', mult_domestic='1', mult_dx='1',
                            mult_prefix='1', mult_zone='1', inhibit_mults='1',
                            domestic_mult='W4'))
      self.assertTrue(self.store.clear_flags(serverstore.ACTION_CLEAR_MULTS))
      a = self.store.read_all()[0]
      for name in serverstore.MULT_FLAG_COLUMNS:
         self.assertEqual(a[NAMES.index(name)], '0', name)
      self.assertEqual(a[NAMES.index('clear_mult_sheet')], '1')
      self.assertEqual(a[NAMES.index('clear_dupe_sheet')], '0')
      self.assertEqual(a[NAMES.index('inhibit_mults')], '1')   # not one of the four
      self.assertEqual(a[NAMES.index('domestic_mult')], 'W4')  # the text, untouched
      with self.assertRaises(ValueError):
         self.store.clear_flags('bogus')

   def test_max_number_sent(self):
      self.assertEqual(self.store.max_number_sent(), 0)
      self.store.append(row(guid='a', serial_sent='12'))
      self.store.append(row(guid='b', serial_sent='7'))
      self.store.append(row(guid='c'))                     # NULL
      self.store.append(row(guid='d', serial_sent='-1'))
      self.assertEqual(self.store.max_number_sent(), 12)

   def test_max_number_sent_is_coalesce_of_max_with_no_clamp(self):
      # Rule 13: COALESCE(MAX(serial_sent), 0) over every row.  A stored -1 is a
      # real -1 (the old "unsent" is a blank, which is NULL).
      self.store.append(row(guid='a', serial_sent='-1'))
      self.assertEqual(self.store.max_number_sent(), -1)

   def test_read_all_is_arrival_order_after_update(self):
      for g in ('a', 'b', 'c'):
         self.store.append(row(guid=g))
      self.store.update_newest(row(guid='a', callsign='X'))
      self.assertEqual([r[GUID_AT] for r in self.store.read_all()], ['a', 'b', 'c'])


WRITER = '''
import os, sys
sys.path.insert(0, {root!r})
import serverstore
cols = serverstore.load_columns({cols!r})
s = serverstore.ServerStore({path!r}, cols)
for i in range({n}):
   s.append({{'guid': 'k%d' % i, 'callsign': 'K1ABC'}})
os._exit(1)   # no close, no release, no flush from Python: the process just ends
'''


class TestDurability(StoreCase):
   N = 200

   def test_second_connection_sees_every_row_without_closing_the_first(self):
      for i in range(self.N):
         self.store.append(row(guid='g%d' % i))
      other = sqlite3.connect(self.path)
      self.addCleanup(other.close)
      self.assertEqual(other.execute('SELECT COUNT(*) FROM qso').fetchone()[0], self.N)

   def test_process_that_exits_without_closing_loses_nothing(self):
      # This is a hard exit (os._exit) after the commits returned, NOT a power
      # loss or a TerminateProcess mid-commit: it proves the commits reached the
      # file without a clean close, not that synchronous=FULL survives the OS
      # dying.
      path = os.path.join(self.tmp.name, 'killed.tr4wsrv')
      script = os.path.join(self.tmp.name, 'writer.py')
      with open(script, 'w', encoding='utf-8') as f:
         f.write(WRITER.format(root=ROOT, cols=COLUMNS_PATH, path=path, n=self.N))
      result = subprocess.run([sys.executable, '-I', script], timeout=60)
      self.assertEqual(result.returncode, 1)
      s = serverstore.ServerStore(path, COLUMNS)
      self.addCleanup(s.close)
      self.assertEqual(s.count(), self.N)
      self.assertEqual(len(s.read_all()), self.N)

   def test_uncommitted_held_run_is_lost_not_half_stored(self):
      path = os.path.join(self.tmp.name, 'held.tr4wsrv')
      s = serverstore.ServerStore(path, COLUMNS)
      s.hold()
      for i in range(10):
         s.append(row(guid='u%d' % i))
      # Simulate the process dying: drop the connection with the run un-released.
      s._conn.close()
      s._conn = None
      s2 = serverstore.ServerStore(path, COLUMNS)
      self.addCleanup(s2.close)
      self.assertEqual(s2.count(), 0)


if __name__ == '__main__':
   unittest.main()
