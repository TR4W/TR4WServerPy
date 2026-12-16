"""The server's QSO log as a SQLite database (TR4W issues 300 and 341, stage W2).

Standard library only (sqlite3), like the rest of this server.

THE RULES are section 13.6 of docs/TR4WSERVER_SQLITE_DESIGN.md in the TR4W
repository, which the Pascal store (src/uServerWireStore.pas) follows too.  The
file is the same thing in both: either server must be able to open the other's,
and tests/test_serverstore.py compares the DDL with the Pascal rules.  Where this
module and that section disagree, the section wins.  Rule numbers below are its.

THE COLUMN LIST IS NOT WRITTEN HERE.  It is the wire's column table, defined once
in the TR4W tree (tr4w/test/wire/columns.json: name, num, def, in tag order) and
handed to ServerStore.  Where the shipped copy lives at run time is decided when
the server is switched over (stage W3).

NULL VERSUS ''  (rule 8).  On the wire NULL and '' are one value, so EVERY column
stores '' as NULL and reads NULL back as ''.  A numeric column holds an integer
(bound as one, read back as its canonical digits); a text column holds text, so
the string "0" stays text.  A numeric value that is not canonical digits (an
optional '-', then ASCII digits: no '$1F', '0x1F', '14.025', spaces, '+') or does
not fit 64 bits is rejected BEFORE any write.

IDENTITY  (rule 5).  `guid`.  An empty guid names nothing: it is stored every
time, is never "held", and an edit carrying it changes nothing.  Uniqueness is
enforced in the INSERT, inside the transaction; the index is NON-unique.

FAILURES  (rule 11).  A database failure in a write rolls back the transaction it
was in, and if a held run was in force the WHOLE run is rolled back and the hold
ends.  The write methods report it as a result, not an exception, as the Pascal
store does; `on_write_failed` (a callable taking a reason string, or None) is
called too.  A row that is merely rejected (wrong width, non-canonical number)
touches nothing, including a held run.

DURABILITY.  WAL with synchronous=FULL: a commit returns only after the data is on
disk.  The file's directory must be writable (WAL needs -wal and -shm).

THREADING.  One write connection, created with check_same_thread=False because
this server's threads already serialise log access with log_lock; this class adds
no lock.  read_all() opens its own short-lived read-only connection.
"""

import json
import logging
import os
import pathlib
import re
import sqlite3

log = logging.getLogger('serverstore')

# Rule 1.  A distinct value from the station's 'TR4W' (0x54523457).
SERVER_APPLICATION_ID = 0x54523453
SERVER_LOG_EXTENSION = '.tr4wsrv'

# Rule 2.  Independent of the protocol version until W3 decides otherwise.
SCHEMA_VERSION = 3

# Rule 5.
IDENTITY_COLUMNS = ('guid',)

# Rule 13.
CLEAR_DUPE_SHEET_COLUMN = 'clear_dupe_sheet'
CLEAR_MULT_SHEET_COLUMN = 'clear_mult_sheet'
MULT_FLAG_COLUMNS = ('mult_domestic', 'mult_dx', 'mult_prefix', 'mult_zone')
ACTION_SET_CLEAR_DUPESHEET = 'set_clear_dupesheet_bit'
ACTION_CLEAR_MULTS = 'clear_mults'
SERIAL_SENT_COLUMN = 'serial_sent'
RECORD_KIND_COLUMN = 'record_kind'
RECORD_KIND_QSO = 'QSO'

# What an insert answers (Pascal: wiStored / wiDuplicate / wiRejected / wiFailed).
INSERT_STORED = 'stored'
INSERT_DUPLICATE = 'duplicate'
INSERT_REJECTED = 'rejected'
INSERT_FAILED = 'failed'

CREATE_META_SQL = 'CREATE TABLE meta (key TEXT PRIMARY KEY, value)'
CREATE_INDEX_SQL = 'CREATE INDEX idx_qso_guid ON qso(guid)'

_CANONICAL_INT = re.compile(r'-?[0-9]+', re.ASCII)
_INT64_MIN = -(2 ** 63)
_INT64_MAX = 2 ** 63 - 1


class ServerStoreError(Exception):
   """The database cannot be used: wrong file, wrong version, wrong layout."""


def load_columns(path):
   """Read the wire's column table (columns.json) and check its shape."""
   with open(path, 'r', encoding='utf-8') as f:
      columns = json.load(f)
   for c in columns:
      if set(c.keys()) != {'name', 'num', 'def'}:
         raise ServerStoreError('columns file: unexpected entry %r' % (c,))
   return columns


def try_canonical_int64(text):
   """The integer for canonical digits, or None (Pascal: TryCanonicalInt64)."""
   if not _CANONICAL_INT.fullmatch(text):
      return None
   n = int(text)
   if n < _INT64_MIN or n > _INT64_MAX:
      return None
   return n


def _sql_literal(column):
   default = column['def']
   if column['num']:
      return str(int(default))
   return "'%s'" % default.replace("'", "''")


def build_create_table(columns):
   """The CREATE TABLE text for `qso`, exactly as rule 3 spells it.

   SQLite keeps this text verbatim in sqlite_master, so another server can be
   compared to it as a string.
   """
   text = 'CREATE TABLE qso (seq INTEGER PRIMARY KEY AUTOINCREMENT'
   for c in columns:
      text += ', %s %s' % (c['name'], 'INTEGER' if c['num'] else 'TEXT')
      if c['def'] != '':
         text += ' DEFAULT ' + _sql_literal(c)
   return text + ')'


def _ro_connect(path):
   """A read-only connection; opening it writes nothing to the database."""
   uri = pathlib.Path(path).resolve().as_uri() + '?mode=ro'
   return sqlite3.connect(uri, uri=True, isolation_level=None)


class ServerStore:
   """The server's log: open, add, rewrite, clear and read QSOs by wire column."""

   def __init__(self, path, columns, on_write_failed=None):
      self._path = str(path)
      self._columns = list(columns)
      self._names = [c['name'] for c in self._columns]
      self._is_num = [bool(c['num']) for c in self._columns]
      self._defaults = [c['def'] for c in self._columns]
      self.on_write_failed = on_write_failed
      for name in IDENTITY_COLUMNS + (SERIAL_SENT_COLUMN, RECORD_KIND_COLUMN,
                                      CLEAR_DUPE_SHEET_COLUMN,
                                      CLEAR_MULT_SHEET_COLUMN) + MULT_FLAG_COLUMNS:
         if name not in self._names:
            raise ServerStoreError('the column table has no column %r' % name)
      self._guid_index = self._names.index('guid')
      marks = ', '.join('?' for _ in self._names)
      cols = ', '.join(self._names)
      self._insert_sql = 'INSERT INTO qso (%s) VALUES (%s)' % (cols, marks)
      # Rule 6: the test and the write are one statement.
      self._insert_absent_sql = (
         'INSERT INTO qso (%s) SELECT %s WHERE NOT EXISTS '
         '(SELECT 1 FROM qso WHERE guid = ?)' % (cols, marks))
      # Rule 7.
      self._update_sql = (
         'UPDATE qso SET %s WHERE seq = '
         '(SELECT MAX(seq) FROM qso WHERE guid = ?)' %
         ', '.join('%s = ?' % n for n in self._names))
      self._select_sql = 'SELECT %s FROM qso ORDER BY seq' % cols
      self._held = False
      self._conn = None
      self._open()

   # ------------------------------------------------------------------ open

   def _open(self):
      """Rule 12: examine an existing file read-only; create only when empty."""
      existed = os.path.exists(self._path) and os.path.getsize(self._path) > 0
      create = True
      if existed:
         create = self._examine()
      conn = sqlite3.connect(self._path, isolation_level=None,
                             check_same_thread=False)
      try:
         if create:
            self._create(conn)
         mode = conn.execute('PRAGMA journal_mode = WAL').fetchone()[0]
         conn.execute('PRAGMA synchronous = FULL')
         sync = conn.execute('PRAGMA synchronous').fetchone()[0]
         if str(mode).lower() != 'wal':
            log.warning('%s: journal mode is %r, not WAL (a network share?); '
                        'commits are less safe', self._path, mode)
         if sync != 2:
            log.warning('%s: synchronous is %r, not FULL', self._path, sync)
      except Exception:
         conn.close()
         raise
      self._conn = conn

   def _examine(self):
      """Refuse a file that is not ours; True when it is an empty database.

      Read-only throughout, so a refused file is left byte for byte as it was.
      """
      try:
         conn = _ro_connect(self._path)
      except sqlite3.Error as e:
         raise ServerStoreError('%s cannot be opened: %s' % (self._path, e))
      try:
         try:
            app_id = conn.execute('PRAGMA application_id').fetchone()[0]
            tables = [r[0] for r in conn.execute(
               "SELECT name FROM sqlite_master WHERE type = 'table'")]
         except sqlite3.DatabaseError as e:
            raise ServerStoreError('%s is not a database: %s' % (self._path, e))
         if app_id == 0 and not tables:
            return True
         if app_id != SERVER_APPLICATION_ID:
            raise ServerStoreError(
               '%s is not a TR4W server log (application_id 0x%08X, expected '
               '0x%08X)' % (self._path, app_id, SERVER_APPLICATION_ID))
         try:
            row = conn.execute(
               "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
         except sqlite3.DatabaseError as e:
            raise ServerStoreError('%s: cannot read its schema_version: %s'
                                   % (self._path, e))
         if row is None or str(row[0]) != str(SCHEMA_VERSION):
            raise ServerStoreError(
               '%s has schema_version %r, this server needs %d'
               % (self._path, None if row is None else row[0], SCHEMA_VERSION))
         found = [r[1] for r in conn.execute('PRAGMA table_info(qso)')]
         if found != ['seq'] + self._names:
            raise ServerStoreError(
               "%s: the qso table is not seq plus the wire's columns in the "
               "wire's order" % self._path)
         try:
            report = [r[0] for r in conn.execute('PRAGMA integrity_check')]
         except sqlite3.DatabaseError as e:
            # A badly damaged file can fail the check by raising.
            report = [str(e)]
         if report != ['ok']:
            raise ServerStoreError('%s failed its integrity check: %s'
                                   % (self._path, '; '.join(report[:3])))
         return False
      finally:
         conn.close()

   def _create(self, conn):
      mode = conn.execute('PRAGMA journal_mode = WAL').fetchone()[0]
      log.debug('creating %s (journal_mode %s)', self._path, mode)
      conn.execute('BEGIN IMMEDIATE')
      try:
         conn.execute('PRAGMA application_id = %d' % SERVER_APPLICATION_ID)
         conn.execute(CREATE_META_SQL)
         conn.execute(build_create_table(self._columns))
         conn.execute(CREATE_INDEX_SQL)
         conn.execute("INSERT INTO meta (key, value) VALUES "
                      "('schema_version', ?)", (SCHEMA_VERSION,))
         conn.execute('COMMIT')
      except Exception:
         conn.execute('ROLLBACK')
         raise

   def close(self):
      if self._conn is not None:
         self.release()
         self._conn.close()
         self._conn = None

   # ------------------------------------------------------- hold / release

   def hold(self):
      """Begin ONE transaction for a run of offline QSOs.  Idempotent."""
      if not self._held:
         self._conn.execute('BEGIN IMMEDIATE')
         self._held = True

   def release(self):
      """Commit the held run.  Does nothing when no hold is in force.

      A caller must ACK a held run only AFTER this returns True (rule 11).
      Returns False when the commit failed: the run is then rolled back, the
      failure reported (see _fail), and nothing in it is durable.
      """
      if not self._held:
         return True
      try:
         self._conn.execute('COMMIT')
      except sqlite3.Error as e:
         self._fail(e, 'commit the held run')
         return False
      self._held = False
      return True

   def _fail(self, error, what):
      """Roll back, end any held run, report."""
      try:
         if self._conn.in_transaction:
            self._conn.execute('ROLLBACK')
      except sqlite3.Error:
         pass
      if self._held:
         self._held = False
         log.error('the held run was rolled back: its rows are not stored')
      log.error('cannot %s: %s', what, error)
      if self.on_write_failed is not None:
         self.on_write_failed(str(error))

   def _write(self, work, what):
      """Run work(conn) as one transaction, or inside the held one.

      Returns (True, result) or (False, None) after a failure (see _fail).
      """
      try:
         if self._held:
            return True, work(self._conn)
         self._conn.execute('BEGIN IMMEDIATE')
         try:
            result = work(self._conn)
         except Exception:
            self._conn.execute('ROLLBACK')
            raise
         self._conn.execute('COMMIT')
         return True, result
      except sqlite3.Error as e:
         self._fail(e, what)
         return False, None

   # ----------------------------------------------------------------- values

   def _bind(self, values):
      """A row as database values, or None when the row is rejected.

      A dict may omit columns; an omitted column takes its default, as an
      omitted field on the wire does.  Every '' becomes NULL; a numeric value
      is bound as an integer once it is known to be canonical digits.
      """
      if isinstance(values, dict):
         unknown = set(values) - set(self._names)
         if unknown:
            raise ValueError('no wire column named %s' % sorted(unknown)[0])
         values = [values.get(n, d) for n, d in zip(self._names, self._defaults)]
      if len(values) != len(self._names):
         log.warning('rejected a row of %d values; the schema has %d columns',
                     len(values), len(self._names))
         return None
      bound = []
      for name, value, is_num in zip(self._names, values, self._is_num):
         value = '' if value is None else str(value)
         if value == '':
            bound.append(None)
         elif is_num:
            n = try_canonical_int64(value)
            if n is None:
               log.warning('rejected a row: column %s is numeric and holds %r',
                           name, value)
               return None
            bound.append(n)
         else:
            bound.append(value)
      return bound

   # ------------------------------------------------------------- operations

   def _store(self, values, check_identity):
      bound = self._bind(values)
      if bound is None:
         return INSERT_REJECTED
      guid = bound[self._guid_index]
      identified = check_identity and guid is not None
      if identified:
         sql, params = self._insert_absent_sql, bound + [guid]
      else:
         sql, params = self._insert_sql, bound
      ok, rows = self._write(lambda c: c.execute(sql, params).rowcount,
                             'store a QSO')
      if not ok:
         return INSERT_FAILED
      if identified and rows == 0:
         return INSERT_DUPLICATE
      return INSERT_STORED

   def append(self, values):
      """Store a QSO unconditionally.  Returns an INSERT_* result."""
      return self._store(values, False)

   def insert_if_absent(self, values):
      """Store a QSO unless one with its guid is held.  Returns an INSERT_*.

      An empty guid names nothing and is stored every time.  INSERT_DUPLICATE
      means nothing was stored and nothing is to be relayed (an OFFLINEQSO is
      still acknowledged).
      """
      return self._store(values, True)

   def update_newest(self, values):
      """Rewrite the NEWEST QSO with this guid as a whole-row snapshot.

      Last writer wins; no edit counter; an omitted field is its default.  Only
      the newest copy changes.  Returns True unless the database failed: an edit
      for a guid not held, an edit with an empty guid, and a row that is not a
      row of this schema store nothing and are NOT failures (the caller relays
      and acknowledges as today; design 6.4, decision D7).
      """
      bound = self._bind(values)
      if bound is None:
         return True
      guid = bound[self._guid_index]
      if guid is None:
         return True
      ok, _ = self._write(
         lambda c: c.execute(self._update_sql, bound + [guid]).rowcount,
         'rewrite an edited QSO')
      return ok

   def holds(self, guid):
      """Does the log hold a QSO with this guid?  False for an empty one."""
      if guid in (None, ''):
         return False
      row = self._conn.execute(
         'SELECT 1 FROM qso WHERE guid = ? LIMIT 1', (guid,)).fetchone()
      return row is not None

   def clear(self):
      """Remove every QSO; seq keeps increasing.  (Back up first: design D9.)"""
      ok, _ = self._write(lambda c: c.execute('DELETE FROM qso'),
                          'clear the log')
      return ok

   def clear_flags(self, action):
      """Apply a bulk flag edit to every QSO row (rule 13).

      ACTION_SET_CLEAR_DUPESHEET sets clear_dupe_sheet = 1;
      ACTION_CLEAR_MULTS sets clear_mult_sheet = 1 and the four mult flags to 0.
      Only rows whose record_kind is 'QSO'.  False for an empty store.
      """
      if action == ACTION_SET_CLEAR_DUPESHEET:
         sets = '%s = 1' % CLEAR_DUPE_SHEET_COLUMN
      elif action == ACTION_CLEAR_MULTS:
         sets = ', '.join(['%s = 1' % CLEAR_MULT_SHEET_COLUMN] +
                          ['%s = 0' % n for n in MULT_FLAG_COLUMNS])
      else:
         raise ValueError('unknown action %r' % (action,))
      if self.count() <= 0:
         return False
      sql = 'UPDATE qso SET %s WHERE %s = ?' % (sets, RECORD_KIND_COLUMN)
      ok, _ = self._write(lambda c: c.execute(sql, (RECORD_KIND_QSO,)),
                          'change the QSO flags')
      return ok

   def max_number_sent(self):
      """COALESCE(MAX(serial_sent), 0) over every row (rule 13)."""
      return self._conn.execute(
         'SELECT COALESCE(MAX(%s), 0) FROM qso' % SERIAL_SENT_COLUMN
      ).fetchone()[0]

   def get_meta(self, key, default=None):
      """The value of a meta row (rule 2's table), or default when absent."""
      row = self._conn.execute(
         'SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
      return default if row is None else row[0]

   def set_meta(self, key, value):
      """Set a meta row (insert or replace).  False after a database failure.

      The server's `contest` lives here (design 13.7 ruling 4): the contest id
      the first accepted station announced.  '' means none.
      """
      ok, _ = self._write(
         lambda c: c.execute('INSERT OR REPLACE INTO meta (key, value) '
                             'VALUES (?, ?)', (key, value)),
         'set meta %s' % key)
      return ok

   def backup(self, dest_path):
      """Copy the whole database to dest_path with SQLite's online backup.

      For Clear-all-logs (design D9): the copy is taken BEFORE the clear and is
      an ordinary server log, openable by this class.  Raises sqlite3.Error or
      OSError when the copy cannot be made; the caller must not clear then.  A
      held run is not part of the copy (the backup sees what is committed).
      """
      if os.path.exists(dest_path):
         raise FileExistsError('backup target exists: %s' % dest_path)
      dest = sqlite3.connect(dest_path)
      try:
         self._conn.backup(dest)
      except Exception:
         dest.close()
         try:
            os.remove(dest_path)
         except OSError:
            pass
         raise
      dest.close()

   def count(self):
      """The number of rows, committed or inside the held run."""
      return self._conn.execute('SELECT COUNT(*) FROM qso').fetchone()[0]

   def read_all(self):
      """Every QSO in arrival order, as lists of wire strings (rule 10).

      One read transaction on a read-only connection of its own: a snapshot of
      what is committed, so rows of a still-held run are NOT in it.
      """
      conn = _ro_connect(self._path)
      try:
         conn.execute('BEGIN')
         rows = conn.execute(self._select_sql).fetchall()
         conn.execute('COMMIT')
      finally:
         conn.close()
      return [['' if v is None else str(v) for v in r] for r in rows]
