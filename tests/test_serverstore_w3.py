"""Tests for what stage W3 added to serverstore.py: meta get/set, the online
backup (Clear-all-logs, design D9) and release() reporting a failed commit.

Run from the repository root, isolated from the current directory:

   python -I -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import serverstore  # noqa: E402

COLUMNS = serverstore.load_columns(os.path.join(HERE, 'data', 'columns.json'))
NAMES = [c['name'] for c in COLUMNS]


def row(n):
   values = [c['def'] for c in COLUMNS]
   values[NAMES.index('guid')] = '%032x' % n
   values[NAMES.index('callsign')] = 'K%dABC' % n
   return values


class StoreCase(unittest.TestCase):
   def setUp(self):
      self.tmp = tempfile.TemporaryDirectory()
      self.addCleanup(self.tmp.cleanup)
      self.path = os.path.join(self.tmp.name, 'log' + serverstore.SERVER_LOG_EXTENSION)
      self.store = serverstore.ServerStore(self.path, COLUMNS)
      self.addCleanup(self.store.close)


class TestMeta(StoreCase):
   def test_the_schema_version_row_is_there(self):
      self.assertEqual(str(self.store.get_meta('schema_version')),
                       str(serverstore.SCHEMA_VERSION))

   def test_absent_key_gives_the_default(self):
      self.assertIsNone(self.store.get_meta('contest'))
      self.assertEqual(self.store.get_meta('contest', ''), '')

   def test_set_then_get_then_replace(self):
      self.assertTrue(self.store.set_meta('contest', 'ARRL-FD'))
      self.assertEqual(self.store.get_meta('contest'), 'ARRL-FD')
      self.assertTrue(self.store.set_meta('contest', 'CQ-WW-CW'))
      self.assertEqual(self.store.get_meta('contest'), 'CQ-WW-CW')

   def test_meta_survives_a_reopen(self):
      self.store.set_meta('contest', 'ARRL-FD')
      self.store.close()
      again = serverstore.ServerStore(self.path, COLUMNS)
      self.addCleanup(again.close)
      self.assertEqual(again.get_meta('contest'), 'ARRL-FD')

   def test_a_reopen_is_still_accepted_with_an_extra_meta_row(self):
      # Rule 12 judges schema_version and the qso columns, not other meta rows.
      self.store.set_meta('contest', 'X')
      self.store.close()
      serverstore.ServerStore(self.path, COLUMNS).close()

   def test_meta_does_not_touch_the_qso_rows(self):
      self.store.insert_if_absent(row(1))
      self.store.set_meta('contest', 'X')
      self.assertEqual(self.store.count(), 1)

   def test_meta_joins_a_held_run_and_rolls_back_with_it(self):
      self.store.hold()
      self.store.set_meta('contest', 'IN-RUN')
      self.store._fail(RuntimeError('x'), 'test')
      self.assertIsNone(self.store.get_meta('contest'))


class TestBackup(StoreCase):
   def test_the_copy_is_a_server_log_holding_the_same_rows_and_meta(self):
      for n in range(1, 6):
         self.store.insert_if_absent(row(n))
      self.store.set_meta('contest', 'ARRL-FD')
      dest = os.path.join(self.tmp.name, 'copy' + serverstore.SERVER_LOG_EXTENSION)
      self.store.backup(dest)
      copy = serverstore.ServerStore(dest, COLUMNS)
      self.addCleanup(copy.close)
      self.assertEqual(copy.read_all(), self.store.read_all())
      self.assertEqual(copy.get_meta('contest'), 'ARRL-FD')

   def test_the_copy_is_unchanged_by_a_later_clear(self):
      self.store.insert_if_absent(row(1))
      dest = os.path.join(self.tmp.name, 'copy' + serverstore.SERVER_LOG_EXTENSION)
      self.store.backup(dest)
      self.assertTrue(self.store.clear())
      copy = serverstore.ServerStore(dest, COLUMNS)
      self.addCleanup(copy.close)
      self.assertEqual(copy.count(), 1)
      self.assertEqual(self.store.count(), 0)

   def test_an_existing_target_is_refused_and_left_alone(self):
      dest = os.path.join(self.tmp.name, 'there.tr4wsrv')
      with open(dest, 'wb') as f:
         f.write(b'precious')
      with self.assertRaises(FileExistsError):
         self.store.backup(dest)
      with open(dest, 'rb') as f:
         self.assertEqual(f.read(), b'precious')

   def test_an_unwritable_target_raises_and_leaves_no_file(self):
      dest = os.path.join(self.tmp.name, 'no-such-dir', 'copy.tr4wsrv')
      with self.assertRaises(Exception):
         self.store.backup(dest)
      self.assertFalse(os.path.exists(dest))


class TestRelease(StoreCase):
   def test_release_with_no_hold_is_true(self):
      self.assertTrue(self.store.release())

   def test_release_commits_and_is_true(self):
      self.store.hold()
      self.store.insert_if_absent(row(1))
      self.assertEqual(len(self.store.read_all()), 0)
      self.assertTrue(self.store.release())
      self.assertEqual(len(self.store.read_all()), 1)

   def test_a_failed_commit_is_false_and_rolls_back(self):
      self.store.hold()
      self.store.insert_if_absent(row(1))
      errors = []
      self.store.on_write_failed = errors.append
      # Take the transaction away from under the held flag: COMMIT then fails.
      self.store._conn.execute('ROLLBACK')
      self.assertFalse(self.store.release())
      self.assertEqual(len(errors), 1)
      self.assertEqual(self.store.count(), 0)
      # The store works again.
      self.assertEqual(self.store.insert_if_absent(row(2)), serverstore.INSERT_STORED)


if __name__ == '__main__':
   unittest.main()
